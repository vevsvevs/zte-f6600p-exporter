# SPDX-License-Identifier: AGPL-3.0-only
"""Shared desktop validation, worker mailbox and local workspace helpers.

Both desktop renderers depend on this module, not on each other's toolkits.
"""
from __future__ import annotations

import codecs
import os
import queue
import re
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from zte_backup import MAX_CONFIG_SIZE
from zte_files import CancelledError, Result, SERIAL, backup_path, read_input, safe_write
from zte_http import private_ipv4


@dataclass(frozen=True)
class RouterRequest:
    host: str
    username: str
    password: str = field(repr=False)
    output_dir: Path
    full: bool = True
    report: bool = True
    keep_telnet: bool = False


@dataclass(frozen=True)
class UnpackRequest:
    source: Path
    output_dir: Path
    password: str = field(default='', repr=False)
    serial: str = ''
    mac1: str = ''
    report: bool = True


@dataclass(frozen=True)
class RebuildRequest:
    source: Path
    output_dir: Path
    password: str = field(repr=False)
    serial: str


def _output_dir(value: str | Path) -> Path:
    if not str(value).strip():
        raise ValueError('Choose an output folder.')
    directory = Path(str(value).strip()).expanduser().absolute()
    if not directory.is_dir():
        raise ValueError('Choose an existing output folder.')
    return directory


def make_router_request(host: str, username: str, password: str, output_dir: str | Path,
                        *, full: bool, report: bool, keep_telnet: bool,
                        authorized: bool) -> RouterRequest:
    address, username = private_ipv4(host.strip()), username.strip()
    if not username or not password:
        raise ValueError('Enter your WEB username and password.')
    if full and not authorized:
        raise ValueError('Confirm that you own or may administer this router.')
    return RouterRequest(address, username, password, _output_dir(output_dir),
                         full, report, keep_telnet if full else False)


def make_unpack_request(source: Path, kind: str, output_dir: str | Path, *,
                        password: str = '', serial: str = '', mac1: str = '',
                        report: bool = True) -> UnpackRequest:
    directory = _output_dir(output_dir)
    source = Path(source).absolute()
    if not source.is_file():
        raise ValueError('The selected backup is no longer available.')
    if kind == 'web':
        if not password:
            raise ValueError('Enter the original backup password.')
        return UnpackRequest(source, directory, password, report=report)
    if kind != 'native':
        raise ValueError('Select a WEB backup or a native Type 6 database.')
    serial = serial.strip().upper()
    if not (SERIAL.fullmatch(serial) or re.fullmatch(r'[0-9A-F]{8}', serial)):
        raise ValueError('Enter the GPON serial or its eight hexadecimal digits.')
    mac_text = mac1.strip().replace(':', '').replace('-', '').upper()
    if not re.fullmatch(r'[0-9A-F]{12}', mac_text):
        raise ValueError('Enter a valid MAC1 address (six hexadecimal bytes).')
    mac_text = ':'.join(mac_text[i:i + 2] for i in range(0, 12, 2))
    return UnpackRequest(source, directory, serial=serial, mac1=mac_text, report=False)


def make_rebuild_request(source: Path, output_dir: str | Path, password: str,
                         confirmation: str, serial: str) -> RebuildRequest:
    if not password:
        raise ValueError('Choose a WEB restore password.')
    if password != confirmation:
        raise ValueError('The passwords do not match.')
    serial = serial.strip().upper()
    if not SERIAL.fullmatch(serial):
        raise ValueError('Enter four vendor letters and eight hexadecimal digits (e.g. ZTEG12345678).')
    path = Path(source).absolute()
    if path.is_dir():
        path = path / 'webcfg_dbase.xml'
    if not path.is_file():
        raise ValueError('The XML source is no longer available.')
    directory = _output_dir(output_dir)
    if backup_path(path, directory).exists():
        raise ValueError('The output backup already exists. Choose another folder.')
    return RebuildRequest(path, directory, password, serial)


def make_telnet_credentials(username: str, password: str) -> tuple[str, str]:
    if any(c in value for value in (username, password) for c in ('\n', '\r', '\x00')):
        raise ValueError('Invalid Telnet credentials.')
    username = username.strip()
    if not username or not password:
        raise ValueError('Enter both Telnet credentials, or skip Telnet.')
    return username, password


@dataclass(frozen=True)
class FileInfo:
    path: Path
    kind: str


def inspect_file(path: Path) -> FileInfo:
    actual, kind, _ = read_input(path)
    return FileInfo(actual, kind)


@dataclass
class _Prompt:
    ready: threading.Event = field(default_factory=threading.Event)
    answer: tuple[str, str] | None = None


@dataclass(frozen=True)
class _Outcome:
    value: object = None
    message: str = ''
    cancelled: bool = False


class Worker:
    """One operation and its UI event mailbox. No Tk calls in this class."""

    def __init__(self, operation: Callable, *, secrets=()):
        self.events = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._prompt: _Prompt | None = None
        self._operation = operation
        self._secrets = list(filter(None, secrets))
        self.thread = threading.Thread(target=self._run, name='zte-job', daemon=False)

    def start(self):
        self.thread.start()

    def cancelled(self):
        return self._stop.is_set()

    def request_cancel(self):
        self._stop.set()
        with self._lock:
            if self._prompt is not None:
                self._prompt.answer = None
                self._prompt.ready.set()

    def _redact(self, message, limit=2000):
        text = str(message)
        with self._lock:
            for secret in self._secrets:
                text = text.replace(secret, '[hidden]')
        return text.strip()[:limit]

    def progress(self, message):
        self.events.put(('progress', self._redact(message)))

    def ask_telnet(self):
        # The worker waits on an event rather than creating a GUI dialog.
        with self._lock:
            if self.cancelled():
                return None
            prompt = self._prompt = _Prompt()
            self.events.put(('telnet', prompt))
        prompt.ready.wait()
        with self._lock:
            answer = None if self.cancelled() else prompt.answer
            prompt.answer = None
            self._prompt = None
        return answer

    def respond(self, prompt, answer):
        with self._lock:
            if prompt is self._prompt and not prompt.ready.is_set():
                if answer and not self.cancelled():
                    self._secrets.extend(filter(None, answer[1:]))
                    prompt.answer = answer
                prompt.ready.set()

    def _run(self):
        try:
            value = self._operation(self)
            if isinstance(value, Result):
                value = Result(value.path, self._redact(value.warning, limit=6000))
            outcome = _Outcome(value=value)
        except CancelledError as exc:
            outcome = _Outcome(message=self._redact(exc), cancelled=True)
        except (ValueError, OSError) as exc:
            # Workflow validation errors are user-facing, protocol failures are
            # handled by the workflow itself. Mask all explicitly entered secrets.
            outcome = _Outcome(message=self._redact(exc) or 'Operation failed.')
        except Exception as exc:
            # In particular, never dump arbitrary firmware/network response text.
            outcome = _Outcome(message=f'Operation failed ({type(exc).__name__}).')
        finally:
            with self._lock:
                self._secrets.clear()
                self._operation = None
        self.events.put(('done', outcome))


# A bounded preview leaves full-sized XML available to an external text editor.
PREVIEW_LIMIT = 2 * 1024 * 1024
WEB_XML = 'webcfg_dbase.xml'
EXPORT_FILES = {
    WEB_XML: 'Decrypted WEB configuration',
    'webcfg_creds.txt': 'Account and service credentials report',
    'telnet_show2.txt': 'Internal device parameters (including GPON identity)',
    'telnet_dbase.xml': 'Decrypted internal configuration database',
    'telnet_creds.txt': 'Telnet connection details',
}


EXPORT_LABELS = {
    WEB_XML: 'WEB configuration',
    'webcfg_creds.txt': 'Account credentials',
    'telnet_show2.txt': 'Device parameters',
    'telnet_dbase.xml': 'Internal database',
    'telnet_creds.txt': 'Telnet details',
}

def _regular_file(path: Path) -> bool:
    """Only use regular files directly inside the selected workspace."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _bounded_read(path: Path, limit: int) -> tuple[bytes, bool]:
    """Read no more than limit + 1 bytes, refusing non-regular files and links."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError('Not a regular file')
    flags = (os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
             | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        after = os.fstat(stream.fileno())
        if not stat.S_ISREG(after.st_mode) or not os.path.samestat(before, after):
            raise ValueError('File changed while opening; refresh the workspace')
        data = stream.read(limit + 1)
    return data[:limit], len(data) > limit


def _preview_text(data: bytes, xml: bool) -> str:
    """Decode only for display; the source bytes are never rewritten."""
    encoding = 'utf-8-sig'
    for marker, candidate in ((codecs.BOM_UTF32_LE, 'utf-32'),
                              (codecs.BOM_UTF32_BE, 'utf-32'),
                              (codecs.BOM_UTF16_LE, 'utf-16'),
                              (codecs.BOM_UTF16_BE, 'utf-16')):
        if data.startswith(marker):
            encoding = candidate
            break
    else:
        if xml:
            if data.startswith(b'\x00\x00\x00<'):
                encoding = 'utf-32-be'
            elif data.startswith(b'<\x00\x00\x00'):
                encoding = 'utf-32-le'
            elif data.startswith(b'\x00<'):
                encoding = 'utf-16-be'
            elif data.startswith(b'<\x00'):
                encoding = 'utf-16-le'
            else:
                declaration = re.match(rb"(?:\xef\xbb\xbf)?\s*<\?xml\s+[^?]{0,300}?\bencoding\s*=\s*['\"]([A-Za-z0-9._-]+)['\"]", data)
                if declaration:
                    encoding = declaration.group(1).decode('ascii')
    try:
        return data.decode(encoding, 'replace')
    except (LookupError, UnicodeError, TypeError):
        return data.decode('utf-8-sig', 'replace')


def preserve_xml_copy(source: Path, *, explicit_xml: bool = False, limit: int = MAX_CONFIG_SIZE) -> Path:
    """Create a uniquely named, private, byte-exact copy before editing."""
    if not _rebuildable_xml(source, explicit_xml=explicit_xml):
        raise ValueError('Only WEB XML files can be edited here')
    data, truncated = _bounded_read(source, limit)
    if truncated:
        raise ValueError('WEB XML exceeds the configuration size limit')
    for n in range(1, 1000):
        suffix = '' if n == 1 else f'-{n}'
        copy = source.with_name(f'{source.stem}.original{suffix}.xml')
        try:
            safe_write(copy, data)
            return copy
        except FileExistsError:
            continue
    raise ValueError('Could not allocate a unique original XML copy')



def _rebuildable_xml(path: Path, *, explicit_xml: bool = False) -> bool:
    """The native Telnet database is not a WEB backup source."""
    return (explicit_xml or path.suffix.casefold() == '.xml') and path.name.casefold() != 'telnet_dbase.xml'


def _describe_size(path: Path) -> str:
    size = path.lstat().st_size
    if size < 1024:
        return f'{size:,} bytes'
    if size < 1024 * 1024:
        return f'{size / 1024:,.1f} KiB'
    return f'{size / (1024 * 1024):,.1f} MiB'


def workspace_files(folder: Path, extra: Path | None = None) -> list[Path]:
    """List known outputs plus the single explicitly opened local XML/CFG."""
    if folder.is_symlink() or not folder.is_dir():
        return []
    found = [folder / name for name in EXPORT_FILES if _regular_file(folder / name)]
    found.extend(path for path in sorted(folder.glob('*_repacked.cfg'), key=lambda p: p.name.casefold())
                 if _regular_file(path))
    if extra and extra.parent == folder and extra not in found and _regular_file(extra):
        found.append(extra)
    return found


