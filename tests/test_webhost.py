# SPDX-License-Identifier: AGPL-3.0-only
"""Offline host tests: in-memory document and narrow native chooser adapter."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from zte_web_gui import assemble_html, NativePlatform


class WebHostTests(unittest.TestCase):
    def test_assets_are_inlined_with_matching_script_hash_and_no_network(self):
        js = 'window.__zteReady=true;\n'
        with TemporaryDirectory() as name:
            root = Path(name)
            (root / 'index.html').write_text('<html><head><link rel="stylesheet" href="style.css"></head><body><script src="app.js"></script></body></html>', encoding='utf-8')
            (root / 'app.js').write_text(js, encoding='utf-8')
            (root / 'style.css').write_text('body { color: black; }', encoding='utf-8')
            result = assemble_html(root)
        digest = base64.b64encode(hashlib.sha256(js.encode()).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}' 'unsafe-eval'", result)
        self.assertIn("connect-src 'none'", result)
        self.assertIn("form-action 'none'", result)
        self.assertIn('<script>' + js + '</script>', result)
        self.assertIn('<style>body { color: black; }</style>', result)
        self.assertNotIn('src="app.js"', result)
        self.assertNotIn('href="style.css"', result)

    def test_output_native_picker_uses_dialog_and_handles_cancel(self):
        webview, window = Mock(), Mock()
        webview.FileDialog.OPEN = 10
        webview.FileDialog.FOLDER = 20
        platform = NativePlatform(webview, window)
        folder = Path.home()
        window.create_file_dialog.return_value = (str(folder / 'example.cfg'),)
        self.assertEqual(platform.choose_file(folder), folder / 'example.cfg')
        window.create_file_dialog.assert_called_once_with(10, directory=str(folder), allow_multiple=False,
            file_types=('Configurations (*.cfg;*.bin;*.xml)', 'All files (*.*)'))
        window.create_file_dialog.reset_mock()
        window.create_file_dialog.return_value = None
        self.assertIsNone(platform.choose_folder(folder))
        window.create_file_dialog.assert_called_once_with(20, directory=str(folder), allow_multiple=False)


if __name__ == '__main__':
    unittest.main()
