# ZTE F6600P Configuration Exporter

Export the configuration of your ZTE ZXHN F6600P, open a saved backup offline, or rebuild a WEB backup after editing its XML. The WEB format was tested for export and restore on **Vodafone Spain firmware V9.1.10P5N20 (V14)**. Other firmware may differ.

## Getting started

On Windows x64, choose the desktop app **`ZTE-F6600P-GUI.exe`** or the console app **`ZTE-F6600P-Export.exe`**. Both run without Python. Windows may warn about unsigned applications.

Find builds under [Actions](https://github.com/vevsvevs/zte-f6600p-exporter/actions/workflows/release.yml) or [Releases](../../releases). Older releases may contain only the original console app. To run this branch from source, see [Development](#development).

![The desktop app showing the WEB export form](docs/gui.png)

Use the app only on equipment you own or administer. Keep the output in a private folder. Even without a separate report, the XML can contain passwords and subscriber information.

## Export from the router

Connect to a trusted local network. In the desktop app, select **Router**, fill in the form, choose a destination and click **Export configuration**. In the console, run the program without arguments.

```text
.\ZTE-F6600P-Export.exe
```

Enter the router’s private IPv4 address and the WEB username and password printed on the router label, or your current login if you changed them. The defaults are `192.168.1.1` and `user`. The router uses HTTP. The app rejects redirects and ignores system proxy settings.

**Changes from the original console app**

- The export uses the account you enter. The app no longer signs in again using a password from the downloaded XML. The available settings depend on that account’s permissions.
- To create a separate plain-text credentials report, select the checkbox or use `--report`.
- Telnet runs only when requested in the console with `--telnet`. Ordinary WEB exports leave it untouched.

```text
.\ZTE-F6600P-Export.exe --report
.\ZTE-F6600P-Export.exe --telnet --report
```

The app creates a new `zte_export_...` folder. Console exports go into the current directory unless you specify an existing folder with `-o`.

| File | When it is saved |
| --- | --- |
| `webcfg_dbase.xml` | On a successful WEB export or offline WEB decryption. Use this file when rebuilding a backup. |
| `webcfg_creds.txt` | When requested. Can include administrator, Wi-Fi, PPPoE and SIP details. |
| `telnet_show2.txt` | After a successful `setmac show2` read. Lists internal parameters including `VENDORID`, `GPONSN`, `GPONPWD` and `MAC1`. |
| `telnet_dbase.xml` | After reading and decrypting the internal database or opening a native Type 6 file. It normally matches the WEB configuration apart from a minor table header difference. |

### Optional Telnet collection

Telnet transmits data without transport encryption. When a service is already running, the console asks for its login and disconnects without changing the service. When the router refuses the connection, temporary access requires an administrator WEB login and a separate confirmation. A timeout does not trigger activation.

The app requests closure of temporary access during cleanup, including after an interruption. Verify that access is disabled when you finish, especially if cleanup fails. The app no longer writes a separate Telnet login file. If collection fails, the WEB files remain available.

## Open a backup offline

In **Open backup**, select a WEB backup, enter the backup password and choose an output folder. The console detects the input format.

```text
.\ZTE-F6600P-Export.exe .\configurationBackup.cfg
.\ZTE-F6600P-Export.exe .\configurationBackup.cfg --report -o .\exports
```

For a **native Type 6 database**, use the console. Pass the file and enter the router’s GPON serial and MAC1 when prompted.

## Rebuild a WEB backup

> **Warning.** Restoring a modified configuration can interrupt Internet or voice service or lock you out. Save a known-good backup and its password and make sure you can recover access before restoring.

1. Save a copy of the target router’s `webcfg_dbase.xml`. Edit the original in its export folder, keeping the XML encoding.
2. Select **Rebuild backup** and choose the edited XML. In the console, pass either the XML file or its export folder.
3. Choose a new backup password and confirm the GPON serial. The app suggests the serial from a nearby `telnet_show2.txt` when available. Otherwise, enter the full serial, for example `ZTEG12345678`.

```text
.\ZTE-F6600P-Export.exe .\export-directory\webcfg_dbase.xml
.\ZTE-F6600P-Export.exe .\export-directory
```

The app checks the XML syntax and `DB` root, then reopens the generated backup in memory and compares the XML with your input before saving. It does not validate individual router settings. The default destination is a new `*_repacked.cfg` beside the XML. Choose a different folder or use `-o` to change it. Existing files are never overwritten.

To apply the backup, use the router’s WEB restore page and the password you chose.

## Development

Use Python 3.11 or later and run these commands from the repository directory. The GUI dependencies include the console requirements.

```bash
python -m pip install -r requirements-gui.txt
python zte_gui.py
```

For the console alone, install `requirements.txt`. Replace `.\ZTE-F6600P-Export.exe` in the examples with `python zte_f6600p_export.py`.

```bash
python -m pip install -r requirements.txt
python zte_f6600p_export.py --help
python -m unittest discover -v
```

Tests use synthetic data and simulated router responses. GUI tests run offscreen when PyQt5 is installed. Console exit codes are `0` for success, `1` for a failed operation, `2` for a partial result or invalid command line, and `130` for interruption.

## Affiliation

This is an independent, unofficial project. ZTE and Vodafone are unaffiliated with the project and provide no endorsement or support. Product and brand names identify the router and firmware.

## Credits, AI disclosure, and license

The source code and this documentation were **generated with assistance from OpenAI ChatGPT**, under the direction of the project maintainer. Core features were tested on the ZTE F6600P described above; other configurations have not been fully validated.

Factory Mode / Telnet functionality is adapted from the work of [langit7/zte-modem-tools-gui](https://github.com/langit7/zte-modem-tools-gui), [langit7/zte_modem_tools](https://github.com/langit7/zte_modem_tools), and [douniwan5788/zte_modem_tools](https://github.com/douniwan5788/zte_modem_tools). Thanks to their contributors.

The WEB packer uses the ZTE container and compression conventions documented by [mkst/zte-config-utility](https://github.com/mkst/zte-config-utility).

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0-only)**. See [LICENSE](LICENSE).
