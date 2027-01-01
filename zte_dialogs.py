# SPDX-License-Identifier: AGPL-3.0-only
"""Compact, local-only task dialogs for the desktop workbench.

These forms collect input, never log in to hardware, and do not retain credentials.
All network and file operations are owned by the workbench's background task.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import tkinter as tk
from tkinter import filedialog, ttk

from zte_files import SERIAL, backup_path, serial_hint
from zte_http import private_ipv4
from zte_workflows import native_identity_hint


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


class _TaskDialog(tk.Toplevel):
    """A naturally sized modal with main-thread keyboard and focus handling."""

    wrap = 425

    def __init__(self, master, title: str, action: str, *, cancel='Cancel'):
        super().__init__(master)
        self.withdraw()
        self.title(title)
        self.transient(master.winfo_toplevel())
        self.resizable(True, False)
        self.result = None
        self._secrets = []
        self._first = None
        self._first_blank = None
        self._row = 0
        self.protocol('WM_DELETE_WINDOW', self.cancel)
        self.bind('<Escape>', lambda _event: self.cancel())
        self.bind('<Return>', self._on_return)

        self.outer = ttk.Frame(self, padding=(18, 15, 18, 14))
        self.outer.pack(fill='both', expand=True)
        self.form = ttk.Frame(self.outer)
        self.form.pack(fill='x', expand=True)
        self.form.columnconfigure(1, weight=1)

        self.error = tk.StringVar(self)
        self.error_label = ttk.Label(self.outer, textvariable=self.error, foreground='#a72824',
                                     wraplength=self.wrap, justify='left')
        # Reserve error space only when an error actually occurs.
        self.footer = ttk.Frame(self.outer)
        self.footer.pack(fill='x', pady=(13, 0), side='bottom')
        self.cancel_button = ttk.Button(self.footer, text=cancel, command=self.cancel)
        self.cancel_button.pack(side='right')
        self.submit_button = ttk.Button(self.footer, text=action, style='Primary.TButton',
                                        command=self.submit, default='active')
        self.submit_button.pack(side='right', padx=(0, 8))

    def description(self, text: str, *, wide=True, pady=(0, 10)):
        widget = ttk.Label(self.form, text=text, style='Muted.TLabel',
                           wraplength=self.wrap, justify='left')
        widget.grid(row=self._row, column=0, columnspan=2 if wide else 1,
                    sticky='ew', pady=pady)
        self._row += 1
        return widget

    def section(self, text: str):
        label = ttk.Label(self.form, text=text, style='Title.TLabel')
        # A lightweight native separator, not another boxed form.
        label.grid(row=self._row, column=0, columnspan=2, sticky='w', pady=(9, 3))
        self._row += 1

    def entry(self, label: str, value='', *, secret=False, browse=False) -> tk.StringVar:
        ttk.Label(self.form, text=label).grid(row=self._row, column=0, sticky='w',
                                              padx=(0, 12), pady=4)
        variable = tk.StringVar(self, value=str(value))
        frame = ttk.Frame(self.form) if browse else None
        widget = ttk.Entry(frame or self.form, textvariable=variable, show='•' if secret else '', width=29)
        if browse:
            widget.pack(side='left', fill='x', expand=True)
            ttk.Button(frame, text='Browse…', command=lambda: self._browse(variable)).pack(side='left', padx=(6, 0))
            frame.grid(row=self._row, column=1, sticky='ew', pady=4)
        else:
            widget.grid(row=self._row, column=1, sticky='ew', pady=4)
        if self._first is None:
            self._first = widget
        if self._first_blank is None and not value:
            self._first_blank = widget
        if secret:
            self._secrets.append(variable)
        self._row += 1
        return variable

    def control(self, widget, *, pady=3):
        widget.grid(row=self._row, column=0, columnspan=2, sticky='w', pady=pady)
        self._row += 1
        return widget

    def _browse(self, variable):
        initial = Path(variable.get()).expanduser()
        if not initial.is_dir():
            initial = Path.home()
        target = filedialog.askdirectory(parent=self, initialdir=str(initial), mustexist=True,
                                         title='Choose output folder')
        if target:
            variable.set(target)

    def _center(self):
        self.update_idletasks()
        width, height = max(460, self.winfo_reqwidth()), self.winfo_reqheight()
        parent = self.master.winfo_toplevel()
        center_x = parent.winfo_rootx() + parent.winfo_width() // 2
        center_y = parent.winfo_rooty() + parent.winfo_height() // 2
        x = max(0, min(center_x - width // 2, self.winfo_screenwidth() - width))
        y = max(0, min(center_y - height // 2, self.winfo_screenheight() - height - 44))
        self.minsize(width, height)
        self.geometry(f'{width}x{height}+{x}+{y}')

    def run(self):
        self._center()
        self.deiconify()
        self.wait_visibility()
        self.grab_set()
        first = self._first_blank or self._first
        if first is not None:
            first.focus_set()
        self.wait_window()
        return self.result

    def _on_return(self, event):
        if isinstance(event.widget, (ttk.Button, ttk.Checkbutton, ttk.Radiobutton)):
            event.widget.invoke()
        else:
            self.submit()
        return 'break'

    def _finish(self, result):
        self.result = result
        self.destroy()

    def destroy(self):
        # Clear the Tcl variables even when the owner destroys the modal.
        for variable in self._secrets:
            try:
                variable.set('')
            except tk.TclError:
                pass
        super().destroy()

    def cancel(self):
        self._finish(None)

    def submit(self):
        try:
            record = self.collect()
        except (ValueError, OSError) as exc:
            self.error.set(str(exc))
            if not self.error_label.winfo_manager():
                self.error_label.pack(fill='x', pady=(8, 0), before=self.footer)
            self.update_idletasks()
            self.geometry(f'{self.winfo_width()}x{self.winfo_reqheight()}')
            return
        self._finish(record)


class RouterDialog(_TaskDialog):
    def __init__(self, master, initial_dir: Path, *, host='192.168.1.1', username='user'):
        super().__init__(master, 'Connect to router', 'Export configuration')
        self.description('Enter the WEB credentials on the router label, or your administrator credentials.')
        self.host = self.entry('Router IPv4', host)
        self.username = self.entry('WEB username', username)
        self.password = self.entry('WEB password', secret=True)
        self.output_dir = self.entry('Save in', initial_dir, browse=True)
        self.section('Export scope')
        self.scope = tk.StringVar(self, value='full')
        scope = ttk.Frame(self.form)
        self.full_radio = ttk.Radiobutton(scope, text='Full export', variable=self.scope,
                                          value='full', command=self.update_scope)
        self.full_radio.pack(side='left', padx=(0, 14))
        self.web_radio = ttk.Radiobutton(scope, text='WEB only', variable=self.scope,
                                         value='web', command=self.update_scope)
        self.web_radio.pack(side='left')
        self.control(scope)
        self.scope_hint = self.description('', pady=(1, 5))
        self.authorized = tk.BooleanVar(self, value=False)
        self.report = tk.BooleanVar(self, value=True)
        self.keep_telnet = tk.BooleanVar(self, value=False)
        self._current_scope = None
        self._report_preferences = {'full': True, 'web': False}
        self.auth_check = self.control(ttk.Checkbutton(self.form,
            text='I own this router or may administer it', variable=self.authorized))
        self.report_check = self.control(ttk.Checkbutton(self.form,
            text='Save credentials report (plain text)', variable=self.report))
        self.keep_check = self.control(ttk.Checkbutton(self.form,
            text='Keep temporary Telnet access enabled', variable=self.keep_telnet))
        self.host.trace_add('write', lambda *_args: self.authorized.set(False))
        self.update_scope()

    def update_scope(self):
        scope = self.scope.get()
        if self._current_scope is not None:
            self._report_preferences[self._current_scope] = self.report.get()
        self._current_scope = scope
        self.report.set(self._report_preferences[scope])
        full = scope == 'full'
        self.authorized.set(False)
        self.keep_telnet.set(False)
        self.auth_check.state(['!disabled'] if full else ['disabled'])
        self.keep_check.state(['!disabled'] if full else ['disabled'])
        self.scope_hint.configure(text=(
            'Full WEB and Telnet export, using the administrator credentials in your backup if needed. '
            'Temporary Telnet access is closed by default.'
            if full else 'WEB settings available to your supplied account; no Telnet or second login.'))

    def collect(self):
        return make_router_request(self.host.get(), self.username.get(), self.password.get(),
                                   self.output_dir.get(), full=self.scope.get() == 'full',
                                   report=self.report.get(), keep_telnet=self.keep_telnet.get(),
                                   authorized=self.authorized.get())


class UnpackDialog(_TaskDialog):
    def __init__(self, master, source: Path, kind: str, initial_dir: Path):
        if kind not in ('web', 'native'):
            raise ValueError('Unsupported encrypted backup type.')
        super().__init__(master, 'Open backup', 'Decrypt')
        self.source, self.kind = Path(source), kind
        self.description(f'{self.source.name}\n' + (
            'WEB backup · decryption is local.' if kind == 'web' else
            'Native Type 6 database · enter the identity of its router.'))
        if kind == 'web':
            self.password = self.entry('Backup password', secret=True)
            self.serial = tk.StringVar(self)
            self.mac1 = tk.StringVar(self)
        else:
            serial, mac1 = native_identity_hint(self.source.parent)
            self.password = tk.StringVar(self)
            self.serial = self.entry('GPON serial', serial)
            self.mac1 = self.entry('MAC1', mac1)
        self.output_dir = self.entry('Save in', initial_dir, browse=True)
        self.report = tk.BooleanVar(self, value=False)
        if kind == 'web':
            self.control(ttk.Checkbutton(self.form, text='Save credentials report (plain text)',
                                         variable=self.report))
        self.description('A new export folder is created; the original file is not changed.', pady=(6, 0))

    def collect(self):
        return make_unpack_request(self.source, self.kind, self.output_dir.get(), password=self.password.get(),
                                   serial=self.serial.get(), mac1=self.mac1.get(), report=self.report.get())


class RebuildDialog(_TaskDialog):
    def __init__(self, master, source: Path):
        super().__init__(master, 'Create WEB backup', 'Create backup')
        path = Path(source).absolute()
        if path.is_dir():
            path /= 'webcfg_dbase.xml'
        self.source = path
        self.description(f'{path.name}\nChoose the password and GPON serial for the new WEB restore file.')
        self.password = self.entry('Restore password', secret=True)
        self.confirmation = self.entry('Repeat password', secret=True)
        self.serial = self.entry('GPON serial', serial_hint(path.parent))
        self.output_dir = self.entry('Save in', path.parent, browse=True)
        self.description(f'Output: {backup_path(path).name}\nExisting files will not be overwritten. Restore manually via the router WEB interface.', pady=(8, 0))

    def collect(self):
        return make_rebuild_request(self.source, self.output_dir.get(), self.password.get(),
                                    self.confirmation.get(), self.serial.get())


class TelnetDialog(_TaskDialog):
    def __init__(self, master):
        super().__init__(master, 'Existing Telnet access', 'Continue', cancel='Skip Telnet')
        self.description('The router already has a Telnet listener. Enter its credentials, or skip this step and keep the WEB export.')
        self.username = self.entry('Telnet username')
        self.password = self.entry('Telnet password', secret=True)

    def collect(self):
        return make_telnet_credentials(self.username.get(), self.password.get())


def router_dialog(master, initial_dir: Path) -> RouterRequest | None:
    return RouterDialog(master, initial_dir).run()


def unpack_dialog(master, source: Path, kind: str, initial_dir: Path) -> UnpackRequest | None:
    return UnpackDialog(master, source, kind, initial_dir).run()


def rebuild_dialog(master, source: Path) -> RebuildRequest | None:
    return RebuildDialog(master, source).run()


def telnet_dialog(master) -> tuple[str, str] | None:
    return TelnetDialog(master).run()
