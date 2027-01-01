# SPDX-License-Identifier: AGPL-3.0-only
"""Result workspace regression tests use only synthetic files."""
from __future__ import annotations

import os
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if find_spec('PyQt5'):
    from PyQt5.QtWidgets import QApplication, QMessageBox
    import zte_viewer as viewer
else:
    viewer = None


@unittest.skipIf(viewer is None, 'PyQt5 is optional for console users')
class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.source = self.folder / 'webcfg_dbase.xml'
        self.xml = '<?xml version="1.0" encoding="UTF-16"?><DB><Tbl name="TEST"/></DB>\r\n'.encode('utf-16')
        self.source.write_bytes(self.xml)
        self.report = self.folder / 'webcfg_creds.txt'
        self.report.write_bytes(b'=== Accounts ===\r\nSynthetic password: EXAMPLE\r\n\r\n=== GPON ===\r\nTest ID\r\n')
        self.window = viewer.ExportBrowser()
        self.addCleanup(self.window.close)
        self.window.show()
        self.window.set_path(self.folder)
        self.app.processEvents()

    def select(self, filename):
        for i in range(self.window.files.count()):
            if self.window.files.item(i).text() == filename:
                self.window.files.setCurrentRow(i)
                self.app.processEvents()
                return
        self.fail(f'Missing expected item: {filename}')

    def test_select_does_not_read_or_expose_sensitive_contents(self):
        w = self.window
        with patch.object(viewer, '_bounded_read', wraps=viewer._bounded_read) as read:
            self.select(self.report.name)
            self.assertEqual(w.preview.toPlainText(), '')
            self.assertFalse(w.search.isVisible())
            read.assert_not_called()
            w.reveal_button.click()
            read.assert_called_once()
        self.assertIn('EXAMPLE', w.preview.toPlainText())
        self.assertTrue(w.search.isVisible())
        self.assertTrue(w.sections.isVisible())
        self.assertTrue(w.preview.isReadOnly())
        w.search.setText('example')
        w.find_next()
        self.assertEqual(w.preview.textCursor().selectedText(), 'EXAMPLE')
        w.sections.setCurrentIndex(2)
        self.assertEqual(w.preview.textCursor().selectedText(), '=== GPON ===')
        self.select(self.source.name)
        self.assertEqual(w.preview.toPlainText(), '')
        self.assertEqual(w.search.text(), '')
        self.assertFalse(w.sections.isVisible())
        w.reveal_button.click()
        self.assertIn('encoding="UTF-16"', w.preview.toPlainText())
        w.clear_preview()
        self.assertEqual(w.preview.toPlainText(), '')
        self.assertFalse(w.search.isVisible())

    def test_only_direct_export_outputs_are_listed(self):
        (self.folder / 'unrelated.txt').write_text('not an export')
        (self.folder / 'other.cfg').write_text('not an explicitly selected result')
        (self.folder / 'user_repacked.cfg').write_bytes(b'fake backup data')
        nested = self.folder / 'nested'
        nested.mkdir()
        (nested / 'telnet_creds.txt').write_text('outside workspace listing')
        target = nested / 'telnet_creds.txt'
        link = self.folder / 'telnet_creds.txt'
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pass  # Some Windows test runners have no symlink privileges.
        self.window.refresh()
        self.assertEqual({self.window.files.item(i).text() for i in range(self.window.files.count())},
                         {self.source.name, self.report.name, 'user_repacked.cfg'})

    def test_direct_cfg_result_and_refresh_retain_selection(self):
        backup = self.folder / 'rebuild.cfg'
        backup.write_bytes(b'fake backup data')
        w = self.window
        w.set_path(backup)
        self.assertEqual(w.files.currentItem().text(), backup.name)
        self.assertFalse(w.reveal_button.isEnabled())
        w.refresh()
        self.assertEqual(w.files.currentItem().text(), backup.name)

    def test_preview_has_strict_byte_limit(self):
        self.select(self.report.name)
        with patch.object(viewer, 'PREVIEW_LIMIT', 20):
            self.window.reveal_button.click()
        # Qt presents line endings uniformly; the byte limit applies before decoding.
        expected = self.report.read_bytes()[:20].decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        self.assertEqual(self.window.preview.toPlainText(), expected)
        self.assertTrue(self.window._truncated)
        self.assertIn('limited', self.window.search_status.text())
        self.window.search.setText('never present')
        self.window.find_next()
        self.assertIn('No match', self.window.search_status.text())

    def test_rebuild_signal_points_to_web_xml(self):
        destinations = []
        self.window.rebuild_requested.connect(destinations.append)
        self.window.rebuild_button.click()
        self.assertEqual(destinations, [self.source])
        self.source.unlink()
        self.window.refresh()
        self.assertFalse(self.window.rebuild_button.isEnabled())
        self.assertFalse(self.window.edit_button.isEnabled())

    def test_edit_preserves_exact_unique_copies_before_editor(self):
        w = self.window
        with patch.object(viewer.QMessageBox, 'question', return_value=QMessageBox.Yes), \
             patch.object(w, '_editor', return_value='test-editor'), \
             patch.object(viewer.QProcess, 'startDetached', return_value=(True, 123)) as launch:
            w.edit_button.click()
            first = self.folder / 'webcfg_dbase.original.xml'
            self.assertEqual(first.read_bytes(), self.xml)
            launch.assert_called_with('test-editor', [str(self.source)])
            self.source.write_bytes(b'<DB>modified</DB>')
            w.edit_button.click()
            self.assertEqual(first.read_bytes(), self.xml)
            self.assertEqual((self.folder / 'webcfg_dbase.original-2.xml').read_bytes(), self.source.read_bytes())
        self.assertIn('Saved', w.status.text())

    def test_edit_does_not_launch_if_copy_fails(self):
        with patch.object(viewer.QMessageBox, 'question', return_value=QMessageBox.Yes), \
             patch.object(self.window, '_editor', return_value='test-editor'), \
             patch.object(viewer, 'preserve_xml_copy', side_effect=OSError), \
             patch.object(viewer.QProcess, 'startDetached') as launch:
            self.window.edit_button.click()
            launch.assert_not_called()
        self.assertIn('not started', self.window.status.text())

    def test_replacing_file_with_symlink_does_not_reveal_target(self):
        w = self.window
        self.select(self.report.name)
        self.report.unlink()
        target = self.folder / 'hidden.txt'
        target.write_text('SYNTHETIC SECRET')
        try:
            self.report.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('No symlink privileges')
        w.reveal_button.click()
        self.assertEqual(w.preview.toPlainText(), '')
        self.assertIn('no longer available', w.status.text())
