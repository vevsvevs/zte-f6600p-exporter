# SPDX-License-Identifier: AGPL-3.0-only
"""WEB export orchestration. No network or device credentials are used."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import requests

import zte_web as web
from zte_backup import pack_web_backup


class WebTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.session = self.enterContext(patch.object(web, 'RouterSession'))
        self.http = self.session.return_value
        self.http.post.return_value.status_code = 200

        def signed_in(router, username, password):
            router.tmp_token = 'test-session'

        self.login = self.enterContext(patch.object(web.Router, 'login', autospec=True,
                                                     side_effect=signed_in))
        self.download = self.enterContext(patch.object(web.Router, 'export_backup',
                                                       return_value=b'backup'))
        self.decrypt = self.enterContext(patch.object(web, 'decrypt_backup', return_value=b'<DB/>'))

    def export(self, **kwargs):
        return web.export_web('192.168.1.1', ' reader ', ' test password ', self.folder, **kwargs)

    def test_one_account_no_optional_requests_or_reports_by_default(self):
        result = self.export()
        self.session.assert_called_once()
        self.login.assert_called_once()
        self.assertEqual(self.login.call_args.args[1:], ('reader', ' test password '))
        self.http.get.assert_not_called()
        self.download.assert_called_once()
        self.http.close.assert_called_once()
        self.assertEqual(list(result.path.iterdir()), [result.path / 'webcfg_dbase.xml'])

    def test_invalid_input_never_opens_session(self):
        for user, password, parent in [(' ', 'pw', self.folder), ('user', '', self.folder),
                                       ('user', 'pw', self.folder / 'missing')]:
            with self.assertRaises(ValueError):
                web.export_web('192.168.1.1', user, password, parent)
        self.session.assert_not_called()

    def test_login_failure_does_not_retry(self):
        self.login.side_effect = ValueError('rejected')
        with self.assertRaisesRegex(ValueError, 'rejected'):
            self.export()
        self.login.assert_called_once()
        self.download.assert_not_called()
        self.http.close.assert_called_once()

    def test_interruption_logs_out_before_leaving(self):
        self.download.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.export()
        self.http.post.assert_called_once()
        self.http.close.assert_called_once()
        self.decrypt.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_logout_failure_preserves_output_and_other_warnings(self):
        self.http.post.side_effect = requests.Timeout('sensitive')
        with patch.object(web, 'save_web', return_value=web.Result(self.folder, 'First warning.')):
            result = self.export()
        self.http.close.assert_called_once()
        self.assertEqual(result.path, self.folder)
        self.assertIn('First warning.', result.warning)
        self.assertIn('logout', result.warning)
        self.assertNotIn('sensitive', result.warning)

    def test_bad_optional_status_does_not_prevent_export(self):
        self.http.get.return_value.status_code = 200
        self.http.get.return_value.content = b'<broken'
        result = self.export(report=True)
        self.http.get.assert_called_once()
        self.http.close.assert_called_once()
        self.assertEqual((result.path / 'webcfg_dbase.xml').read_bytes(), b'<DB/>')
        self.assertTrue((result.path / 'webcfg_creds.txt').is_file())

    def test_invalid_login_responses_do_not_echo_remote_content(self):
        for status, body in [(200, b'sensitive'), (200, b'["sensitive"]'), (401, b'sensitive')]:
            response = requests.Response()
            response.status_code = status
            response.reason = 'sensitive'
            response._content = body
            with self.assertRaises(ValueError) as error:
                web.Router._login_data(response)
            self.assertNotIn('sensitive', str(error.exception))


# Synthetic database values for the same-router full export workflow.
LABEL_PASSWORD = 'synthetic label password'
ADMIN_PASSWORD = 'synthetic administrator password'
USER_XML = (b'<DB><Tbl name="DevAuthInfo"><Row><DM name="User" val="admin"/>'
            b'<DM name="Level" val="1"/><DM name="Enable" val="1"/>'
            b'<DM name="Pass" val="synthetic administrator password"/></Row></Tbl></DB>')
ADMIN_XML = b'<DB><Tbl name="CompleteConfig"/></DB>'


class FullWebTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.initial = Mock(spec=web.Router)
        self.initial.login.return_value = '2'
        self.initial.export_backup.side_effect = lambda password: pack_web_backup(USER_XML, password)
        self.initial.logout.return_value = True
        self.admin = Mock(spec=web.Router)
        self.admin.login.return_value = '1'
        self.admin.export_backup.side_effect = lambda password: pack_web_backup(ADMIN_XML, password)
        self.admin.logout.return_value = True
        self.order = Mock()
        self.order.attach_mock(self.initial, 'initial')
        self.order.attach_mock(self.admin, 'admin')
        self.router = self.enterContext(patch.object(web, 'Router', side_effect=[self.initial, self.admin]))
        self.progress = Mock()
        self.status = self.enterContext(patch.object(web, '_read_status', return_value={}))

    def export(self, username=' user ', password=LABEL_PASSWORD, **kwargs):
        return web.export_full_web('192.168.1.1', username, password, self.folder,
                                   progress=self.progress, **kwargs)

    def assert_partial(self, output):
        self.assertIsNone(output.admin_password)
        self.assertIn('Only the supplied WEB account', output.result.warning)
        self.assertEqual((output.result.path / 'webcfg_dbase.xml').read_bytes(), USER_XML)
        self.assertEqual(list(self.folder.iterdir()), [output.result.path])
        self.assertNotIn(ADMIN_PASSWORD, output.result.warning)
        self.assertNotIn(LABEL_PASSWORD, output.result.warning)

    def test_label_credentials_get_complete_backup_with_one_same_router_login(self):
        output = self.export(report=False)
        self.assertEqual(output.admin_password, ADMIN_PASSWORD)
        self.assertFalse(output.result.warning)
        self.assertNotIn(ADMIN_PASSWORD, repr(output))
        self.assertEqual(self.router.call_args_list, [call('192.168.1.1'), call('192.168.1.1')])
        self.initial.login.assert_called_once_with('user', LABEL_PASSWORD)
        self.admin.login.assert_called_once_with('admin', ADMIN_PASSWORD)
        self.initial.logout.assert_called_once()
        self.admin.logout.assert_called_once()
        self.assertLess(self.order.mock_calls.index(call.initial.logout()),
                        self.order.mock_calls.index(call.admin.login('admin', ADMIN_PASSWORD)))
        self.assertEqual((output.result.path / 'webcfg_dbase.xml').read_bytes(), ADMIN_XML)
        self.assertEqual(list(self.folder.iterdir()), [output.result.path])
        self.assertEqual(list(output.result.path.iterdir()), [output.result.path / 'webcfg_dbase.xml'])
        self.status.assert_not_called()
        self.assertFalse(any(ADMIN_PASSWORD in message.args[0] or LABEL_PASSWORD in message.args[0]
                             for message in self.progress.call_args_list))

    def test_confirmed_admin_session_skips_intermediate_login_and_lookup(self):
        self.initial.login.return_value = '1'
        self.initial.export_backup.side_effect = lambda password: pack_web_backup(ADMIN_XML, password)
        with patch.object(web, 'find_admin_password', side_effect=AssertionError('unexpected lookup')):
            # Authoritative WEB role matters, even with a non-default username.
            output = self.export(username='different-admin-name', password=ADMIN_PASSWORD)
        self.assertEqual(output.admin_password, ADMIN_PASSWORD)
        self.initial.login.assert_called_once_with('different-admin-name', ADMIN_PASSWORD)
        self.initial.logout.assert_called_once()
        self.admin.login.assert_not_called()
        self.router.assert_called_once_with('192.168.1.1')
        self.assertEqual((output.result.path / 'webcfg_dbase.xml').read_bytes(), ADMIN_XML)

    def test_direct_admin_account_with_wrong_role_is_not_retried(self):
        output = self.export(username='ADMIN', password=ADMIN_PASSWORD)
        self.assert_partial(output)
        self.initial.login.assert_called_once_with('admin', ADMIN_PASSWORD)
        self.initial.logout.assert_called_once()
        self.router.assert_called_once_with('192.168.1.1')

    def test_web_only_does_not_use_available_admin_account(self):
        with patch.object(web, 'find_admin_password', side_effect=AssertionError('unexpected lookup')):
            output = web.export_web('192.168.1.1', 'user', LABEL_PASSWORD, self.folder)
        self.assertEqual((output.path / 'webcfg_dbase.xml').read_bytes(), USER_XML)
        self.initial.login.assert_called_once_with('user', LABEL_PASSWORD)
        self.router.assert_called_once_with('192.168.1.1')
        self.admin.login.assert_not_called()

    def test_missing_active_admin_account_preserves_initial_web_backup(self):
        no_admin = USER_XML.replace(b'name="Enable" val="1"', b'name="Enable" val="0"')
        self.initial.export_backup.side_effect = lambda password: pack_web_backup(no_admin, password)
        output = self.export()
        self.assertIsNone(output.admin_password)
        self.assertIn('active administrator account was not available', output.result.warning)
        self.assertEqual((output.result.path / 'webcfg_dbase.xml').read_bytes(), no_admin)
        self.assertEqual(list(self.folder.iterdir()), [output.result.path])
        self.router.assert_called_once_with('192.168.1.1')
        self.initial.logout.assert_called_once()
        self.admin.login.assert_not_called()

    def test_second_login_rejected_keeps_partial_backup_and_sanitizes_warning(self):
        self.admin.login.side_effect = ValueError('rejected ' + ADMIN_PASSWORD)
        output = self.export()
        self.assert_partial(output)
        self.assertIn('Administrator WEB export failed', output.result.warning)
        self.admin.login.assert_called_once_with('admin', ADMIN_PASSWORD)
        self.admin.logout.assert_called_once()
        self.initial.logout.assert_called_once()
        self.admin.export_backup.assert_not_called()
        self.assertEqual(self.router.call_count, 2)

    def test_second_login_wrong_role_never_downloads_or_returns_password(self):
        self.admin.login.return_value = '2'
        output = self.export()
        self.assert_partial(output)
        self.admin.export_backup.assert_not_called()
        self.admin.logout.assert_called_once()
        self.assertEqual(self.router.call_count, 2)

    def test_report_uses_original_wan_status_when_admin_status_empty(self):
        self.status.side_effect = [{'WAN': 'up'}, {}]
        with patch.object(web, 'save_web', wraps=web.save_web) as save:
            output = self.export(report=True)
        self.assertEqual(save.call_args.args[4], {'WAN': 'up'})
        self.assertTrue((output.result.path / 'webcfg_creds.txt').is_file())
        self.assertEqual(self.status.call_args_list, [call(self.initial), call(self.admin)])

    def test_unacknowledged_first_logout_prevents_second_login(self):
        self.initial.logout.return_value = False
        output = self.export()
        self.assert_partial(output)
        self.assertIn('logout', output.result.warning)
        self.router.assert_called_once_with('192.168.1.1')
        self.admin.login.assert_not_called()

    def test_unacknowledged_admin_logout_preserves_admin_backup_but_skips_telnet(self):
        self.admin.logout.return_value = False
        output = self.export()
        self.assertIsNone(output.admin_password)
        self.assertIn('Telnet collection was skipped', output.result.warning)
        self.assertEqual((output.result.path / 'webcfg_dbase.xml').read_bytes(), ADMIN_XML)

    def test_cancel_between_sessions_preserves_initial_backup(self):
        cancelled = False

        def progress(message):
            nonlocal cancelled
            if message.startswith('Reading the administrator account'):
                cancelled = True

        self.progress.side_effect = progress
        output = self.export(cancelled=lambda: cancelled)
        self.assert_partial(output)
        self.assertIn('cancelled', output.result.warning)
        self.router.assert_called_once_with('192.168.1.1')
        self.initial.logout.assert_called_once()

    def test_cancel_after_second_login_logs_out_and_preserves_initial_backup(self):
        cancelled = False

        def admin_logged_in(*args):
            nonlocal cancelled
            cancelled = True
            return '1'

        self.admin.login.side_effect = admin_logged_in
        output = self.export(cancelled=lambda: cancelled)
        self.assert_partial(output)
        self.assertIn('cancelled', output.result.warning)
        self.initial.logout.assert_called_once()
        self.admin.logout.assert_called_once()
        self.admin.export_backup.assert_not_called()
