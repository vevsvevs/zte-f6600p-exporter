# SPDX-License-Identifier: AGPL-3.0-only
import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from zte_dialogs import (
    RebuildDialog, RouterDialog, TelnetDialog, UnpackDialog,
    make_rebuild_request, make_router_request, make_telnet_credentials,
    make_unpack_request,
)


class RequestTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).absolute()
        self.backup = self.directory / 'saved.cfg'
        self.backup.write_bytes(b'placeholder')
        self.xml = self.directory / 'webcfg_dbase.xml'
        self.xml.write_bytes(b'<root/>')

    def router(self, **overrides):
        options = dict(host='192.168.1.1', username=' label-user ',
                       password=' password ', output_dir=self.directory,
                       full=True, report=True, keep_telnet=False, authorized=True)
        options.update(overrides)
        return make_router_request(**options)

    def test_router_request_requires_private_ip_and_permission_for_full(self):
        with self.assertRaisesRegex(ValueError, 'private IPv4'):
            self.router(host='8.8.8.8')
        with self.assertRaisesRegex(ValueError, 'own or may administer'):
            self.router(authorized=False)
        with self.assertRaisesRegex(ValueError, 'username and password'):
            self.router(password='')
        with self.assertRaisesRegex(ValueError, 'existing output folder'):
            self.router(output_dir=self.directory / 'missing')
        request = self.router()
        self.assertEqual(request.username, 'label-user')
        self.assertEqual(request.password, ' password ')
        self.assertTrue(request.full)
        self.assertTrue(request.report)
        self.assertFalse(request.keep_telnet)
        self.assertNotIn(' password ', repr(request))

    def test_web_scope_never_keeps_telnet_even_if_selected(self):
        request = self.router(username='admin', full=False, report=False,
                              keep_telnet=True, authorized=False)
        self.assertEqual(request.username, 'admin')
        self.assertFalse(request.full)
        self.assertFalse(request.report)
        self.assertFalse(request.keep_telnet)
        self.assertTrue(self.router(keep_telnet=True).keep_telnet)

    def test_unpack_web_requires_original_password_and_can_opt_out_of_report(self):
        with self.assertRaisesRegex(ValueError, 'original backup password'):
            make_unpack_request(self.backup, 'web', self.directory)
        with self.assertRaisesRegex(ValueError, 'no longer available'):
            make_unpack_request(self.directory / 'missing.cfg', 'web', self.directory,
                                password='secret')
        request = make_unpack_request(self.backup, 'web', self.directory,
                                      password=' backup-secret ', report=False)
        self.assertEqual(request.source, self.backup)
        self.assertEqual(request.output_dir, self.directory)
        self.assertEqual(request.password, ' backup-secret ')
        self.assertFalse(request.report)
        self.assertNotIn('backup-secret', repr(request))

    def test_unpack_native_validates_router_identity_and_normalizes_hex(self):
        request = make_unpack_request(self.backup, 'native', self.directory,
                                      serial='zteg1234abcd', mac1='00-11-22-aa-bb-cc')
        self.assertEqual(request.serial, 'ZTEG1234ABCD')
        self.assertEqual(request.mac1, '00:11:22:AA:BB:CC')
        self.assertEqual(request.password, '')
        self.assertFalse(request.report)
        self.assertEqual(make_unpack_request(self.backup, 'native', self.directory,
                                             serial='1234abcd', mac1='001122aabbcc').serial,
                         '1234ABCD')
        with self.assertRaisesRegex(ValueError, 'GPON serial'):
            make_unpack_request(self.backup, 'native', self.directory,
                                serial='123', mac1='001122aabbcc')
        with self.assertRaisesRegex(ValueError, 'MAC1'):
            make_unpack_request(self.backup, 'native', self.directory,
                                serial='1234abcd', mac1='001122aabb')

    def test_rebuild_requires_matching_passwords_and_no_existing_output(self):
        with self.assertRaisesRegex(ValueError, 'do not match'):
            make_rebuild_request(self.xml, self.directory, 'alpha', 'beta', 'ZTEG12345678')
        with self.assertRaisesRegex(ValueError, 'four vendor letters'):
            make_rebuild_request(self.xml, self.directory, 'alpha', 'alpha', '12345678')
        request = make_rebuild_request(self.directory, self.directory,
                                       ' restore-secret ', ' restore-secret ', 'zteg1234abcd')
        self.assertEqual(request.source, self.xml)
        self.assertEqual(request.serial, 'ZTEG1234ABCD')
        self.assertEqual(request.password, ' restore-secret ')
        self.assertNotIn('restore-secret', repr(request))
        (self.directory / 'webcfg_dbase_repacked.cfg').touch()
        with self.assertRaisesRegex(ValueError, 'already exists'):
            make_rebuild_request(self.xml, self.directory, 'alpha', 'alpha', 'ZTEG12345678')

    def test_telnet_credentials_preserve_password_but_reject_controls(self):
        self.assertEqual(make_telnet_credentials(' account ', ' padded '), ('account', ' padded '))
        with self.assertRaisesRegex(ValueError, 'both Telnet credentials'):
            make_telnet_credentials('account', '')
        for username, password in [('account\n', 'pw'), ('account', 'pw\r'), ('account', 'pw\x00')]:
            with self.subTest(username=username, password=password):
                with self.assertRaisesRegex(ValueError, 'Invalid Telnet credentials'):
                    make_telnet_credentials(username, password)


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest(f'Tk display unavailable: {exc}')
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).absolute()
        self.backup = self.directory / 'save.cfg'
        self.backup.write_bytes(b'placeholder')
        self.xml = self.directory / 'webcfg_dbase.xml'
        self.xml.write_bytes(b'<root/>')

    def track(self, dialog):
        self.addCleanup(lambda: dialog.destroy() if dialog.winfo_exists() else None)
        self.root.update_idletasks()
        return dialog

    def test_router_defaults_scope_switch_and_authorization_reset(self):
        dialog = self.track(RouterDialog(self.root, self.directory))
        self.assertEqual(dialog.scope.get(), 'full')
        self.assertEqual(dialog.username.get(), 'user')
        self.assertFalse(dialog.authorized.get())
        self.assertTrue(dialog.report.get())
        self.assertFalse(dialog.keep_telnet.get())
        dialog.authorized.set(True)
        dialog.host.set('10.0.0.1')
        self.assertFalse(dialog.authorized.get())
        dialog.report.set(False)
        dialog.keep_telnet.set(True)
        dialog.web_radio.invoke()
        self.assertFalse(dialog.report.get())
        self.assertFalse(dialog.keep_telnet.get())
        self.assertTrue(dialog.keep_check.instate(['disabled']))
        self.assertTrue(dialog.auth_check.instate(['disabled']))
        dialog.report.set(True)
        dialog.full_radio.invoke()
        self.assertFalse(dialog.report.get())
        self.assertFalse(dialog.authorized.get())
        self.assertTrue(dialog.auth_check.instate(['!disabled']))
        self.assertTrue(dialog.keep_check.instate(['!disabled']))
        dialog.web_radio.invoke()
        self.assertTrue(dialog.report.get())

    def test_submit_error_then_submit_success_and_clear_secret(self):
        dialog = self.track(RouterDialog(self.root, self.directory))
        dialog.password.set('example')
        dialog.submit()
        self.assertTrue(dialog.winfo_exists())
        self.assertIn('own or may administer', dialog.error.get())
        dialog.authorized.set(True)
        dialog.submit()
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(dialog.password.get(), '')
        self.assertEqual(dialog.result.password, 'example')

    def test_native_and_rebuild_identity_hints(self):
        with patch('zte_dialogs.native_identity_hint', return_value=('ZTEG12345678', '00:11:22:33:44:55')):
            dialog = self.track(UnpackDialog(self.root, self.backup, 'native', self.directory))
        self.assertEqual(dialog.serial.get(), 'ZTEG12345678')
        self.assertEqual(dialog.mac1.get(), '00:11:22:33:44:55')
        self.assertFalse(dialog.collect().report)
        dialog.cancel()
        with patch('zte_dialogs.serial_hint', return_value='ZTEG12345678'):
            rebuild = self.track(RebuildDialog(self.root, self.xml))
        self.assertEqual(rebuild.serial.get(), 'ZTEG12345678')
        self.assertEqual(rebuild.output_dir.get(), str(self.directory))
        rebuild.password.set('restore-secret')
        rebuild.confirmation.set('restore-secret')
        rebuild.cancel()
        self.assertEqual(rebuild.password.get(), '')
        self.assertEqual(rebuild.confirmation.get(), '')
        self.assertIsNone(rebuild.result)

    def test_web_and_telnet_passwords_clear_on_close(self):
        web = self.track(UnpackDialog(self.root, self.backup, 'web', self.directory))
        self.assertFalse(web.report.get())
        web.password.set('backup-secret')
        web.submit()
        self.assertEqual(web.result.password, 'backup-secret')
        self.assertEqual(web.password.get(), '')
        telnet = self.track(TelnetDialog(self.root))
        telnet.password.set('telnet-secret')
        telnet.destroy()
        self.assertEqual(telnet.password.get(), '')
        self.assertIsNone(telnet.result)


if __name__ == '__main__':
    unittest.main()
