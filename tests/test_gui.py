# SPDX-License-Identifier: AGPL-3.0-only
import os
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if find_spec('PyQt5'):
    import zte_gui as gui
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
        self.addCleanup(self.window.close)
        self.window.show()
        self.app.processEvents()

    def test_switching_pages_clears_sensitive_fields(self):
        w = self.window
        self.assertTrue(w.network.isVisible())
        self.assertEqual(w.password.echoMode(), gui.QLineEdit.Password)
        w.password.setText('router')
        w.report.setChecked(True)
        w.tabs.button(gui.ROUTER).click()
        self.assertEqual(w.password.text(), 'router')
        self.assertTrue(w.report.isChecked())
        w.tabs.button(gui.REBUILD).click()
        self.assertFalse(w.network.isVisible())
        self.assertTrue(w.serial.isVisible() and w.confirm.isVisible())
        self.assertEqual(w.password.text(), '')
        w.password.setText('backup')
        w.confirm.setText('backup')
        w.tabs.button(gui.OPEN).click()
        self.assertTrue(w.source.isVisible())
        self.assertFalse(w.confirm.isVisible())
        self.assertFalse(w.report.isChecked())
        self.assertEqual((w.password.text(), w.confirm.text()), ('', ''))

    def test_web_action_is_independent_of_the_console(self):
        w = self.window
        self.assertIn('WEB', w.heading.text())
        w.password.setText('example')
        w.dest.setText(str(self.folder))
        with patch.object(gui, 'export_web', return_value=gui.Result(self.folder)) as web:
            w.action.click()
            self.assertTrue(w.worker.wait(5000))
            self.app.processEvents()
            web.assert_called_once()
        self.assertEqual(w.password.text(), '')
        self.assertEqual(w.folder, self.folder)
        self.assertEqual(w.status.objectName(), 'success')

    def test_mismatched_passwords_do_not_start_a_job(self):
        w = self.window
        w.tabs.button(gui.REBUILD).click()
        w.source.setText(str(self.folder))
        w.dest.setText(str(self.folder))
        w.password.setText('first')
        w.confirm.setText('second')
        w.action.click()
        self.assertIsNone(w.worker)
        self.assertIn('do not match', w.status.text())
        self.assertEqual(list(self.folder.iterdir()), [])

    def run_job(self, page, source):
        w = self.window
        w.tabs.button(page).click()
        w.source.setText(str(source))
        w.dest.setText(str(self.folder))
        w.password.setText('example')
        if page == gui.REBUILD:
            w.serial.setText('ZTEG12345678')
            w.confirm.setText('example')
        w.action.click()
        self.assertFalse(w.action.isEnabled(), w.status.text())
        self.assertEqual((w.password.text(), w.confirm.text()), ('', ''))
        self.assertTrue(w.worker.wait(5000), 'Timed out processing a local file')
        self.app.processEvents()
        self.assertTrue(w.action.isEnabled())
        self.assertEqual(w.status.objectName(), 'success', w.status.text())
        self.assertTrue(w.browse_result.isVisible())
        return w.folder

    def test_rebuild_then_open_offline(self):
        source = self.folder / 'webcfg_dbase.xml'
        xml = b'<DB><Tbl name="Example"/></DB>\r\n'
        source.write_bytes(xml)
        with patch.object(gui, 'export_web') as network:
            output = self.run_job(gui.REBUILD, source)
            backup = output / 'webcfg_dbase_repacked.cfg'
            self.assertTrue(backup.is_file())
            extracted = self.run_job(gui.OPEN, backup)
            network.assert_not_called()
        self.assertNotEqual(extracted, source.parent)
        self.assertEqual(list(extracted.iterdir()), [extracted / source.name])
        self.assertEqual((extracted / source.name).read_bytes(), xml)
