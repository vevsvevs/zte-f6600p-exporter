#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Desktop front end for WEB export and local WEB backups."""
from __future__ import annotations

import sys
from functools import partial
from pathlib import Path

from PyQt5.QtCore import Qt, QThread, QTimer, QUrl
from PyQt5.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from zte_files import Result, read_input, rebuild, serial_hint, unpack_web
from zte_web import export_web

ROUTER, OPEN, REBUILD = range(3)
PAGES = (
    ('WEB export', 'Export WEB settings', 'Export WEB settings',
     'This exports only the settings available to your WEB account.\n'
     'For a full export including Telnet, use the console app.'),
    ('Open backup', 'Open a WEB backup', 'Extract configuration',
     'Decrypt a saved backup into a new folder. This runs offline.'),
    ('Rebuild backup', 'Rebuild a WEB backup', 'Create backup',
     'Keep a copy of the original XML. Creating a backup here does not change the router.'),
)

STYLE = """
QWidget { color: #172f39; font-size: 14px; }
QWidget#window { background: #f7f9fa; }
QFrame#rail { background: #112e37; }
QLabel#brand { color: #ffffff; font-size: 21px; font-weight: bold; }
QLabel#caption { color: #a7c3c6; font-size: 13px; }
QLabel#group { color: #8eb6ba; font-size: 11px; font-weight: bold; letter-spacing: 1px; }
QLabel#heading { font-size: 25px; font-weight: bold; }
QLabel#hint, QLabel#status { color: #4a636e; }
QLabel#success { color: #086552; }
QLabel#error { color: #ae3420; }
QLabel#warning { color: #8a5316; }
QLabel#field { font-size: 13px; font-weight: bold; }
QLineEdit, QPushButton { border: 1px solid #bdcdd2; border-radius: 6px; background: white;
                         padding: 8px 11px; min-height: 19px; }
QLineEdit:focus, QPushButton:focus { border-color: #008477; }
QLineEdit:disabled, QPushButton:disabled { color: #7a8a91; background: #e4ebed; }
QPushButton { font-weight: bold; }
QPushButton:hover { background: #e9f1f1; }
QPushButton:pressed { background: #d3e6e5; }
QPushButton#nav { background: transparent; color: #c8dce0; border: 1px solid transparent;
                   text-align: left; padding: 10px 12px; }
QPushButton#nav:hover { background: #1c424b; }
QPushButton#nav:checked { background: #23515a; color: #8ef0d6; }
QPushButton#nav:focus { border-color: #80c4bc; }
QPushButton#primary { background: #006e64; color: white; padding: 10px 20px; border: none; }
QPushButton#primary:hover { background: #04574f; }
QPushButton#primary:disabled { background: #678985; }
QCheckBox { spacing: 8px; font-size: 13px; }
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


def label(text: str, name: str) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    widget.setObjectName(name)
    return widget


def button(text, callback, name='') -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setCursor(Qt.PointingHandCursor)
    widget.clicked.connect(callback)
    return widget


def row(*widgets) -> QFrame:
    frame = QFrame()
    layout = QHBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(10)
    for widget in widgets:
        layout.addWidget(widget)
    return frame


def process_file(page: int, source: Path, password: str, dest: Path, serial: str,
                 report: bool) -> Result:
    path, kind, data = read_input(source)
    if kind == 'native':
        raise ValueError('Use the console version for a native Type 6 database.')
    if page == OPEN:
        if kind != 'web':
            raise ValueError('Select a WEB backup, or use Rebuild backup for XML.')
        return unpack_web(data, password, dest, report)
    if kind != 'xml':
        raise ValueError('Select webcfg_dbase.xml or its export folder.')
    return rebuild(path, data, password, serial, dest)


class Worker(QThread):
    """Run a single job without accessing Qt controls from the worker thread."""

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.result = None
        self.error = ''

    def run(self):
        try:
            self.result = self.operation()
        except (OSError, ValueError) as exc:
            self.error = str(exc) or type(exc).__name__
        except Exception as exc:
            self.error = f'Unexpected error ({type(exc).__name__}). Check the destination folder.'
        finally:
            self.operation = None


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.worker = None
        self.folder = None
        self.setWindowTitle('ZTE F6600P • WEB Backup Tools')
        self.setObjectName('window')
        self.setStyleSheet(STYLE)
        self.setWindowIcon(app_icon())
        self.resize(800, 570)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.rail = QFrame()
        self.rail.setObjectName('rail')
        self.rail.setFixedWidth(205)
        outer.addWidget(self.rail)
        nav = QVBoxLayout(self.rail)
        nav.setContentsMargins(18, 30, 18, 26)
        nav.setSpacing(6)
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(38, 38))
        nav.addWidget(logo)
        nav.addSpacing(5)
        nav.addWidget(label('F6600P', 'brand'))
        nav.addWidget(label('WEB Backup Tools', 'caption'))
        nav.addSpacing(24)
        self.tabs = QButtonGroup(self)
        for i, (name, *_) in enumerate(PAGES):
            if i in (ROUTER, OPEN):
                nav.addSpacing(12)
                nav.addWidget(label('ROUTER' if i == ROUTER else 'LOCAL WEB FILES', 'group'))
            tab = button(name, partial(self.select, i), 'nav')
            tab.setCheckable(True)
            self.tabs.addButton(tab, i)
            nav.addWidget(tab)
        nav.addStretch()
        nav.addWidget(label('ZTE ZXHN F6600P\nVodafone Spain  ·  V14', 'caption'))

        content = QVBoxLayout()
        outer.addLayout(content, 1)
        content.setContentsMargins(32, 30, 32, 26)
        content.setSpacing(10)
        self.heading = label('', 'heading')
        self.hint = label('', 'hint')
        self.hint.setWordWrap(True)
        content.addWidget(self.heading)
        content.addWidget(self.hint)
        content.addSpacing(6)
        self.form = QFrame()
        fields = QVBoxLayout(self.form)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(13)
        content.addWidget(self.form)

        def field(title, value='', browse=None, hidden=False):
            entry = QLineEdit(value)
            entry.setAccessibleName(title)
            if hidden:
                entry.setEchoMode(QLineEdit.Password)
            group = QFrame()
            layout = QVBoxLayout(group)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(5)
            caption = label(title, 'field')
            caption.setBuddy(entry)
            layout.addWidget(caption)
            layout.addWidget(row(entry, button('Browse…', browse)) if browse else entry)
            return group, entry

        ip, self.ip = field('Router IPv4 address', '192.168.1.1')
        user, self.user = field('WEB username', 'user')
        self.network = row(ip, user)
        fields.addWidget(self.network)
        self.file_row, self.source = field('Input file', browse=self.choose_input)
        self.source.editingFinished.connect(self.suggest_serial)
        fields.addWidget(self.file_row)
        self.serial_row, self.serial = field('GPON serial')
        self.source.textChanged.connect(self.serial.clear)
        self.serial.setPlaceholderText('ZTEG12345678')
        fields.addWidget(self.serial_row)
        password, self.password = field('Password', hidden=True)
        self.confirm_row, self.confirm = field('Repeat password', hidden=True)
        fields.addWidget(row(password, self.confirm_row))
        output, self.dest = field('Save in', str(Path.home()), self.choose_dest)
        fields.addWidget(output)
        self.report = QCheckBox('Also save a plain-text credentials report')
        fields.addWidget(self.report)
        content.addStretch()

        self.progress = QProgressBar()
        self.progress.setFixedHeight(3)
        self.progress.setTextVisible(False)
        content.addWidget(self.progress)
        self.status = label('', 'status')
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.status.setWordWrap(True)
        content.addWidget(self.status)
        self.browse_result = button('Open folder', self.open_folder)
        self.action = button('', self.start, 'primary')
        actions = QHBoxLayout()
        actions.addWidget(self.browse_result)
        actions.addStretch()
        actions.addWidget(self.action)
        content.addLayout(actions)
        self.select(ROUTER)

    def message(self, text, style='status'):
        self.status.setObjectName(style)
        self.status.style().polish(self.status)
        self.status.setText(text)

    def select(self, page):
        if getattr(self, 'page', None) == page:
            return
        self.page = page
        self.tabs.button(page).setChecked(True)
        _, title, action, hint = PAGES[page]
        self.heading.setText(title)
        self.hint.setText(hint)
        self.action.setText(action)
        self.network.setVisible(page == ROUTER)
        self.file_row.setVisible(page != ROUTER)
        self.source.setPlaceholderText('webcfg_dbase.xml or export folder' if page == REBUILD
                                       else 'configurationBackup.cfg')
        self.serial_row.setVisible(page == REBUILD)
        self.confirm_row.setVisible(page == REBUILD)
        self.report.setVisible(page != REBUILD)
        self.report.setChecked(False)
        self.source.clear()
        self.serial.clear()
        self.password.clear()
        self.confirm.clear()
        self.password.setPlaceholderText(('WEB password', 'Backup password', 'New password')[page])
        self.folder = None
        self.browse_result.hide()
        self.progress.hide()
        self.dest.setText(str(Path.home()))
        self.dest.setModified(False)
        self.message('A new file is created. Existing backups are kept.' if page == REBUILD
                     else 'The exported XML may contain passwords. Choose a private folder.')

    def choose_input(self):
        pattern = 'WEB XML (*.xml)' if self.page == REBUILD else 'WEB backups (*.cfg *.bin)'
        name, _ = QFileDialog.getOpenFileName(self, 'Select input', '', pattern + ';;All files (*)')
        if name:
            self.source.setText(name)
            self.suggest_serial()

    def suggest_serial(self):
        if self.page == REBUILD and self.source.text() and not self.serial.text():
            path = Path(self.source.text())
            folder = path if path.is_dir() else path.parent
            self.serial.setText(serial_hint(folder))
            if not self.dest.isModified():
                self.dest.setText(str(folder))

    def choose_dest(self):
        name = QFileDialog.getExistingDirectory(self, 'Select output folder', self.dest.text())
        if name:
            self.dest.setText(name)
            self.dest.setModified(True)

    def open_folder(self):
        if self.folder and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder))):
            self.message(f'Open the folder manually: {self.folder}', 'warning')

    def operation(self):
        password = self.password.text()
        if not password:
            raise ValueError('Enter a password.')
        if not self.dest.text().strip():
            raise ValueError('Choose an output folder.')
        dest = Path(self.dest.text()).expanduser()
        report = self.report.isChecked()
        if self.page == ROUTER:
            return partial(export_web, self.ip.text().strip(), self.user.text(),
                           password, dest, report)
        if not self.source.text().strip():
            raise ValueError('Select an input file.')
        if self.page == REBUILD and self.confirm.text() != password:
            raise ValueError('The passwords do not match.')
        return partial(process_file, self.page, Path(self.source.text()).expanduser(), password,
                       dest, self.serial.text(), report)

    def start(self):
        if self.worker:
            return
        self.browse_result.hide()
        self.folder = None
        try:
            operation = self.operation()
        except (ValueError, RuntimeError) as exc:
            self.message(str(exc), 'error')
            return
        self.password.clear()
        self.confirm.clear()
        self.rail.setEnabled(False)
        self.form.setEnabled(False)
        self.action.setEnabled(False)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.message(('Requesting WEB export…', 'Checking the backup…',
                      'Packing and verifying the backup…')[self.page])
        self.worker = Worker(operation)
        self.worker.finished.connect(self.finished)
        self.worker.start()

    def finished(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.rail.setEnabled(True)
        self.form.setEnabled(True)
        self.action.setEnabled(True)
        self.progress.hide()
        if worker.error:
            self.message(worker.error, 'error')
            return
        result = worker.result
        self.folder = result.path.parent if self.page == REBUILD else result.path
        self.browse_result.show()
        if result.warning:
            self.message(f'{result.warning}\n{result.path}', 'warning')
        else:
            self.message(f'Saved: {result.path}', 'success')

    def closeEvent(self, event):
        if self.worker:
            self.message('Please wait for the current operation to finish.', 'warning')
            event.ignore()
        else:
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
