# SPDX-License-Identifier: AGPL-3.0-only
"""Local backup operations shared by the console and the desktop app."""
from __future__ import annotations

import datetime
import hashlib
import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from zte_backup import (
    MAGIC, MAX_BACKUP_SIZE, MAX_CONFIG_SIZE, PAYLOAD_MAGIC, ZTE_IV,
    decrypt_backup, pack_web_backup, unpack_zte_chunks,
)
from zte_report import make_credentials_text


def decrypt_internal_config(blob: bytes, gpon_sn: str, router_mac: str) -> bytes:
    """Decrypt the router's native Type-6 user DB without modifying the router.

    This is NOT the WEB backup encryption: the key uses the router GPON serial
    suffix and its own MAC1 (byte-reversed). The PC's MAC is irrelevant here.
    """
    if len(blob) < 88 or len(blob) > MAX_CONFIG_SIZE:
        raise ValueError('Unexpected internal DB size')
    magic, kind = struct.unpack_from('>II', blob)
    if (magic, kind) != (PAYLOAD_MAGIC, 6):
        raise ValueError('Internal file is not a raw Type-6 ZTE DB')
    plain_len, cipher_len, following = struct.unpack_from('>III', blob, 60)
    if (plain_len < 60 or cipher_len % 16 or plain_len > cipher_len or
            cipher_len != len(blob)-72 or following != 0):
        raise ValueError('Unexpected encrypted internal DB layout')

    serial = gpon_sn.strip().upper()
    if re.fullmatch(r'[A-Z]{4}[0-9A-F]{8}', serial):
        serial = serial[4:]
    if not re.fullmatch(r'[0-9A-F]{8}', serial):
        raise ValueError('GPON serial suffix must contain exactly 8 hex digits')
    mac_text = router_mac.replace(':', '').replace('-', '').strip()
    if not re.fullmatch(r'[0-9A-Fa-f]{12}', mac_text):
        raise ValueError('Router MAC1 is not a valid six-byte MAC')
    key_material = serial + bytes.fromhex(mac_text)[::-1].hex()
    key = hashlib.sha256(key_material.encode('ascii')).digest()
    iv = hashlib.sha256(ZTE_IV).digest()[:16]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    unwrapped = (decryptor.update(blob[72:]) + decryptor.finalize())[:plain_len]
    return unpack_zte_chunks(unwrapped)


def show2_value(raw_telnet: str, key: str) -> str | None:
    match = re.search(r'(?im)^[ \t]*' + re.escape(key) +
                      r'[ \t]*\[ID:[ \t]*\d+\][ \t]+is set to[ \t]+([^\r\n]+)', raw_telnet)
    return match.group(1).strip() if match else None


@dataclass(frozen=True)
class Result:
    """The created directory or backup, even if a secondary job failed."""

    path: Path
    warning: str = ''


def safe_write(path: Path, contents: bytes) -> None:
    """Create one private binary file, never replacing an existing entry."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(contents)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def new_output_dir(parent: Path) -> Path:
    if not parent.is_dir():
        raise ValueError(f'Choose an existing output folder: {parent}')
    stamp = datetime.datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')
    base = parent.absolute() / f'zte_export_{stamp}'
    for n in range(1000):
        folder = base if n == 0 else base.with_name(f'{base.name}_{n}')
        try:
            folder.mkdir(mode=0o700)
            return folder
        except FileExistsError:
            continue
    raise FileExistsError('Cannot allocate a unique export folder')


def read_limited(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError(f'Expected an existing file: {path}')
    with path.open('rb') as stream:
        if os.fstat(stream.fileno()).st_size > limit:
            raise ValueError(f'Input exceeds {limit:,} bytes')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'Input exceeds {limit:,} bytes')
    if not data:
        raise ValueError('The input file is empty')
    return data


def read_input(path: Path) -> tuple[Path, str, bytes]:
    if path.is_dir():
        path = path / 'webcfg_dbase.xml'
    data = read_limited(path, MAX_BACKUP_SIZE)
    if data.startswith(struct.pack('>II', PAYLOAD_MAGIC, 6)):
        kind = 'native'
    elif MAGIC in data:
        kind = 'web'
    elif path.suffix.lower() == '.xml' or data.lstrip().startswith(
            (b'<', b'\xef\xbb\xbf', b'\xff\xfe', b'\xfe\xff', b'\0<', b'\0\0\xfe\xff')):
        kind = 'xml'
    else:
        raise ValueError('Unrecognized file. Select a WEB backup, Type 6 database or WEB XML.')
    return path, kind, data


def serial_hint(directory: Path) -> str:
    """An adjacent readout is optional and must never prevent manual entry."""
    path = directory / 'telnet_show2.txt'
    try:
        if path.is_symlink() or not path.is_file():
            return ''
        text = read_limited(path, 2_000_000).decode('utf-8-sig', 'replace')
    except (OSError, ValueError):
        return ''
    sn = show2_value(text, 'GPONSN') or ''
    if re.fullmatch(r'[0-9A-Fa-f]{8}', sn):
        sn = (show2_value(text, 'VENDORID') or '') + sn
    return sn.upper() if SERIAL.fullmatch(sn) else ''


SERIAL = re.compile(r'[A-Za-z]{4}[0-9A-Fa-f]{8}')


def backup_path(source: Path, destination: Path | None = None) -> Path:
    return (destination or source.parent) / f'{source.stem}_repacked.cfg'


def rebuild(source: Path, xml: bytes, password: str, serial: str,
            destination: Path | None = None) -> Result:
    output = backup_path(source, destination)
    if output.exists():
        raise FileExistsError(f'Backup already exists: {output}')
    if not password:
        raise ValueError('Choose a backup password')
    serial = serial.strip()
    if not SERIAL.fullmatch(serial):
        raise ValueError('Enter four vendor letters and eight hexadecimal digits, e.g. ZTEG12345678.')
    board = serial[:4].upper().encode('ascii') + bytes.fromhex(serial[4:])
    header = f'Board S/N:{board.hex().upper()}\n'.encode('ascii')
    backup = header + pack_web_backup(xml, password)
    if decrypt_backup(backup, password) != xml:
        raise ValueError('Rebuilt backup failed verification')
    safe_write(output, backup)
    return Result(output.absolute())


def save_xml(parent: Path, filename: str, xml: bytes) -> Path:
    out = new_output_dir(parent)
    try:
        safe_write(out / filename, xml)
    except BaseException:
        # Only remove the empty folder that we just created.
        try:
            out.rmdir()
        except OSError:
            pass
        raise
    return out


def save_web(parent: Path, xml: bytes, blob: bytes, report: bool,
             statuses: dict[str, str] | None = None) -> Result:
    out = save_xml(parent, 'webcfg_dbase.xml', xml)
    if report:
        try:
            text = make_credentials_text(xml, blob, statuses)
            safe_write(out / 'webcfg_creds.txt', text.encode('utf-8'))
        except (OSError, ValueError, LookupError) as exc:
            return Result(out, f'XML saved. Report unavailable ({type(exc).__name__}).')
    return Result(out)


def unpack_web(blob: bytes, password: str, parent: Path, report: bool = False) -> Result:
    if not password:
        raise ValueError('Enter the backup password')
    xml = decrypt_backup(blob, password)
    return save_web(parent, xml, blob, report)


def unpack_native(blob: bytes, serial: str, mac: str, parent: Path) -> Result:
    xml = decrypt_internal_config(blob, serial, mac)
    return Result(save_xml(parent, 'telnet_dbase.xml', xml))
