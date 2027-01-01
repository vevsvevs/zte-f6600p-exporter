# SPDX-License-Identifier: AGPL-3.0-only
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import zte_files as files


class FileTests(unittest.TestCase):
    xml = b'<?xml version="1.0"?>\r\n<DB><Tbl name="Example"/></DB>\r\n'

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).absolute()
        self.source = self.folder / 'webcfg_dbase.xml'

    def test_read_limits_including_growth_during_read(self):
        with self.assertRaises(ValueError):
            files.read_limited(self.folder, 4)
        self.source.touch()
        with self.assertRaises(ValueError):
            files.read_limited(self.source, 4)
        self.source.write_bytes(b'1234')
        self.assertEqual(files.read_limited(self.source, 4), b'1234')
        with self.assertRaises(ValueError):
            files.read_limited(self.source, 3)
        with patch.object(files.os, 'fstat') as stat:
            stat.return_value.st_size = 3
            with self.assertRaises(ValueError):
                files.read_limited(self.source, 3)

    def test_rebuild_from_folder_and_unpack(self):
        self.source.write_bytes(self.xml)
        source, kind, xml = files.read_input(self.folder)
        self.assertEqual((source, kind, xml), (self.source, 'xml', self.xml))
        result = files.rebuild(source, xml, 'test', ' zteg1234abcd ')
        self.assertEqual(result.path, self.folder / 'webcfg_dbase_repacked.cfg')
        _, kind, data = files.read_input(result.path)
        self.assertEqual(kind, 'web')
        self.assertTrue(data.startswith(b'Board S/N:5A5445471234ABCD\n' + files.MAGIC))
        with self.assertRaises(FileExistsError):
            files.rebuild(source, xml, 'another', 'ZTEG11111111')
        self.assertEqual(result.path.read_bytes(), data)
        with patch.object(files, 'make_credentials_text') as report:
            out = files.unpack_web(data, 'test', self.folder)
            report.assert_not_called()
        self.assertFalse(out.warning)
        self.assertEqual(list(out.path.iterdir()), [out.path / self.source.name])
        self.assertEqual((out.path / self.source.name).read_bytes(), self.xml)

    def test_failed_validation_never_creates_a_backup(self):
        for password, serial in [('', 'ZTEG12345678'), ('test', 'ZTEG12G45678')]:
            with self.subTest(serial=serial), self.assertRaises(ValueError):
                files.rebuild(self.source, self.xml, password, serial)
        with patch.object(files, 'decrypt_backup', return_value=b'<DB/>'):
            with self.assertRaises(ValueError):
                files.rebuild(self.source, self.xml, 'test', 'ZTEG12345678')
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_serial_hint_accepts_full_or_split_serial(self):
        readout = self.folder / 'telnet_show2.txt'
        self.assertEqual(files.serial_hint(self.folder), '')
        for raw, expected in [
            ('VENDORID [ID: 1] is set to zteg\nGPONSN [ID: 2] is set to 1234abcd', 'ZTEG1234ABCD'),
            ('GPONSN [ID: 2] is set to zteg1234abcd', 'ZTEG1234ABCD'),
            ('GPONSN [ID: 2] is set to 1234abcd', ''),
            ('GPONSN [ID: 2] is set to ZTEG1234XXXX', ''),
        ]:
            with self.subTest(raw=raw):
                readout.write_text(raw, encoding='utf-8-sig')
                self.assertEqual(files.serial_hint(self.folder), expected)

    def test_collisions_keep_existing_files(self):
        with patch.object(files.datetime, 'datetime') as clock:
            clock.now.return_value.astimezone.return_value.strftime.return_value = 'same'
            first = files.new_output_dir(self.folder)
            second = files.new_output_dir(self.folder)
        self.assertNotEqual(first, second)
        target = first / 'example.cfg'
        files.safe_write(target, b'original')
        with self.assertRaises(FileExistsError):
            files.safe_write(target, b'new')
        self.assertEqual(target.read_bytes(), b'original')

    @unittest.skipUnless(os.name == 'posix', 'Unix permissions')
    def test_private_export_permissions_and_symlinks(self):
        out = files.save_xml(self.folder, self.source.name, self.xml)
        target = out / self.source.name
        for path in (out, target):
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.source.symlink_to(target)
        with self.assertRaises(FileExistsError):
            files.safe_write(self.source, b'new')
        self.assertEqual(target.read_bytes(), self.xml)

    def test_failed_primary_write_removes_empty_directory(self):
        with patch.object(files, 'safe_write', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                files.save_xml(self.folder, self.source.name, self.xml)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_report_failure_preserves_xml_and_redacts_error(self):
        with patch.object(files, 'make_credentials_text', side_effect=ValueError('private detail')):
            out = files.save_web(self.folder, self.xml, b'', report=True)
        self.assertTrue(out.warning)
        self.assertNotIn('private detail', out.warning)
        self.assertEqual((out.path / self.source.name).read_bytes(), self.xml)
        self.assertFalse((out.path / 'webcfg_creds.txt').exists())
