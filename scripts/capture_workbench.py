"""Capture the real workbench using synthetic data on a virtual display.

Developer-only utility; requires Pillow in addition to the desktop dependencies.
No router is accessed and no local configuration is used.
"""
from __future__ import annotations

import argparse
import base64
import sys
import tempfile
import time
from pathlib import Path

from PIL import ImageGrab

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zte_gui import Window
from zte_dialogs import RouterDialog


def capture(window, label, destination, log_preview):
    window.update_idletasks()
    window.update()
    time.sleep(0.15)
    x, y = window.winfo_rootx(), window.winfo_rooty()
    image = ImageGrab.grab(bbox=(x, y, x + window.winfo_width(), y + window.winfo_height()))
    file = destination / (label + '.png')
    image.quantize(colors=128).save(file, optimize=True)
    if log_preview:
        data = base64.b64encode(file.read_bytes()).decode('ascii')
        for seq, start in enumerate(range(0, len(data), 1800)):
            print(f'PREVIEW {label} {seq:04d} {data[start:start+1800]}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--log-preview', action='store_true')
    args = parser.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='workbench-demo-') as temp:
        folder = Path(temp) / 'Example export'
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
        (folder / 'webcfg_creds.txt').write_text('=== Accounts ===\nExample only\n', encoding='utf-8')
        (folder / 'telnet_show2.txt').write_text('Synthetic device information\n', encoding='utf-8')
        (folder / 'telnet_dbase.xml').write_text('<DB/>\n', encoding='utf-8')
        root = Window()
        root.geometry('790x548+100+100')
        root.update()
        try:
            capture(root, 'empty', args.destination, args.log_preview)
            dialog = RouterDialog(root, Path('/home/user/Documents'))
            dialog._center()
            dialog.deiconify()
            dialog.lift()
            capture(dialog, 'connect', args.destination, args.log_preview)
            dialog.destroy()
            root.open_workspace(folder)
            root.update()
            root.workspace._toggle_preview()
            capture(root, 'workspace', args.destination, args.log_preview)
        finally:
            root.destroy()


if __name__ == '__main__':
    main()
