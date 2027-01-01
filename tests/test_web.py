# SPDX-License-Identifier: AGPL-3.0-only
"""WEB export orchestration. No network or device credentials are used."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

import zte_web as web


class WebTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.session = self.enterContext(patch.object(web, 'RouterSession'))
        self.http = self.session.return_value
        self.http.post.return_value.status_code = 200

        def signed_in(router, username, password):
            router.tmp_token = 'test-session'
            return '2'

        self.login = self.enterContext(patch.object(web.Router, 'login', autospec=True,
                                                     side_effect=signed_in))
        self.download = self.enterContext(patch.object(web.Router, 'export_backup',
                                                       return_value=b'backup'))
        self.decrypt = self.enterContext(patch.object(web, 'decrypt_backup', return_value=b'<DB/>'))

    def export(self, **kwargs):
        return web.export_web('192.168.1.1', ' reader ', ' test password ', self.folder, **kwargs)

    def test_one_account_no_optional_requests_or_reports_by_default(self):
        result, admin = self.export()
        self.assertFalse(admin)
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
            result, _ = self.export()
        self.http.close.assert_called_once()
        self.assertEqual(result.path, self.folder)
        self.assertIn('First warning.', result.warning)
        self.assertIn('logout', result.warning)
        self.assertNotIn('sensitive', result.warning)

    def test_bad_optional_status_does_not_prevent_export(self):
        self.http.get.return_value.status_code = 200
        self.http.get.return_value.content = b'<broken'
        result, _ = self.export(report=True)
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
