# SPDX-License-Identifier: AGPL-3.0-only
import os
import struct
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if find_spec('PyQt5'):
    import zte_gui as gui
    from PyQt5.QtTest import QTest
else:
    gui = None


@unittest.skipIf(gui is None, 'PyQt5 is optional for console users')
class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'):
            cls.app = gui.QApplication.instance() or gui.QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).absolute()
        self.window = gui.Window()
        self.addCleanup(self.close_window)
        self.window.show()
        self.app.processEvents()

    def close_window(self):
        if self.window.worker:
            self.window.worker.request_cancel()
            self.wait_job()
        self.window.close()
        self.app.processEvents()

    def wait_until(self, predicate, timeout_ms=5000):
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            QTest.qWait(10)
        self.fail('Timed out waiting for GUI condition')

    def wait_job(self):
        self.wait_until(lambda: self.window.worker is None)

    def inspect(self, source):
        self.window.set_source(source)
        self.wait_job()
        self.assertIsNotNone(self.window.file_info, self.window.status.text())

    def test_scope_and_navigation_clear_sensitive_fields(self):
        w = self.window
        self.assertTrue(w.full.isChecked())
        self.assertEqual(w.user.text(), 'user')
        self.assertFalse(w.user.isReadOnly())
        self.assertEqual(w.router_password.echoMode(), gui.QLineEdit.Password)
        self.assertTrue(w.keep_telnet.isVisible())
        self.assertFalse(w.keep_telnet.isChecked())
        self.assertTrue(w.authorized.isVisible())
        self.assertFalse(w.authorized.isChecked())
        self.assertTrue(w.router_report.isChecked())
        w.router_report.click()  # Opt out of saving a readable report for full export.
        w.user.setText('example-user')
        w.router_password.setText('example-password')
        w.authorized.click()
        w.account.click()
        self.assertEqual(w.user.text(), 'example-user')
        self.assertFalse(w.user.isReadOnly())
        self.assertEqual(w.router_password.text(), '')
        self.assertFalse(w.keep_telnet.isVisible())
        self.assertFalse(w.authorized.isVisible())
        self.assertFalse(w.router_report.isChecked())
        w.router_report.click()
        w.router_password.setText('another-password')
        w.full.click()
        self.assertEqual(w.user.text(), 'example-user')
        self.assertFalse(w.user.isReadOnly())
        self.assertEqual(w.router_password.text(), '')
        self.assertTrue(w.keep_telnet.isVisible())
        self.assertFalse(w.keep_telnet.isChecked())
        self.assertFalse(w.authorized.isChecked())
        self.assertFalse(w.router_report.isChecked())  # Earlier full-mode choice is preserved.
        w.user.setText('admin')
        w.router_password.setText('admin-password')
        w.account.click()
        self.assertEqual(w.user.text(), 'admin')
        self.assertEqual(w.router_password.text(), '')
        self.assertTrue(w.router_report.isChecked())  # Earlier WEB-only choice is preserved.
        w.router_password.setText('another-password')
        w.tabs.button(gui.FILES).click()
        self.assertEqual(w.router_password.text(), '')
        self.assertFalse(w.local_form.isVisible())
        w.file_password.setText('file-password')
        w.tabs.button(gui.ROUTER).click()
        self.assertEqual(w.file_password.text(), '')

    def test_web_only_action_uses_supplied_account_and_opens_workspace(self):
        w = self.window
        w.account.click()
        w.router_password.setText('example')
        w.router_dest.setText(str(self.folder))
        with patch.object(gui, 'export_router', return_value=gui.Result(self.folder)) as web:
            w.action.click()
            self.assertEqual(w.router_password.text(), '')
            self.wait_job()
            web.assert_called_once()
            args, kw = web.call_args
            self.assertEqual(args, ('192.168.1.1', 'user', 'example', self.folder))
            self.assertFalse(kw['full'])
            self.assertFalse(kw['report'])
            self.assertFalse(kw['keep_telnet'])
        self.assertEqual(w.page, gui.WORKSPACE)
        self.assertEqual(w.workspace_path, self.folder)
        self.assertEqual(w.status.objectName(), 'success')
        self.assertNotIn('example', w.log.toPlainText())

    def test_default_complete_export_uses_label_credentials_and_requires_confirmation(self):
        w = self.window
        self.assertTrue(w.full.isChecked())
        w.router_password.setText('example')
        w.router_dest.setText(str(self.folder))
        with patch.object(gui, 'export_router', return_value=gui.Result(self.folder)) as web:
            w.action.click()
            self.assertIsNone(w.worker)
            web.assert_not_called()
            self.assertIn('Confirm', w.status.text())
            w.authorized.click()
            w.ip.setText('192.168.0.1')
            self.assertFalse(w.authorized.isChecked())
            w.action.click()
            web.assert_not_called()
            w.authorized.click()
            w.router_report.setChecked(False)
            w.action.click()
            self.assertEqual(w.router_password.text(), '')
            self.wait_job()
            args, kw = web.call_args
            self.assertEqual(args, ('192.168.0.1', 'user', 'example', self.folder))
            self.assertTrue(kw['full'])
            self.assertFalse(kw['report'])
            self.assertFalse(kw['keep_telnet'])
        self.assertEqual(w.status.objectName(), 'success')
        self.assertNotIn('example', w.log.toPlainText())

    def test_complete_export_accepts_direct_admin_credentials(self):
        w = self.window
        w.user.setText('admin')
        w.router_password.setText('example')
        w.router_dest.setText(str(self.folder))
        with patch.object(gui, 'export_router', return_value=gui.Result(self.folder)) as web:
            w.authorized.click()
            w.keep_telnet.click()
            w.action.click()
            self.wait_job()
            args, kw = web.call_args
            self.assertEqual(args[1:3], ('admin', 'example'))
            self.assertTrue(kw['full'])
            self.assertTrue(kw['report'])
            self.assertTrue(kw['keep_telnet'])
        self.assertEqual(w.status.objectName(), 'success')

    def test_existing_telnet_credentials_are_requested_on_main_thread(self):
        w = self.window
        w.user.setText('admin')
        w.authorized.click()
        w.router_password.setText('administrator')
        w.router_dest.setText(str(self.folder))
        answers = []

        def export(*args, **kwargs):
            answers.append(kwargs['ask_telnet']())
            return gui.Result(self.folder)

        with patch.object(gui, 'export_router', side_effect=export):
            w.action.click()
            self.wait_until(lambda: w.telnet_dialog is not None)
            modal = w.telnet_dialog
            self.assertEqual(modal.password.echoMode(), gui.QLineEdit.Password)
            modal.username.setText('existing-user')
            modal.password.setText('existing-password')
            modal.buttons.button(gui.QDialogButtonBox.Ok).click()
            self.wait_job()
        self.assertEqual(answers, [('existing-user', 'existing-password')])
        self.assertNotIn('existing-password', w.log.toPlainText())
        self.assertIsNone(w.telnet_dialog)

    def test_router_cancel_waits_for_cleanup_and_keeps_partial_workspace(self):
        w = self.window
        w.authorized.click()
        w.router_password.setText('example')
        w.router_dest.setText(str(self.folder))

        def export(*args, **kwargs):
            end = time.monotonic() + 3
            while not kwargs['cancelled']() and time.monotonic() < end:
                time.sleep(0.01)
            return gui.Result(self.folder, 'WEB saved; Telnet interrupted.')

        with patch.object(gui, 'export_router', side_effect=export):
            w.action.click()
            self.assertTrue(w.cancel.isVisible())
            self.assertIsNotNone(w.worker)
            w.cancel.click()
            self.wait_job()
        self.assertEqual(w.page, gui.WORKSPACE)
        self.assertEqual(w.status.objectName(), 'warning')
        self.assertIn('Telnet interrupted', w.status.text())

    def test_invalid_input_is_reported_without_requesting_password(self):
        source = self.folder / 'example.bin'
        source.write_bytes(b'Not a backup')
        self.window.set_source(source)
        self.wait_job()
        self.assertIsNone(self.window.file_info)
        self.assertFalse(self.window.local_form.isVisible())
        self.assertEqual(self.window.status.objectName(), 'error')

    def test_native_input_only_requests_device_identity(self):
        w = self.window
        native = self.folder / 'internal.bin'
        native.write_bytes(struct.pack('>II', 0x01020304, 6) + bytes(80))
        self.inspect(native)
        self.assertEqual(w.file_info.kind, 'native')
        self.assertTrue(w.serial.isVisible())
        self.assertTrue(w.mac.isVisible())
        self.assertFalse(w.file_password.isVisible())
        self.assertFalse(w.file_report.isVisible())
        w.serial.setText('ZTEG11223344')
        w.mac.setText('11:22:33:44:55:66')
        w.file_dest.setText(str(self.folder))
        with patch.object(gui, 'open_backup', return_value=gui.Result(self.folder)) as open_:
            w.action.click()
            self.wait_job()
            args, kw = open_.call_args
            self.assertEqual(args, (native, '', self.folder))
            self.assertEqual(kw['serial'], 'ZTEG11223344')
            self.assertEqual(kw['mac'], '11:22:33:44:55:66')
        self.assertEqual(w.page, gui.WORKSPACE)

    def test_rebuild_then_open_offline_in_one_local_file_view(self):
        w = self.window
        source = self.folder / 'webcfg_dbase.xml'
        xml = b'<DB><Tbl name="Example"/></DB>\r\n'
        source.write_bytes(xml)
        self.inspect(source)
        self.assertEqual(w.file_info.kind, 'xml')
        self.assertTrue(w.confirm.isVisible())
        self.assertEqual(w.file_dest.text(), str(self.folder))
        w.file_password.setText('example')
        w.confirm.setText('wrong')
        w.serial.setText('ZTEG12345678')
        w.action.click()
        self.assertIsNone(w.worker)
        self.assertIn('do not match', w.status.text())
        w.confirm.setText('example')
        with patch.object(gui, 'export_router') as network:
            w.action.click()
            self.wait_job()
            self.assertEqual(w.status.objectName(), 'success', w.status.text())
            self.assertEqual(w.page, gui.WORKSPACE)
            backup = self.folder / 'webcfg_dbase_repacked.cfg'
            self.assertTrue(backup.is_file())
            self.assertEqual(w.workspace_path, backup)
            self.inspect(backup)
            self.assertEqual(w.file_info.kind, 'web')
            self.assertFalse(w.confirm.isVisible())
            self.assertFalse(w.serial.isVisible())
            w.file_password.setText('example')
            w.file_dest.setText(str(self.folder))
            w.action.click()
            self.wait_job()
            network.assert_not_called()
        self.assertEqual(w.status.objectName(), 'success', w.status.text())
        self.assertEqual(w.page, gui.WORKSPACE)
        extracted = w.workspace_path
        self.assertNotEqual(extracted, source.parent)
        self.assertEqual(list(extracted.iterdir()), [extracted / source.name])
        self.assertEqual((extracted / source.name).read_bytes(), xml)
        self.assertEqual(source.read_bytes(), xml)
