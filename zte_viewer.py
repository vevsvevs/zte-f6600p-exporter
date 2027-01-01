# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only export workspace with opt-in previews of sensitive local files."""
from __future__ import annotations

import codecs
import os
import re
import stat
import sys
from pathlib import Path

from PyQt5.QtCore import Qt, QProcess, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices, QFontDatabase, QTextCursor, QTextDocument
from PyQt5.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QSplitter,
    QVBoxLayout, QWidget,
)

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


def preserve_xml_copy(source: Path) -> Path:
    """Create a uniquely named, private, byte-exact copy before editing."""
    if source.name != WEB_XML:
        raise ValueError('Only the WEB XML is supported here')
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


def _plain_label(text: str = '', name: str = '') -> QLabel:
    label = QLabel(text)
    label.setObjectName(name)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def _describe_size(path: Path) -> str:
    size = path.stat().st_size
    if size < 1024:
        return f'{size:,} bytes'
    if size < 1024 * 1024:
        return f'{size / 1024:,.1f} KiB'
    return f'{size / (1024 * 1024):,.1f} MiB'


class ExportBrowser(QWidget):
    """Inspect an export directory and continue the XML -> WEB backup workflow.

    This widget never contacts the router and never reads preview contents until
    the user explicitly reveals the selected file. Rebuild delegates to the main
    application's existing validated file workflow.
    """

    rebuild_requested = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.folder: Path | None = None
        self._selected: Path | None = None
        self._preferred: Path | None = None
        self._extra: Path | None = None
        self._revealed = False
        self._truncated = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        self.path_label = _plain_label('No export folder selected', 'hint')
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        top = QHBoxLayout()
        top.addWidget(self.path_label, 1)
        self.open_folder_button = QPushButton('Open folder')
        self.open_folder_button.clicked.connect(self.open_folder)
        top.addWidget(self.open_folder_button)
        self.refresh_button = QPushButton('Refresh')
        self.refresh_button.clicked.connect(self.refresh)
        top.addWidget(self.refresh_button)
        outer.addLayout(top)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.files = QListWidget()
        self.files.setAccessibleName('Export files')
        self.files.setMinimumWidth(155)
        self.files.setAlternatingRowColors(True)
        self.files.currentItemChanged.connect(self._selection_changed)
        splitter.addWidget(self.files)

        detail = QWidget()
        layout = QVBoxLayout(detail)
        layout.setContentsMargins(4, 0, 0, 0)
        layout.setSpacing(7)
        self.file_title = _plain_label('Select a file', 'field')
        self.file_description = _plain_label('', 'hint')
        layout.addWidget(self.file_title)
        layout.addWidget(self.file_description)
        reveal_row = QHBoxLayout()
        self.visibility = _plain_label('', 'hint')
        reveal_row.addWidget(self.visibility, 1)
        self.reveal_button = QPushButton('Show contents')
        self.reveal_button.clicked.connect(self._toggle_preview)
        reveal_row.addWidget(self.reveal_button)
        layout.addLayout(reveal_row)

        self.search_row = QWidget()
        search_layout = QHBoxLayout(self.search_row)
        search_layout.setContentsMargins(0, 0, 0, 0)
        search_layout.setSpacing(6)
        self.search = QLineEdit()
        self.search.setAccessibleName('Find text in selected file')
        self.search.setPlaceholderText('Find in preview')
        self.search.returnPressed.connect(self.find_next)
        self.search.textChanged.connect(self._search_changed)
        search_layout.addWidget(self.search, 1)
        self.previous_button = QPushButton('Previous')
        self.previous_button.clicked.connect(self.find_previous)
        self.next_button = QPushButton('Next')
        self.next_button.clicked.connect(self.find_next)
        search_layout.addWidget(self.previous_button)
        search_layout.addWidget(self.next_button)
        layout.addWidget(self.search_row)

        self.sections = QComboBox()
        self.sections.setAccessibleName('Report sections')
        self.sections.currentIndexChanged.connect(self._jump_section)
        layout.addWidget(self.sections)
        self.preview = QPlainTextEdit()
        self.preview.setAccessibleName('Read-only file preview')
        self.preview.setReadOnly(True)
        self.preview.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.preview.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.preview.setPlaceholderText('Select a file to inspect its contents.')
        layout.addWidget(self.preview, 1)
        self.search_status = _plain_label('', 'hint')
        layout.addWidget(self.search_status)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([200, 500])
        outer.addWidget(splitter, 1)

        self.status = _plain_label('', 'status')
        outer.addWidget(self.status)
        actions = QHBoxLayout()
        self.edit_button = QPushButton('Edit WEB XML…')
        self.edit_button.setToolTip('Preserve the current XML as a separate copy before opening the original.')
        self.edit_button.clicked.connect(self._edit_xml)
        actions.addWidget(self.edit_button)
        actions.addStretch()
        self.rebuild_button = QPushButton('Rebuild WEB backup…')
        self.rebuild_button.setObjectName('primary')
        self.rebuild_button.clicked.connect(self._request_rebuild)
        actions.addWidget(self.rebuild_button)
        outer.addLayout(actions)
        self._sync_actions()
        self.clear_preview()

    def set_path(self, path: Path) -> None:
        """Select an existing export folder or an explicitly produced .cfg file."""
        self.clear_preview()
        self.folder = self._preferred = self._extra = None
        path = Path(path).absolute()
        if not path.is_symlink() and path.is_dir():
            self.folder = path.resolve()
        elif path.suffix.lower() == '.cfg' and _regular_file(path):
            self.folder = path.parent.resolve()
            self._preferred = self._extra = self.folder / path.name
        self.path_label.setText(str(self.folder) if self.folder else 'No valid export folder selected')
        self.path_label.setToolTip(str(self.folder or ''))
        self.refresh()

    def _workspace_files(self) -> list[Path]:
        if self.folder is None or self.folder.is_symlink() or not self.folder.is_dir():
            return []
        found = [self.folder / name for name in EXPORT_FILES if _regular_file(self.folder / name)]
        # Only known export products and rebuilt backups, not unrelated local files.
        for path in sorted(self.folder.glob('*_repacked.cfg'), key=lambda p: p.name.casefold()):
            if _regular_file(path):
                found.append(path)
        if self._extra and self._extra not in found and _regular_file(self._extra):
            found.append(self._extra)
        return found

    def refresh(self) -> None:
        previous = self._preferred or self._selected
        self.clear_preview()
        self.files.clear()
        try:
            paths = self._workspace_files()
        except OSError:
            paths = []
            self.status.setText('Could not read the selected folder.')
        else:
            self.status.setText('' if paths else 'No export files found in this folder.')
        selected = 0
        for i, path in enumerate(paths):
            item = QListWidgetItem(path.name)
            item.setData(Qt.UserRole, str(path))
            item.setToolTip(EXPORT_FILES.get(path.name, 'Encrypted WEB backup'))
            self.files.addItem(item)
            if path == previous:
                selected = i
        self._preferred = None
        if paths:
            self.files.setCurrentRow(selected)
        else:
            self._selection_changed(None, None)
        self._sync_actions()

    def _current_path(self) -> Path | None:
        path = self._selected
        if (path is None or self.folder is None or path.parent != self.folder
                or self.folder.is_symlink() or not _regular_file(path)):
            return None
        return path

    def _web_xml(self) -> Path | None:
        if self.folder is not None and not self.folder.is_symlink():
            path = self.folder / WEB_XML
            if _regular_file(path):
                return path
        return None

    def _sync_actions(self) -> None:
        exists = bool(self.folder and self.folder.is_dir() and not self.folder.is_symlink())
        self.open_folder_button.setEnabled(exists)
        self.refresh_button.setEnabled(exists)
        has_xml = self._web_xml() is not None
        self.edit_button.setEnabled(has_xml)
        self.rebuild_button.setEnabled(has_xml)
        path = self._current_path()
        self.reveal_button.setEnabled(bool(path and path.suffix.lower() in ('.xml', '.txt')))

    def _selection_changed(self, current, previous) -> None:
        self.clear_preview()
        self._selected = Path(current.data(Qt.UserRole)) if current else None
        path = self._current_path()
        if path is None:
            self.file_title.setText('Select a file')
            self.file_description.setText('')
        else:
            self.file_title.setText(path.name)
            try:
                size = _describe_size(path)
            except OSError:
                size = 'Unavailable'
            self.file_description.setText(f'{EXPORT_FILES.get(path.name, "Encrypted WEB backup")} · {size}')
        self.clear_preview()
        self._sync_actions()

    def clear_preview(self) -> None:
        """Hide contents on page changes, file selection changes, and refresh."""
        self._revealed = self._truncated = False
        self.preview.clear()
        self.search.clear()
        self.search_status.clear()
        self.sections.clear()
        self.sections.hide()
        self.search_row.hide()
        self.reveal_button.setText('Show contents')
        if self._selected and self._selected.suffix.lower() == '.cfg':
            self.visibility.setText('Encrypted WEB backup')
            self.preview.setPlaceholderText('Use the router’s WEB restore page with the password you chose when packing.')
        elif self._selected:
            self.visibility.setText('Contents hidden for privacy')
            self.preview.setPlaceholderText('This file may contain passwords or device identifiers.')
        else:
            self.visibility.clear()
            self.preview.setPlaceholderText('Select a file to inspect its contents.')

    def _toggle_preview(self) -> None:
        if self._revealed:
            self.clear_preview()
            return
        path = self._current_path()
        if path is None or path.suffix.lower() not in ('.xml', '.txt'):
            self.status.setText('File is no longer available. Refresh the workspace.')
            return
        self.status.clear()
        try:
            data, truncated = _bounded_read(path, PREVIEW_LIMIT)
        except (OSError, ValueError):
            self.status.setText('Could not read this file. Refresh the workspace or check permissions.')
            return
        self._revealed, self._truncated = True, truncated
        self.preview.setPlainText(_preview_text(data, path.suffix.lower() == '.xml'))
        self.preview.moveCursor(QTextCursor.Start)
        self.visibility.setText('Contents visible')
        self.reveal_button.setText('Hide contents')
        self.search_row.show()
        if path.name == 'webcfg_creds.txt':
            self.sections.blockSignals(True)
            self.sections.addItem('Jump to report section…', None)
            # Include only section headings; no parsing or execution of the file.
            for line in self.preview.toPlainText().splitlines():
                heading = re.fullmatch(r'=== (.{1,80}) ===', line)
                if heading:
                    self.sections.addItem(heading.group(1), line)
                    if self.sections.count() > 40:
                        break
            self.sections.blockSignals(False)
            self.sections.setVisible(self.sections.count() > 1)
        self._search_changed()

    def _jump_section(self, index: int) -> None:
        if not self._revealed or index <= 0:
            return
        heading = self.sections.itemData(index)
        if heading:
            cursor = self.preview.document().find(heading, 0, QTextDocument.FindCaseSensitively)
            if not cursor.isNull():
                self.preview.setTextCursor(cursor)
                self.preview.ensureCursorVisible()

    def _search_changed(self, *_args) -> None:
        enabled = self._revealed and bool(self.search.text())
        self.previous_button.setEnabled(enabled)
        self.next_button.setEnabled(enabled)
        self.search_status.setText('Preview limited to the first 2 MiB. Open the full file in a text editor.'
                                   if self._revealed and self._truncated else '')

    def _find(self, backwards: bool) -> None:
        query = self.search.text()
        if not self._revealed or not query:
            return
        flags = QTextDocument.FindBackward if backwards else QTextDocument.FindFlags()
        cursor = self.preview.textCursor()
        if self.preview.find(query, flags):
            self._search_changed()
            return
        self.preview.moveCursor(QTextCursor.End if backwards else QTextCursor.Start)
        if self.preview.find(query, flags):
            self._search_changed()
            return
        self.preview.setTextCursor(cursor)
        message = 'No match in preview.'
        if self._truncated:
            message += ' Only the first 2 MiB are shown.'
        self.search_status.setText(message)

    def find_next(self) -> None:
        self._find(False)

    def find_previous(self) -> None:
        self._find(True)

    def open_folder(self) -> None:
        if (self.folder and self.folder.is_dir() and not self.folder.is_symlink()
                and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder)))):
            self.status.setText('Could not open this folder in the file manager.')

    def _request_rebuild(self) -> None:
        source = self._web_xml()
        if source is not None:
            self.clear_preview()
            self.rebuild_requested.emit(source)
        else:
            self.status.setText('WEB XML not found. Refresh the workspace.')

    def _editor(self) -> str:
        if sys.platform == 'win32':
            # Opening .xml through the default association often starts a browser.
            return str(Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'notepad.exe')
        editor, _ = QFileDialog.getOpenFileName(self, 'Choose a text editor', '/usr/bin')
        return editor

    def _edit_xml(self) -> None:
        source = self._web_xml()
        if source is None:
            self.status.setText('WEB XML not found. Refresh the workspace.')
            return
        if QMessageBox.question(self, 'Edit WEB XML',
                'Save a byte-exact copy of the current XML, then open the original for editing?\n\n'
                'Keep the original XML encoding. Editing this file does not change the router.',
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        editor = self._editor()
        if not editor:
            return
        try:
            copy = preserve_xml_copy(source)
        except (OSError, ValueError):
            self.status.setText('Could not preserve a copy of the XML; editor was not started.')
            return
        self.clear_preview()
        # No shell interpolation: the editor receives just the selected file path.
        try:
            launched = QProcess.startDetached(editor, [str(source)])
            ok = launched[0] if isinstance(launched, tuple) else launched
        except (OSError, ValueError):
            ok = False
        self.status.setText(f'Saved {copy.name}. Edit the original in your editor, then refresh.' if ok else
                            f'Saved {copy.name}, but could not start the editor. Open the original manually.')
