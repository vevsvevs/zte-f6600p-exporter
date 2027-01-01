# SPDX-License-Identifier: AGPL-3.0-only
"""Compact, local-only file workspace for the desktop workbench."""
from __future__ import annotations

import codecs
import os
import re
import stat
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from zte_backup import MAX_CONFIG_SIZE
from zte_files import safe_write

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


def preserve_xml_copy(source: Path, *, explicit_xml: bool = False) -> Path:
    """Create a uniquely named, private, byte-exact copy before editing."""
    if not _rebuildable_xml(source, explicit_xml=explicit_xml):
        raise ValueError('Only WEB XML files can be edited here')
    data, truncated = _bounded_read(source, MAX_CONFIG_SIZE)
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


def _set_enabled(widget: ttk.Widget, enabled: bool) -> None:
    widget.state(('!disabled',) if enabled else ('disabled',))


def _open_directory(folder: Path) -> None:
    if sys.platform == 'win32':
        os.startfile(str(folder))
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', str(folder)])
    else:
        subprocess.Popen(['xdg-open', str(folder)])


class WorkspaceView(ttk.Frame):
    """Inspect local files. Content is exposed only after an explicit reveal.

    This widget handles no networking or backup creation. The application owns
    the job and calls ``set_path`` after it completes; rebuilding is delegated
    to ``on_rebuild(Path)``.
    """

    def __init__(self, master, on_rebuild, on_status):
        super().__init__(master)
        self.on_rebuild, self.on_status = on_rebuild, on_status
        self.folder: Path | None = None
        self._selected: Path | None = None
        self._extra: Path | None = None
        self._extra_kind: str | None = None
        self._paths: dict[str, Path] = {}
        self._section_indices: dict[str, str] = {}
        self._busy = self._revealed = self._truncated = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self._title_font = font.nametofont('TkDefaultFont').copy()
        self._title_font.configure(size=14, weight='bold')
        self._heading_font = font.nametofont('TkDefaultFont').copy()
        self._heading_font.configure(weight='bold')

        self.empty = ttk.Frame(self)
        self.empty.columnconfigure(0, weight=1)
        self.empty.rowconfigure(0, weight=1)
        self.empty.rowconfigure(3, weight=1)
        ttk.Label(self.empty, text='No configuration open', font=self._title_font).grid(
            row=1, column=0, pady=(0, 7))
        ttk.Label(self.empty, text='Connect to a router or open a local configuration.',
                  foreground='#56616d', wraplength=480, justify='center').grid(row=2, column=0)
        self.empty.grid(row=0, column=0, sticky='nsew')

        self.workspace = ttk.Frame(self)
        self.workspace.columnconfigure(0, weight=1)
        self.workspace.rowconfigure(1, weight=1)
        top = ttk.Frame(self.workspace)
        top.grid(row=0, column=0, sticky='ew', pady=(0, 8))
        top.columnconfigure(0, weight=1)
        self.folder_var = tk.StringVar(master=self)
        self.folder_entry = ttk.Entry(top, textvariable=self.folder_var, state='readonly')
        self.folder_entry.grid(row=0, column=0, sticky='ew', padx=(0, 6))
        self.open_folder_button = ttk.Button(top, text='Open location', command=self.open_folder)
        self.open_folder_button.grid(row=0, column=1, padx=(0, 6))
        self.refresh_button = ttk.Button(top, text='Refresh', command=self.refresh)
        self.refresh_button.grid(row=0, column=2)

        # Lightweight responsive two-column layout instead of cards or a rail.
        panes = ttk.Frame(self.workspace)
        panes.grid(row=1, column=0, sticky='nsew')
        panes.columnconfigure(1, weight=1)
        panes.rowconfigure(0, weight=1)
        left = ttk.Frame(panes, padding=(0, 0, 8, 0))
        left.grid(row=0, column=0, sticky='nsw')
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        ttk.Label(left, text='Results', font=self._heading_font).grid(
            row=0, column=0, sticky='w', pady=(0, 5))
        self.files = ttk.Treeview(left, show='tree', selectmode='browse', height=7)
        self.files.column('#0', width=174, minwidth=125, stretch=False)
        self.files.grid(row=1, column=0, sticky='nsew')
        list_scroll = ttk.Scrollbar(left, orient='vertical', command=self.files.yview)
        list_scroll.grid(row=1, column=1, sticky='ns')
        list_horizontal = ttk.Scrollbar(left, orient='horizontal', command=self.files.xview)
        list_horizontal.grid(row=2, column=0, sticky='ew')
        self.files.configure(yscrollcommand=list_scroll.set, xscrollcommand=list_horizontal.set)
        self.files.bind('<<TreeviewSelect>>', self._selection_changed)

        detail = ttk.Frame(panes, padding=(8, 0, 0, 0))
        detail.grid(row=0, column=1, sticky='nsew')
        detail.columnconfigure(0, weight=1)
        detail.rowconfigure(5, weight=1)
        self.file_title = ttk.Label(detail, text='Select a file', font=self._heading_font)
        self.file_title.grid(row=0, column=0, sticky='w')
        self.file_description = ttk.Label(detail, foreground='#56616d')
        self.file_description.grid(row=1, column=0, sticky='w', pady=(2, 8))
        actions = ttk.Frame(detail)
        actions.grid(row=2, column=0, sticky='ew', pady=(0, 7))
        self.reveal_button = ttk.Button(actions, text='Show contents', command=self._toggle_preview)
        self.reveal_button.pack(side='left')
        self.xml_actions = ttk.Frame(actions)
        self.edit_button = ttk.Button(self.xml_actions, text='Edit XML…', command=self._edit_xml)
        self.edit_button.pack(side='left', padx=(0, 6))
        self.rebuild_button = ttk.Button(self.xml_actions, text='Build backup…', command=self._request_rebuild)
        self.rebuild_button.pack(side='left')
        self.xml_actions.pack(side='left', padx=(6, 0))

        self.search_row = ttk.Frame(detail)
        self.search_row.columnconfigure(1, weight=1)
        ttk.Label(self.search_row, text='Find:').grid(row=0, column=0, sticky='w', padx=(0, 4))
        self.search_var = tk.StringVar(master=self)
        self.search = ttk.Entry(self.search_row, textvariable=self.search_var)
        self.search.grid(row=0, column=1, sticky='ew', padx=(0, 4))
        self.search.bind('<Return>', lambda _event: self.find_next())
        self.search_var.trace_add('write', self._search_changed)
        self.previous_button = ttk.Button(self.search_row, text='Prev', width=5, command=self.find_previous)
        self.previous_button.grid(row=0, column=2, padx=(0, 4))
        self.next_button = ttk.Button(self.search_row, text='Next', width=5, command=self.find_next)
        self.next_button.grid(row=0, column=3)
        self.search_row.grid(row=3, column=0, sticky='ew', pady=(0, 5))
        self.sections = ttk.Combobox(detail, state='readonly', width=24)
        self.sections.bind('<<ComboboxSelected>>', self._jump_section)
        self.sections.grid(row=4, column=0, sticky='ew', pady=(0, 5))

        text_frame = ttk.Frame(detail, borderwidth=1, relief='solid')
        text_frame.grid(row=5, column=0, sticky='nsew')
        text_frame.columnconfigure(0, weight=1)
        text_frame.rowconfigure(0, weight=1)
        textfont = font.nametofont('TkFixedFont').copy()
        textfont.configure(size=10)
        self._preview_font = textfont  # keep Tcl font live
        self.preview = tk.Text(text_frame, wrap='none', state='disabled', undo=False,
                               height=5, width=20, font=textfont, highlightthickness=0,
                               borderwidth=0, padx=7, pady=6, exportselection=False)
        self.preview.grid(row=0, column=0, sticky='nsew')
        self.vscroll = ttk.Scrollbar(text_frame, orient='vertical', command=self.preview.yview)
        self.vscroll.grid(row=0, column=1, sticky='ns')
        self.hscroll = ttk.Scrollbar(text_frame, orient='horizontal', command=self.preview.xview)
        self.hscroll.grid(row=1, column=0, sticky='ew')
        self.preview.configure(yscrollcommand=self.vscroll.set, xscrollcommand=self.hscroll.set)
        self.preview.bind('<Control-a>', self._select_all)
        self.preview.bind('<Control-f>', self._focus_find)
        self.placeholder = ttk.Label(text_frame, justify='center', anchor='center', wraplength=300,
                                     foreground='#56616d', padding=12)
        self.placeholder.grid(row=0, column=0, columnspan=2, rowspan=2, sticky='nsew')
        self.search_status = ttk.Label(detail, foreground='#56616d', wraplength=385)
        self.search_status.grid(row=6, column=0, sticky='w', pady=(4, 0))
        self.clear_preview()
        self._sync_actions()

    @property
    def current_path(self) -> Path | None:
        path = self._selected
        if (path is None or self.folder is None or path.parent != self.folder
                or self.folder.is_symlink() or not _regular_file(path)):
            return None
        return path

    def _kind(self, path: Path) -> str:
        # The controller has already recognized an explicitly opened XML by
        # signature when its extension is not .xml.
        if path == self._extra and self._extra_kind:
            return self._extra_kind
        return path.suffix.casefold().lstrip('.')

    def _is_web_xml(self, path: Path) -> bool:
        return _rebuildable_xml(path, explicit_xml=self._kind(path) == 'xml')

    def set_path(self, path: Path, *, kind: str | None = None) -> None:
        """Load a folder, a directly opened XML, or a newly created CFG.

        Unrelated files in that folder are never traversed or displayed.
        """
        self.clear_preview()
        self.folder = self._selected = self._extra = self._extra_kind = None
        path = Path(path).absolute()
        try:
            if not path.is_symlink() and path.is_dir():
                self.folder = path.resolve()
            elif (kind == 'xml' or path.suffix.casefold() in ('.xml', '.cfg', '.txt')) and _regular_file(path):
                self.folder = path.parent.resolve()
                self._extra = self.folder / path.name
                self._extra_kind = kind if kind == 'xml' else None
        except OSError:
            pass
        if self.folder is None:
            self.workspace.grid_remove()
            self.empty.grid()
            self.on_status('Could not open the selected location.')
            self.refresh()
            return
        self.empty.grid_remove()
        self.workspace.grid(row=0, column=0, sticky='nsew')
        self.folder_var.set(str(self.folder))
        self.refresh(preferred=self._extra)

    def refresh(self, preferred: Path | None = None) -> None:
        if self._busy:
            return
        previous = preferred or self._selected
        self.clear_preview()
        self._selected = None
        children = self.files.get_children()
        if children:
            self.files.delete(*children)
        self._paths.clear()
        try:
            paths = workspace_files(self.folder, self._extra) if self.folder is not None else []
        except OSError:
            paths = []
            self.on_status('Could not read the selected folder.')
        for i, path in enumerate(paths):
            item = f'file{i}'
            self._paths[item] = path
            self.files.insert('', 'end', iid=item, text=EXPORT_LABELS.get(path.name, path.name))
        selected = next((item for item, path in self._paths.items() if path == previous), None)
        if self._paths:
            selected = selected or next(iter(self._paths))
            self.files.selection_set(selected)
            self.files.focus(selected)
            self.files.see(selected)
        else:
            self.file_title.configure(text='No export files')
            self.file_description.configure(text='')
            self.placeholder.configure(text='Choose an export folder, WEB backup or XML file.')
        self._selection_changed()
        self._sync_actions()

    def _selection_changed(self, _event=None) -> None:
        selected = self.files.selection()
        path = self._paths.get(selected[0]) if selected else None
        if path == self._selected:
            return
        self._selected = path
        self.clear_preview()
        valid = self.current_path
        if valid is None:
            self.file_title.configure(text='Select a file')
            self.file_description.configure(text='')
        else:
            self.file_title.configure(text=valid.name)
            description = EXPORT_FILES.get(valid.name)
            if description is None:
                description = {'xml': 'WEB XML configuration', 'cfg': 'Encrypted WEB backup',
                               'txt': 'Text report'}.get(self._kind(valid), 'Configuration')
            try:
                size = _describe_size(valid)
            except OSError:
                size = 'Unavailable'
            self.file_description.configure(text=f'{description}  ·  {size}')
        self._sync_actions()

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        if busy:
            self.clear_preview()
        self._sync_actions()

    def _sync_actions(self) -> None:
        exists = bool(self.folder and self.folder.is_dir() and not self.folder.is_symlink())
        _set_enabled(self.open_folder_button, exists and not self._busy)
        _set_enabled(self.refresh_button, exists and not self._busy)
        path = self.current_path
        can_rebuild = path is not None and self._is_web_xml(path)
        if can_rebuild:
            self.xml_actions.pack(side='left', padx=(6, 0))
        else:
            self.xml_actions.pack_forget()
        _set_enabled(self.edit_button, can_rebuild and not self._busy)
        _set_enabled(self.rebuild_button, can_rebuild and not self._busy)
        can_reveal = path is not None and self._kind(path) in ('xml', 'txt')
        _set_enabled(self.reveal_button, can_reveal and not self._busy)

    def _set_preview_text(self, text: str) -> None:
        self.preview.configure(state='normal')
        self.preview.delete('1.0', 'end')
        # Present newlines consistently, without touching on-disk bytes.
        self.preview.insert('1.0', text.replace('\r\n', '\n').replace('\r', '\n'))
        self.preview.configure(state='disabled')
        self.preview.mark_set('insert', '1.0')
        self.preview.xview_moveto(0)
        self.preview.yview_moveto(0)

    def clear_preview(self) -> None:
        """Clear the text and search query before changing source or selection."""
        self._revealed = self._truncated = False
        self._set_preview_text('')
        self.search_var.set('')
        self.sections.set('')
        self.sections.configure(values=())
        self._section_indices.clear()
        self.sections.grid_remove()
        self.search_row.grid_remove()
        self.search_status.configure(text='')
        self.reveal_button.configure(text='Show contents')
        path = self.current_path
        if path and self._kind(path) == 'cfg':
            self.placeholder.configure(text='Encrypted WEB backup.\nRestore it on the router using its WEB restore page.')
        elif path:
            self.placeholder.configure(text='Contents hidden.\nThe file may contain passwords or device identifiers.')
        else:
            self.placeholder.configure(text='Select a file to inspect its contents.')
        self.placeholder.grid()
        self.placeholder.lift()
        self.search_status.configure(text='')
        self._search_changed()

    def _toggle_preview(self) -> None:
        if self._busy:
            return
        if self._revealed:
            self.clear_preview()
            return
        path = self.current_path
        if path is None or self._kind(path) not in ('xml', 'txt'):
            self.on_status('File is no longer available. Refresh the workspace.')
            return
        try:
            data, truncated = _bounded_read(path, PREVIEW_LIMIT)
        except (OSError, ValueError):
            self.on_status('Could not read this file. Refresh the workspace or check permissions.')
            return
        self._revealed, self._truncated = True, truncated
        self._set_preview_text(_preview_text(data, self._kind(path) == 'xml'))
        self.reveal_button.configure(text='Hide contents')
        self.placeholder.grid_remove()
        self.search_row.grid()
        if path.name.casefold() == 'webcfg_creds.txt':
            for i, line in enumerate(self.preview.get('1.0', 'end-1c').splitlines(), 1):
                match = re.fullmatch(r'=== (.{1,80}) ===', line)
                if match and match.group(1) not in self._section_indices:
                    self._section_indices[match.group(1)] = f'{i}.0'
                    if len(self._section_indices) >= 40:
                        break
            if self._section_indices:
                self.sections.configure(values=tuple(self._section_indices))
                self.sections.set('Jump to report section…')
                self.sections.grid()
        self._search_changed()

    def _jump_section(self, _event=None) -> None:
        if not self._revealed:
            return
        index = self._section_indices.get(self.sections.get())
        if index:
            self.preview.tag_remove('sel', '1.0', 'end')
            self.preview.tag_add('sel', index, f'{index} lineend')
            self.preview.mark_set('insert', index)
            self.preview.see(index)

    def _search_changed(self, *_args) -> None:
        enabled = self._revealed and bool(self.search_var.get())
        _set_enabled(self.previous_button, enabled)
        _set_enabled(self.next_button, enabled)
        self.search_status.configure(text=self._preview_note())

    def _preview_note(self) -> str:
        return 'Preview limited to the first 2 MiB. Open the full file separately.' if (
            self._revealed and self._truncated) else ''

    def _select_all(self, _event=None):
        if self._revealed:
            self.preview.tag_add('sel', '1.0', 'end-1c')
        return 'break'

    def _focus_find(self, _event=None):
        if self._revealed:
            self.search.focus_set()
            self.search.selection_range(0, 'end')
        return 'break'

    def _find(self, backwards: bool) -> None:
        query = self.search_var.get()
        if not self._revealed or not query:
            return
        try:
            start = self.preview.index('sel.first' if backwards else 'sel.last')
        except tk.TclError:
            start = self.preview.index('insert')
        count = tk.IntVar(master=self)
        first, last = '1.0', 'end-1c'
        kwargs = {'backwards': backwards, 'nocase': True, 'count': count}
        bound, wrap_from = (first, last) if backwards else (last, first)
        found = self.preview.search(query, start, stopindex=bound, **kwargs)
        if not found:
            found = self.preview.search(query, wrap_from, stopindex=bound, **kwargs)
        if not found:
            self.search_status.configure(text='No match in preview.' + (
                ' Only the first 2 MiB are shown.' if self._truncated else ''))
            return
        end = self.preview.index(f'{found}+{count.get()}c')
        self.preview.tag_remove('sel', '1.0', 'end')
        self.preview.tag_add('sel', found, end)
        self.preview.mark_set('insert', found if backwards else end)
        self.preview.see(found)
        self._search_changed()

    def find_next(self) -> None:
        self._find(False)

    def find_previous(self) -> None:
        self._find(True)

    def open_folder(self) -> None:
        if self._busy or self.folder is None or self.folder.is_symlink() or not self.folder.is_dir():
            return
        try:
            _open_directory(self.folder)
        except (OSError, ValueError):
            self.on_status('Could not open this folder in the file manager.')

    def _request_rebuild(self) -> None:
        source = self.current_path
        if not self._busy and source is not None and self._is_web_xml(source):
            self.clear_preview()
            self.on_rebuild(source)
        else:
            self.on_status('Select a WEB XML file to build a backup.')

    def _editor(self) -> str:
        if sys.platform == 'win32':
            # The default .xml association often opens a browser, not an editor.
            return str(Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'notepad.exe')
        return filedialog.askopenfilename(parent=self, title='Choose a text editor', initialdir='/usr/bin')

    def _edit_xml(self) -> None:
        source = self.current_path
        if self._busy or source is None or not self._is_web_xml(source):
            self.on_status('Select a WEB XML file to edit.')
            return
        if not messagebox.askyesno('Edit WEB XML',
                'Save a byte-exact copy of this XML, then open the original for editing?\n\n'
                'Keep the original XML encoding. Editing this file does not change the router.', parent=self):
            return
        editor = self._editor()
        if not editor:
            return
        try:
            copy = preserve_xml_copy(source, explicit_xml=self._kind(source) == 'xml')
        except (OSError, ValueError):
            self.on_status('Could not preserve a copy of the XML; editor was not started.')
            return
        self.clear_preview()
        # Pass argv directly. The selected filename is never shell-interpolated.
        try:
            subprocess.Popen([editor, str(source)])
        except (OSError, ValueError):
            self.on_status(f'Saved {copy.name}, but could not start the editor. Open the original manually.')
        else:
            self.on_status(f'Saved {copy.name}. Edit the original in your editor, then refresh.')
