# SPDX-License-Identifier: AGPL-3.0-only
"""Result workspace regression tests use only synthetic files."""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

try:
    import tkinter as tk
except ImportError:
    tk = None

if tk is not None:
    import zte_viewer as viewer
else:
    viewer = None


@unittest.skipIf(viewer is None, 'Tkinter is optional for console users')
class WorkspaceFileTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.source = self.folder / 'webcfg_dbase.xml'
        self.xml = '<?xml version="1.0" encoding="UTF-16"?><DB><Tbl name="TEST"/></DB>\r\n'.encode('utf-16')
        self.source.write_bytes(self.xml)

    def test_workspace_lists_only_direct_export_outputs(self):
        report = self.folder / 'webcfg_creds.txt'
        report.write_text('report')
        unrelated = self.folder / 'unrelated.txt'
        unrelated.write_text('not an export')
        (self.folder / 'other.cfg').write_text('not an explicitly selected result')
        cfg = self.folder / 'user_repacked.cfg'
        cfg.write_bytes(b'fake backup data')
        nested = self.folder / 'nested'
        nested.mkdir()
        (nested / 'telnet_creds.txt').write_text('outside workspace listing')
        expected = [self.source, report, cfg]
        self.assertEqual(viewer.workspace_files(self.folder), expected)
        self.assertEqual(viewer.workspace_files(self.folder, unrelated), expected + [unrelated])
        self.assertEqual(viewer.workspace_files(self.folder, cfg), expected)
        self.assertEqual(viewer.workspace_files(self.folder, nested / 'telnet_creds.txt'), expected)

    def test_workspace_refuses_symlink_file_and_folder(self):
        target = self.folder / 'hidden.txt'
        target.write_text('SYNTHETIC SECRET')
        link = self.folder / 'telnet_creds.txt'
        alias = self.folder / 'other'
        try:
            link.symlink_to(target)
            alias.symlink_to(self.folder, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('No symlink privileges')
        self.assertNotIn(link, viewer.workspace_files(self.folder, link))
        self.assertFalse(viewer.workspace_files(alias))
        with self.assertRaises((ValueError, OSError)):
            viewer._bounded_read(link, 100)

    def test_bounded_read_and_preview_decoding(self):
        data, truncated = viewer._bounded_read(self.source, 20)
        self.assertEqual(data, self.xml[:20])
        self.assertTrue(truncated)
        data, truncated = viewer._bounded_read(self.source, len(self.xml))
        self.assertEqual(data, self.xml)
        self.assertFalse(truncated)
        self.assertIn('encoding="UTF-16"', viewer._preview_text(data, xml=True))
        self.assertEqual(viewer._preview_text(b'caf\xc3\xa9', xml=False), 'café')

    def test_preserve_exact_unique_copies(self):
        first = viewer.preserve_xml_copy(self.source)
        self.assertEqual(first.name, 'webcfg_dbase.original.xml')
        self.assertEqual(first.read_bytes(), self.xml)
        modified = b'<?xml version="1.0"?><DB>modified</DB>'
        self.source.write_bytes(modified)
        second = viewer.preserve_xml_copy(self.source)
        self.assertEqual(second.name, 'webcfg_dbase.original-2.xml')
        self.assertEqual(first.read_bytes(), self.xml)
        self.assertEqual(second.read_bytes(), modified)
        self.assertEqual(self.source.read_bytes(), modified)
        with patch.object(viewer, 'MAX_CONFIG_SIZE', 10):
            with self.assertRaises(ValueError):
                viewer.preserve_xml_copy(self.source)
        self.assertFalse((self.folder / 'webcfg_dbase.original-3.xml').exists())

    def test_xml_eligibility_supports_selected_unusual_extension_but_not_telnet(self):
        arbitrary = self.folder / 'backup-data'
        arbitrary.write_bytes(self.xml)
        telnet = self.folder / 'telnet_dbase.xml'
        telnet.write_bytes(self.xml)
        self.assertFalse(viewer._rebuildable_xml(arbitrary))
        self.assertTrue(viewer._rebuildable_xml(arbitrary, explicit_xml=True))
        self.assertTrue(viewer._rebuildable_xml(self.source))
        self.assertFalse(viewer._rebuildable_xml(telnet, explicit_xml=True))
        with self.assertRaises(ValueError):
            viewer.preserve_xml_copy(telnet, explicit_xml=True)
        self.assertEqual(viewer.preserve_xml_copy(arbitrary, explicit_xml=True).read_bytes(), self.xml)


@unittest.skipIf(viewer is None, 'Tkinter is optional for console users')
class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest(f'Tk display unavailable: {exc}')
        cls.root.geometry('790x548')

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.source = self.folder / 'webcfg_dbase.xml'
        self.xml = '<?xml version="1.0" encoding="UTF-16"?><DB><Tbl name="TEST"/></DB>\r\n'.encode('utf-16')
        self.source.write_bytes(self.xml)
        self.report = self.folder / 'webcfg_creds.txt'
        self.report.write_bytes(b'=== Accounts ===\r\nSynthetic password: EXAMPLE\r\n\r\n=== GPON ===\r\nTest ID\r\n')
        self.destinations = []
        self.messages = []
        self.window = viewer.WorkspaceView(self.root, self.destinations.append, self.messages.append)
        self.addCleanup(self.window.destroy)
        self.window.pack(fill='both', expand=True)
        self.window.set_path(self.folder)
        self.root.update()

    def select(self, filename):
        for item in self.window.files.get_children():
            if self.window._paths[item].name == filename:
                self.window.files.selection_set(item)
                self.root.update()
                return
        self.fail(f'Missing expected item: {filename}')

    def preview(self):
        return self.window.preview.get('1.0', 'end-1c')

    def selected_text(self):
        return self.window.preview.get('sel.first', 'sel.last')

    def test_select_does_not_read_or_expose_sensitive_contents(self):
        w = self.window
        with patch.object(viewer, '_bounded_read', wraps=viewer._bounded_read) as read:
            self.select(self.report.name)
            self.assertEqual(self.preview(), '')
            self.assertEqual(w.files.item(w.files.selection()[0], 'text'), 'Account credentials')
            self.assertFalse(w.search_row.winfo_manager())
            read.assert_not_called()
            w.reveal_button.invoke()
            read.assert_called_once()
        self.assertIn('EXAMPLE', self.preview())
        self.assertEqual(w.search_row.winfo_manager(), 'grid')
        self.assertEqual(w.sections.winfo_manager(), 'grid')
        self.assertEqual(w.preview.cget('state'), 'disabled')
        w.search_var.set('example')
        w.find_next()
        self.assertEqual(self.selected_text(), 'EXAMPLE')
        w.sections.set('GPON')
        w._jump_section()
        self.assertEqual(self.selected_text(), '=== GPON ===')
        self.select(self.source.name)
        self.assertEqual(self.preview(), '')
        self.assertEqual(w.search_var.get(), '')
        self.assertFalse(w.sections.winfo_manager())
        w.reveal_button.invoke()
        self.assertIn('encoding="UTF-16"', self.preview())
        w.clear_preview()
        self.assertEqual(self.preview(), '')
        self.assertFalse(w.search_row.winfo_manager())

    def test_direct_cfg_result_and_refresh_retain_selection(self):
        backup = self.folder / 'rebuild.cfg'
        backup.write_bytes(b'fake backup data')
        w = self.window
        w.set_path(backup)
        self.assertEqual(w.current_path, backup)
        self.assertTrue(w.reveal_button.instate(['disabled']))
        w.refresh()
        self.assertEqual(w.current_path, backup)

    def test_preview_clear_on_busy_and_source_change(self):
        w = self.window
        w.reveal_button.invoke()
        self.assertTrue(w._revealed)
        w.set_busy(True)
        self.assertEqual(self.preview(), '')
        self.assertTrue(w.rebuild_button.instate(['disabled']))
        self.assertTrue(w.reveal_button.instate(['disabled']))
        w.set_busy(False)
        w.reveal_button.invoke()
        self.assertTrue(w._revealed)
        w.set_path(self.report)
        self.assertEqual(w.current_path, self.report)
        self.assertEqual(self.preview(), '')

    def test_preview_has_strict_byte_limit(self):
        self.select(self.report.name)
        with patch.object(viewer, 'PREVIEW_LIMIT', 20):
            self.window.reveal_button.invoke()
        expected = self.report.read_bytes()[:20].decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        self.assertEqual(self.preview(), expected)
        self.assertTrue(self.window._truncated)
        self.assertIn('limited', self.window.search_status.cget('text'))
        self.window.search_var.set('never present')
        self.window.find_next()
        self.assertIn('No match', self.window.search_status.cget('text'))

    def test_rebuild_routes_only_selected_web_xml(self):
        w = self.window
        w.rebuild_button.invoke()
        self.assertEqual(self.destinations, [self.source])
        telnet = self.folder / 'telnet_dbase.xml'
        telnet.write_bytes(self.xml)
        w.set_path(telnet)
        self.assertEqual(w.current_path, telnet)
        self.assertTrue(w.rebuild_button.instate(['disabled']))
        arbitrary = self.folder / 'custom-source'
        arbitrary.write_bytes(self.xml)
        w.set_path(arbitrary, kind='xml')
        self.assertEqual(w.current_path, arbitrary)
        self.assertFalse(w.rebuild_button.instate(['disabled']))
        w.rebuild_button.invoke()
        self.assertEqual(self.destinations, [self.source, arbitrary])
        self.source.unlink()
        arbitrary.unlink()
        w.refresh()
        self.assertTrue(w.rebuild_button.instate(['disabled']))
        self.assertTrue(w.edit_button.instate(['disabled']))

    def test_edit_preserves_exact_unique_copies_before_editor(self):
        w = self.window
        with patch.object(viewer.messagebox, 'askyesno', return_value=True), \
             patch.object(w, '_editor', return_value='test-editor'), \
             patch.object(viewer.subprocess, 'Popen') as launch:
            w.edit_button.invoke()
            first = self.folder / 'webcfg_dbase.original.xml'
            self.assertEqual(first.read_bytes(), self.xml)
            launch.assert_called_with(['test-editor', str(self.source)])
            self.source.write_bytes(b'<DB>modified</DB>')
            w.edit_button.invoke()
            self.assertEqual(first.read_bytes(), self.xml)
            self.assertEqual((self.folder / 'webcfg_dbase.original-2.xml').read_bytes(), self.source.read_bytes())
        self.assertIn('Saved', self.messages[-1])

    def test_edit_does_not_launch_if_copy_fails(self):
        with patch.object(viewer.messagebox, 'askyesno', return_value=True), \
             patch.object(self.window, '_editor', return_value='test-editor'), \
             patch.object(viewer, 'preserve_xml_copy', side_effect=OSError), \
             patch.object(viewer.subprocess, 'Popen') as launch:
            self.window.edit_button.invoke()
            launch.assert_not_called()
        self.assertIn('not started', self.messages[-1])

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
        w.reveal_button.invoke()
        self.assertEqual(self.preview(), '')
        self.assertIn('no longer available', self.messages[-1])
