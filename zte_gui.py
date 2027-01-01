# SPDX-License-Identifier: AGPL-3.0-only
"""Lightweight source-first configuration workbench, built with Python's Tk.

The desktop is a coordinator, not a second implementation of the protocol.
Blocking network/file work runs outside Tk; credential prompts always use Tk's
main thread. No job is abandoned while its protocol cleanup is still running.
"""
from __future__ import annotations

import argparse
import queue
import threading
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk
from typing import Callable

from zte_dialogs import router_dialog, unpack_dialog, rebuild_dialog, telnet_dialog
from zte_files import CancelledError, Result, read_input
from zte_viewer import WorkspaceView
from zte_workflows import export_router, open_backup, rebuild_backup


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


# A restrained palette and spacing shared with the modal dialogs and viewer.
BACKGROUND = '#f4f6f8'
FOREGROUND = '#243345'
MUTED = '#607183'
ACCENT = '#236594'


def configure_style(root):
    style = ttk.Style(root)
    if 'clam' in style.theme_names():
        style.theme_use('clam')
    default_font = font.nametofont('TkDefaultFont', root=root)
    default_font.configure(size=10)
    if root.tk.call('tk', 'windowingsystem') == 'win32':
        default_font.configure(family='Segoe UI')
    title_font = font.Font(root=root, font=default_font, name='WorkbenchTitle')
    title_font.configure(size=14, weight='bold')
    root._title_font = title_font
    style.configure('.', background=BACKGROUND, foreground=FOREGROUND,
                    font=default_font)
    style.configure('TFrame', background=BACKGROUND)
    style.configure('TLabel', background=BACKGROUND, foreground=FOREGROUND)
    style.configure('Title.TLabel', font=title_font)
    style.configure('Muted.TLabel', foreground=MUTED)
    style.configure('TButton', padding=(10, 5), borderwidth=1,
                    background='#ffffff', relief='flat')
    style.map('TButton', background=[('disabled', '#e9edf0'), ('pressed', '#dce7ee'),
                                     ('active', '#e7eef4')],
              foreground=[('disabled', '#8e9ba8')])
    style.configure('Primary.TButton', background=ACCENT, foreground='white')
    style.map('Primary.TButton', background=[('disabled', '#d3dde4'),
                                              ('pressed', '#174c72'), ('active', '#1d567f')],
              foreground=[('disabled', '#748b9c'), ('!disabled', 'white')])
    style.configure('TEntry', fieldbackground='white', padding=4)
    style.configure('TCheckbutton', padding=(0, 3))
    style.configure('TRadiobutton', padding=(0, 3))
    style.configure('Treeview', background='white', fieldbackground='white', rowheight=23)
    style.configure('Treeview.Heading', background='#e8edf2', padding=(6, 4))
    style.map('Treeview', background=[('selected', '#d5e5f1')],
              foreground=[('selected', '#173b57')])
    root.configure(background=BACKGROUND)


class Window(tk.Tk):
    """A single workspace; source choices and context actions open small dialogs."""

    def __init__(self):
        super().__init__()
        self.title('ZTE F6600P · Configuration workspace')
        self.geometry('560x280')
        self.minsize(500, 240)
        configure_style(self)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.worker: Worker | None = None
        self._job_kind = ''
        self._outcome: _Outcome | None = None
        self._close_after_job = False
        self._poll_id = None
        self.output_dir = Path.home()
        self.workspace_path: Path | None = None
        self.status = tk.StringVar(value='Ready')
        self._activity = []
        self._activity_open = False
        self._build()
        self.bind('<Control-n>', lambda _: self.connect_router())
        self.bind('<Control-o>', lambda _: self.open_file())
        self.bind('<Control-Shift-O>', lambda _: self.open_folder())
        self.bind('<Control-q>', lambda _: self.close())

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        toolbar = ttk.Frame(self, padding=(12, 10, 12, 8))
        toolbar.grid(row=0, column=0, sticky='ew')
        self.connect_button = ttk.Button(toolbar, text='Connect to router…',
                                         style='Primary.TButton', command=self.connect_router)
        self.file_button = ttk.Button(toolbar, text='Open file…', command=self.open_file)
        self.folder_button = ttk.Button(toolbar, text='Open folder…', command=self.open_folder)
        self.source_buttons = (self.connect_button, self.file_button, self.folder_button)
        for column, button in enumerate(self.source_buttons):
            button.grid(row=0, column=column, padx=(0, 7))
        ttk.Separator(self).grid(row=1, column=0, sticky='ew')
        self.workspace = WorkspaceView(self, self.rebuild_from_workspace, self.set_status)
        self.workspace.grid(row=2, column=0, sticky='nsew', padx=12, pady=(10, 8))
        ttk.Separator(self).grid(row=3, column=0, sticky='ew')
        bottom = self.bottom = ttk.Frame(self, padding=(12, 7, 12, 8))
        bottom.grid(row=4, column=0, sticky='ew')
        bottom.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(bottom, textvariable=self.status, style='Muted.TLabel',
                                      wraplength=480, justify='left')
        self.status_label.grid(row=0, column=0, sticky='w', padx=(0, 8))
        bottom.bind('<Configure>', self._wrap_status)
        self.spinner = ttk.Progressbar(bottom, mode='indeterminate', length=78)
        self.spinner.grid(row=0, column=1, padx=(0, 6))
        self.spinner.grid_remove()
        self.cancel_button = ttk.Button(bottom, text='Cancel export', command=self.cancel_job)
        self.cancel_button.grid(row=0, column=2, padx=(0, 6))
        self.cancel_button.grid_remove()
        self.activity_button = ttk.Button(bottom, text='Activity ▾', command=self.toggle_activity)
        self.activity_button.grid(row=0, column=3, sticky='e')
        self.activity_frame = ttk.Frame(self, padding=(12, 0, 12, 10))
        self.activity_frame.grid(row=5, column=0, sticky='ew')
        self.activity_frame.columnconfigure(0, weight=1)
        self.activity_text = tk.Text(self.activity_frame, height=5, wrap='word',
                                     font='TkDefaultFont', relief='flat', borderwidth=0,
                                     background='#ffffff', foreground=FOREGROUND,
                                     padx=8, pady=5, state='disabled')
        scroll = ttk.Scrollbar(self.activity_frame, command=self.activity_text.yview)
        self.activity_text.configure(yscrollcommand=scroll.set)
        self.activity_text.grid(row=0, column=0, sticky='ew')
        scroll.grid(row=0, column=1, sticky='ns')
        self.activity_frame.grid_remove()

    def _wrap_status(self, event=None):
        reserve = self.activity_button.winfo_reqwidth() + 24
        if self.worker is not None:
            reserve += self.spinner.winfo_reqwidth() + 8
            if self._job_kind == 'export':
                reserve += self.cancel_button.winfo_reqwidth() + 8
        width = event.width if event else self.bottom.winfo_width()
        self.status_label.configure(wraplength=max(140, width - reserve))

    def set_status(self, message):
        self.status.set(message)

    def _record(self, message):
        self.set_status(message)
        self._activity.append(message)
        self._activity = self._activity[-100:]
        if self._activity_open:
            self._paint_activity()

    def _paint_activity(self):
        self.activity_text.configure(state='normal')
        self.activity_text.delete('1.0', 'end')
        self.activity_text.insert('1.0', '\n'.join(self._activity))
        self.activity_text.configure(state='disabled')
        self.activity_text.see('end')

    def toggle_activity(self):
        self._activity_open = not self._activity_open
        self.activity_button.configure(text='Activity ▴' if self._activity_open else 'Activity ▾')
        if self._activity_open:
            self._paint_activity()
            self.activity_frame.grid()
        else:
            self.activity_frame.grid_remove()

    def connect_router(self):
        if self.worker is not None:
            return
        request = router_dialog(self, self.output_dir)
        if request is None:
            return
        self.output_dir = request.output_dir
        self._start('export', 'Starting router export…', lambda job: export_router(
            request.host, request.username, request.password, request.output_dir,
            full=request.full, report=request.report, keep_telnet=request.keep_telnet,
            ask_telnet=job.ask_telnet, progress=job.progress, cancelled=job.cancelled),
            secrets=(request.password,))

    def open_file(self):
        if self.worker is not None:
            return
        chosen = filedialog.askopenfilename(parent=self, title='Open a configuration',
            initialdir=str(self._initial_dir()), filetypes=[('Configurations', '*.cfg *.bin *.xml'),
                                                     ('All files', '*')])
        if chosen:
            self.open_source(Path(chosen))

    def open_folder(self):
        if self.worker is not None:
            return
        chosen = filedialog.askdirectory(parent=self, title='Open an export folder',
                                         initialdir=str(self._initial_dir()), mustexist=True)
        if chosen:
            self.open_workspace(Path(chosen))

    def _initial_dir(self):
        if self.workspace_path:
            return self.workspace_path if self.workspace_path.is_dir() else self.workspace_path.parent
        return self.output_dir

    def open_source(self, path):
        if self.worker is not None:
            return
        path = Path(path).expanduser().absolute()
        if path.is_dir():
            self.open_workspace(path)
        else:
            self._start('inspect', 'Recognizing the configuration…', lambda _: inspect_file(path))

    def open_workspace(self, path, *, kind=None):
        path = Path(path).absolute()
        try:
            self.workspace.set_path(path, kind=kind)
        except (OSError, ValueError):
            self._record('Could not open the selected location.')
            return False
        if self.workspace.folder is None:
            self.workspace_path = None
            self._record('Could not open the selected location.')
            return False
        if self.workspace_path is None:
            # Keep the launcher small; allocate space only when there is data.
            self.minsize(690, 470)
            width = max(790, self.winfo_width())
            height = max(548, self.winfo_height())
            self.geometry(f'{width}x{height}')
        self.workspace_path = path
        self.set_status('Workspace ready.')
        return True

    def rebuild_from_workspace(self, path):
        if self.worker is not None:
            return
        request = rebuild_dialog(self, Path(path))
        if request is None:
            return
        self._start('rebuild', 'Building the WEB backup…', lambda job: rebuild_backup(
            request.source, request.password, request.serial, request.output_dir,
            progress=job.progress), secrets=(request.password,))

    def _unpack(self, info):
        request = unpack_dialog(self, info.path, info.kind, info.path.parent)
        if request is None:
            self._record('Open cancelled.')
            return
        self.output_dir = request.output_dir
        self._start('unpack', 'Opening the encrypted configuration…', lambda job: open_backup(
            request.source, request.password, request.output_dir, serial=request.serial,
            mac=request.mac1, report=request.report, progress=job.progress),
            secrets=(request.password,))

    def _start(self, kind, message, operation, *, secrets=()):
        if self.worker is not None:
            return
        self._job_kind = kind
        self._outcome = None
        self.worker = Worker(operation, secrets=secrets)
        self._set_busy(True)
        self._record(message)
        self.worker.start()
        self._schedule_poll()

    def _set_busy(self, busy):
        for button in self.source_buttons:
            button.state(['disabled'] if busy else ['!disabled'])
        self.workspace.set_busy(busy)
        if busy:
            self.spinner.grid()
            self.spinner.start(18)
            if self._job_kind == 'export':
                self.cancel_button.state(['!disabled'])
                self.cancel_button.grid()
        else:
            self.spinner.stop()
            self.spinner.grid_remove()
            self.cancel_button.grid_remove()
        self._wrap_status()

    def _schedule_poll(self):
        self._poll_id = self.after(40, self._poll)

    def _poll(self):
        self._poll_id = None
        worker = self.worker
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
                answer = None
                try:
                    if not worker.cancelled():
                        answer = telnet_dialog(self)
                except tk.TclError:
                    self._record('Could not open the Telnet prompt; continuing without Telnet.')
                finally:
                    worker.respond(value, answer)
            elif event == 'done':
                self._outcome = value
        if self._outcome is None or worker.thread.is_alive():
            self._schedule_poll()
            return
        # A delivered outcome alone is not proof the thread has returned.
        worker.thread.join()
        outcome, kind = self._outcome, self._job_kind
        self.worker = None
        self._outcome = None
        self._job_kind = ''
        self._set_busy(False)
        if self._close_after_job:
            self.destroy()
            return
        self._finish(kind, outcome)

    def _finish(self, kind, outcome):
        if outcome.message:
            self._record(outcome.message)
            if not outcome.cancelled:
                messagebox.showwarning('Operation not completed', outcome.message, parent=self)
            return
        value = outcome.value
        if kind == 'inspect':
            if value.kind == 'xml':
                self.open_workspace(value.path, kind=value.kind)
            else:
                self._unpack(value)
            return
        if not isinstance(value, Result):
            self._record('Operation did not return a workspace.')
            return
        if not self.open_workspace(value.path):
            self._record('Output saved, but the workspace could not be opened.')
        elif value.warning:
            # The output is useful on its own even if a later phase was stopped.
            self._record('Output saved with notes.')
            self._activity.append(value.warning)
            if not self._activity_open:
                self.toggle_activity()
            else:
                self._paint_activity()
        else:
            self._record('Backup built.' if kind == 'rebuild' else 'Configuration saved.')

    def cancel_job(self):
        if self.worker is not None and self._job_kind == 'export':
            self.worker.request_cancel()
            self.cancel_button.state(['disabled'])
            self._record('Stopping export; waiting for the router session to close…')

    def close(self):
        if self.worker is None:
            self.destroy()
        elif not self._close_after_job:
            text = ('Stop the export and close after the router session has been released? '
                    'Already saved files will be kept.' if self._job_kind == 'export' else
                    'Close after the current file operation finishes?')
            if messagebox.askyesno('Close workspace?', text, parent=self):
                self._close_after_job = True
                if self._job_kind == 'export':
                    self.cancel_job()
                else:
                    self._record('Waiting for the file operation to finish…')


def main(argv=None):
    parser = argparse.ArgumentParser(description='ZTE F6600P configuration workspace')
    parser.add_argument('source', nargs='?', help='optional configuration file or export folder')
    parser.add_argument('--smoke-test', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    window = Window()
    if args.smoke_test:
        window.after(100, window.close)
    elif args.source:
        window.after_idle(lambda: window.open_source(Path(args.source)))
    window.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
