# SPDX-License-Identifier: AGPL-3.0-only
"""Exercise the local WebView bridge with no browser, router or display.

Only synthetic inputs are used. The injected platform simulates native file
pickers and records editor calls, so opening a document never launches a real
external program. Router workflows are mocked in this suite; the backup
round-trip deliberately uses the real local encoder and decoder.
"""
from __future__ import annotations

import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from zte_backup import MAGIC, PAYLOAD_MAGIC
from zte_files import Result
from zte_webbridge import WebBridge


class FakePlatform:
    def __init__(self):
        self.file = None
        self.folder = None
        self.file_choices = []
        self.folder_choices = []
        self.opened = []
        self.edited = []

    def choose_file(self, initial: Path):
        self.file_choices.append(initial)
        return self.file

    def choose_folder(self, initial: Path):
        self.folder_choices.append(initial)
        return self.folder

    def open_folder(self, folder: Path):
        self.opened.append(folder)

    def edit_file(self, path: Path):
        self.edited.append(path)


class WebBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.platform = FakePlatform()
        self.bridge = WebBridge(self.platform)
        self.addCleanup(self.close)
        self.platform.folder = self.folder
        self.assertEqual(self.ok(self.bridge.browse_output(str(self.folder)))['path'], str(self.folder))
        self.platform.folder = None

    def close(self):
        """Keep test teardown deterministic even after a pending TELNET prompt."""
        self.bridge._request_close()
        self.wait_until(lambda s: not s['busy'])
        self.assertTrue(self.bridge._request_close())

    def ok(self, response):
        self.assertTrue(response.get('ok'), response)
        return response

    def state(self):
        return self.ok(self.bridge.state())

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.state()
            if predicate(state):
                return state
            time.sleep(.005)
        self.fail(f'Timed out waiting for bridge state; last state was {state!r}')

    def settle(self):
        return self.wait_until(lambda s: not s['busy'])

    def open_file(self, path):
        self.platform.file = path
        self.ok(self.bridge.browse_file())
        return self.settle()

    def open_workspace(self, path=None):
        self.platform.folder = path if path is not None else self.folder
        self.ok(self.bridge.browse_folder())
        return self.settle()

    def select_file(self, filename, state=None):
        state = self.state() if state is None else state
        file_id = next(f['id'] for f in state['files'] if f['name'] == filename)
        self.ok(self.bridge.select(file_id))
        self.assertEqual(self.state()['selected'], file_id)
        return file_id

    def fields(self, **overrides):
        fields = dict(host='192.168.1.1', username='user', password='synthetic-router-password',
                      output_dir=str(self.folder), full=True, report=True,
                      keep_telnet=False, authorized=True)
        fields.update(overrides)
        return fields

    def test_initial_state_is_empty_and_picker_cancellation_is_neutral(self):
        state = self.state()
        self.assertEqual(state['files'], [])
        self.assertIsNone(state['folder'])
        self.assertIsNone(state['selected'])
        self.assertIsNone(state['unpack'])
        self.assertFalse(state['busy'])
        self.assertFalse(state['telnet'])
        self.ok(self.bridge.browse_file())
        self.ok(self.bridge.browse_folder())
        self.assertIsNone(self.ok(self.bridge.browse_output(str(self.folder)))['path'])
        self.assertEqual(self.state()['files'], [])
        self.assertFalse(self.state()['busy'])

    def test_file_type_recognized_from_bytes_not_extension_and_invalid_never_prompts(self):
        # Unusually named XML is still a usable WEB input and selected as the
        # explicit file; folder browsing does not show unrelated files by name.
        source = self.folder / 'source.dat'
        source.write_bytes(b'<DB><Tbl name="TEST"/></DB>')
        state = self.open_file(source)
        self.assertIsNone(state['unpack'])
        self.assertEqual(Path(state['folder']), self.folder)
        selected = next(f for f in state['files'] if f['id'] == state['selected'])
        self.assertEqual(selected['name'], source.name)
        self.assertEqual(selected['kind'], 'xml')
        self.assertTrue(selected['rebuildable'])
        invalid = self.folder / 'wrong.bin'
        invalid.write_text('not a valid configuration')
        state = self.open_file(invalid)
        self.assertIsNone(state['unpack'])
        self.assertIn('Unrecognized', ' '.join([state['status'], *state['activity']]))

    def test_encrypted_source_leads_to_appropriate_prompt_and_dismiss_is_terminal(self):
        web = self.folder / 'input.dat'
        web.write_bytes(MAGIC + bytes(60))
        state = self.open_file(web)
        self.assertEqual(state['unpack']['kind'], 'web')
        self.assertEqual(state['unpack']['name'], web.name)
        self.assertFalse(state['busy'])
        self.assertTrue(self.ok(self.bridge.dismiss_unpack())['ok'])
        self.assertIsNone(self.state()['unpack'])
        self.assertFalse(self.bridge.unpack(dict(password='unused', output_dir=str(self.folder),
                                                report=False))['ok'])
        # Adjacent readout contains synthetic identity; no router is queried.
        native = self.folder / 'native.cfg'
        native.write_bytes(struct.pack('>II', PAYLOAD_MAGIC, 6) + bytes(64))
        (self.folder / 'telnet_show2.txt').write_text(
            'VENDORID [ID: 1] is set to ZTEG\nGPONSN [ID: 2] is set to A1B2C3D4\n'
            'MAC1 [ID: 3] is set to 00:11:22:33:44:55\n')
        state = self.open_file(native)
        self.assertEqual(state['unpack']['kind'], 'native')
        self.assertEqual(state['unpack']['name'], native.name)
        self.assertEqual(state['unpack']['serial'], 'ZTEGA1B2C3D4')
        self.assertEqual(state['unpack']['mac1'], '00:11:22:33:44:55')
        self.ok(self.bridge.dismiss_unpack())

    def test_native_unpack_forwards_validated_identity_and_no_credentials_report(self):
        native = self.folder / 'internal.bin'
        native.write_bytes(struct.pack('>II', PAYLOAD_MAGIC, 6) + bytes(64))
        export = self.folder / 'export'; export.mkdir()
        (export / 'telnet_dbase.xml').write_bytes(b'<DB/>')
        self.open_file(native)
        fields = dict(password='', serial='ztegabcd0001', mac1='00-11-22-33-44-aa',
                      output_dir=str(self.folder), report=True)
        with patch('zte_webbridge.open_backup', return_value=Result(export)) as op:
            self.ok(self.bridge.unpack(fields))
            state = self.settle()
        self.assertEqual(op.call_args.args, (native, '', self.folder))
        self.assertEqual(op.call_args.kwargs['serial'], 'ZTEGABCD0001')
        self.assertEqual(op.call_args.kwargs['mac'], '00:11:22:33:44:AA')
        self.assertFalse(op.call_args.kwargs['report'])
        self.assertEqual(Path(state['folder']), export)
        self.assertIsNone(state['unpack'])

    def test_rebuild_roundtrip_real_local_files_and_no_network(self):
        source = self.folder / 'webcfg_dbase.xml'
        original = b'<?xml version="1.0"?><DB><Tbl name="Example"/></DB>\r\n'
        source.write_bytes(original)
        (self.folder / 'webcfg_creds.txt').write_text('GPON Serial Number: ZTEGFEDCBA98\n')
        state = self.open_file(source)
        source_id = self.select_file(source.name, state)
        info = self.ok(self.bridge.rebuild_info(source_id))
        self.assertEqual(info['serial'], 'ZTEGFEDCBA98')
        self.assertEqual(info['name'], source.name)
        fields = dict(password='synthetic-backup-password', confirmation='synthetic-backup-password',
                      serial=info['serial'], output_dir=str(self.folder))
        with patch('zte_webbridge.export_router') as network:
            self.ok(self.bridge.rebuild(source_id, fields))
            state = self.settle()
            backup = source.with_name('webcfg_dbase_repacked.cfg')
            self.assertTrue(backup.is_file())
            selected = next(f for f in state['files'] if f['id'] == state['selected'])
            self.assertEqual(selected['name'], backup.name)
            self.assertEqual(selected['kind'], 'backup')
            self.assertFalse(self.bridge.preview(selected['id'])['ok'])
            state = self.open_file(backup)
            self.assertEqual(state['unpack']['kind'], 'web')
            self.ok(self.bridge.unpack(dict(password=fields['password'], output_dir=str(self.folder), report=False)))
            state = self.settle()
            restored = Path(state['folder']) / source.name
            self.assertIsNone(state['unpack'])
            self.assertEqual(restored.read_bytes(), original)
            self.assertEqual(source.read_bytes(), original)
            network.assert_not_called()
        self.assertNotIn(fields['password'], json.dumps(state))
        self.assertFalse((restored.parent / 'webcfg_creds.txt').exists())

    def test_workspace_metadata_is_not_secret_preview_and_arbitrary_paths_are_rejected(self):
        source = self.folder / 'webcfg_dbase.xml'
        source.write_bytes(b'<?xml version="1.0"?><DB/>')
        secret = 'SYNTHETIC-CREDENTIAL-FOR-TEST'
        report = self.folder / 'webcfg_creds.txt'
        report.write_text(f'=== Accounts ===\n{secret}\n')
        private = self.folder / 'private.txt'
        private.write_text('unrelated data')
        state = self.open_workspace()
        self.assertNotIn(private.name, [f['name'] for f in state['files']])
        self.assertNotIn(secret, json.dumps(state))
        report_id = self.select_file(report.name, state)
        self.assertNotIn(secret, json.dumps(self.state()))
        self.assertIn(secret, self.ok(self.bridge.preview(report_id))['text'])
        self.assertNotIn(secret, json.dumps(self.state()))
        self.assertFalse(self.bridge.preview(str(private))['ok'])
        self.assertFalse(self.bridge.preview('../private.txt')['ok'])
        self.assertFalse(self.bridge.edit_xml(str(private))['ok'])
        self.select_file(source.name)
        self.assertFalse(self.bridge.preview(report_id)['ok'])
        self.ok(self.bridge.open_folder())
        self.assertEqual(self.platform.opened, [self.folder])

    def test_symlink_replacement_cannot_leak_unlisted_file(self):
        report = self.folder / 'webcfg_creds.txt'; report.write_text('safe placeholder')
        target = self.folder / 'private.txt'; target.write_text('PRIVATE-SYNTHETIC-TEXT')
        state = self.open_workspace()
        report_id = self.select_file(report.name, state)
        report.unlink()
        try:
            report.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('No symbolic link permissions')
        self.assertFalse(self.bridge.preview(report_id)['ok'])
        self.ok(self.bridge.refresh())
        self.assertNotIn(report.name, [f['name'] for f in self.state()['files']])

    def test_edit_preserves_unique_copy_of_original_and_never_uses_other_paths(self):
        source = self.folder / 'webcfg_dbase.xml'
        original = '<?xml version="1.0" encoding="UTF-16"?><DB/>\r\n'.encode('utf-16')
        source.write_bytes(original)
        telnet = self.folder / 'telnet_dbase.xml'; telnet.write_bytes(b'<DB/>')
        state = self.open_workspace()
        source_id = self.select_file(source.name, state)
        self.ok(self.bridge.edit_xml(source_id))
        self.assertEqual(self.platform.edited, [source])
        self.assertEqual(source.with_name('webcfg_dbase.original.xml').read_bytes(), original)
        modified = b'<?xml version="1.0"?><DB>edited</DB>'
        source.write_bytes(modified)
        self.ok(self.bridge.edit_xml(source_id))
        self.assertEqual(source.with_name('webcfg_dbase.original.xml').read_bytes(), original)
        self.assertEqual(source.with_name('webcfg_dbase.original-2.xml').read_bytes(), modified)
        telnet_id = self.select_file(telnet.name)
        self.assertFalse(self.bridge.edit_xml(telnet_id)['ok'])
        self.assertFalse(self.bridge.rebuild_info(telnet_id)['ok'])
        self.assertEqual(self.platform.edited, [source, source])

    def test_full_export_requires_authorization_before_starting_any_work(self):
        with patch('zte_webbridge.export_router') as op:
            response = self.bridge.connect(self.fields(authorized=False))
            self.assertFalse(response['ok'])
            self.assertFalse(self.bridge.connect(self.fields(host='8.8.8.8'))['ok'])
            self.assertFalse(self.bridge.connect(self.fields(password=''))['ok'])
            self.assertFalse(self.state()['busy'])
            op.assert_not_called()

    def test_output_must_be_admitted_and_malformed_fields_do_not_start_jobs(self):
        unchosen = self.folder / 'unchosen'; unchosen.mkdir()
        with patch('zte_webbridge.export_router') as op:
            self.assertFalse(self.bridge.connect(self.fields(output_dir=str(unchosen)))['ok'])
            self.assertFalse(self.bridge.connect(self.fields(authorized='yes'))['ok'])
            self.assertFalse(self.bridge.connect(self.fields(host={'unexpected': 1}))['ok'])
            self.assertFalse(self.bridge.connect(None)['ok'])
            self.assertFalse(self.state()['busy'])
            op.assert_not_called()
        self.assertEqual(list(unchosen.iterdir()), [])

    def test_preview_has_byte_limit_and_old_workspace_ids_are_invalidated(self):
        source = self.folder / 'webcfg_dbase.xml'; source.write_bytes(b'<DB>Example</DB>')
        state = self.open_workspace()
        old = self.select_file(source.name, state)
        with patch('zte_webbridge.PREVIEW_LIMIT', 8):
            result = self.ok(self.bridge.preview(old))
        self.assertEqual(result['text'], '<DB>Exam')
        self.assertTrue(result['truncated'])
        self.ok(self.bridge.refresh())
        self.assertEqual(self.state()['selected'], old)
        state = self.open_workspace(self.folder)
        self.assertNotEqual(state['selected'], old)
        self.assertFalse(self.bridge.select(old)['ok'])
        self.assertFalse(self.bridge.preview(old)['ok'])

    def test_router_export_modes_forward_options_and_redact_progress_warnings(self):
        source = self.folder / 'webcfg_dbase.xml'; source.write_bytes(b'<DB/>')
        secret = 'synthetic-router-password'

        def export(*args, **kwargs):
            kwargs['progress']('Debug of ' + secret)
            return Result(self.folder, f'Warning about {secret}')

        for full in (True, False):
            with self.subTest(full=full), patch('zte_webbridge.export_router', side_effect=export) as op:
                self.ok(self.bridge.connect(self.fields(full=full, authorized=full, report=full, keep_telnet=True)))
                state = self.settle()
                self.assertEqual(op.call_args.args, ('192.168.1.1', 'user', secret, self.folder))
                self.assertEqual(op.call_args.kwargs['full'], full)
                self.assertEqual(op.call_args.kwargs['report'], full)
                self.assertEqual(op.call_args.kwargs['keep_telnet'], full)
                self.assertEqual(Path(state['folder']), self.folder)
                self.assertNotIn(secret, json.dumps(state))

    def test_telnet_prompt_awaits_answer_and_does_not_expose_any_password(self):
        received = []
        pw = 'synthetic-existing-telnet-password'
        request_thread = threading.get_ident()

        def export(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), request_thread)
            answer = kwargs['ask_telnet']()
            received.append(answer)
            kwargs['progress']('TELNET response: ' + str(answer))
            return Result(self.folder, f'Warning about {pw}')

        with patch('zte_webbridge.export_router', side_effect=export):
            self.ok(self.bridge.connect(self.fields()))
            state = self.wait_until(lambda s: s['telnet'])
            self.assertTrue(state['busy'])
            self.ok(self.bridge.answer_telnet(dict(username='existing-user', password=pw)))
            state = self.settle()
        self.assertEqual(received, [('existing-user', pw)])
        self.assertFalse(state['telnet'])
        self.assertNotIn(pw, json.dumps(state))

    def test_cancel_waits_for_cleanup_retaining_partial_output(self):
        cleanup_started = threading.Event()
        release = threading.Event()
        source = self.folder / 'webcfg_dbase.xml'; source.write_bytes(b'<DB/>')

        def export(*args, **kwargs):
            deadline = time.monotonic() + 2
            while not kwargs['cancelled']() and time.monotonic() < deadline:
                time.sleep(.005)
            cleanup_started.set()
            release.wait(3)
            return Result(self.folder, 'WEB export saved; Telnet interrupted.')

        with patch('zte_webbridge.export_router', side_effect=export):
            self.ok(self.bridge.connect(self.fields()))
            self.assertTrue(self.state()['cancellable'])
            try:
                self.ok(self.bridge.cancel())
                self.assertTrue(cleanup_started.wait(2))
                self.assertTrue(self.state()['busy'])
                choices = len(self.platform.file_choices)
                self.assertFalse(self.bridge.browse_file()['ok'])
                self.assertEqual(len(self.platform.file_choices), choices)
            finally:
                release.set()
            state = self.settle()
        self.assertEqual(Path(state['folder']), self.folder)
        self.assertIn('Telnet interrupted', ' '.join([state['status'], *state['activity']]))

    def test_close_cancels_waiting_telnet_and_waits_until_worker_finished(self):
        cleanup_started = threading.Event()
        release = threading.Event()
        received = []

        def export(*args, **kwargs):
            received.append(kwargs['ask_telnet']())
            cleanup_started.set()
            release.wait(3)
            return Result(self.folder)

        with patch('zte_webbridge.export_router', side_effect=export):
            self.ok(self.bridge.connect(self.fields()))
            self.wait_until(lambda s: s['telnet'])
            try:
                self.assertFalse(self.bridge._request_close())
                self.assertTrue(cleanup_started.wait(2))
                self.assertTrue(self.state()['closing'])
                self.assertTrue(self.state()['busy'])
            finally:
                release.set()
            self.settle()
        self.assertEqual(received, [None])
        self.assertTrue(self.bridge._request_close())


if __name__ == '__main__':
    unittest.main()
