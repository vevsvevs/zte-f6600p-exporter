# SPDX-License-Identifier: AGPL-3.0-only
"""Workflow tests with synthetic backup data and mocked router operations only."""
import hashlib
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import zte_backup as backup
import zte_web as web
import zte_workflows as flow
from zte_files import Result, serial_hint
from zte_f6600p_export import decrypt_internal_config

XML = b'<?xml version="1.0"?>\r\n<DB><Tbl name="Example"/></DB>\r\n'
SERIAL = 'ZTEG11223344'
MAC = '02:00:00:00:00:01'  # synthetic locally administered address
READOUT = f'VENDORID [ID: 1] is set to ZTEG\nGPONSN [ID: 2] is set to 11223344\nMAC1 [ID: 3] is set to {MAC}\n'


def native_fixture(xml=XML):
    inner = backup.pack_zte_chunks(xml)
    key_material = SERIAL[4:] + bytes.fromhex(MAC.replace(':', ''))[::-1].hex()
    key = hashlib.sha256(key_material.encode('ascii')).digest()
    iv = hashlib.sha256(backup.ZTE_IV).digest()[:16]
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(inner + bytes(-len(inner) % 16)) + enc.finalize()
    return (struct.pack('>II', backup.PAYLOAD_MAGIC, 6) + bytes(52)
            + struct.pack('>III', len(inner), len(ciphertext), 0) + ciphertext)


class LocalWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.network = self.enterContext(patch.object(flow, 'export_web', side_effect=AssertionError('network')))
        self.full_network = self.enterContext(patch.object(flow, 'export_full_web', side_effect=AssertionError('network')))

    def test_native_auto_detect_and_legacy_compatibility(self):
        source = self.folder / 'db.xml'  # format, not filename, determines workflow
        source.write_bytes(native_fixture())
        self.assertEqual(decrypt_internal_config(source.read_bytes(), SERIAL, MAC), XML)
        result = flow.open_backup(source, '', self.folder, serial=SERIAL, mac=MAC)
        self.assertEqual(list(result.path.iterdir()), [result.path / 'telnet_dbase.xml'])
        self.assertEqual((result.path / 'telnet_dbase.xml').read_bytes(), XML)
        self.network.assert_not_called()

    def test_native_invalid_identity_or_malformed_input_never_writes(self):
        source = self.folder / 'native'
        source.write_bytes(native_fixture())
        for serial, mac in [('bad', MAC), (SERIAL, 'bad'), ('ZTEG11223345', MAC)]:
            with self.subTest(serial=serial, mac=mac), self.assertRaises(ValueError):
                flow.open_backup(source, '', self.folder, serial=serial, mac=mac)
        with self.assertRaises(ValueError):
            backup.decrypt_native(native_fixture(b'<!DOCTYPE DB [<!ENTITY x "expanded">]><DB>&x;</DB>'), SERIAL, MAC)
        for end in (8, 60, 72, len(source.read_bytes()) - 1):
            with self.assertRaises(ValueError):
                backup.decrypt_native(source.read_bytes()[:end], SERIAL, MAC)
        self.assertEqual(list(self.folder.iterdir()), [source])

    def test_offline_roundtrip_and_report_opt_in(self):
        source = self.folder / 'webcfg_dbase.xml'
        source.write_bytes(XML)
        (self.folder / 'telnet_show2.txt').write_text(READOUT, encoding='utf-8')
        self.assertEqual(flow.native_identity_hint(self.folder), (SERIAL, MAC))
        packed = flow.rebuild_backup(self.folder, 'backup password', '')
        result = flow.open_backup(packed.path, 'backup password', self.folder, report=False)
        self.assertEqual((result.path / source.name).read_bytes(), XML)
        self.assertFalse((result.path / 'webcfg_creds.txt').exists())
        with self.assertRaises(FileExistsError):
            flow.rebuild_backup(self.folder, 'other password', SERIAL)
        self.network.assert_not_called()

    def test_web_report_restores_serial_hint_for_web_only_rebuild(self):
        report = self.folder / 'webcfg_creds.txt'
        for ending in ('\n', '\r\n'):
            with self.subTest(ending=repr(ending)):
                report.write_bytes(f'GPON Serial Number: {SERIAL}{ending}'.encode('utf-8'))
                self.assertEqual(serial_hint(self.folder), SERIAL)
        # Do not mistake the report's generic base MAC for native MAC1.
        self.assertEqual(flow.native_identity_hint(self.folder), ('', ''))


class RouterWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.folder / 'export'
        self.out.mkdir()
        (self.out / 'webcfg_dbase.xml').write_bytes(XML)
        self.export = self.enterContext(patch.object(flow, 'export_web', return_value=Result(self.out)))
        self.full_export = self.enterContext(patch.object(
            flow, 'export_full_web', return_value=web.FullWebResult(Result(self.out), 'verified admin password')))
        self.sock = Mock()
        self.probe = self.enterContext(patch.object(flow, 'probe_existing_telnet', return_value=('open', self.sock)))
        self.connect = self.enterContext(patch.object(flow.socket, 'create_connection', return_value=Mock()))
        self.shell = self.enterContext(patch.object(flow, 'TelnetShell'))
        self.readout = self.enterContext(patch.object(flow, 'telnet_readout', return_value=(READOUT, native_fixture())))
        self.session = self.enterContext(patch.object(flow, '_FactorySession'))
        self.route = self.enterContext(patch.object(flow, 'route_interface', return_value=('192.168.1.2', bytes(6))))

    def request(self, username='admin', password='administrator password', **kwargs):
        return flow.export_router('192.168.1.1', username, password, self.folder, **kwargs)

    def test_account_only_no_telnet_or_additional_accounts(self):
        result = self.request(username='user', password='label password', report=False)
        self.assertEqual(result.path, self.out)
        self.assertEqual(self.export.call_args.args[1:3], ('user', 'label password'))
        self.full_export.assert_not_called()
        self.probe.assert_not_called()
        self.session.assert_not_called()

    def test_full_label_flow_uses_verified_admin_for_factory_session(self):
        self.probe.return_value = ('unresponsive', None)
        self.session.return_value.open.return_value = ('temporary', 'temporary password')
        result = self.request(username='user', password='label password', full=True, report=False)
        self.assertFalse(result.warning)
        self.assertEqual(self.full_export.call_args.args,
                         ('192.168.1.1', 'user', 'label password', self.folder, False))
        self.export.assert_not_called()
        self.assertEqual(self.session.call_count, 2)
        for call in self.session.call_args_list:
            self.assertEqual(call.args, ('192.168.1.1', 'verified admin password', bytes(6)))
        self.assertTrue((self.out / 'telnet_dbase.xml').is_file())

    def test_full_existing_listener_collects_in_same_directory_and_requests_close(self):
        progress = Mock()
        result = self.request(username='ADMIN', full=True, progress=progress,
                              ask_telnet=lambda: ('synth-user', 'synth-pass'))
        self.assertFalse(result.warning)
        self.assertEqual(self.full_export.call_args.args[1], 'ADMIN')
        self.export.assert_not_called()
        self.shell.assert_called_once_with('192.168.1.1', 'synth-user', 'synth-pass', existing_socket=self.sock)
        self.shell.return_value.close.assert_called_once()
        self.session.return_value.request_close.assert_called_once()
        self.assertEqual((self.out / 'telnet_dbase.xml').read_bytes(), XML)
        self.assertEqual((self.out / 'telnet_show2.txt').read_text(encoding='utf-8'), READOUT)
        self.assertFalse((self.out / 'telnet_creds.txt').exists())
        self.connect.assert_not_called()
        self.assertTrue(any('not verified' in call.args[0] for call in progress.call_args_list))
        self.assertFalse(any('synth-pass' in call.args[0] for call in progress.call_args_list))

    def test_partial_web_export_never_starts_telnet(self):
        partial = Result(self.out, 'Only the supplied WEB account was exported.')
        self.full_export.return_value = web.FullWebResult(partial, None)
        result = self.request(username='user', password='label password', full=True)
        self.assertEqual(partial, result)
        self.export.assert_not_called()
        self.probe.assert_not_called()
        self.session.assert_not_called()
        self.assertFalse((self.out / 'telnet_show2.txt').exists())

    def test_probe_failure_preserves_web_without_attempting_activation(self):
        self.probe.side_effect = ConnectionError('private remote response')
        result = self.request(full=True)
        self.assertIn('WEB export was saved', result.warning)
        self.assertNotIn('private remote response', result.warning)
        self.assertTrue((self.out / 'webcfg_dbase.xml').is_file())
        self.session.assert_not_called()

    def test_socket_is_closed_even_if_client_construction_fails(self):
        self.shell.side_effect = OSError('socket setup failed')
        result = self.request(full=True, ask_telnet=lambda: ('test', 'test'))
        self.assertTrue(result.warning)
        self.sock.close.assert_called_once()
        self.session.assert_not_called()

    def test_cancel_after_web_save_does_not_probe(self):
        cancel = False

        def web_saved(*args, **kwargs):
            nonlocal cancel
            cancel = True
            return web.FullWebResult(Result(self.out), 'verified admin password')

        self.full_export.side_effect = web_saved
        result = self.request(full=True, cancelled=lambda: cancel)
        self.assertIn('WEB export was saved', result.warning)
        self.probe.assert_not_called()

    def test_cancel_after_temporary_activation_closes_despite_keep_setting(self):
        cancel = False
        self.probe.return_value = ('unresponsive', None)
        factory, closer = Mock(), Mock()
        factory.http.close.side_effect = OSError('close transport failed')
        self.session.side_effect = [factory, closer]

        def opened():
            nonlocal cancel
            cancel = True
            return ('temporary', 'temporary password')

        factory.open.side_effect = opened
        result = self.request(full=True, keep_telnet=True, cancelled=lambda: cancel)
        self.assertIn('stopped', result.warning)
        closer.request_close.assert_called_once()
        factory.http.close.assert_called_once()
        self.connect.assert_not_called()
        self.assertFalse((self.out / 'telnet_creds.txt').exists())
        self.assertTrue((self.out / 'telnet_show2.txt').is_file())

    def test_close_failure_records_required_details_but_not_remote_exception(self):
        self.session.return_value.request_close.side_effect = ValueError('secret response')
        result = self.request(full=True, ask_telnet=lambda: ('test', 'password'))
        self.assertIn('close request failed', result.warning)
        self.assertNotIn('secret response', result.warning)
        details = (self.out / 'telnet_creds.txt').read_text(encoding='utf-8')
        self.assertEqual(details, 'Host: 192.168.1.1\nPort: 23\nUsername: test\nPassword: password\n')

    def test_keep_telnet_explicit_does_not_request_close(self):
        result = self.request(full=True, keep_telnet=True, ask_telnet=lambda: ('test', 'test'))
        self.assertIn('left open by request', result.warning)
        self.assertTrue((self.out / 'telnet_creds.txt').exists())
        self.session.assert_not_called()

    def test_unconfirmed_activation_warns_without_automatic_retry(self):
        self.probe.return_value = ('unresponsive', None)
        self.session.return_value.open.side_effect = ValueError('bad response')
        result = self.request(full=True)
        self.assertIn('activation was not confirmed', result.warning)
        self.session.assert_called_once()
        self.session.return_value.request_close.assert_not_called()


class WebCancellationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.router = self.enterContext(patch.object(web, 'Router')).return_value
        self.router.logout.return_value = True

    def test_role_mismatch_never_exports_or_activates(self):
        self.router.login.return_value = '2'
        with self.assertRaisesRegex(ValueError, 'administrator session'):
            web.export_web('192.168.1.1', 'admin', 'pw', self.folder, require_admin=True)
        self.router.export_backup.assert_not_called()
        self.router.logout.assert_called_once()

    def test_cancellation_after_login_logs_out(self):
        self.router.login.return_value = '1'
        cancelled = Mock(side_effect=[False, True])
        with self.assertRaises(flow.CancelledError):
            web.export_web('192.168.1.1', 'user', 'pw', self.folder, cancelled=cancelled)
        self.router.export_backup.assert_not_called()
        self.router.logout.assert_called_once()
