# Desktop application: workflow boundaries

The desktop application is a companion to the original console exporter, not a terminal embedded in a window. It does not read console input or redirect global standard streams.

## User workflows

1. **Router export.** A user supplies the target private IPv4 address, WEB credentials and the output location. The current-account mode is read-only and never opens Telnet. Full export is a separate, explicitly authorized operation that requires administrator credentials; it uses the original device-specific Telnet transport and leaves WEB files intact if subsequent collection fails.
2. **Local files.** Identify the file format from bytes, not the extension alone. WEB extraction, native database extraction, and WEB XML rebuilding share the bounded input and exclusive output helpers. The relevant credentials, GPON identity or restore password are requested only for the chosen operation. This path does not contact a router.
3. **Workspace.** Display the actual files in the result directory or a previously selected export. Keep the content hidden until the user asks to inspect it. The original XML can be edited with an external editor and passed back to the rebuild workflow; packing does not upload the output.

## Module responsibilities

- `zte_gui.py`: Qt forms, selection, progress, prompts, and background worker lifecycle.
- `zte_viewer.py`: read-only previews, export navigation and rebuild handoff.
- `zte_workflows.py`: GUI-independent workflow orchestration, cancellation boundaries, result paths and warnings.
- `zte_files.py`, `zte_backup.py`, `zte_report.py`: file format detection, bounded XML processing, encryption/decryption, report and export file handling.
- `zte_web.py`, `zte_http.py`: WEB protocol and explicit local-only HTTP policy.
- `zte_f6600p_export.py`: original console entry point and existing device-specific Telnet protocol; its command line remains unchanged.

The `Result` object points to output already saved and has a warning field for partial success. An error before saving an output is distinct from a later warning. All Qt state and prompts are managed on the UI thread, not by the network worker. Closing the window must not terminate an active worker before the existing session cleanup can complete.

## Verification

Offline tests cover file round trips with synthetic XML, compatibility with existing console-produced WEB backups, workflow dispatch, failure and cancellation behavior, and headless GUI interactions. The Windows build workflow additionally starts and closes the packaged executable. Physical router behavior and other firmware versions need hardware testing, which the mocked tests do not replace.
