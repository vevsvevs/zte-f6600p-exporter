# SPDX-License-Identifier: AGPL-3.0-only
"""Regression tests at the boundary between the original CLI and the desktop app."""
import io
import sys
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import zte_f6600p_export as cli
import zte_files as desktop


class ConsoleCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).absolute()
        self.enterContext(chdir(self.folder))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.online = self.enterContext(patch.object(cli, 'online', return_value=0))
        self.xml = '<DB><Tbl name="Example"/></DB>\r\n'.encode('utf-16')
        self.source = self.folder / 'webcfg_dbase.xml'

    def test_no_arguments_still_dispatch_to_the_original_online_workflow(self):
        with patch.object(sys, 'argv', ['exporter']), patch.object(cli, 'offline') as offline:
            self.assertEqual(cli.main(), 0)
        self.online.assert_called_once_with(cli.DEFAULT_PROFILE)
        offline.assert_not_called()

    def test_desktop_can_open_a_console_backup(self):
        self.source.write_bytes(self.xml)
        with patch.object(sys, 'argv', ['exporter', str(self.folder)]), \
                patch('builtins.input', side_effect=['example', 'ZTEG11223344']):
            self.assertEqual(cli.main(), 0)
        self.online.assert_not_called()
        backup = self.folder / 'webcfg_dbase_repacked.cfg'
        result = desktop.unpack_web(backup.read_bytes(), 'example', self.folder)
        self.assertEqual((result.path / self.source.name).read_bytes(), self.xml)

    def test_console_can_open_a_desktop_backup(self):
        backup = desktop.rebuild(self.source, self.xml, 'example', 'ZTEG11223344')
        with patch.object(sys, 'argv', ['exporter', str(backup.path)]), \
                patch('builtins.input', return_value='example'):
            self.assertEqual(cli.main(), 0)
        self.online.assert_not_called()
        exports = list(self.folder.glob('zte_export_*'))
        self.assertEqual(len(exports), 1)
        self.assertEqual((exports[0] / self.source.name).read_bytes(), self.xml)
        self.assertTrue((exports[0] / 'webcfg_creds.txt').is_file())

    def test_console_preserves_existing_backup(self):
        self.source.write_bytes(self.xml)
        backup = self.folder / 'webcfg_dbase_repacked.cfg'
        backup.write_bytes(b'original')
        with patch('builtins.input', side_effect=AssertionError('unexpected prompt')):
            self.assertEqual(cli.offline(self.source), 1)
        self.assertEqual(backup.read_bytes(), b'original')
        self.online.assert_not_called()
