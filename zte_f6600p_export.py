#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""ZTE F6600P configuration export, WEB backup packing, and factory Telnet reader.
The script never reboots the router or changes its saved configuration.

Factory-mode protocol adaptation references:
https://github.com/langit7/zte-modem-tools-gui (AGPL-3.0)
https://github.com/langit7/zte_modem_tools
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import re
import secrets
import socket
import struct
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from zte_files import (
    SERIAL, Result, backup_path, decrypt_internal_config, read_input, rebuild,
    safe_write, serial_hint, show2_value, unpack_native, unpack_web,
)
from zte_http import RouterSession, private_ipv4
from zte_web import DEFAULT_PROFILE, WEB_PROFILES, export_web


def warn(message: str) -> None:
    print(f'! {message}', file=sys.stderr, flush=True)


def secret(prompt: str) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return input(prompt)


def extract_internal_identity(raw_telnet: str) -> tuple[str, str]:
    """Read the unaltered GPON serial and MAC1 from `setmac show2`."""
    vendor, sn, mac = (show2_value(raw_telnet, key) for key in ('VENDORID', 'GPONSN', 'MAC1'))
    if not sn or not mac:
        raise ValueError('setmac show2 did not return both GPONSN and MAC1')
    return (vendor + sn if vendor else sn), mac


# AES-192 key pools and factory protocol model adapted from
# langit7/zte-modem-tools-gui (AGPL-3.0), with credit above.
_KEY_POOLS = [
 bytes.fromhex('''
 7B 56 B0 F7 DA 0E 68 52 C8 19 F3 2B 84 90 79 E5 62 F8 EA D2
 64 93 87 DF 73 D7 FB CC AA FE 75 43 1C 29 DF 4C 52 2C 6E 7B
 45 3D 1F F1 DE BC 27 85 8A 45 91 BE 38 13 DE 67 32 08 54 11
 75 F4 D3 B4 A4 B3 12 86 67 23 99 4C 61 7F B1 D2 30 DF 47 F1
 76 93 A3 8C 95 D3 59 BF 87 8E F3 B3 E4 76 49 88'''),
 bytes.fromhex('''
 8C 23 65 D1 FC 32 45 37 11 28 71 63 07 20 69 14 73 E7 D4 53
 13 24 36 C2 B5 E1 FC CF 8A 9A 41 89 3C 49 CF 5C 72 8C 9E EB
 75 0D 3F D1 FE CC 57 65 7A 35 21 3E 68 53 7E 97 02 48 74 71
 95 34 53 84 B4 C3 E2 D6 27 3D E6 5D 72 9C BC 3D 03 FD 76 C1
 9C 25 A8 92 47 E4 18 0F 24 3F 4F 67 EC 97 F4 99'''),
 bytes.fromhex('''
 9C 33 75 D1 1C 42 45 37 18 48 91 73 17 45 79 44 43 D7 D5 73
 33 54 76 D2 C5 F1 2C 4F 7A BA 61 D9 5C 69 DF 8C D2 1C DE 3B
 35 2D 2F E1 DE 4C 77 F5 1A 65 D1 FE 18 43 8E A7 42 08 04 78
 D5 E4 F3 34 A4 D3 F2 36 47 6D 86 9D 42 65 13 42 DC 42 99 48
 DC 67 9F 9E DC 46 37 5F 84 9F 6F 76 CE 79 4F 49'''),
]


def route_interface(ip: str) -> tuple[str, bytes]:
    """Return the IPv4 source IP and MAC of precisely that local interface."""
    try:
        import psutil
    except ImportError:
        raise ValueError('Temporary Telnet requires psutil') from None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.connect((ip, 80))
        source = udp.getsockname()[0]
    matched = []
    for name, entries in psutil.net_if_addrs().items():
        ipv4 = any(e.family == socket.AF_INET and e.address == source for e in entries)
        if ipv4:
            candidates = [e.address for e in entries if e.family == psutil.AF_LINK]
            for candidate in candidates:
                mac = re.sub(r'[^0-9a-fA-F]', '', candidate)
                if len(mac) == 12:
                    matched.append((name, bytes.fromhex(mac)))
    if len(matched) != 1 or matched[0][1] == b'\0'*6:
        raise ValueError('Cannot uniquely identify the source interface MAC')
    return source, matched[0][1]


def proof_for_mac(method: int, bridge: bytes, mac: bytes) -> bytes:
    """Encode a single MAC proof, with no fallback/probing of other adapters."""
    if method == 2:
        backwards = {}
        for value in range(0x9e9):
            backwards.setdefault(pow(value, 0x4f7, 0x9e9) & 255, value)
        if any(b not in backwards for b in mac):
            raise ValueError('Unable to encode client MAC for factory method 2')
        result = bytearray(46)
        for i, byte in enumerate(mac):
            struct.pack_into('<I', result, i*4, backwards[byte])
        return bytes(result)
    if method == 3:
        if len(bridge) != 6:
            raise ValueError('Invalid factory method 3 bridge identifier')
        values = ([0, 1, 0, 9893] +
                  list(bridge+mac+mac+bytes.fromhex('00FF7246341100FF72463411')))
        return b''.join(struct.pack('<I', x) for x in values)
    raise ValueError(f'Unsupported factory method {method}')


def _aes_ecb(key: bytes, content: bytes, decrypt: bool = False) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    op = cipher.decryptor() if decrypt else cipher.encryptor()
    if not decrypt:
        content += b'\0' * (-len(content) % 16)
    elif len(content) % 16:
        # Some ZTE builds truncate authentication response at a null byte.
        content += b'\0' * (-len(content) % 16)
    return op.update(content) + op.finalize()


def probe_existing_telnet(ip: str) -> socket.socket | None:
    """Only an explicit refusal permits considering temporary access."""
    try:
        return socket.create_connection((ip, 23), timeout=4)
    except ConnectionRefusedError:
        return None
    except OSError as exc:
        raise ConnectionError('Telnet state unknown. No changes were requested.') from exc


class FactoryTelnet:
    """Single factory-mode session; temporary activation only."""
    def __init__(self, ip: str, factory_user: str, factory_password: str, mac: bytes,
                 profile_name: str = DEFAULT_PROFILE):
        self.ip = ip
        self.profile_name = profile_name
        self.profile = WEB_PROFILES[profile_name]
        self.user = factory_user
        self.password = factory_password
        self.mac = mac
        self.base = f'http://{ip}'
        self.http = RouterSession()
        self.http.headers.update({'User-Agent': 'Mozilla/5.0', 'Referer': f'{self.base}/login.html'})
        self.key: bytes | None = None
        self.close_required = False

    def _post(self, path: str, raw: bytes) -> requests.Response:
        r = self.http.post(self.base + path, data=raw,
                           headers={'Content-Type': 'application/octet-stream'},
                           timeout=(5, 12), allow_redirects=False)
        return r

    def _encrypted(self, command: str) -> requests.Response:
        if self.key is None:
            raise ValueError('Factory mode is not authenticated')
        return self._post(self.profile['factory_commands'], _aes_ecb(self.key, command.encode('utf-8')))

    def _authenticated(self) -> None:
        # A failed previous step is reset with an intentionally invalid request.
        try:
            self.http.get(self.base + '/', timeout=(5, 8))
        except requests.RequestException:
            pass
        reset = self._post(self.profile['factory_handshake'], b'SendSq.gch')
        if reset.status_code not in (200, 400):
            raise ValueError(f'Factory reset handshake HTTP {reset.status_code}')
        try:
            self._post(self.profile['factory_handshake'], b'RequestFactoryMode.gch')
        except requests.ConnectionError:
            pass
        rand = secrets.randbelow(60)
        sq = self._post(self.profile['factory_handshake'], f'SendSq.gch?rand={rand}\r\n'.encode('ascii'))
        if sq.status_code != 200:
            raise ValueError(f'Factory handshake rejected (HTTP {sq.status_code})')
        bridge = b''
        if not sq.content:
            method, index = 1, rand
        elif sq.content.startswith(b'newrand='):
            try:
                rerand = int(sq.content.split(b'=', 1)[1])
            except ValueError as exc:
                raise ValueError('Unexpected factory newrand value') from exc
            method, index = 2, (((0x1000193 * rand) & 63) ^ rerand) % 60
        else:
            m = re.fullmatch(rb're_rand=(\d+)&(\d+)&(.{6})', sq.content, re.S)
            if m is None:
                raise ValueError('Unsupported factory handshake response')
            rerand = int(m.group(1))
            bridge = m.group(3)
            method, index = 3, (((0x1000193 * rand) & 63) ^ rerand) % 60
        pool = _KEY_POOLS[method-1]
        self.key = bytes(b ^ 0xa5 for b in pool[index:index+24])
        if len(self.key) != 24:
            raise ValueError('Factory protocol key is incomplete')
        if method != 1:
            count = 12 if method == 2 else 34
            payload = f'SendInfo.gch?info={count}|'.encode('ascii') + proof_for_mac(method, bridge, self.mac)
            r = self._post(self.profile['factory_commands'], _aes_ecb(self.key, payload))
            if r.status_code != 200:
                raise ValueError(f'Factory MAC proof rejected (HTTP {r.status_code})')
        check = self._encrypted(f'CheckLoginAuth.gch?version50&user={self.user}&pass={self.password}')
        if check.status_code != 200:
            raise ValueError(f'Factory credentials rejected (HTTP {check.status_code})')
        response = _aes_ecb(self.key, check.content, decrypt=True).rstrip(b'\0')
        if not response.startswith(b'FactoryMode.gch'):
            raise ValueError('Invalid factory authentication response')

    def open(self) -> tuple[str, str]:
        self._authenticated()
        # On a lost response the service may already have been enabled.
        self.close_required = True
        r = self._encrypted('FactoryMode.gch?mode=2&user=notused')
        if r.status_code != 200:
            self.close_required = False
            raise ValueError(f'Temporary Telnet activation rejected (HTTP {r.status_code})')
        answer = _aes_ecb(self.key, r.content, decrypt=True).rstrip(b'\0').decode('utf-8', 'replace')
        m = re.search(r'[?&]user=([^&\s]+)&pass=([^&\s]+)', answer)
        if not m:
            raise ValueError('Factory reply does not contain temporary Telnet credentials')
        return m.group(1), m.group(2)

    def request_close(self) -> None:
        """Request Telnet closure with a fresh factory login.

        Only an HTTP 200 response with an empty body is accepted. No TCP/23
        probe or retries are performed. Connection errors remain failures.
        """
        self.key = None
        self._authenticated()
        response = self._encrypted('FactoryMode.gch?close')
        if response.status_code != 200 or response.content:
            raise ValueError('Factory close request was not acknowledged')


class TelnetShell:
    """Minimal Telnet client supporting existing interactive login sessions.

    A live TCP socket can be passed in, avoiding an extra probe connection.
    The client handles IAC negotiation and several common prompt formats.
    """

    LOGIN = re.compile(rb'(?:login|user\s*name|username)\s*:\s*', re.I)
    PASSWORD = re.compile(rb'password\s*:\s*', re.I)
    PROMPT = re.compile(rb'(?:^|[\r\n])[^\r\n]{0,120}[#$>]\s*$', re.M)
    AUTH_FAILED = re.compile(rb'(?:login incorrect|authentication failed|invalid password|login failed)', re.I)

    def __init__(self, host: str, username: str, password: str,
                 existing_socket: socket.socket | None = None):
        self.sock = existing_socket or socket.create_connection((host, 23), timeout=8)
        self.sock.settimeout(0.5)
        self.state = 0
        self._negotiation = 0
        self._buffer = bytearray()
        self.authenticated = False
        try:
            # Some implementations do not send their first prompt until they
            # receive a carriage return. Nudge once only if initially silent.
            initial, _ = self._expect((self.LOGIN, self.PROMPT), 20,
                                      'login prompt', nudge_when_silent=True)
            if initial == 1:  # A shell prompt with no login challenge.
                self.authenticated = True
                return
            self._send(username)
            next_step, _ = self._expect((self.PASSWORD, self.PROMPT, self.LOGIN,
                                        self.AUTH_FAILED), 15, 'password prompt')
            if next_step == 1:
                self.authenticated = True
                return  # Passwordless account.
            if next_step in (2, 3):
                raise ValueError('Telnet rejected the username')
            self._send(password)
            final, _ = self._expect((self.PROMPT, self.LOGIN, self.AUTH_FAILED),
                                    20, 'shell prompt')
            if final != 0:
                raise ValueError('Telnet rejected the credentials')
            self.authenticated = True
        except BaseException:
            self.close()
            raise

    def close(self):
        """Log out of an authenticated shell, then release the TCP connection.

        Only the local Telnet session is closed. The remote Telnet service is
        never disabled and no factory-mode close command is sent.
        """
        sock = self.sock
        if sock is None:
            return
        self.sock = None
        try:
            if self.authenticated:
                try:
                    sock.sendall(b'exit\r\n')
                except OSError:
                    pass
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            sock.settimeout(0.25)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    if not sock.recv(2048):
                        break
                except OSError:
                    break
        finally:
            sock.close()

    def _send(self, text: str):
        self.sock.sendall(text.encode('utf-8') + b'\r\n')

    def _filter(self, data: bytes) -> bytes:
        result = bytearray()
        for b in data:
            if self.state == 0:
                if b == 255: self.state = 1
                else: result.append(b)
            elif self.state == 1:
                if b == 255: result.append(255); self.state = 0
                elif b in (251, 252, 253, 254): self._negotiation = b; self.state = 2
                elif b == 250: self.state = 3
                else: self.state = 0
            elif self.state == 2:
                reply = 254 if self._negotiation in (251, 252) else 252
                try: self.sock.sendall(bytes([255, reply, b]))
                except OSError: pass
                self.state = 0
            elif self.state == 3:
                if b == 255: self.state = 4
            elif self.state == 4:
                self.state = 0 if b == 240 else 3
        return bytes(result)

    def _expect(self, patterns: tuple[re.Pattern, ...], seconds: float,
                stage: str, nudge_when_silent: bool = False,
                cap: int = 2_000_000) -> tuple[int, bytes]:
        deadline = time.monotonic() + seconds
        start = time.monotonic()
        nudged = False
        received = len(self._buffer)
        while time.monotonic() < deadline:
            buf = bytes(self._buffer)
            for index, pattern in enumerate(patterns):
                match = pattern.search(buf)
                if match:
                    consumed = buf[:match.end()]
                    del self._buffer[:match.end()]
                    return index, consumed
            if nudge_when_silent and not nudged and not received and time.monotonic() - start > 8.0:
                self.sock.sendall(b'\r\n')
                nudged = True
            try:
                packet = self.sock.recv(8192)
            except socket.timeout:
                continue
            if not packet:
                raise ConnectionError(f'Telnet disconnected while waiting for {stage}')
            filtered = self._filter(packet)
            received += len(filtered)
            self._buffer.extend(filtered)
            if len(self._buffer) > cap:
                raise ValueError(f'Telnet response too large while waiting for {stage}')
        # Avoid printing a received login banner or any secrets to the console.
        message = f'Telnet timed out waiting for {stage} ({received} bytes received)'
        if stage == 'login prompt':
            message += '; close any active PuTTY session and retry'
        raise TimeoutError(message)

    def command(self, command: str) -> str:
        marker = '__ZTE_EXPORT_' + secrets.token_hex(8) + '__'
        self._send(command)
        self._send(f'printf "\\n{marker}\\n"')
        pattern = re.compile(rb'[\r\n]' + marker.encode() + rb'[\r\n]')
        _, content = self._expect((pattern,), 25, f'output of {command}')
        text = re.split(pattern, content, maxsplit=1)[0]
        return clean_telnet_output(text.decode('utf-8', 'replace'), command, marker)


def clean_telnet_output(text: str, command: str, marker: str) -> str:
    """Remove local shell echoes, sync markers and trailing BusyBox prompts."""
    cleaned = []
    for raw in text.replace('\r', '').replace('\0', '').split('\n'):
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            cleaned.append('')
            continue
        # BusyBox shell may echo the command with or without a prompt.
        if stripped == command or re.fullmatch(r'[^\n]*[#$]\s*' + re.escape(command), stripped):
            continue
        if marker in stripped and 'printf' in stripped:
            continue
        if re.fullmatch(r'(?:[/~\w.-]+\s+)?[#$]', stripped):
            continue
        cleaned.append(line)
    return '\n'.join(cleaned).strip('\n')


DB_USER_CONFIG = '/userconfig/cfg/db_user_cfg.xml'


def telnet_fetch_user_config(shell: TelnetShell) -> bytes:
    """Transfer the existing file using printable base64; no remote writes."""
    errors = []
    for encoder in ('base64', 'busybox base64'):
        try:
            output = shell.command(f'{encoder} {DB_USER_CONFIG}')
            payload = re.sub(r'\s+', '', output)
            if not payload:
                raise ValueError('empty base64 output')
            data = base64.b64decode(payload, validate=True)
            if not (1 <= len(data) <= 2_000_000):
                raise ValueError('unexpected file length')
            size_text = shell.command(f'wc -c < {DB_USER_CONFIG}')
            match = re.search(r'(?m)^\s*(\d+)\s*$', size_text)
            if match and int(match.group(1)) != len(data):
                raise ValueError('remote file length mismatch')
            # The remote sha256sum utility is optional on BusyBox builds.
            digest_text = shell.command(f'sha256sum {DB_USER_CONFIG}')
            match = re.search(r'(?m)^([0-9a-fA-F]{64})\s+', digest_text)
            if match and hashlib.sha256(data).hexdigest().lower() != match.group(1).lower():
                raise ValueError('remote checksum mismatch')
            return data
        except (ValueError, OSError) as exc:
            errors.append(f'{encoder}: {type(exc).__name__}: {str(exc)[:80]}')
    raise ValueError('Could not transfer the internal configuration (' + '; '.join(errors) + ')')


def close_temporary(factory: FactoryTelnet) -> None:
    """Only request closure for a service started by this run."""
    if not factory.close_required:
        return
    print('Requesting closure of temporary Telnet access…', flush=True)
    try:
        # The firmware requires a new factory session for the close request.
        closer = FactoryTelnet(factory.ip, factory.user, factory.password, factory.mac,
                               profile_name=factory.profile_name)
        try:
            closer.request_close()
        finally:
            closer.http.close()
    except BaseException:
        warn('Telnet closure was not confirmed. Check the router immediately.')
        raise
    print('Close request accepted. Verify Telnet is off when finished.')


def collect_telnet(ip: str, out: Path, admin_password: str | None,
                   profile: str) -> None:
    """Optional console-only step. Preserve existing service state."""
    with ExitStack() as cleanup:
        existing = probe_existing_telnet(ip)
        if existing is not None:
            cleanup.callback(existing.close)
            user = input('Telnet username: ').strip()
            password = secret('Telnet password: ')
            if not user or not password:
                raise ValueError('Telnet username and password are required')
            shell = TelnetShell(ip, user, password, existing_socket=existing)
        else:
            if not admin_password:
                raise ValueError('Temporary Telnet requires an administrator WEB login.')
            if input('Allow temporary Telnet on this router? [y/N] ').strip().lower() not in ('y', 'yes'):
                raise ValueError('Temporary access declined. WEB files were kept.')
            _, mac = route_interface(ip)
            factory = FactoryTelnet(ip, 'admin', admin_password, mac, profile_name=profile)
            cleanup.callback(factory.http.close)
            cleanup.callback(close_temporary, factory)
            credentials = factory.open()
            shell = TelnetShell(ip, *credentials)
        cleanup.callback(shell.close)
        text = shell.command('setmac show2')
        if not text.strip():
            raise ValueError('No internal parameters returned')
        safe_write(out / 'telnet_show2.txt', (text + '\n').encode('utf-8'))
        identity = extract_internal_identity(text)
        internal = telnet_fetch_user_config(shell)

    xml = decrypt_internal_config(internal, *identity)
    safe_write(out / 'telnet_dbase.xml', xml)


def offline(filename: Path, parent: Path | None, report: bool) -> Result:
    source, kind, data = read_input(filename)
    if kind == 'web':
        return unpack_web(data, secret('Backup password: '), parent or Path.cwd(), report)
    if report:
        raise ValueError('--report applies only to a WEB export or WEB backup')
    if kind == 'native':
        serial = input('GPON serial: ').strip()
        mac = input('Router MAC1: ').strip()
        return unpack_native(data, serial, mac, parent or Path.cwd())

    output = backup_path(source, parent)
    if output.exists():
        raise FileExistsError(f'Backup already exists: {output}')
    password = secret('New backup password: ')
    if not password:
        raise ValueError('Backup password is required')
    if sys.stdin.isatty() and password != secret('Repeat password: '):
        raise ValueError('Passwords do not match')
    default = serial_hint(source.parent)
    hint = f' [{default}]' if default else ''
    while True:
        serial = input(f'GPON serial (e.g. ZTEG12345678){hint}: ').strip() or default
        if SERIAL.fullmatch(serial):
            return rebuild(source, data, password, serial, parent)
        warn('Enter four vendor letters and eight hexadecimal digits.')


def online(profile: str, parent: Path, report: bool, telnet: bool) -> Result:
    ip = private_ipv4(input('Router IPv4 [192.168.1.1]: ').strip() or '192.168.1.1')
    user = input('WEB username [user]: ').strip() or 'user'
    password = secret('WEB password: ')
    print('Exporting WEB configuration…', flush=True)
    result, admin = export_web(ip, user, password, parent, report, profile)
    if not telnet:
        return result

    print(f'WEB files saved in {result.path}', flush=True)
    try:
        collect_telnet(ip, result.path, password if admin and user == 'admin' else None, profile)
    except (OSError, EOFError, ValueError, struct.error) as exc:
        warning = f'Telnet export incomplete. {exc or type(exc).__name__}'
        return Result(result.path, ' '.join(filter(None, (result.warning, warning))))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Export a ZTE F6600P WEB configuration or process a local backup.',
        epilog='For the desktop app use ZTE-F6600P-GUI.exe or python zte_gui.py.')
    parser.add_argument('backup', nargs='?', type=Path,
                        help='WEB backup or native Type 6 DB to decrypt, XML or folder to rebuild')
    parser.add_argument('--profile', choices=sorted(WEB_PROFILES), help='WEB endpoint profile')
    parser.add_argument('-o', '--output-dir', type=Path, help='existing destination folder')
    parser.add_argument('--report', action='store_true',
                        help='also write a sensitive plain-text WEB credentials report')
    parser.add_argument('--telnet', action='store_true',
                        help='also collect internal configuration over Telnet (online only)')
    args = parser.parse_args(argv)
    if args.backup and (args.profile or args.telnet):
        parser.error('--profile and --telnet require online mode')
    try:
        if args.output_dir is not None and not args.output_dir.is_dir():
            raise ValueError('Choose an existing output folder')
        if args.backup:
            result = offline(args.backup, args.output_dir, args.report)
        else:
            result = online(args.profile or DEFAULT_PROFILE, args.output_dir or Path.cwd(),
                            args.report, args.telnet)
        print(f'Saved: {result.path}')
        if result.warning:
            warn(result.warning)
            return 2
        return 0
    except KeyboardInterrupt:
        warn('Interrupted.')
        return 130
    except EOFError:
        warn('Input closed before all required answers were entered.')
    except (OSError, ValueError, struct.error) as exc:
        warn(str(exc))
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
