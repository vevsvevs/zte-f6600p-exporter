# ZTE F6600P Configuration Exporter

Export and inspect your router's configuration, decrypt a saved backup offline, or rebuild a WEB backup from edited XML. Export and restore of rebuilt WEB backups were tested on the **ZTE ZXHN F6600P with Vodafone Spain firmware V9.1.10P5N20 (V14)**. Compatibility with other firmware versions and router models may vary.

## Which app should I use?

| Application | Scope |
| --- | --- |
| **Configuration Exporter** · desktop | A lightweight workspace for router export, offline backups and configuration inspection. |
| **Configuration Exporter** · console | The unchanged original command-line workflow for terminal and scripted use. |

## Desktop workbench

The lightweight desktop application is a single window for working with a router or local configuration. It uses Python's standard **Tkinter/ttk**, with no Qt dependency. Download the Windows x64 artifact from the [desktop workflow](https://github.com/vevsvevs/zte-f6600p-exporter/actions/workflows/desktop.yml), or launch it from an installation of Python 3.11+ with Tk:

```bash
python -m pip install -r requirements-gui.txt
python zte_gui.py
```

The launcher starts at 560×280 and expands into a 790×548 workspace when a configuration is opened.

![Workbench with a synthetic export, captured using Tk on Linux](docs/gui.png)

See also the [compact launcher](docs/gui-launcher.png) and the [connection dialog](docs/gui-connect.png). All screenshots use synthetic data.

Start with the three source actions:

- **Connect to router** — enter the WEB login printed on the router label (or the administrator login). The default complete export follows the same automatic administrator and Telnet workflow as the console, after confirming you have permission to administer the device. You can choose WEB-only, report generation, output folder and whether to leave Telnet enabled.
- **Open file** — select an encrypted WEB backup, native Type 6 database or XML. The format is detected; encrypted files prompt only for the required password or device identity. XML opens directly in the workspace.
- **Open folder** — return to an existing export without connecting to a router again.

Results have descriptive names and show the actual file name, with read-only text preview, search and report navigation. Files may contain sensitive data; reveal the contents when you want to inspect them. Open the export folder in the file manager, or edit and rebuild the selected WEB XML directly from its context actions. Before launching the editor, the application creates a byte-exact copy and edits the original. A rebuilt backup is checked and saved as a new `.cfg`, not uploaded to the router. Restore using the router's own WEB interface.

The report is enabled by default for complete exports and optional in either scope. Telnet closure is requested by default; a successful close request is not independent confirmation that the port has closed. If administrator export or Telnet collection cannot complete, the available WEB export is preserved with a warning. A background operation shows its progress without blocking the window and is allowed to perform session cleanup when cancelled.

See [desktop architecture](docs/desktop-architecture.md) for module responsibilities. Run the offline suite with `python -m unittest discover -v` after installing the requirements. The desktop tests require a graphical display (on Linux, Xvfb works); no tests connect to a real router. The CI builds a standalone Windows GUI executable and tests its startup.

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

## Responsible use and affiliation

Use the tool only on equipment you own or have permission to administer. Keep decrypted exports, credentials reports, and Telnet files private. They can contain passwords and subscriber or device information.

This is an independent, unofficial project. ZTE and Vodafone are unaffiliated with the project and provide no endorsement or support for it. Product and brand names are used to identify the router and firmware.

## Credits, AI disclosure, and license

The source code and this documentation were **generated with assistance from OpenAI ChatGPT**, under the direction of the project maintainer. Core features were tested on the ZTE F6600P described above; other configurations have not been fully validated.

Factory Mode / Telnet functionality is adapted from the work of [langit7/zte-modem-tools-gui](https://github.com/langit7/zte-modem-tools-gui), [langit7/zte_modem_tools](https://github.com/langit7/zte_modem_tools), and [douniwan5788/zte_modem_tools](https://github.com/douniwan5788/zte_modem_tools). Thanks to their contributors.

The WEB packer uses the ZTE container and compression conventions documented by [mkst/zte-config-utility](https://github.com/mkst/zte-config-utility).

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0-only)**. See [LICENSE](LICENSE).
