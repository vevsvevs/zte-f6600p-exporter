# SPDX-License-Identifier: AGPL-3.0-only
"""Application workflows shared by desktop screens, independent of Qt or stdin.

The original console entry point remains unchanged. This module reuses the
existing protocol client for explicitly authorized administrator operations,
with the desktop's bounded transport and file handling. It never uses a
password discovered in exported XML to authenticate another account.
"""
from __future__ import annotations

import socket
from pathlib import Path

from zte_backup import decrypt_native
from zte_files import (
    CancelledError, Result, ensure_active, read_input, readout_hint,
    readout_identity, rebuild, safe_write, save_xml, serial_hint, unpack_web,
)
from zte_http import RouterSession, private_ipv4
from zte_web import export_web
from zte_f6600p_export import (
    FactoryTelnet, TelnetShell, probe_existing_telnet, route_interface,
    telnet_readout,
)


class _FactorySession(FactoryTelnet):
    """Use the established factory wire protocol with the hardened HTTP policy."""

    def __init__(self, address: str, password: str, mac: bytes):
        super().__init__(private_ipv4(address), 'admin', password, mac)
        headers = self.http.headers.copy()
        self.http.close()
        self.http = RouterSession()
        self.http.headers.update(headers)
        # Legacy headers include requests' default compression negotiation.
        self.http.headers['Accept-Encoding'] = 'identity'


def native_identity_hint(directory: Path) -> tuple[str, str]:
    """Suggest identity fields from an adjacent local Telnet readout."""
    return readout_identity(readout_hint(Path(directory)))


def open_backup(source: Path, password: str, parent: Path, *, serial: str = '',
                mac: str = '', report: bool = True, progress=lambda _: None) -> Result:
    """Decrypt either recognized backup format offline, without router access."""
    _, kind, data = read_input(Path(source))
    parent = Path(parent)
    if kind == 'web':
        progress('Decrypting and validating the WEB backup…')
        result = unpack_web(data, password, parent, report)
    elif kind == 'native':
        progress('Decrypting and validating the native database…')
        xml = decrypt_native(data, serial, mac)
        progress('Saving the native XML…')
        result = Result(save_xml(parent, 'telnet_dbase.xml', xml))
    else:
        raise ValueError('This is an XML configuration. Use Create WEB backup instead.')
    return result


def rebuild_backup(source: Path, password: str, serial: str, destination: Path | None = None,
                   progress=lambda _: None) -> Result:
    """Build and verify a WEB backup from the selected XML or export folder."""
    path, kind, data = read_input(Path(source))
    if kind != 'xml':
        raise ValueError('Select an XML configuration or its export folder.')
    progress('Validating XML and building the WEB backup…')
    result = rebuild(path, data, password, serial or serial_hint(path.parent),
                     Path(destination) if destination is not None else None)
    progress('WEB backup verified and saved.')
    return result


def _save_telnet_credentials(out: Path, address: str, credentials: tuple[str, str],
                             warnings: list[str], progress) -> None:
    # These details belong only in the explicitly requested local export.
    try:
        username, password = credentials
        safe_write(out / 'telnet_creds.txt', (
            f'Host: {address}\nPort: 23\nUsername: {username}\nPassword: {password}\n'
        ).encode('utf-8'))
    except (OSError, UnicodeError):
        warnings.append('Could not save Telnet connection details.')
    else:
        progress('Saved Telnet connection details to telnet_creds.txt.')


def _close_telnet(address: str, admin_password: str, out: Path,
                  credentials: tuple[str, str], warnings: list[str], progress) -> None:
    progress('Requesting Telnet closure…')
    closer = None
    try:
        _, mac = route_interface(address)
        closer = _FactorySession(address, admin_password, mac)
        closer.request_close()
    except Exception:
        warnings.append('Telnet close request failed. Check the service on the router.')
        _save_telnet_credentials(out, address, credentials, warnings, progress)
    else:
        # Acknowledgement is not proof that TCP/23 actually stopped listening.
        progress('Telnet close request accepted; actual service state is not verified.')
    finally:
        if closer is not None:
            try:
                closer.http.close()
            except Exception:
                warnings.append('Could not release the factory HTTP session normally.')


def _connect_shell(address: str, credentials: tuple[str, str], connection=None):
    """Keep local socket ownership until the established client takes over."""
    if connection is None:
        connection = socket.create_connection((address, 23), timeout=8)
    try:
        return TelnetShell(address, *credentials, existing_socket=connection)
    except BaseException:
        # The client closes sockets on ordinary authentication errors. This
        # also covers errors before its authentication block, e.g. settimeout.
        try:
            connection.close()
        except Exception:
            pass
        raise


def _collect_telnet(address: str, admin_password: str, result: Result, *,
                    keep_telnet: bool, ask_telnet, progress, cancelled) -> Result:
    out = result.path
    warnings = [result.warning] if result.warning else []
    shell = factory = existing_socket = None
    credentials = None
    confirmed = False
    interrupted = False
    activation_attempted = False
    collection_attempted = False
    internal_text = ''
    try:
        ensure_active(cancelled)
        progress('Checking existing Telnet access…')
        collection_attempted = True
        state, existing_socket = probe_existing_telnet(address)
        ensure_active(cancelled)
        if state == 'open':
            progress('Existing Telnet listener found; waiting for its credentials…')
            # Never guess or replay credentials from the WEB configuration.
            credentials = ask_telnet() if ask_telnet is not None else None
            if credentials is None:
                raise CancelledError('Existing Telnet connection skipped.')
            if not all(credentials):
                raise ValueError('Both Telnet credentials are required')
            if any('\n' in value or '\r' in value or '\x00' in value for value in credentials):
                raise ValueError('Invalid Telnet credentials')
            ensure_active(cancelled)
            connection, existing_socket = existing_socket, None
            try:
                shell = _connect_shell(address, credentials, connection)
            except TimeoutError as exc:
                # Preserve the original single fallback for a listener with no
                # login prompt. Other login errors never cause new activation.
                if 'waiting for login prompt' not in str(exc):
                    raise
                credentials = None
                progress('No login prompt; trying the authorized temporary service once.')
            else:
                confirmed = True
        if shell is None:
            ensure_active(cancelled)
            progress('Opening temporary Telnet access through Factory Mode…')
            _, mac = route_interface(address)
            factory = _FactorySession(address, admin_password, mac)
            activation_attempted = True
            credentials = factory.open()
            confirmed = True
            ensure_active(cancelled)
            shell = _connect_shell(address, credentials)
        ensure_active(cancelled)
        progress('Reading internal device parameters and configuration…')
        internal_text, native = telnet_readout(shell)
        ensure_active(cancelled)
        if native is None:
            warnings.append('Internal database unavailable. See telnet_show2.txt for details.')
        else:
            ensure_active(cancelled)
            try:
                serial, mac = readout_identity(internal_text)
                xml = decrypt_native(native, serial, mac)
                safe_write(out / 'telnet_dbase.xml', xml)
            except (OSError, ValueError) as exc:
                warnings.append(f'The native database could not be saved ({type(exc).__name__}).')
            else:
                progress('Saved telnet_dbase.xml.')
    except CancelledError:
        interrupted = True
        warnings.append('Telnet collection stopped. The WEB export was saved.')
    except Exception as exc:
        # Do not expose protocol exceptions containing arbitrary device data.
        warnings.append(f'Telnet collection incomplete ({type(exc).__name__}). The WEB export was saved.')
        internal_text = internal_text or f'Telnet collection unavailable ({type(exc).__name__}).\n'
    finally:
        if shell is not None:
            try:
                shell.close()
            except Exception:
                warnings.append('Telnet connection could not be released normally.')
        if existing_socket is not None:
            try:
                existing_socket.close()
            except Exception:
                warnings.append('Telnet probe connection could not be released normally.')
        if collection_attempted:
            internal_text = internal_text or '[Telnet collection stopped before a readout was available.]\n'
            try:
                safe_write(out / 'telnet_show2.txt', internal_text.encode('utf-8'))
            except OSError:
                warnings.append('Could not save telnet_show2.txt.')
            else:
                progress('Saved telnet_show2.txt.')
        if factory is not None:
            try:
                factory.http.close()
            except Exception:
                warnings.append('Could not release the factory HTTP session normally.')
        if confirmed and credentials is not None:
            # Cancellation never leaves a newly activated listener open merely
            # because Keep Telnet was selected before the cancelled collection.
            if keep_telnet and not (interrupted or cancelled()):
                _save_telnet_credentials(out, address, credentials, warnings, progress)
                warnings.append('Telnet left open by request. Disable it after use.')
            else:
                _close_telnet(address, admin_password, out, credentials, warnings, progress)
        elif activation_attempted:
            warnings.append('Temporary Telnet activation was not confirmed. Check the router service.')
    return Result(out, '\n'.join(warnings))


def export_router(address: str, username: str, password: str, parent: Path, *,
                  full: bool = False, report: bool = True, keep_telnet: bool = False,
                  ask_telnet=None, progress=lambda _: None, cancelled=lambda: False,
                  ask_admin=None) -> Result:
    """Export the explicit WEB account, optionally including internal hardware data.

    Full is an explicit administrator action. A user who starts from a normal
    account can enter administrator credentials in a separate prompt; we never
    silently authenticate using an administrator password found in the export.
    The cancellation callback is checked between bounded, synchronous protocol
    operations. After the WEB export is saved, further failures return a partial
    Result so the desktop still offers access to the completed files.
    """
    address, username, parent = private_ipv4(address), username.strip(), Path(parent)
    if not parent.is_dir():
        raise ValueError('Choose an existing output folder')
    ensure_active(cancelled)
    if full:
        if username.lower() != 'admin':
            if ask_admin is None:
                raise ValueError('Full export requires explicit administrator credentials. Enter the admin password.')
            password = ask_admin()
            if password is None:
                raise CancelledError('Administrator login cancelled.')
        username = 'admin'
    if not username or not password:
        raise ValueError('Enter your WEB username and password')
    ensure_active(cancelled)
    result = export_web(address, username, password, parent, report,
                        require_admin=full, progress=progress, cancelled=cancelled)
    if not full:
        return result
    progress('WEB export saved.')
    return _collect_telnet(address, password, result, keep_telnet=keep_telnet,
                           ask_telnet=ask_telnet, progress=progress, cancelled=cancelled)
