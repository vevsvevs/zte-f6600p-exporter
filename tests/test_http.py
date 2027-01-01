# SPDX-License-Identifier: AGPL-3.0-only
"""Transport tests use the real requests session with a memory-only adapter."""
import io
import unittest
from unittest.mock import Mock

import requests

from zte_http import RouterResponseError, RouterSession, private_ipv4


class AddressTests(unittest.TestCase):
    def test_rfc1918(self):
        for value in ('10.0.0.1', '172.16.0.1', '172.31.255.254', '192.168.1.1'):
            with self.subTest(value=value):
                self.assertEqual(private_ipv4(value), value)

    def test_reject_other_networks_and_hostnames(self):
        for value in ('0.0.0.0', '127.0.0.1', '100.64.0.1', '169.254.1.1', '172.15.255.255',
                      '172.32.0.0', '192.0.2.1', '192.169.0.1', '224.0.0.1', '240.0.0.1',
                      '255.255.255.255', '::1', 'fd00::1', '::ffff:192.168.1.1', 'router',
                      '192.168.1.1:80', '10.0.0.1@host', '192.168.001.001', '10.1', ''):
            with self.subTest(value=value), self.assertRaises(ValueError):
                private_ipv4(value)


class TransportTests(unittest.TestCase):
    url = 'http://192.168.1.1/'

    def setUp(self):
        self.client = RouterSession()
        self.addCleanup(self.client.close)
        self.adapter = Mock()
        self.client.mount('http://', self.adapter)
        self.client.mount('https://', self.adapter)

    def reply(self, body=b'', status=200, **headers):
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response.raw = io.BytesIO(body)
        response.raw.release_conn = Mock()
        self.adapter.send.return_value = response
        return response.raw

    def test_normal_response_is_reusable(self):
        raw = self.reply(b'{"ok":1}', **{'Content-Length': '8'})
        response = self.client.post(self.url, data=b'form', max_bytes=8)
        self.assertFalse(self.client.trust_env)
        request = self.adapter.send.call_args.args[0]
        self.assertEqual(request.headers['Accept-Encoding'], 'identity')
        self.assertTrue(self.adapter.send.call_args.kwargs['stream'])
        self.assertEqual(response.json(), {'ok': 1})
        self.assertEqual(response.content, b'{"ok":1}')
        self.assertEqual(response.text, '{"ok":1}')
        self.assertIsNone(response.next)
        raw.release_conn.assert_called_once()

    def test_redirect_never_consumes_body_or_issues_followup(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.adapter.send.reset_mock()
                raw = self.reply(b'private', status, Location='https://invalid.example/private')
                raw.read = Mock(side_effect=AssertionError('redirect body was read'))
                with self.assertRaisesRegex(RouterResponseError, 'redirect') as error:
                    self.client.post(self.url, data=b'private', allow_redirects=True)
                self.assertNotIn('private', str(error.exception))
                self.assertTrue(raw.closed)
                self.adapter.send.assert_called_once()

    def test_reject_compression_and_invalid_lengths_before_read(self):
        for headers in ({'Content-Encoding': 'gzip'}, {'Content-Encoding': 'br'},
                        {'Content-Length': '9'}, {'Content-Length': 'invalid'},
                        {'Content-Length': '9' * 5000}):
            with self.subTest(header=next(iter(headers))):
                raw = self.reply(b'private', **headers)
                raw.read = Mock(side_effect=AssertionError('body was read'))
                with self.assertRaises(RouterResponseError):
                    self.client.get(self.url, max_bytes=8)
                self.assertTrue(raw.closed)

    def test_limit_applies_to_running_total_and_error_responses(self):
        for headers in ({}, {'Transfer-Encoding': 'chunked'}, {'Content-Length': '2'}):
            with self.subTest(headers=headers):
                raw = self.reply(b'x' * 65537, status=400, **headers)
                with self.assertRaisesRegex(RouterResponseError, 'size limit'):
                    self.client.get(self.url, max_bytes=65536)
                self.assertTrue(raw.closed)
                raw.release_conn.assert_called_once()

    def test_default_limit(self):
        self.reply(**{'Content-Length': str(4 * 1024 * 1024 + 1)})
        with self.assertRaisesRegex(RouterResponseError, 'size limit'):
            self.client.get(self.url)

    def test_status_errors_left_to_caller(self):
        for status in (400, 500):
            self.reply(b'error', status=status)
            self.assertEqual(self.client.get(self.url).status_code, status)

    def test_read_error_releases_connection_and_hides_details(self):
        for exc in (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
            raw = self.reply()
            raw.read = Mock(side_effect=exc('private'))
            with self.assertRaises(requests.RequestException) as error:
                self.client.get(self.url)
            self.assertNotIn('private', str(error.exception))
            self.assertTrue(raw.closed)
            raw.release_conn.assert_called_once()
