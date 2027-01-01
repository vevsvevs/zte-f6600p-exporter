# ZTE F6600P Configuration Exporter

Export and inspect your router's configuration, decrypt a saved backup offline, or rebuild a WEB backup from edited XML. Export and restore of rebuilt WEB backups were tested on the **ZTE ZXHN F6600P with Vodafone Spain firmware V9.1.10P5N20 (V14)**. Compatibility with other firmware versions and router models may vary.

## Which app should I use?

| Application | Scope |
| --- | --- |
| **Configuration Exporter** · desktop | Guided router export, local backup extraction/rebuilding, and a workspace for inspecting previous exports. |
| **Configuration Exporter** · console | The unchanged original command-line workflow for terminal and scripted use. |

## Console: getting started

Download **`ZTE-F6600P-Export.exe`** for Windows x64 and open a terminal in the download folder. The executable runs without a Python installation. Windows SmartScreen may show a warning because the executable is unsigned. [Releases](../../releases/latest)

To run from source, use Python 3.11 or later.

```bash
python -m pip install -r requirements.txt
python zte_f6600p_export.py
```

For the Windows commands below, replace `.\ZTE-F6600P-Export.exe` with `python zte_f6600p_export.py` when running from source.

## Console: export from the router

Connect to the router's local network and run the tool without arguments.

```text
.\ZTE-F6600P-Export.exe
```

Enter the router's private IPv4 address and the web interface username and password printed on the router's label. Press Enter to accept `192.168.1.1` and `user` if they match your setup. The tool downloads and decrypts the WEB configuration, then tries to collect the internal configuration over Telnet. It uses an existing Telnet service if available and asks for its credentials. Otherwise, it attempts to open temporary Factory Telnet access.

The tool prints the path to the new `zte_export_...` folder in the working directory.

| File | Contents |
| --- | --- |
| `webcfg_dbase.xml` | Decrypted WEB configuration. Use this XML as the starting point for rebuilding a WEB backup. |
| `webcfg_creds.txt` | Readable credentials report, which can include administrator, Wi-Fi, PPPoE, and SIP details. |
| `telnet_show2.txt` | Output of `setmac show2`, which lists internal device parameters such as `VENDORID`, `GPONSN`, `GPONPWD`, and `MAC1`. |
| `telnet_dbase.xml` | Decrypted configuration database read over Telnet. It normally contains the same configuration as `webcfg_dbase.xml`, with a minor difference in a table header. |
| `telnet_creds.txt` | Connection details the tool can save if you keep Telnet open or the close request fails. |

If Telnet collection fails, you can still use the WEB files from a successful WEB export. By default, the tool requests closure of confirmed Telnet access. Check that access is disabled after you finish.

## Console: decrypt an existing backup offline

Pass the file to the tool. This mode works without a router connection.

```text
.\ZTE-F6600P-Export.exe .\configurationBackup.cfg
```

- **WEB backup**. Enter the backup password. The tool saves `webcfg_dbase.xml` and `webcfg_creds.txt` in a new `zte_export_...` folder.
- **Native Type 6 database**. Pass the database file and enter the router's GPON serial and MAC1, if available from its Telnet readout. The tool saves the decrypted database as `telnet_dbase.xml` in a new export folder.

## Console: rebuild a WEB backup

> **Warning.** Uploading a modified configuration can overwrite settings, interrupt Internet or voice service, or lock you out of the router. Before restoring, save a known-good backup and its password and make sure you have a recovery method. Restore at your own risk.

Save a backup copy of `webcfg_dbase.xml` from the target router, then edit the original file in the export folder, keeping its XML encoding. Pass either the edited XML file or the export folder.

```text
.\ZTE-F6600P-Export.exe .\export-directory\webcfg_dbase.xml
.\ZTE-F6600P-Export.exe .\export-directory
```

Choose a password for the new backup, then enter the router's GPON serial. Press Enter to accept the serial suggested from `telnet_show2.txt` in the same folder, if available. Otherwise, enter the full serial, for example `ZTEG12345678`.

The tool checks XML syntax and saves a new `*_repacked.cfg` beside the XML. It refuses to overwrite an existing backup. To apply the file, use the router's WEB restore page and the password you chose during packing.

## Desktop application

The desktop app is built around three workflows rather than console prompts. Download the Windows x64 artifact from the [desktop workflow](https://github.com/vevsvevs/zte-f6600p-exporter/actions/workflows/desktop.yml) for this branch, or run from source:

```bash
python -m pip install -r requirements-gui.txt
python zte_gui.py
```

![Desktop router export screen with no credentials entered](docs/gui.png)

### Router export

Connect to your router's local network. Choose the output folder (each export gets a new directory), then choose the scope:

- **Full export (default)** uses the WEB username and password printed on the router's label, just like the console exporter. After downloading the initial configuration, it uses the active administrator account from that same device's backup to obtain the full WEB configuration, then attempts to collect the internal device parameters and database over Telnet. If you enter an administrator account directly, the intermediate export is skipped. Confirm that you own or may administer the router before starting.
- **WEB export** returns only the configuration available to the WEB account you enter. It does not initiate a second login or open Telnet.

The credentials report is enabled by default for full export and optional in either scope; the administrative WEB export works regardless of that option. By default, the tool requests closure of confirmed Telnet access; you can explicitly keep it available instead. The app asks for existing Telnet credentials if needed. The close result indicates whether the request was accepted, not whether the listener has been independently verified as closed. If the administrator step cannot complete, the initial WEB export remains available with a warning. If Telnet collection fails, the successful full WEB export remains available.

### Local files

Choose a saved backup, native Type 6 database or edited WEB XML. The app detects the format and displays only the required fields. WEB backups need their backup password; native databases need the GPON serial and the device's MAC1. Both can be extracted without connecting to a router. Edited WEB XML is packed with the new backup password and target GPON serial, suggested from an adjacent `telnet_show2.txt` or WEB report when available. It is validated and the generated backup is decrypted again to check it before saving. Existing backups are not overwritten.

### Workspace

Inspect the output of the last operation or open an existing export folder. Select a configuration or report file to inspect its contents; these may disclose credentials or device identifiers, so contents are not displayed until requested. Search and copy the information you need. For XML changes, preserve a backup copy, edit the original outside the app, then start a rebuild from the workspace. The resulting `.cfg` can be restored using the router's own WEB restore page; the desktop app never uploads a configuration or reboots the router.

The desktop operations are independent of the original console prompts. The app performs network and file-processing work in a background worker; a partial export and any cleanup warnings remain accessible. The desktop app keeps the existing output filenames and container formats, and the original console application and release workflow are unchanged.

See [desktop architecture](docs/desktop-architecture.md) for the module boundaries and workflow design. Run the offline test suite with `python -m unittest discover -v` after installing the GUI requirements. The tests use synthetic files and mocked router operations; they never connect to a real router. The desktop workflow runs the tests on Linux and Windows and builds a standalone Windows GUI executable.

## Responsible use and affiliation

Use the tool only on equipment you own or have permission to administer. Keep decrypted exports, credentials reports, and Telnet files private. They can contain passwords and subscriber or device information.

This is an independent, unofficial project. ZTE and Vodafone are unaffiliated with the project and provide no endorsement or support for it. Product and brand names are used to identify the router and firmware.

## Credits, AI disclosure, and license

The source code and this documentation were **generated with assistance from OpenAI ChatGPT**, under the direction of the project maintainer. Core features were tested on the ZTE F6600P described above; other configurations have not been fully validated.

Factory Mode / Telnet functionality is adapted from the work of [langit7/zte-modem-tools-gui](https://github.com/langit7/zte-modem-tools-gui), [langit7/zte_modem_tools](https://github.com/langit7/zte_modem_tools), and [douniwan5788/zte_modem_tools](https://github.com/douniwan5788/zte_modem_tools). Thanks to their contributors.

The WEB packer uses the ZTE container and compression conventions documented by [mkst/zte-config-utility](https://github.com/mkst/zte-config-utility).

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0-only)**. See [LICENSE](LICENSE).
