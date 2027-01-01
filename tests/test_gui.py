# SPDX-License-Identifier: AGPL-3.0-only
import struct
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import zte_gui as gui
from zte_backup import MAGIC, PAYLOAD_MAGIC
from zte_dialogs import RebuildRequest, RouterRequest, UnpackRequest


class WorkerTests(unittest.TestCase):
    """The mailbox and file recognition do not require a graphical display."""

    def collect(self, worker, *, telnet=None):
        events = []
        try:
            while True:
                event, value = worker.events.get(timeout=3)
                events.append((event, value))
                if event == 'telnet':
                    worker.respond(value, telnet)
                if event == 'done':
                    break
        finally:
            worker.request_cancel()
            worker.thread.join(3)
        self.assertFalse(worker.thread.is_alive())
        return events

    def test_worker_requests_telnet_on_main_thread_and_redacts_messages(self):
        main = threading.get_ident()
        seen = []

        def operation(job):
            seen.append(threading.get_ident())
            job.progress('router-password')
            self.assertEqual(job.ask_telnet(), ('login', 'telnet-password'))
            job.progress('telnet-password')
            return gui.Result(Path('example'), 'Warning: router-password and telnet-password')

        worker = gui.Worker(operation, secrets=('router-password',))
        worker.start()
        events = self.collect(worker, telnet=('login', 'telnet-password'))
        self.assertNotEqual(seen, [main])
        self.assertEqual(events[0], ('progress', '[hidden]'))
        self.assertEqual(events[2], ('progress', '[hidden]'))
        self.assertEqual(events[-1][1].value.warning, 'Warning: [hidden] and [hidden]')
        self.assertIsNone(events[1][1].answer)

    def test_cancellation_releases_waiting_credential_prompt(self):
        def operation(job):
            self.assertIsNone(job.ask_telnet())
            self.assertTrue(job.cancelled())
            return gui.Result(Path('example'), 'Partial output saved.')

        worker = gui.Worker(operation)
        worker.start()
        try:
            event, prompt = worker.events.get(timeout=3)
            self.assertEqual(event, 'telnet')
            worker.request_cancel()
            worker.respond(prompt, ('late', 'answer'))
            event, value = worker.events.get(timeout=3)
            self.assertEqual(event, 'done')
            self.assertEqual(value.value.warning, 'Partial output saved.')
            self.assertIsNone(prompt.answer)
        finally:
            worker.request_cancel()
            worker.thread.join(3)
        self.assertFalse(worker.thread.is_alive())

    def test_protocol_exception_and_validation_errors_do_not_expose_secrets(self):
        def unexpected(_):
            raise RuntimeError('arbitrary router response')
        worker = gui.Worker(unexpected)
        worker.start()
        outcome = self.collect(worker)[-1][1]
        self.assertEqual(outcome.message, 'Operation failed (RuntimeError).')

        def bad_input(_):
            raise ValueError('Invalid password secret-example')
        worker = gui.Worker(bad_input, secrets=('secret-example',))
        worker.start()
        outcome = self.collect(worker)[-1][1]
        self.assertEqual(outcome.message, 'Invalid password [hidden]')

    def test_file_kind_is_recognized_from_bounded_input_not_only_extension(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            for name, data, kind in (
                ('document.bin', b'<DB/>', 'xml'),
                ('backup.dat', MAGIC + bytes(60), 'web'),
                ('native.cfg', struct.pack('>II', PAYLOAD_MAGIC, 6), 'native'),
            ):
                with self.subTest(kind=kind):
                    path = folder / name
                    path.write_bytes(data)
                    self.assertEqual(gui.inspect_file(path), gui.FileInfo(path, kind))
            bad = folder / 'invalid.dat'
            bad.write_bytes(b'Not a backup')
            with self.assertRaises(ValueError):
                gui.inspect_file(bad)


class WindowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        try:
            self.window = gui.Window()
        except tk.TclError as exc:
            if 'display' in str(exc).lower():
                self.skipTest(f'A graphical display is required: {exc}')
            raise
        self.addCleanup(self.close_window)
        self.window.update()

    def close_window(self):
        w = self.window
        try:
            alive = w.winfo_exists()
        except tk.TclError:
            return
        if not alive:
            return
        if w.worker:
            w.worker.request_cancel()
            self.wait_job()
        w.close()

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self.window.update()
            except tk.TclError:
                if predicate():
                    return
                raise
            if predicate():
                return
            time.sleep(0.01)
        self.fail('Timed out waiting for GUI condition')

    def wait_job(self):
        self.wait_until(lambda: self.window.worker is None)

    def request(self, **kwargs):
        return RouterRequest('192.168.1.1', 'user', 'example-password', self.folder, **kwargs)

    def test_source_actions_start_empty_without_a_giant_configuration_form(self):
        w = self.window
        self.assertIsNone(w.workspace_path)
        self.assertFalse(w.activity_frame.winfo_ismapped())
        self.assertEqual((w.winfo_width(), w.winfo_height()), (560, 280))
        self.assertTrue(w.connect_button.winfo_ismapped())
        with patch.object(gui, 'router_dialog', return_value=None), patch.object(gui, 'export_router') as export:
            w.connect_button.invoke()
            self.assertIsNone(w.worker)
            export.assert_not_called()

    def test_router_export_modes_forward_selected_options(self):
        w = self.window
        for full, report, keep in ((True, True, True), (False, False, False)):
            with self.subTest(full=full), patch.object(gui, 'router_dialog',
                    return_value=self.request(full=full, report=report, keep_telnet=keep)), \
                    patch.object(gui, 'export_router', return_value=gui.Result(self.folder)) as export:
                w.connect_button.invoke()
                self.assertIsNotNone(w.worker)
                self.assertIn('disabled', w.file_button.state())
                self.wait_job()
                args, options = export.call_args
                self.assertEqual(args, ('192.168.1.1', 'user', 'example-password', self.folder))
                self.assertEqual((options['full'], options['report'], options['keep_telnet']),
                                 (full, report, keep))
                self.assertEqual(w.workspace_path, self.folder)
                self.assertNotIn('disabled', w.file_button.state())
                self.assertNotIn('example-password', '\n'.join(w._activity))

    def test_telnet_prompt_is_on_main_thread(self):
        main = threading.get_ident()
        received = []

        def export(*args, **kwargs):
            received.append(kwargs['ask_telnet']())
            return gui.Result(self.folder)

        def telnet(master):
            self.assertEqual(threading.get_ident(), main)
            self.assertIs(master, self.window)
            return 'existing-user', 'existing-password'

        with patch.object(gui, 'router_dialog', return_value=self.request()), \
                patch.object(gui, 'export_router', side_effect=export), \
                patch.object(gui, 'telnet_dialog', side_effect=telnet):
            self.window.connect_router()
            self.wait_job()
        self.assertEqual(received, [('existing-user', 'existing-password')])
        self.assertNotIn('existing-password', '\n'.join(self.window._activity))

    def test_cancel_keeps_partial_workspace_and_does_not_finish_before_cleanup(self):
        cleanup_started = threading.Event()
        release = threading.Event()

        def export(*args, **kwargs):
            deadline = time.monotonic() + 3
            while not kwargs['cancelled']() and time.monotonic() < deadline:
                time.sleep(0.01)
            cleanup_started.set()
            release.wait(3)
            return gui.Result(self.folder, 'WEB saved; Telnet interrupted.')

        w = self.window
        with patch.object(gui, 'router_dialog', return_value=self.request()), \
                patch.object(gui, 'export_router', side_effect=export):
            w.connect_router()
            w.cancel_job()
            try:
                self.wait_until(cleanup_started.is_set)
                self.assertIsNotNone(w.worker)
                self.assertTrue(w.worker.thread.is_alive())
                self.assertIn('disabled', w.folder_button.state())
            finally:
                release.set()
            self.wait_job()
        self.assertEqual(w.workspace_path, self.folder)
        self.assertTrue(w._activity_open)
        self.assertIn('Telnet interrupted', '\n'.join(w._activity))

    def test_close_requests_cancellation_but_waits_for_worker(self):
        cleanup_started = threading.Event()
        release = threading.Event()

        def export(*args, **kwargs):
            deadline = time.monotonic() + 3
            while not kwargs['cancelled']() and time.monotonic() < deadline:
                time.sleep(0.01)
            cleanup_started.set()
            release.wait(3)
            return gui.Result(self.folder)

        w = self.window
        with patch.object(gui, 'router_dialog', return_value=self.request()), \
                patch.object(gui, 'export_router', side_effect=export), \
                patch.object(gui.messagebox, 'askyesno', return_value=True):
            w.connect_router()
            worker = w.worker
            w.close()
            try:
                self.wait_until(cleanup_started.is_set)
                self.assertTrue(w.winfo_exists())
                self.assertTrue(worker.thread.is_alive())
            finally:
                release.set()
            self.wait_job()
        self.assertFalse(worker.thread.is_alive())
        try:
            exists = w.winfo_exists()
        except tk.TclError:
            exists = False
        self.assertFalse(exists)

    def test_invalid_input_never_requests_a_password(self):
        source = self.folder / 'invalid.bin'
        source.write_bytes(b'Not a backup')
        with patch.object(gui, 'unpack_dialog') as unpack, \
                patch.object(gui.messagebox, 'showwarning'):
            self.window.open_source(source)
            self.wait_job()
            unpack.assert_not_called()
        self.assertIsNone(self.window.workspace_path)
        self.assertIn('Unrecognized', self.window.status.get())

    def test_native_file_prompts_for_device_identity_then_opens_result(self):
        native = self.folder / 'native.bin'
        native.write_bytes(struct.pack('>II', PAYLOAD_MAGIC, 6) + bytes(80))
        request = UnpackRequest(native, self.folder, serial='ZTEG11223344',
                                mac1='11:22:33:44:55:66', report=False)
        with patch.object(gui, 'unpack_dialog', return_value=request) as dialog, \
                patch.object(gui, 'open_backup', return_value=gui.Result(self.folder)) as unpack:
            self.window.open_source(native)
            self.wait_job()
            self.assertEqual(dialog.call_args.args[1:3], (native, 'native'))
            args, options = unpack.call_args
            self.assertEqual(args, (native, '', self.folder))
            self.assertEqual(options['serial'], request.serial)
            self.assertEqual(options['mac'], request.mac1)
            self.assertFalse(options['report'])
        self.assertEqual(self.window.workspace_path, self.folder)

    def test_open_xml_then_build_and_decrypt_roundtrip_entirely_offline(self):
        source = self.folder / 'webcfg_dbase.xml'
        data = b'<DB><Tbl name="Example"/></DB>\r\n'
        source.write_bytes(data)
        request = RebuildRequest(source, self.folder, 'example-password', 'ZTEG12345678')
        w = self.window
        with patch.object(gui, 'rebuild_dialog', return_value=request) as rebuild, \
                patch.object(gui, 'export_router') as network, \
                patch.object(gui, 'unpack_dialog') as unpack:
            w.open_source(source)
            self.wait_job()
            # Opening XML is a workspace action, not an instruction to rebuild.
            rebuild.assert_not_called()
            unpack.assert_not_called()
            self.assertEqual(w.workspace.current_path, source)
            self.assertEqual(w.workspace_path, source)
            self.assertGreaterEqual(w.winfo_width(), 790)
            self.assertGreaterEqual(w.winfo_height(), 548)
            w.rebuild_from_workspace(source)
            self.wait_job()
            backup = self.folder / 'webcfg_dbase_repacked.cfg'
            self.assertTrue(backup.is_file())
            self.assertEqual(w.workspace_path, backup)
            unpack.return_value = UnpackRequest(backup, self.folder, 'example-password', report=False)
            w.open_source(backup)
            self.wait_job()
            self.assertEqual(unpack.call_args.args[1:3], (backup, 'web'))
            self.assertTrue(w.workspace_path.is_dir())
            self.assertEqual((w.workspace_path / source.name).read_bytes(), data)
            self.assertEqual(source.read_bytes(), data)
            network.assert_not_called()

    def test_open_existing_folder_bypasses_encrypted_file_prompt(self):
        source = self.folder / 'webcfg_dbase.xml'
        source.write_text('<DB/>')
        with patch.object(gui.filedialog, 'askdirectory', return_value=str(self.folder)), \
                patch.object(gui, 'unpack_dialog') as unpack:
            self.window.folder_button.invoke()
            self.window.update()
            self.assertEqual(self.window.workspace.current_path, source)
            unpack.assert_not_called()


if __name__ == '__main__':
    unittest.main()
