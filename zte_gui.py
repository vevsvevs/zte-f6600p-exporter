#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Task-oriented graphical front end. Network and file jobs run off the UI thread."""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox,
    QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QProgressBar, QPushButton, QRadioButton, QScrollArea, QStackedWidget,
    QVBoxLayout, QWidget,
)

from zte_files import Result, read_input, serial_hint
from zte_http import private_ipv4
from zte_viewer import ExportBrowser
from zte_workflows import (
    CancelledError, export_router, native_identity_hint, open_backup, rebuild_backup,
)

ROUTER, FILES, WORKSPACE = range(3)
STYLE = """
QWidget { color: #20333b; font-size: 13px; }
QWidget#window, QScrollArea, QWidget#page { background: #f4f7f8; }
QFrame#rail { background: #17343e; }
QLabel#brand { color: #ffffff; font-size: 22px; font-weight: bold; }
QLabel#caption { color: #b7cfd2; font-size: 12px; }
QLabel#heading { font-size: 27px; font-weight: bold; }
QLabel#section { font-size: 15px; font-weight: bold; }
QLabel#hint, QLabel#status { color: #4a636e; }
QLabel#success { color: #086552; font-weight: bold; }
QLabel#error { color: #ad3928; font-weight: bold; }
QLabel#warning { color: #8a5316; font-weight: bold; }
QLabel#field { font-weight: bold; }
QFrame#card { background: white; border: 1px solid #d5e0e3; border-radius: 9px; }
QFrame#footer { background: white; border-top: 1px solid #d5e0e3; }
QLineEdit, QPushButton, QPlainTextEdit { background: white; border: 1px solid #bdcdd2;
    border-radius: 6px; padding: 8px 11px; min-height: 19px; }
QLineEdit:focus, QPushButton:focus, QPlainTextEdit:focus { border-color: #008477; }
QLineEdit:disabled, QPushButton:disabled { color: #6f7e84; background: #e4ebed; }
QPushButton { font-weight: bold; }
QPushButton:hover { background: #e9f1f1; }
QPushButton:pressed { background: #d3e6e5; }
QPushButton#nav { background: transparent; color: #c8dce0; border: 1px solid transparent;
    text-align: left; padding: 11px 12px; }
QPushButton#nav:hover { background: #244750; }
QPushButton#nav:checked { background: #29545d; color: #b2f3df; }
QPushButton#nav:disabled { color: #91aab0; }
QPushButton#nav:focus { border-color: #80c4bc; }
QPushButton#primary { background: #006e64; color: white; padding: 10px 19px; border: none; }
QPushButton#primary:hover { background: #04574f; }
QPushButton#primary:disabled { background: #71928e; }
QCheckBox, QRadioButton { spacing: 8px; padding: 2px 0; }
QListWidget { background: white; border: 1px solid #d5e0e3; border-radius: 6px;
    alternate-background-color: #f4f7f8; padding: 3px; }
QListWidget::item { padding: 8px; border-radius: 3px; }
QListWidget::item:selected { background: #d3ebe6; color: #174940; }
QComboBox { background: white; border: 1px solid #bdcdd2; border-radius: 6px;
    padding: 6px 9px; min-height: 19px; }
QProgressBar { background: #dbe8e9; border: 0; }
QProgressBar::chunk { background: #008979; }
"""


def app_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor('#80e8ce'))
    painter.drawRoundedRect(1, 1, 62, 62, 15, 15)
    painter.setPen(QPen(QColor('#112e37'), 4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(12, 31, 40, 15, 4, 4)
    for x in (17, 47):
        painter.drawLine(x, 30, x, 17)
    for x in (21, 29):
        painter.drawPoint(x, 39)
    painter.end()
    return QIcon(pixmap)


def label(text='', name='') -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    widget.setObjectName(name)
    widget.setWordWrap(True)
    return widget


def button(text, callback, name='') -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setCursor(Qt.PointingHandCursor)
    widget.clicked.connect(lambda _checked=False: callback())
    return widget


def row(*widgets) -> QWidget:
    container = QWidget()
    layout = QHBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(10)
    for widget in widgets:
        layout.addWidget(widget, 1 if not isinstance(widget, QPushButton) else 0)
    return container


def field(title, text='', *, secret=False, browse=None, extra=()) -> tuple[QWidget, QLineEdit]:
    entry = QLineEdit(text)
    entry.setAccessibleName(title)
    if secret:
        entry.setEchoMode(QLineEdit.Password)
    group = QWidget()
    layout = QVBoxLayout(group)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    caption = label(title, 'field')
    caption.setBuddy(entry)
    layout.addWidget(caption)
    buttons = ([button('Browse…', browse)] if browse else []) + list(extra)
    layout.addWidget(row(entry, *buttons) if buttons else entry)
    group.caption = caption
    return group, entry


def card(title, *widgets) -> QFrame:
    frame = QFrame()
    frame.setObjectName('card')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 11, 16, 12)
    layout.setSpacing(8)
    layout.addWidget(label(title, 'section'))
    for widget in widgets:
        layout.addWidget(widget)
    return frame


def scrolled_page(title, hint) -> tuple[QScrollArea, QVBoxLayout]:
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidgetResizable(True)
    page = QWidget()
    page.setObjectName('page')
    layout = QVBoxLayout(page)
    layout.setContentsMargins(28, 18, 28, 18)
    layout.setSpacing(10)
    layout.addWidget(label(title, 'heading'))
    layout.addWidget(label(hint, 'hint'))
    scroll.setWidget(page)
    return scroll, layout


@dataclass(frozen=True)
class FileInfo:
    path: Path
    kind: str
    serial: str = ''
    mac: str = ''


def inspect_file(source: Path) -> FileInfo:
    path, kind, data = read_input(source)
    del data
    serial, mac = '', ''
    if kind == 'xml':
        serial = serial_hint(path.parent)
    elif kind == 'native':
        serial, mac = native_identity_hint(path.parent)
    return FileInfo(path, kind, serial, mac)


class Worker(QThread):
    """One job; a signal + event safely hand Telnet sign-in back to the UI thread."""
    progress = pyqtSignal(str)
    telnet_requested = pyqtSignal()

    def __init__(self, kind, operation):
        super().__init__()
        self.kind = kind
        self.operation = operation
        self.result = None
        self.error = ''
        self.was_cancelled = False
        self._stop = threading.Event()
        self._answer = threading.Event()
        self._credentials = None
        self._answer_lock = threading.Lock()

    def run(self):
        try:
            self.result = self.operation(self)
        except CancelledError as exc:
            self.was_cancelled = True
            self.error = str(exc) or 'Operation cancelled.'
        except (OSError, ValueError) as exc:
            self.error = str(exc) or type(exc).__name__
        except Exception as exc:
            self.error = f'Unexpected error ({type(exc).__name__}). Check the input and destination.'
        finally:
            self.operation = None
            with self._answer_lock:
                self._credentials = None

    def cancelled(self):
        return self._stop.is_set()

    def request_cancel(self):
        with self._answer_lock:
            self._stop.set()
            self._answer.set()

    def answer_telnet(self, credentials):
        with self._answer_lock:
            self._credentials = None if self.cancelled() else credentials
            self._answer.set()

    def ask_telnet(self):
        with self._answer_lock:
            if self.cancelled():
                return None
            self._credentials = None
            self._answer.clear()
        self.telnet_requested.emit()
        self._answer.wait()
        with self._answer_lock:
            credentials, self._credentials = self._credentials, None
        return None if self.cancelled() else credentials


class TelnetDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('Existing Telnet session')
        layout = QVBoxLayout(self)
        layout.addWidget(label('Telnet is already available. Enter its existing credentials, '
                               'or skip the Telnet part of this export.', 'hint'))
        user, self.username = field('Telnet username')
        password, self.password = field('Telnet password', secret=True)
        layout.addWidget(user)
        layout.addWidget(password)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Connect')
        self.buttons.button(QDialogButtonBox.Cancel).setText('Skip Telnet')
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.username.textChanged.connect(self.validate)
        self.password.textChanged.connect(self.validate)
        layout.addWidget(self.buttons)
        self.setMinimumWidth(365)

    def validate(self):
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(
            bool(self.username.text().strip() and self.password.text()))

    def take_credentials(self):
        credentials = self.username.text().strip(), self.password.text()
        self.username.clear()
        self.password.clear()
        return credentials


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.worker: Worker | None = None
        self.telnet_dialog: TelnetDialog | None = None
        self.file_info: FileInfo | None = None
        self.workspace_path: Path | None = None
        self.folder: Path | None = None
        self.page = -1
        self.setWindowTitle('ZTE F6600P Configuration Exporter')
        self.setObjectName('window')
        self.setStyleSheet(STYLE)
        self.setWindowIcon(app_icon())
        self.setAcceptDrops(True)
        self.setMinimumSize(720, 490)
        screen = QApplication.primaryScreen()
        size = screen.availableGeometry().size() if screen else None
        if size and QApplication.platformName() != 'offscreen':
            self.resize(min(1000, max(720, size.width() - 24)),
                        min(790, max(490, size.height() - 48)))
        else:
            self.resize(1000, 790)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.rail = QFrame()
        self.rail.setObjectName('rail')
        self.rail.setFixedWidth(205)
        outer.addWidget(self.rail)
        nav = QVBoxLayout(self.rail)
        nav.setContentsMargins(17, 25, 17, 22)
        nav.setSpacing(8)
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(38, 38))
        nav.addWidget(logo)
        nav.addWidget(label('F6600P', 'brand'))
        nav.addWidget(label('Configuration Exporter', 'caption'))
        nav.addSpacing(22)
        self.tabs = QButtonGroup(self)
        for page, title in ((ROUTER, 'Router export'), (FILES, 'Local files'), (WORKSPACE, 'Workspace')):
            tab = button(title, lambda p=page: self.select(p), 'nav')
            tab.setCheckable(True)
            self.tabs.addButton(tab, page)
            nav.addWidget(tab)
        nav.addStretch()
        nav.addWidget(label('ZTE ZXHN F6600P\nVodafone Spain · V14', 'caption'))

        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        outer.addLayout(main, 1)
        self.pages = QStackedWidget()
        main.addWidget(self.pages, 1)
        self._make_router_page()
        self._make_file_page()
        self._make_workspace_page()

        footer = QFrame()
        footer.setObjectName('footer')
        controls = QVBoxLayout(footer)
        controls.setContentsMargins(20, 10, 20, 14)
        controls.setSpacing(7)
        main.addWidget(footer)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(4)
        self.progress.setTextVisible(False)
        controls.addWidget(self.progress)
        self.progress.hide()
        self.status = label('', 'status')
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        controls.addWidget(self.status)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setAccessibleName('Operation activity')
        self.log.setMaximumHeight(116)
        self.log.document().setMaximumBlockCount(100)
        controls.addWidget(self.log)
        self.log.hide()
        bottom = QHBoxLayout()
        self.activity_btn = button('Show activity', self.toggle_activity)
        self.cancel = button('Cancel', self.cancel_job)
        self.action = button('', self.start, 'primary')
        self.action.setMinimumWidth(185)
        bottom.addWidget(self.activity_btn)
        bottom.addStretch(1)
        bottom.addWidget(self.cancel)
        bottom.addWidget(self.action)
        controls.addLayout(bottom)
        self.cancel.hide()
        self.select(ROUTER)

    def _make_router_page(self):
        page, layout = scrolled_page('Export from the router',
            'Connect to the local network and choose how much of the configuration to export.')
        self.pages.addWidget(page)
        self.full = QRadioButton('Complete device export — administrator WEB and Telnet')
        self.account = QRadioButton('WEB configuration — supplied account only')
        self.full.setChecked(True)
        self.account.setAccessibleName('WEB-only export')
        self.full.setAccessibleName('Complete device export')
        scope = QWidget()
        scope_layout = QVBoxLayout(scope)
        scope_layout.setContentsMargins(0, 0, 0, 0)
        scope_layout.addWidget(self.full)
        scope_layout.addWidget(self.account)
        self.scope_hint = label('', 'hint')
        self.scope_hint.setMinimumHeight(48)
        scope_layout.addWidget(self.scope_hint)
        layout.addWidget(card('Export scope', scope))
        ip_group, self.ip = field('Router IPv4 address', '192.168.1.1')
        user_group, self.user = field('WEB username', 'user')
        self.router_password_group, self.router_password = field('WEB password', secret=True)
        self.authorized = QCheckBox('I own this router or have permission to administer it')
        self.ip.textChanged.connect(lambda _: self.authorized.setChecked(False))
        layout.addWidget(card('Connection', row(ip_group, user_group), self.router_password_group,
                              self.authorized))
        self.router_dest_group, self.router_dest = field('Save in', str(Path.home()),
                                                         browse=lambda: self.choose_dest(self.router_dest))
        self.router_report = QCheckBox('Also save a plain-text credentials report')
        self.router_report.setToolTip('Optional output file; not needed to perform a complete export.')
        self.keep_telnet = QCheckBox('Leave Telnet enabled after the export')
        self.keep_hint = label('Default: request Telnet closure after collection; the request does not verify that the port is closed.', 'hint')
        self.keep_hint.setMinimumHeight(32)
        layout.addWidget(card('Output', self.router_dest_group, self.router_report, self.keep_telnet,
                              self.keep_hint))
        layout.addStretch()
        self._report_preferences = {True: True, False: False}
        self._router_scope = None
        self.full.toggled.connect(self.update_scope)
        self.update_scope(True)

    def _make_file_page(self):
        page, layout = scrolled_page('Work with local files',
            'Open an encrypted backup or rebuild a WEB backup from an edited XML file. No router connection is used.')
        self.pages.addWidget(page)
        source_group, self.source = field('Input file', browse=self.choose_input,
            extra=[button('Inspect', self.inspect_source)])
        self.source.setPlaceholderText('Select a backup, database or XML file…')
        self.source.returnPressed.connect(self.inspect_source)
        self.source.textChanged.connect(self.source_changed)
        self.file_description = label('The input format is detected from the file contents.', 'hint')
        layout.addWidget(card('Input', source_group, self.file_description))
        self.file_password_group, self.file_password = field('Backup password', secret=True)
        self.confirm_group, self.confirm = field('Repeat backup password', secret=True)
        self.serial_group, self.serial = field('GPON serial')
        self.serial.setPlaceholderText('ZTEG12345678')
        self.mac_group, self.mac = field('MAC1 (router MAC)')
        self.mac.setPlaceholderText('00:11:22:33:44:55')
        self.password_row = row(self.file_password_group, self.confirm_group)
        self.identity_row = row(self.serial_group, self.mac_group)
        self.local_form = card('Required information', self.password_row, self.identity_row)
        layout.addWidget(self.local_form)
        self.file_dest_group, self.file_dest = field('Save in', str(Path.home()),
            browse=lambda: self.choose_dest(self.file_dest))
        self.file_report = QCheckBox('Also save a plain-text credentials report')
        self.output_hint = label('', 'hint')
        self.local_output = card('Output', self.file_dest_group, self.file_report, self.output_hint)
        layout.addWidget(self.local_output)
        layout.addStretch()
        self._export_dest = str(Path.home())
        self.source_changed()

    def _make_workspace_page(self):
        page = QWidget()
        page.setObjectName('page')
        self.pages.addWidget(page)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(26, 22, 26, 18)
        layout.setSpacing(11)
        heading = QHBoxLayout()
        heading.addWidget(label('Workspace', 'heading'))
        heading.addStretch()
        heading.addWidget(button('Open export folder…', self.choose_workspace))
        layout.addLayout(heading)
        self.viewer = ExportBrowser(page)
        self.viewer.rebuild_requested.connect(self.rebuild_from_workspace)
        layout.addWidget(self.viewer, 1)

    def message(self, text, style='status'):
        self.status.setObjectName(style)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        self.status.setText(text)

    def update_scope(self, full):
        if self._router_scope is not None:
            self._report_preferences[self._router_scope] = self.router_report.isChecked()
        self._router_scope = full
        self.router_report.setChecked(self._report_preferences[full])
        self.router_password.clear()
        self.authorized.setVisible(full)
        self.authorized.setChecked(False)
        self.keep_telnet.setVisible(full)
        self.keep_telnet.setChecked(False)
        self.keep_hint.setVisible(full)
        self.scope_hint.setText('Use the WEB login printed on the router label or administrator credentials. '
                                'If needed, the app obtains the administrator account from this router’s '
                                'backup and signs in to the same router before collecting WEB and Telnet settings.'
            if full else 'Exports WEB settings available to the supplied account only, with no additional sign-in or Telnet.')

    def select(self, page):
        if self.worker or page == self.page:
            return
        if self.page == WORKSPACE:
            self.viewer.clear_preview()
        self.router_password.clear()
        self.file_password.clear()
        self.confirm.clear()
        self.page = page
        self.tabs.button(page).setChecked(True)
        self.pages.setCurrentIndex(page)
        self.tabs.button(page).setFocus(Qt.OtherFocusReason)
        self.refresh_action()
        messages = {ROUTER: 'Credentials are not written to the activity log.',
                    FILES: 'Choose a local file to see the available operation.',
                    WORKSPACE: 'Open a previous export or run an export to inspect its files.'}
        self.message(messages[page])

    def refresh_action(self):
        if not hasattr(self, 'action'):
            return
        self.action.setVisible(self.page != WORKSPACE)
        if self.page == ROUTER:
            self.action.setText('Export configuration')
        elif self.page == FILES:
            kind = self.file_info.kind if self.file_info else ''
            self.action.setText({'xml': 'Create WEB backup', 'web': 'Decrypt backup',
                                 'native': 'Decrypt database'}.get(kind, 'Inspect file'))

    def choose_dest(self, entry):
        name = QFileDialog.getExistingDirectory(self, 'Choose output folder', entry.text())
        if name:
            entry.setText(name)

    def choose_input(self):
        filename, _ = QFileDialog.getOpenFileName(self, 'Select configuration file',
            self.source.text(), 'Configuration files (*.cfg *.bin *.xml);;All files (*)')
        if filename:
            self.set_source(Path(filename))

    def choose_workspace(self):
        name = QFileDialog.getExistingDirectory(self, 'Open export folder',
            str(self.workspace_path or Path.home()))
        if name:
            self.open_workspace(Path(name))

    def open_workspace(self, path):
        self.workspace_path = path
        self.folder = path if path.is_dir() else path.parent
        self.select(WORKSPACE)
        self.viewer.set_path(path)
        self.message(f'Workspace: {self.folder}')

    def rebuild_from_workspace(self, path):
        self.set_source(Path(path))

    def source_changed(self, *_):
        if self.file_info and self.file_info.kind != 'xml':
            self._export_dest = self.file_dest.text()
        self.file_info = None
        self.file_password.clear()
        self.confirm.clear()
        self.serial.clear()
        self.mac.clear()
        self.local_form.hide()
        self.local_output.hide()
        self.file_report.setChecked(False)
        self.file_description.setText('The input format is detected from the file contents.')
        self.refresh_action()

    def set_source(self, path: Path):
        if self.worker:
            return
        self.select(FILES)
        self.source.setText(str(path))
        self.inspect_source()

    def inspect_source(self):
        if self.worker:
            return
        if not self.source.text().strip():
            self.message('Select an input file.', 'error')
            return
        path = Path(self.source.text().strip()).expanduser()
        self.source_changed()
        self.run_job('inspect', lambda _worker: inspect_file(path), 'Recognizing the input format…')

    def show_file_info(self, info):
        self.file_info = info
        kind = info.kind
        self.file_description.setText({
            'web': 'Detected WEB backup. Enter its backup password.',
            'native': 'Detected native Type 6 database. Enter the router identity used to encrypt it.',
            'xml': 'Detected XML configuration. Create a password-protected WEB backup for manual restoration.',
        }[kind])
        self.file_password_group.setVisible(kind != 'native')
        self.password_row.setVisible(kind != 'native')
        self.identity_row.setVisible(kind in ('xml', 'native'))
        self.file_password_group.caption.setText('New WEB restore password' if kind == 'xml' else 'Backup password')
        self.file_password.setAccessibleName(self.file_password_group.caption.text())
        self.confirm_group.setVisible(kind == 'xml')
        self.serial_group.setVisible(kind in ('xml', 'native'))
        self.mac_group.setVisible(kind == 'native')
        self.file_report.setVisible(kind == 'web')
        self.serial.setText(info.serial)
        self.mac.setText(info.mac)
        self.file_dest.setText(str(info.path.parent) if kind == 'xml' else self._export_dest)
        self.output_hint.setText('The backup is saved alongside the XML by default. Existing files are never overwritten. '
                                 'Keep a known-good backup before restoring via the router WEB interface.' if kind == 'xml'
                                 else 'A new export folder is created. The extracted files may contain secrets.')
        self.local_form.show()
        self.local_output.show()
        self.refresh_action()
        self.message('Input recognized. Fill in the required information.')

    def dragEnterEvent(self, event):
        if not self.worker and event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if len(urls) == 1 and urls[0].isLocalFile():
                event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if self.worker or len(urls) != 1 or not urls[0].isLocalFile():
            return
        path = Path(urls[0].toLocalFile())
        if path.is_dir():
            self.open_workspace(path)
        else:
            self.set_source(path)
        event.acceptProposedAction()

    @staticmethod
    def destination(entry):
        if not entry.text().strip():
            raise ValueError('Choose an output folder.')
        path = Path(entry.text().strip()).expanduser()
        if not path.is_dir():
            raise ValueError('Choose an existing output folder.')
        return path

    def router_operation(self):
        address = private_ipv4(self.ip.text().strip())
        user = self.user.text().strip()
        password = self.router_password.text()
        dest = self.destination(self.router_dest)
        full = self.full.isChecked()
        report = self.router_report.isChecked()
        keep = self.keep_telnet.isChecked() if full else False
        if not user or not password:
            raise ValueError('Enter your WEB username and password.')
        if full and not self.authorized.isChecked():
            raise ValueError('Confirm that you own or may administer this router.')
        def run(worker):
            return export_router(address, user, password, dest, full=full, report=report,
                                 keep_telnet=keep, ask_telnet=worker.ask_telnet,
                                 progress=worker.progress.emit, cancelled=worker.cancelled)
        return run

    def local_operation(self):
        if not self.file_info:
            raise ValueError('Inspect an input file first.')
        source, kind = self.file_info.path, self.file_info.kind
        destination = self.destination(self.file_dest)
        password, serial, mac = self.file_password.text(), self.serial.text().strip(), self.mac.text().strip()
        report = self.file_report.isChecked()
        if kind != 'native' and not password:
            raise ValueError('Enter a backup password.')
        if kind == 'xml':
            if self.confirm.text() != password:
                raise ValueError('The passwords do not match.')
            if not serial:
                raise ValueError('Enter the router GPON serial.')
            return lambda worker: rebuild_backup(source, password, serial, destination,
                                                 progress=worker.progress.emit)
        if kind == 'native' and (not serial or not mac):
            raise ValueError('Enter the GPON serial and MAC1.')
        self._export_dest = self.file_dest.text()
        return lambda worker: open_backup(source, password, destination, serial=serial, mac=mac,
                                          report=report if kind == 'web' else False,
                                          progress=worker.progress.emit)

    def start(self):
        if self.worker or self.page == WORKSPACE:
            return
        if self.page == FILES and not self.file_info:
            self.inspect_source()
            return
        try:
            if self.page == ROUTER:
                kind, operation = 'router', self.router_operation()
            else:
                kind, operation = self.file_info.kind, self.local_operation()
        except (ValueError, OSError) as exc:
            self.message(str(exc), 'error')
            return
        self.router_password.clear()
        self.file_password.clear()
        self.confirm.clear()
        self.run_job(kind, operation, 'Starting operation…')

    def run_job(self, kind, operation, initial):
        self.rail.setEnabled(False)
        self.pages.setEnabled(False)
        self.action.setEnabled(False)
        self.cancel.setVisible(kind == 'router')
        self.cancel.setEnabled(True)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.log.clear()
        self.add_activity(initial)
        self.worker = Worker(kind, operation)
        self.worker.progress.connect(self.add_activity)
        self.worker.telnet_requested.connect(self.ask_telnet)
        self.worker.finished.connect(self.finished)
        self.worker.start()

    def add_activity(self, text):
        self.log.appendPlainText(text)
        if self.worker and self.worker.cancelled():
            self.message('Stopping safely. Please wait for cleanup…', 'warning')
        else:
            self.message(text)

    def toggle_activity(self):
        visible = self.log.isHidden()
        self.log.setVisible(visible)
        self.activity_btn.setText('Hide activity' if visible else 'Show activity')

    def ask_telnet(self):
        worker = self.worker
        if worker is None or worker.cancelled():
            if worker:
                worker.answer_telnet(None)
            return
        dialog = TelnetDialog(self)
        self.telnet_dialog = dialog

        def answered(code):
            credentials = dialog.take_credentials()
            worker.answer_telnet(credentials if code == QDialog.Accepted else None)
            self.telnet_dialog = None
            dialog.deleteLater()

        dialog.finished.connect(answered)
        dialog.open()

    def cancel_job(self):
        if not self.worker or self.worker.kind != 'router':
            return
        self.worker.request_cancel()
        self.cancel.setEnabled(False)
        self.message('Stopping safely. Please wait for router cleanup…', 'warning')
        if self.telnet_dialog:
            self.telnet_dialog.reject()

    def finished(self):
        worker, self.worker = self.worker, None
        # All callbacks and signals for this job have completed before it is deleted.
        worker.deleteLater()
        self.rail.setEnabled(True)
        self.pages.setEnabled(True)
        self.action.setEnabled(True)
        self.progress.hide()
        self.cancel.hide()
        if worker.was_cancelled:
            status = worker.error or 'Operation cancelled.'
            self.message(status, 'warning')
            self.log.appendPlainText(status)
            return
        if worker.error:
            self.message(worker.error, 'error')
            self.log.appendPlainText(worker.error)
            return
        result = worker.result
        if worker.kind == 'inspect':
            self.show_file_info(result)
            return
        self.open_workspace(result.path)
        status = f'Saved: {result.path}'
        if result.warning:
            status = f'{result.warning}\n{status}'
        self.message(status, 'warning' if result.warning else 'success')
        self.log.appendPlainText(status)

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            if self.worker.kind == 'router':
                self.cancel_job()
            else:
                self.message('Please wait for the local operation to finish.', 'warning')
            return
        self.viewer.clear_preview()
        self.router_password.clear()
        self.file_password.clear()
        self.confirm.clear()
        event.accept()


def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    window = Window()
    window.show()
    if '--smoke-test' in sys.argv:
        QTimer.singleShot(0, window.close)
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
