# SPDX-License-Identifier: AGPL-3.0-only
"""Exercise and capture the browser frontend using a real local WebBridge.

Developer-only utility. Requires Playwright and a Chromium-compatible browser.
It simulates native file pickers and editor launch, uses synthetic configuration
files only, and blocks every HTTP(S) request. No router is accessed.
"""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import shutil
import sys
import tempfile

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zte_webbridge import WebBridge
from zte_web_gui import assemble_html, MIN_SIZE, START_SIZE, WORKSPACE_SIZE


API = (
    'state', 'browse_file', 'browse_folder', 'browse_output', 'connect',
    'unpack', 'dismiss_unpack', 'select', 'preview', 'refresh', 'open_folder',
    'edit_xml', 'rebuild_info', 'rebuild', 'cancel', 'answer_telnet',
)


class SyntheticPlatform:
    def __init__(self, folder):
        self.folder = folder
        self.file = folder / 'webcfg_dbase.xml'
        self.opened = []
        self.edited = []

    def choose_file(self, initial):
        return self.file

    def choose_folder(self, initial):
        return self.folder

    def open_folder(self, folder):
        self.opened.append(folder)

    def edit_file(self, source):
        self.edited.append(source)


def synthetic_export(folder):
    folder = folder / 'Example export'
    folder.mkdir()
    (folder / 'webcfg_dbase.xml').write_text('''<?xml version="1.0" encoding="UTF-8"?>
<DB>
  <Tbl name="DeviceInfo">
    <Row No="0">
      <DM name="ModelName" val="F6600P" />
      <DM name="Manufacturer" val="ZTE" />
    </Row>
  </Tbl>
  <Tbl name="LAN">
    <Row No="0">
      <DM name="IPAddress" val="192.168.1.1" />
      <DM name="SubnetMask" val="255.255.255.0" />
    </Row>
  </Tbl>
</DB>
''', encoding='utf-8')
    (folder / 'webcfg_creds.txt').write_text('=== Accounts ===\nSynthetic account: example\n'
                                           '=== GPON ===\nGPON Serial Number: ZTEGFEDCBA98\n', encoding='utf-8')
    (folder / 'telnet_show2.txt').write_text('Synthetic device information\n', encoding='utf-8')
    (folder / 'telnet_dbase.xml').write_text('<DB/>\n', encoding='utf-8')
    return folder


def capture(page, label, directory, log_preview):
    file = directory / (label + '.png')
    page.screenshot(path=file, animations='disabled')
    if log_preview and label in ('empty', 'connect', 'workspace'):
        data = base64.b64encode(file.read_bytes()).decode('ascii')
        for seq, start in enumerate(range(0, len(data), 1800)):
            print(f'PREVIEW {label} {seq:04d} {data[start:start+1800]}', flush=True)


def browser_path(explicit):
    return explicit or os.environ.get('CHROMIUM_PATH') or shutil.which('google-chrome') or None


def configure_page(page, bridge):
    external, errors = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda msg: print('Browser console:', msg.text, flush=True) if msg.type == 'error' else None)

    def handle_route(route):
        if route.request.url.startswith(('http://', 'https://')):
            external.append(route.request.url)
            route.abort()
        else:
            route.continue_()

    page.route('**/*', handle_route)
    methods = set(API)

    def invoke(method, args):
        if method not in methods:
            raise ValueError(f'Unexpected UI bridge method: {method}')
        if method == 'connect':
            raise ValueError('The smoke test never contacts a router')
        return getattr(bridge, method)(*args)

    page.expose_function('__testBridge', invoke)
    page.add_init_script('''
        window.pywebview = {api: {}};
        for (const method of %s) {
            window.pywebview.api[method] = (...args) => window.__testBridge(method, args);
        }
    ''' % repr(list(API)))
    # Same in-memory document (including its restrictive CSP) as the real host.
    payload = base64.b64encode(assemble_html().encode('utf-8')).decode('ascii')
    page.goto('data:text/html;charset=utf-8;base64,' + payload)
    page.evaluate("window.dispatchEvent(new Event('pywebviewready'))")
    return external, errors


def check_no_horizontal_scroll(page):
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'Horizontal page overflow'
    overflow = page.evaluate("""() => [...document.querySelectorAll(
        '.source-grid,.workspace-heading,.file-heading,.preview-toolbar,.statusbar')].filter(node =>
        node.getClientRects().length && node.clientWidth > 0 && node.scrollWidth > node.clientWidth + 2
    ).map(node => node.className)""")
    assert not overflow, f'Horizontal overflow in control surfaces: {overflow}'


def run(page, directory, platform, bridge, log_preview):
    external, errors = configure_page(page, bridge)
    page.wait_for_function("window.__zteReady === true")
    home = page.locator('#home-view')
    expect(home).to_be_visible()
    check_no_horizontal_scroll(page)
    capture(page, 'empty', directory, log_preview)

    home.locator('[data-action=connect]').click()
    router = page.locator('#router-dialog')
    expect(router).to_be_visible()
    expect(router.locator('[name=host]')).to_have_value('192.168.1.1')
    expect(router.locator('[name=scope][value=full]')).to_be_checked()
    expect(router.locator('[name=report]')).to_be_checked()
    # Native title bar lowers the available WebView viewport. The default router
    # form must still fit, without the advanced options row disappearing under
    # the fixed submit/cancel footer.
    page.set_viewport_size({'width': START_SIZE[0] - 16, 'height': START_SIZE[1] - 40})
    advanced = router.locator('#advanced-options summary')
    expect(advanced).to_be_visible()
    assert advanced.evaluate('element => element.getBoundingClientRect().bottom <= element.closest(".dialog-body").getBoundingClientRect().bottom'), 'Default router form has clipped options'
    capture(page, 'connect', directory, log_preview)
    page.set_viewport_size({'width': START_SIZE[0], 'height': START_SIZE[1]})
    router.locator('[name=scope][value=web]').check()
    expect(router.locator('[name=scope][value=web]')).to_be_checked()
    router.locator('[name=password]').fill('synthetic-unsubmitted-password')
    router.get_by_role('button', name='Cancel', exact=True).click()
    expect(router).to_be_hidden()
    expect(router.locator('[name=password]')).to_have_value('')

    home.locator('[data-action=browse-folder]').click()
    workspace = page.locator('#workspace-view')
    expect(workspace).to_be_visible()
    page.set_viewport_size({'width': WORKSPACE_SIZE[0], 'height': WORKSPACE_SIZE[1]})
    expect(page.locator('#result-list button')).to_have_count(4)
    expect(page.locator('#preview-panel')).to_be_hidden()
    page.locator('#reveal-preview').click()
    expect(page.locator('#preview-text')).to_contain_text('F6600P')
    capture(page, 'workspace', directory, log_preview)
    page.locator('#find-input').fill('DM')
    expect(page.locator('#find-count')).not_to_have_text('')
    page.locator('#find-next').click()
    page.locator('#result-list').get_by_role('button', name='Account credentials', exact=False).click()
    expect(page.locator('#preview-panel')).to_be_hidden()
    expect(page.locator('#preview-text')).to_have_text('')
    page.locator('#reveal-preview').click()
    expect(page.locator('#preview-text')).to_contain_text('Synthetic account')
    expect(page.locator('#report-sections')).to_be_visible()

    # Verify the compact view doesn't overflow horizontally, and capture a
    # screenshot after showing results instead of constructing a mock image.
    page.set_viewport_size({'width': MIN_SIZE[0], 'height': MIN_SIZE[1]})
    check_no_horizontal_scroll(page)
    capture(page, 'compact', directory, log_preview)
    page.set_viewport_size({'width': WORKSPACE_SIZE[0], 'height': WORKSPACE_SIZE[1]})

    page.locator('#result-list').get_by_role('button', name='WEB configuration', exact=False).click()
    page.locator('#edit-xml').click()
    edit = page.locator('#edit-dialog')
    expect(edit).to_be_visible()
    edit.get_by_role('button', name='Cancel', exact=True).click()
    expect(edit).to_be_hidden()
    assert platform.edited == [], 'Editing ran despite cancellation'

    page.locator('#build-backup').click()
    rebuild = page.locator('#rebuild-dialog')
    expect(rebuild).to_be_visible()
    expect(rebuild.locator('[name=serial]')).to_have_value('ZTEGFEDCBA98')
    capture(page, 'rebuild', directory, log_preview)
    rebuild.locator('[name=password]').fill('synthetic-smoke-password')
    rebuild.locator('[name=confirmation]').fill('synthetic-smoke-password')
    rebuild.get_by_role('button', name='Build backup', exact=True).click()
    expect(rebuild).to_be_hidden()
    expect(page.locator('#file-heading')).to_contain_text('webcfg_dbase_repacked.cfg')
    backup = platform.folder / 'webcfg_dbase_repacked.cfg'
    assert backup.is_file(), 'Rebuild did not create an output file'
    platform.file = backup
    page.locator('#new-source').click()
    page.locator('#source-menu [data-action=browse-file]').click()
    unpack = page.locator('#unpack-dialog')
    expect(unpack).to_be_visible()
    expect(unpack.locator('#unpack-name')).to_contain_text(backup.name)
    unpack.locator('[name=password]').fill('synthetic-smoke-password')
    unpack.get_by_role('button', name='Decrypt backup', exact=True).click()
    expect(unpack).to_be_hidden()
    expect(page.locator('#selected-label')).to_have_text('WEB configuration')
    # Look at the bridge result too: actual data went through local packing
    # and decryption and did not touch the exported original.
    state = bridge.state()
    restored = Path(state['folder']) / 'webcfg_dbase.xml'
    assert restored != platform.folder / restored.name
    assert restored.read_bytes() == (platform.folder / restored.name).read_bytes()
    return external, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--browser', help='Path to Chromium or Google Chrome; defaults to installed Playwright Chromium')
    parser.add_argument('--log-preview', action='store_true')
    args = parser.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='web-workbench-demo-') as directory:
        folder = synthetic_export(Path(directory).resolve())
        platform = SyntheticPlatform(folder)
        bridge = WebBridge(platform)
        with sync_playwright() as playwright:
            options = {'headless': True}
            browser = browser_path(args.browser)
            if browser:
                options['executable_path'] = browser
            launched = playwright.chromium.launch(**options)
            context = launched.new_context(viewport={'width': START_SIZE[0], 'height': START_SIZE[1]}, device_scale_factor=1)
            page = context.new_page()
            page.set_default_timeout(10000)
            try:
                external, errors = run(page, args.destination, platform, bridge, args.log_preview)
                assert not external, f'Unexpected external requests: {external}'
                assert not errors, f'Frontend JavaScript errors: {errors}'
                print('Frontend smoke passed; no external resources requested.', flush=True)
            except Exception:
                try:
                    page.screenshot(path=args.destination / 'failure.png', animations='disabled')
                except Exception:
                    pass
                raise
            finally:
                context.close()
                launched.close()
                bridge._request_close()


if __name__ == '__main__':
    main()
