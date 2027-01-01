# Desktop application: workflow boundaries

The desktop application is a companion to the original console exporter, not a terminal embedded in a window. It does not read console input or redirect global standard streams.

## User workflows

1. **Router export.** A user supplies the target private IPv4 address, WEB credentials and the output location. Full export is the default, explicitly authorized operation: it follows the existing console workflow for the same router, uses the initial WEB backup if administrator sign-in is needed, then exports the full configuration and uses the original device-specific Telnet transport. Only the same explicitly selected address is used for the second authentication; the recovered credential is passed in memory to the existing full-export workflow. Current-account mode is read-only and never initiates a second login or opens Telnet. WEB files remain available if a subsequent stage fails; a report is optional in either scope.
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
