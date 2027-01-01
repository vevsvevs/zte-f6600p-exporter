# Modern desktop workbench

The app is a configuration workbench, not a series of console prompts. The system WebView2 runtime renders the app's local HTML/CSS/JavaScript inside a native Windows window. All operations remain in Python: the app neither ships Chromium/Qt nor runs an HTTP server for the UI. The host embeds the local style and script in its HTML document, disables external resources and navigation, and exposes only the listed workbench operations through pywebview. It runs with private browser storage and does not request external web resources.

The initial launcher grows into a file workspace only when a configuration is available. The same workspace stays visible while users change the source or perform a contextual operation.

## Source-oriented workflow

1. **Connect to router.** Choose the target device, provide the WEB username and password from its label or the administrator login, and confirm the requested scope. The existing full WEB/Telnet export is the default. WEB-only is also available. Successful and partial results open the same workspace.
2. **Open backup.** Inspect the local file's bytes to identify the format. Encrypted WEB or native backups prompt for their required input; an XML file opens directly, rather than automatically entering packing mode. No network request is made.
3. **Open export folder.** Browse a previous export. Task buttons follow the selected XML/report/backup; viewing does not mutate files. Editing preserves a copy and launches a local text editor. Rebuilding validates the XML and writes a new backup beside it or in a selected folder. Restore remains a manual action in the router's WEB interface.

## Responsibilities

- `zte_web_gui.py`: native WebView2 window, native file/folder choosers, startup and cleanup, embedded UI assets.
- `webui/`: offline HTML, CSS and JavaScript rendering the workspace and contextual forms.
- `zte_webbridge.py`: allowlisted local capability interface; opaque file IDs, path admission, worker lifecycle, validation and workflow orchestration. The renderer cannot arbitrarily read files or launch commands.
- `zte_desktop_core.py`: common desktop validation, worker mailbox and local workspace helpers, independent of the UI toolkit.
- `zte_gui.py`, `zte_dialogs.py`, `zte_viewer.py`: optional previous Tkinter renderer. Not included in the modern Windows package.
- `zte_workflows.py`: existing GUI-independent workflows, error and cancellation boundaries; no GUI imports.
- `zte_files.py`, `zte_backup.py`, `zte_report.py`: detection, XML/backup formats, report and export files.
- `zte_web.py`, `zte_http.py`: WEB protocol and local-address transport policy.
- `zte_f6600p_export.py`: original console entry point and the existing device-specific Telnet transport. Untouched by the desktop redesign.

Only one background operation runs at a time; it reports progress and any interactive Telnet prompt through a thread-safe mailbox. A job that has already saved output can return its result with a warning. Neither worker cancellation nor window closure forcibly terminates an active router operation before its cleanup has run.

## Tests and packaging

Run `python -m unittest discover -v` after installing dependencies. Tests are offline and use synthetic configuration files or mocked transports. The legacy Tk tests need a display (Xvfb on Linux). The modern bridge requires no GUI toolkit to test.

The CI also drives the actual frontend with its real local bridge under Chromium and synthetic file picker/editor adapters, checking an offline rebuild and decrypt cycle. It captures the actual rendered frontend. On Windows, CI packages only the modern host, bridge, application dependencies and local frontend assets, not Tkinter, Qt or WebView2 Runtime. It then starts the packed EXE with WebView2, checks that the JavaScript bridge responds and a synthetic workspace loads, and closes it. The fixture does not connect to a physical router.
