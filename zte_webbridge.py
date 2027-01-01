# SPDX-License-Identifier: AGPL-3.0-only
"""Narrow, renderer-independent API for the embedded local desktop workbench.

The host exposes only WEB_API_METHODS. Native dialogs admit paths, opaque IDs
refer to results in a single workspace, and the renderer never receives a
general-purpose filesystem or shell API. A thread-safe mailbox keeps WebView
callbacks, router work and native window teardown separate.
"""
from __future__ import annotations

import queue
import threading
import uuid
from pathlib import Path
from typing import Protocol

from zte_backup import MAX_CONFIG_SIZE
from zte_desktop_core import (
    EXPORT_FILES, EXPORT_LABELS, PREVIEW_LIMIT, FileInfo, Worker, _Outcome,
    _bounded_read, _describe_size, _preview_text, _rebuildable_xml, _regular_file,
    inspect_file, make_rebuild_request, make_router_request,
    make_telnet_credentials, make_unpack_request, preserve_xml_copy,
    workspace_files,
)
from zte_files import Result, serial_hint
from zte_workflows import export_router, native_identity_hint, open_backup, rebuild_backup


WEB_API_METHODS = (
    'state', 'browse_file', 'browse_folder', 'browse_output', 'connect', 'unpack',
    'dismiss_unpack', 'select', 'preview', 'refresh', 'open_folder', 'edit_xml',
    'rebuild_info', 'rebuild', 'cancel', 'answer_telnet',
)


class Platform(Protocol):
    """Native dialogs and OS integration, supplied only by the trusted host."""

    def choose_file(self, initial: Path) -> Path | None: ...
    def choose_folder(self, initial: Path) -> Path | None: ...
    def open_folder(self, folder: Path) -> None: ...
    def edit_file(self, path: Path) -> None: ...


def _ok(**payload):
    return {'ok': True, **payload}


def _error(message: str):
    return {'ok': False, 'error': message}


def _form_text(form, key, *, default='', limit=4096):
    if not isinstance(form, dict):
        raise ValueError('Invalid form input.')
    value = form.get(key, default)
    if not isinstance(value, str) or len(value) > limit or '\x00' in value:
        raise ValueError('Invalid form input.')
    return value


def _form_flag(form, key, default=False):
    if not isinstance(form, dict):
        raise ValueError('Invalid form input.')
    value = form.get(key, default)
    if not isinstance(value, bool):
        raise ValueError('Invalid form input.')
    return value


def _real_directory(path: Path) -> Path:
    """Canonical existing directory; later use refuses a replaced/symlinked one."""
    try:
        actual = path.expanduser().absolute().resolve(strict=True)
        if actual.is_dir() and not actual.is_symlink():
            return actual
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValueError('Choose an existing folder.')


def _same_directory(path: Path) -> bool:
    try:
        return (not path.is_symlink() and path.is_dir()
                and path.resolve(strict=True) == path)
    except (OSError, RuntimeError, ValueError):
        return False


class WebBridge:
    """Application state and the small native capability surface sent to WebView."""

    def __init__(self, platform: Platform):
        self._platform = platform
        self._lock = threading.RLock()
        self._worker: Worker | None = None
        self._outcome: _Outcome | None = None
        self._job: str | None = None
        self._prompt = None
        self._closing = self._native_busy = False
        self._output_dir = _real_directory(Path.home())
        self._folder: Path | None = None
        self._selected: str | None = None
        self._extra: Path | None = None
        self._extra_kind: str | None = None
        self._paths: dict[str, Path] = {}
        self._file_list: list[dict] = []
        self._unpack: FileInfo | None = None
        self._unpack_fields: dict | None = None
        self._status = 'Ready'
        self._activity: list[str] = []
        self._notice: str = ''
        self._outputs: set[Path] = {self._output_dir}

    def _record(self, message):
        self._status = message
        self._activity.append(message)
        self._activity = self._activity[-100:]

    def _require_idle(self):
        self._pump()
        if self._closing:
            raise ValueError('Closing the workbench.')
        if self._native_busy or self._worker is not None:
            raise ValueError('Wait for the current operation to finish.')

    def _allow_output(self, path: Path) -> Path:
        actual = _real_directory(path)
        # Keep a bounded, per-launch admission list. Paths are not persisted.
        if len(self._outputs) > 256:
            self._outputs = {self._output_dir}
            if self._folder is not None:
                self._outputs.add(self._folder)
            if self._unpack is not None:
                self._outputs.add(self._unpack.path.parent)
        self._outputs.add(actual)
        return actual

    def _admitted_output(self, form):
        value = _form_text(form, 'output_dir')
        if not value:
            raise ValueError('Select the output folder with Browse.')
        # All admitted paths are canonical and displayed exactly in forms.
        # Check membership before filesystem queries to avoid a path oracle.
        path = Path(value)
        if path not in self._outputs or not _same_directory(path):
            raise ValueError('Select the output folder with Browse.')
        return path

    def _initial_dir(self):
        return self._folder if self._folder and _same_directory(self._folder) else self._output_dir

    def _file_kind(self, path: Path) -> str:
        if path == self._extra and self._extra_kind == 'xml':
            return 'xml'
        suffix = path.suffix.casefold()
        if suffix == '.xml':
            return 'xml'
        if suffix == '.cfg':
            return 'backup'
        if path.name.casefold() == 'webcfg_creds.txt':
            return 'report'
        return 'text'

    def _can_rebuild(self, path: Path) -> bool:
        return _rebuildable_xml(path, explicit_xml=self._file_kind(path) == 'xml')

    def _refresh_workspace(self, preferred: Path | None = None):
        old = self._paths
        previous = preferred or old.get(self._selected)
        self._paths = {}
        self._file_list = []
        if self._folder is None or not _same_directory(self._folder):
            self._selected = None
            self._folder = self._extra = self._extra_kind = None
            return
        existing_ids = {path: token for token, path in old.items()}
        for path in workspace_files(self._folder, self._extra):
            token = existing_ids.get(path) or uuid.uuid4().hex
            kind = self._file_kind(path)
            if not _regular_file(path):
                continue
            try:
                size = _describe_size(path)
            except OSError:
                continue
            self._paths[token] = path
            self._file_list.append({
                'id': token,
                'name': path.name,
                'label': EXPORT_LABELS.get(path.name, path.name),
                'description': EXPORT_FILES.get(path.name, {
                    'xml': 'WEB XML configuration',
                    'backup': 'Encrypted WEB restore file',
                    'report': 'Credentials report',
                    'text': 'Text report',
                }[kind]),
                'kind': kind,
                'size': size,
                'rebuildable': self._can_rebuild(path),
            })
        self._selected = next((token for token, path in self._paths.items() if path == previous),
                              next(iter(self._paths), None))

    def _load_workspace(self, path: Path, kind: str | None = None):
        path = Path(path).absolute()
        if path.is_symlink():
            raise ValueError('The selected file or folder is a symbolic link.')
        if path.is_dir():
            folder = _real_directory(path)
            extra, extra_kind = None, None
        elif _regular_file(path) and (kind == 'xml' or path.suffix.casefold() in ('.xml', '.cfg', '.txt')):
            folder = _real_directory(path.parent)
            extra, extra_kind = folder / path.name, kind
        else:
            raise ValueError('Could not open the selected location.')
        # Invalidate every old opaque ID on a source switch, even when re-opening
        # the same directory. Refreshing alone keeps existing IDs stable.
        self._folder = self._allow_output(folder)
        self._extra, self._extra_kind = extra, extra_kind
        self._paths = {}
        self._selected = None
        self._refresh_workspace(preferred=extra)
        self._unpack = self._unpack_fields = None

    def _selected_path(self, token: str, *, rebuildable=False) -> Path:
        if not isinstance(token, str) or self._selected != token:
            raise ValueError('Select a file in the current workspace.')
        path = self._paths.get(token)
        if (path is None or self._folder is None or path.parent != self._folder
                or not _same_directory(self._folder) or not _regular_file(path)):
            raise ValueError('File is no longer available. Refresh the workspace.')
        if rebuildable and not self._can_rebuild(path):
            raise ValueError('Select a WEB XML configuration.')
        return path

    def _start(self, job, message, operation, *, secrets=()):
        self._job = job
        self._outcome = self._prompt = None
        self._notice = ''
        self._worker = Worker(operation, secrets=secrets)
        try:
            self._worker.start()
        except RuntimeError:
            self._worker = None
            self._job = None
            raise ValueError('Could not start the operation.') from None
        self._record(message)

    def _pump(self):
        """Must be called under the bridge lock; never wait for a running worker."""
        worker = self._worker
        if worker is None:
            return
        while True:
            try:
                event, value = worker.events.get_nowait()
            except queue.Empty:
                break
            if event == 'progress':
                self._record(value)
            elif event == 'telnet':
                if self._closing or worker.cancelled():
                    worker.respond(value, None)
                else:
                    self._prompt = value
                    self._record('Telnet credentials required.')
            elif event == 'done':
                self._outcome = value
        if worker.thread.is_alive():
            return
        if self._outcome is None:
            # A final event may have arrived after the first drain but before
            # is_alive() observed termination. Now that the thread is stopped,
            # the queue cannot grow again.
            if not worker.events.empty():
                self._pump()
                return
            # Even an abnormal worker exit must not permanently block closing.
            self._outcome = _Outcome(message='Operation ended unexpectedly.')
        worker.thread.join()
        job, outcome = self._job, self._outcome
        self._worker = self._prompt = self._outcome = None
        self._job = None
        if self._closing:
            self._record('Operation finished. Closing the workbench…')
            return
        self._finish(job, outcome)

    def _finish(self, job, outcome):
        if outcome.message:
            self._record(outcome.message)
            self._notice = outcome.message if not outcome.cancelled else ''
            return
        try:
            value = outcome.value
            if job == 'inspect':
                if not isinstance(value, FileInfo):
                    raise ValueError('Invalid configuration file.')
                if value.kind == 'xml':
                    self._load_workspace(value.path, kind='xml')
                    self._record('Workspace ready.')
                else:
                    parent = self._allow_output(value.path.parent)
                    serial, mac1 = ('', '') if value.kind != 'native' else native_identity_hint(parent)
                    self._unpack = value
                    self._unpack_fields = {
                        'kind': value.kind, 'name': value.path.name,
                        'serial': serial, 'mac1': mac1, 'output_dir': str(parent),
                    }
                    self._record('Choose decryption options.')
                return
            if not isinstance(value, Result):
                raise ValueError('Operation did not return a workspace.')
            self._load_workspace(value.path)
            self._record('Backup built.' if job == 'rebuild' else 'Configuration saved.')
            if value.warning:
                self._record('Output saved with notes.')
                self._activity.append(value.warning)
                self._notice = value.warning
        except (OSError, ValueError):
            self._record('Could not open the operation result.')
            self._notice = self._status

    def state(self):
        with self._lock:
            self._pump()
            busy = self._native_busy or self._worker is not None
            return _ok(
                busy=busy,
                job=self._job,
                cancellable=bool(self._worker and self._job == 'export'
                                 and not self._worker.cancelled() and not self._closing),
                status=self._status, activity=list(self._activity), notice=self._notice,
                folder=str(self._folder) if self._folder is not None else None,
                files=[dict(item) for item in self._file_list], selected=self._selected,
                output_dir=str(self._output_dir), closing=self._closing,
                unpack=dict(self._unpack_fields) if self._unpack_fields and not self._worker else None,
                telnet=self._prompt is not None and not self._closing,
            )

    def _inspect(self, path: Path) -> FileInfo:
        if not _regular_file(path):
            raise ValueError('Choose a regular configuration file, not a symbolic link.')
        return inspect_file(path)

    def _open_source(self, path: Path):
        """Trusted CLI/native-dialog entry point; never exposed to JavaScript."""
        with self._lock:
            try:
                self._require_idle()
                path = Path(path).expanduser().absolute()
                if path.is_symlink():
                    raise ValueError('Choose a file or folder, not a symbolic link.')
                if path.is_dir():
                    self._load_workspace(path)
                    self._notice = ''
                    self._record('Workspace ready.')
                elif _regular_file(path):
                    path = _real_directory(path.parent) / path.name
                    self._unpack = self._unpack_fields = None
                    self._start('inspect', 'Recognizing the configuration…',
                                lambda _: self._inspect(path))
                else:
                    raise ValueError('Choose an existing configuration file or folder.')
                return _ok()
            except (OSError, RuntimeError, ValueError) as exc:
                # The path was selected by a native chooser or the command line.
                message = str(exc) if isinstance(exc, ValueError) else 'Could not open the selected location.'
                self._record(message)
                self._notice = message
                return _error(message)

    def _choose_source(self, *, folder=False):
        with self._lock:
            try:
                self._require_idle()
                initial = self._initial_dir()
                self._native_busy = True
            except ValueError as exc:
                return _error(str(exc))
        # Never hold the bridge lock when the native modal is opened: the
        # GUI thread may concurrently be delivering the window's close event.
        try:
            native = self._platform.choose_folder if folder else self._platform.choose_file
            chosen = native(initial)
        except Exception:
            chosen = None
            failed = True
        else:
            failed = False
        with self._lock:
            self._native_busy = False
            if self._closing:
                return _error('Closing the workbench.')
            if failed:
                return _error('Could not open the native chooser.')
            if chosen is None:
                return _ok()
            path = Path(chosen)
            if folder and not path.is_dir():
                return _error('Choose an existing folder.')
            if not folder and path.is_dir():
                return _error('Choose a configuration file.')
            return self._open_source(path)

    def browse_file(self):
        return self._choose_source()

    def browse_folder(self):
        return self._choose_source(folder=True)

    def browse_output(self, initial=''):
        with self._lock:
            try:
                self._require_idle()
                start = self._output_dir
                if isinstance(initial, str) and initial and len(initial) <= 4096:
                    candidate = Path(initial).expanduser()
                    if candidate in self._outputs and _same_directory(candidate):
                        start = candidate
                self._native_busy = True
            except (ValueError, OSError):
                return _error('Choose an output folder after the current operation.')
        try:
            chosen = self._platform.choose_folder(start)
        except Exception:
            failed, chosen = True, None
        else:
            failed = False
        with self._lock:
            self._native_busy = False
            if self._closing:
                return _error('Closing the workbench.')
            if failed:
                return _error('Could not open the native chooser.')
            try:
                return _ok(path=str(self._allow_output(Path(chosen))) if chosen is not None else None)
            except (OSError, ValueError):
                return _error('Choose an existing folder.')

    def connect(self, form):
        with self._lock:
            try:
                self._require_idle()
                output = self._admitted_output(form)
                request = make_router_request(
                    _form_text(form, 'host'), _form_text(form, 'username'),
                    _form_text(form, 'password'), output,
                    full=_form_flag(form, 'full', True), report=_form_flag(form, 'report', True),
                    keep_telnet=_form_flag(form, 'keep_telnet'),
                    authorized=_form_flag(form, 'authorized'),
                )
                self._output_dir = output
                self._unpack = self._unpack_fields = None
                self._start('export', 'Starting router export…', lambda job: export_router(
                    request.host, request.username, request.password, request.output_dir,
                    full=request.full, report=request.report, keep_telnet=request.keep_telnet,
                    ask_telnet=job.ask_telnet, progress=job.progress, cancelled=job.cancelled,
                ), secrets=(request.password,))
                return _ok()
            except ValueError as exc:
                return _error(str(exc))
            except OSError:
                return _error('Could not start the router export.')

    def unpack(self, form):
        with self._lock:
            try:
                self._require_idle()
                if self._unpack is None:
                    raise ValueError('Open an encrypted backup first.')
                source = self._unpack.path
                if not _same_directory(source.parent) or not _regular_file(source):
                    raise ValueError('The selected backup is no longer available.')
                output = self._admitted_output(form)
                request = make_unpack_request(
                    source, self._unpack.kind, output,
                    password=_form_text(form, 'password'), serial=_form_text(form, 'serial'),
                    mac1=_form_text(form, 'mac1'), report=_form_flag(form, 'report'),
                )
                self._output_dir = output
                # Preserve only non-secret options for a retry if opening fails.
                self._unpack_fields.update(output_dir=str(output), serial=request.serial, mac1=request.mac1)
                self._start('unpack', 'Opening the encrypted configuration…', lambda job: open_backup(
                    request.source, request.password, request.output_dir,
                    serial=request.serial, mac=request.mac1, report=request.report, progress=job.progress,
                ), secrets=(request.password,))
                return _ok()
            except ValueError as exc:
                return _error(str(exc))
            except OSError:
                return _error('Could not start the decryption.')

    def dismiss_unpack(self):
        with self._lock:
            try:
                self._require_idle()
                self._unpack = self._unpack_fields = None
                self._notice = ''
                self._record('Open cancelled.')
                return _ok()
            except ValueError as exc:
                return _error(str(exc))

    def select(self, token):
        with self._lock:
            try:
                self._require_idle()
                path = self._paths.get(token) if isinstance(token, str) else None
                if (path is None or self._folder is None or not _same_directory(self._folder)
                        or not _regular_file(path)):
                    raise ValueError('Select an available file from the workspace.')
                self._selected = token
                return _ok()
            except ValueError as exc:
                return _error(str(exc))

    def preview(self, token):
        with self._lock:
            try:
                self._require_idle()
                path = self._selected_path(token)
                kind = self._file_kind(path)
                if kind not in ('xml', 'report', 'text'):
                    raise ValueError('This binary backup cannot be previewed.')
                data, truncated = _bounded_read(path, PREVIEW_LIMIT)
                text = _preview_text(data, xml=kind == 'xml').replace('\r\n', '\n').replace('\r', '\n')
                return _ok(text=text, truncated=truncated)
            except ValueError as exc:
                return _error(str(exc))
            except OSError:
                return _error('Could not read the file. Refresh the workspace or check permissions.')

    def refresh(self):
        with self._lock:
            try:
                self._require_idle()
                self._refresh_workspace()
                self._record('Workspace refreshed.')
                return _ok()
            except (ValueError, OSError):
                return _error('Could not refresh the workspace.')

    def open_folder(self):
        with self._lock:
            try:
                self._require_idle()
                folder = self._folder
                if folder is None or not _same_directory(folder):
                    raise ValueError('Select a workspace folder.')
                self._native_busy = True
            except ValueError as exc:
                return _error(str(exc))
        try:
            self._platform.open_folder(folder)
            return _ok()
        except Exception:
            return _error('Could not open the workspace folder.')
        finally:
            with self._lock:
                self._native_busy = False

    def edit_xml(self, token):
        with self._lock:
            try:
                self._require_idle()
                path = self._selected_path(token, rebuildable=True)
                # Same original-copy semantics as the console and Tk desktop.
                copy = preserve_xml_copy(path, explicit_xml=self._file_kind(path) == 'xml',
                                         limit=MAX_CONFIG_SIZE)
                self._native_busy = True
            except ValueError as exc:
                return _error(str(exc))
            except OSError:
                return _error('Could not preserve a copy of the original XML.')
        try:
            self._platform.edit_file(path)
            with self._lock:
                self._record(f'Original saved as {copy.name}. Edit the XML and refresh when done.')
            return _ok(copy=copy.name)
        except Exception:
            with self._lock:
                message = f'Original saved as {copy.name}, but the editor was not started.'
                self._record(message)
            return _error(message)
        finally:
            with self._lock:
                self._native_busy = False

    def rebuild_info(self, token):
        with self._lock:
            try:
                self._require_idle()
                path = self._selected_path(token, rebuildable=True)
                return _ok(name=path.name, serial=serial_hint(path.parent),
                           output_dir=str(self._allow_output(path.parent)))
            except ValueError as exc:
                return _error(str(exc))
            except OSError:
                return _error('Could not read the source configuration.')

    def rebuild(self, token, form):
        with self._lock:
            try:
                self._require_idle()
                path = self._selected_path(token, rebuildable=True)
                output = self._admitted_output(form)
                request = make_rebuild_request(
                    path, output, _form_text(form, 'password'), _form_text(form, 'confirmation'),
                    _form_text(form, 'serial'),
                )
                self._start('rebuild', 'Building the WEB backup…', lambda job: rebuild_backup(
                    request.source, request.password, request.serial, request.output_dir,
                    progress=job.progress,
                ), secrets=(request.password,))
                return _ok()
            except ValueError as exc:
                return _error(str(exc))
            except OSError:
                return _error('Could not start rebuilding the backup.')

    def cancel(self):
        with self._lock:
            self._pump()
            if self._worker is None or self._job != 'export':
                return _error('There is no router export to cancel.')
            self._worker.request_cancel()
            self._prompt = None
            self._record('Stopping export; waiting for the router session to close…')
            return _ok()

    def answer_telnet(self, form=None):
        with self._lock:
            self._pump()
            if self._worker is None or self._prompt is None or self._closing:
                return _error('There is no Telnet prompt.')
            try:
                answer = None if form is None else make_telnet_credentials(
                    _form_text(form, 'username'), _form_text(form, 'password'))
            except ValueError as exc:
                return _error(str(exc))
            self._worker.respond(self._prompt, answer)
            self._prompt = None
            self._record('Continuing export…' if answer is not None else 'Skipping Telnet login…')
            return _ok()

    def _request_close(self) -> bool:
        """Trusted host close event: request cancellation and report readiness."""
        with self._lock:
            self._pump()
            if not self._closing:
                self._closing = True
                self._unpack = self._unpack_fields = None
                if self._worker is not None:
                    if self._job == 'export':
                        self._worker.request_cancel()
                        self._prompt = None
                        self._record('Stopping export; waiting for the router session to close…')
                    else:
                        self._record('Waiting for the file operation to finish…')
            return self._worker is None and not self._native_busy

    def _can_close(self) -> bool:
        with self._lock:
            self._pump()
            return self._worker is None and not self._native_busy
