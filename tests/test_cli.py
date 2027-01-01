# SPDX-License-Identifier: AGPL-3.0-only
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import zte_f6600p_export as cli


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.messages = io.StringIO()
        self.enterContext(redirect_stderr(self.messages))
        self.enterContext(redirect_stdout(self.messages))
        self.network = self.enterContext(patch.object(cli, 'export_web',
                                                      side_effect=AssertionError('unexpected network')))

    def invoke(self, args, stdin=''):
        with patch('sys.stdin', io.StringIO(stdin)):
            return cli.main([*args, '-o', str(self.parent)])

    def test_roundtrip_keeps_spaces_and_does_not_log_password(self):
        xml = self.parent / 'webcfg_dbase.xml'
        expected = '<DB>Ejemplo</DB>'.encode('utf-16')
        xml.write_bytes(expected)
        self.assertEqual(self.invoke([str(self.parent)], '  test phrase \nZTEG11223344\n'), 0)
        cfg = self.parent / 'webcfg_dbase_repacked.cfg'
        self.assertEqual(self.invoke([str(xml)]), 1)
        self.assertIn('already exists', self.messages.getvalue())
        self.assertEqual(self.invoke([str(cfg)], 'test phrase\n'), 1)
        self.assertEqual(self.invoke([str(cfg), '--report'], '  test phrase \n'), 0)
        folders = list(self.parent.glob('zte_export_*'))
        self.assertEqual(len(folders), 1)
        self.assertEqual((folders[0] / xml.name).read_bytes(), expected)
        self.assertTrue((folders[0] / 'webcfg_creds.txt').is_file())
        self.assertNotIn('test phrase', self.messages.getvalue())

    def test_eof_and_invalid_input_have_no_side_effects(self):
        self.assertEqual(self.invoke([]), 1)
        self.assertEqual(self.invoke([], '127.0.0.1\n'), 1)
        self.assertEqual(self.invoke([str(self.parent / 'absent')]), 1)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_options_do_not_change_offline_mode_into_online(self):
        with self.assertRaises(SystemExit) as result:
            self.invoke(['file.xml', '--telnet'])
        self.assertEqual(result.exception.code, 2)
        self.network.assert_not_called()

    def test_default_web_only_and_optional_failure(self):
        self.network.side_effect = None
        self.network.return_value = (cli.Result(self.parent), False)
        with patch.object(cli, 'collect_telnet', side_effect=TimeoutError) as extra:
            self.assertEqual(self.invoke([], '\n\nexample\n'), 0)
            extra.assert_not_called()
            self.assertEqual(self.invoke(['--telnet'], '\n\nexample\n'), 2)
            self.assertIn('incomplete', self.messages.getvalue())
            self.assertNotIn('example', self.messages.getvalue())
            self.assertIsNone(extra.call_args.args[2])

    def test_disconnect_existing_session_without_changing_service(self):
        with (patch.object(cli, 'probe_existing_telnet') as probe,
              patch.object(cli, 'FactoryTelnet') as factory,
              patch.object(cli, 'TelnetShell') as shell,
              patch('sys.stdin', io.StringIO('test\ntest\n'))):
            shell.return_value.command.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                cli.collect_telnet('192.168.1.1', self.parent, None, cli.DEFAULT_PROFILE)
            factory.assert_not_called()
            shell.return_value.close.assert_called_once()
            probe.return_value.close.assert_called_once()
            self.assertEqual(list(self.parent.iterdir()), [])

    def test_uncertain_state_does_not_start_a_temporary_service(self):
        with (patch.object(cli.socket, 'create_connection', side_effect=TimeoutError),
              patch.object(cli, 'FactoryTelnet') as factory, self.assertRaises(ConnectionError)):
            cli.collect_telnet('192.168.1.1', self.parent, 'test', cli.DEFAULT_PROFILE)
        factory.assert_not_called()

    def test_cleanup_after_an_interrupted_temporary_session(self):
        factory = Mock(close_required=True)
        factory.open.side_effect = KeyboardInterrupt
        closer = Mock()
        with (patch.object(cli, 'probe_existing_telnet', return_value=None),
              patch.object(cli, 'route_interface', return_value=(None, None)),
              patch.object(cli, 'FactoryTelnet', side_effect=[factory, closer]),
              patch('builtins.input', return_value='y'),
              self.assertRaises(KeyboardInterrupt)):
            cli.collect_telnet('192.168.1.1', self.parent, 'test', cli.DEFAULT_PROFILE)
        closer.request_close.assert_called_once()
        closer.http.close.assert_called_once()
        factory.http.close.assert_called_once()
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_failed_closure_warns_and_does_not_save_credentials(self):
        with patch.object(cli, 'FactoryTelnet') as client:
            client.return_value.request_close.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                cli.close_temporary(Mock(close_required=True))
            self.assertIn('not confirmed', self.messages.getvalue())
            client.return_value.http.close.assert_called_once()
            self.assertEqual(list(self.parent.iterdir()), [])
