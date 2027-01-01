# Lightweight desktop workbench

The app is a configuration workbench, not a series of console prompts. The initial compact launcher grows into a file workspace only when a configuration is available. The same workspace stays visible while users change the source or perform a contextual operation. Tkinter/ttk is supplied with Python; the Windows package does not need Qt or a separately installed Python interpreter.

## Source-oriented workflow

1. **Connect to router.** Choose the target device, provide the WEB login from its label or the administrator login, and confirm the requested scope. The existing full WEB/Telnet export is the default. WEB-only is also available. Successful and partial results open the same workspace.
2. **Open file.** Inspect the local file's bytes to identify the format. Encrypted WEB or native backups prompt for their required input; an XML file opens directly, rather than automatically entering packing mode. No network request is made.
3. **Open folder.** Browse a previous export. Task buttons follow the selected XML/report/backup; viewing does not mutate files. Editing preserves a byte-exact copy and launches a local text editor. Rebuilding validates the XML and writes a new backup beside it or in a selected folder. Restore remains a manual action in the router's WEB interface.

## Responsibilities

- `zte_gui.py`: small main window, source actions, worker lifecycle, progress and task handoff.
- `zte_dialogs.py`: contextual modal forms and their validation.
- `zte_viewer.py`: workspace navigation, bounded read-only previews, search, safe XML-copy/edit actions.
- `zte_workflows.py`: existing GUI-independent workflows, error and cancellation boundaries; no GUI imports.
- `zte_files.py`, `zte_backup.py`, `zte_report.py`: detection, XML/backup formats, report and export files.
- `zte_web.py`, `zte_http.py`: WEB protocol and local-address transport policy.
- `zte_f6600p_export.py`: original console entry point and the existing device-specific Telnet transport. Untouched by the desktop redesign.

Only one background operation runs at a time; it communicates progress and any interactive Telnet prompt back to the main thread. A job that has already saved output can return its result with a warning. Neither worker cancellation nor window closure forcibly terminates an active router operation before its cleanup has run.

The CI runs offline unit and GUI tests on Linux with a virtual display and on Windows, then builds and starts the standalone Windows executable. The mocked tests do not replace verification on the physical router.
