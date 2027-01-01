# SPDX-License-Identifier: AGPL-3.0-only
"""Modern Windows desktop host using the system WebView2 runtime.

The UI is an in-memory local HTML document, not a local web server. The
JavaScript bridge exposes only the explicitly enumerated workbench operations.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


TITLE = 'ZTE F6600P · Configuration workspace'
START_SIZE = (740, 490)
WORKSPACE_SIZE = (860, 590)
MIN_SIZE = (650, 430)
ASSET_ROOT = Path(__file__).resolve().parent / 'webui'


def assemble_html(asset_root: Path = ASSET_ROOT) -> str:
    """Inline the exact packaged assets; disallow external resources and forms."""
    html = (asset_root / 'index.html').read_text(encoding='utf-8')
    css = (asset_root / 'style.css').read_text(encoding='utf-8')
    js = (asset_root / 'app.js').read_text(encoding='utf-8')
    style_tag = '<link rel="stylesheet" href="style.css">'
    script_tag = '<script src="app.js"></script>'
    if html.count(style_tag) != 1 or html.count(script_tag) != 1 or html.count('<head>') != 1:
        raise ValueError('The desktop UI asset references are invalid.')
    if '</script' in js.casefold() or '</style' in css.casefold():
        raise ValueError('The desktop UI assets contain an invalid closing tag.')
    # pywebview generates its Python API functions with JavaScript Function()
    # and evaluate_js uses eval internally. Permit these in the trusted local
    # document, but only allow its exact application script to be loaded.
    script_hash = base64.b64encode(hashlib.sha256(js.encode('utf-8')).digest()).decode('ascii')
    policy = (
        "default-src 'none'; "
        f"script-src 'sha256-{script_hash}' 'unsafe-eval'; "
        "style-src 'unsafe-inline'; img-src data:; connect-src 'none'; "
        "object-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'"
    )
    return (html.replace('<head>', f'<head><meta http-equiv="Content-Security-Policy" content="{policy}">', 1)
            .replace(style_tag, f'<style>{css}</style>', 1)
            .replace(script_tag, f'<script>{js}</script>', 1))


class NativePlatform:
    """Only the workbench can request these native file and editor operations."""

    def __init__(self, webview, window=None):
        self.webview = webview
        self.window = window

    def _dialog(self, dialog_type, initial: Path, **options) -> Path | None:
        selected = self.window.create_file_dialog(dialog_type, directory=str(initial),
                                                  allow_multiple=False, **options)
        return Path(selected[0]) if selected else None

    def choose_file(self, initial: Path) -> Path | None:
        return self._dialog(self.webview.FileDialog.OPEN, initial,
                            file_types=('Configurations (*.cfg;*.bin;*.xml)', 'All files (*.*)'))

    def choose_folder(self, initial: Path) -> Path | None:
        return self._dialog(self.webview.FileDialog.FOLDER, initial)

    def open_folder(self, folder: Path) -> None:
        if sys.platform == 'win32':
            os.startfile(str(folder))
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', str(folder)])
        else:
            subprocess.Popen(['xdg-open', str(folder)])

    def edit_file(self, path: Path) -> None:
        if sys.platform == 'win32':
            editor = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'notepad.exe'
        else:
            editor = self._dialog(self.webview.FileDialog.OPEN, Path('/usr/bin'),
                                  file_types=('All files (*.*)',))
            if editor is None:
                raise ValueError('Text editor selection was cancelled.')
        # Do not let the .xml association open a browser, and never run a shell.
        subprocess.Popen([str(editor), str(path)])


def _demo_folder(folder: Path) -> Path:
    """Only synthetic data, for exercising the packed executable's actual UI."""
    (folder / 'webcfg_dbase.xml').write_text(
        '<?xml version="1.0"?><DB><Tbl name="Example"><Row No="0"/></Tbl></DB>\n',
        encoding='utf-8')
    (folder / 'webcfg_creds.txt').write_text('=== Accounts ===\nSynthetic example\n', encoding='utf-8')
    return folder


def run(source: Path | None = None, *, smoke: bool = False, smoke_log: Path | None = None) -> int:
    try:
        import webview
        from zte_webbridge import WebBridge, WEB_API_METHODS
    except (ImportError, OSError):
        return _failure('Cannot initialize the desktop host. Install the desktop requirements.', smoke, smoke_log)

    webview.settings['ALLOW_FILE_URLS'] = False
    webview.settings['ALLOW_DOWNLOADS'] = False
    webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = False
    webview.settings['SHOW_DEFAULT_MENUS'] = False
    platform = NativePlatform(webview)
    bridge = WebBridge(platform)
    window = webview.create_window(TITLE, html=assemble_html(), width=START_SIZE[0],
                                   height=START_SIZE[1], min_size=MIN_SIZE,
                                   background_color='#f7f8fb', text_select=True)
    platform.window = window
    window.expose(*(getattr(bridge, name) for name in WEB_API_METHODS))
    failures: list[str] = []
    closing = threading.Event()
    ready = threading.Event()
    guard_attached = threading.Event()

    def renderer_initialized(renderer):
        # An explicit edgechromium request can fall back to MSHTML if the
        # runtime is missing. Do NOT load the workbench in that legacy engine.
        if sys.platform == 'win32' and renderer != 'edgechromium':
            failures.append('Microsoft Edge WebView2 Runtime is required. Install the Evergreen Runtime from Microsoft, then reopen the app.')
            return False
        return True

    def protect_windows_navigation():
        if sys.platform != 'win32':
            return
        # pywebview 6.2.1 exposes this native WinForms control. Prevent the
        # bound API from ever reaching a navigated external document.
        view = window.native.webview

        def navigating(_sender, event):
            uri = str(event.Uri)
            if not ready.is_set() and (uri == 'about:blank' or uri.startswith('data:text/html')):
                return
            event.Cancel = True

        view.NavigationStarting += navigating
        if hasattr(view, 'AllowExternalDrop'):
            view.AllowExternalDrop = False
        guard_attached.set()

    def on_close():
        if bridge._request_close():
            return True
        closing.set()
        return False

    window.events.initialized += renderer_initialized
    window.events.before_show += protect_windows_navigation
    window.events.closing += on_close

    def monitor():
        expanded = False
        try:
            if not window.events.loaded.wait(25):
                raise RuntimeError('The WebView failed to load.')
            if sys.platform == 'win32' and not guard_attached.is_set():
                raise RuntimeError('Could not protect the desktop window from external navigation.')
            deadline = time.monotonic() + 15
            while not window.events.closed.is_set():
                if window.evaluate_js('Boolean(window.__zteReady)'):
                    ready.set()
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError('The desktop UI could not connect to its local bridge.')
                time.sleep(0.1)
            if window.events.closed.is_set():
                return
            if source is not None and not smoke:
                bridge._open_source(source)
            if smoke:
                with tempfile.TemporaryDirectory(prefix='zte-workbench-smoke-') as name:
                    bridge._open_source(_demo_folder(Path(name)))
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline:
                        if window.evaluate_js("document.body.innerText.includes('webcfg_dbase.xml')"):
                            break
                        time.sleep(0.1)
                    else:
                        raise RuntimeError('The workspace did not render the synthetic configuration.')
                    if webview.renderer != 'edgechromium' and sys.platform == 'win32':
                        raise RuntimeError('The application did not use Edge WebView2.')
                    window.destroy()
                return
            while not window.events.closed.wait(0.25):
                if closing.is_set() and bridge._can_close():
                    window.destroy()
                    return
                if not expanded:
                    # No periodic JS inspection once the workspace is displayed.
                    if bridge.state().get('folder'):
                        expanded = True
                        if window.width <= START_SIZE[0] and window.height <= START_SIZE[1]:
                            window.resize(*WORKSPACE_SIZE)
        except Exception as exc:
            failures.append(str(exc) if smoke else 'The local desktop interface could not initialize.')
            try:
                window.destroy()
            except Exception:
                pass

    try:
        webview.start(monitor, gui='edgechromium' if sys.platform == 'win32' else None,
                      debug=False, private_mode=True, http_server=False)
    except Exception as exc:
        failures.append(str(exc) if smoke else 'The system WebView could not start. Check that the Microsoft Edge WebView2 Runtime is installed.')
    if failures:
        return _failure(failures[0], smoke, smoke_log)
    if smoke and smoke_log:
        smoke_log.write_text('WebView2 startup, JavaScript bridge and synthetic workspace: OK\n', encoding='utf-8')
    return 0


def _failure(message: str, smoke: bool, log: Path | None) -> int:
    if log is not None:
        log.write_text(message + '\n', encoding='utf-8')
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    if sys.platform == 'win32' and not smoke:
        from ctypes import windll
        windll.user32.MessageBoxW(None, message, TITLE, 0x10)
    return 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument('source', nargs='?', type=Path, help='optional configuration file or export folder')
    parser.add_argument('--smoke-test', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--smoke-log', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        return run(args.source, smoke=args.smoke_test, smoke_log=args.smoke_log)
    except Exception as exc:
        return _failure(str(exc) if args.smoke_test else 'Could not start the configuration workspace.',
                        args.smoke_test, args.smoke_log)


if __name__ == '__main__':
    raise SystemExit(main())
