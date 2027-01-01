# SPDX-License-Identifier: AGPL-3.0-only
"""Authenticated WEB export for the explicitly selected router."""
from __future__ import annotations

import base64
import codecs
import hashlib
import html
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import requests
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from urllib3.filepost import encode_multipart_formdata

from zte_backup import MAGIC, MAX_BACKUP_SIZE, decrypt_backup, parse_xml
from zte_files import CancelledError, Result, ensure_active, save_web
from zte_http import RouterSession, private_ipv4
from zte_report import records
from zte_f6600p_export import find_admin_password

TIMEOUT = (5, 25)


# WEB endpoints used by the desktop application on Vodafone Spain V14.
WEB_PROFILE = {
    'login_entry': '/?_type=loginData&_tag=login_entry',         # Login state and submission.
    'login_token': '/?_type=loginData&_tag=login_token',         # Challenge/nonce for login.
    'logout': '/?_type=loginData&_tag=logout_entry',             # End the WEB session.
    'backup_page': 'usrCfgMgr',                                 # Backup page (menuView tag).
    'prepare_backup': '/?_type=menuData&_tag=vdf_download_prevent_ctl.lua',  # Authorize export.
    'download_backup': '/?_type=menuData&_tag=vdf_do_download_usercfg.lua',  # Download .cfg.
    'wan_status': 'wan_internetstatus_lua.lua',                  # WAN status (menuData tag).
}


class Router:
    def __init__(self, address: str):
        self.base = f'http://{private_ipv4(address)}'
        self.profile = WEB_PROFILE
        self.s = RouterSession()
        self.s.headers['User-Agent'] = (
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36'
        )
        self.tmp_token = ''
        self.home_html = ''

    @staticmethod
    def _checked(response: requests.Response) -> requests.Response:
        if response.status_code != 200:
            raise ValueError(f'Router returned HTTP {response.status_code}')
        return response

    def get(self, tag: str = '', typ: str = '', **params) -> requests.Response:
        query = {'_type': typ, '_tag': tag, **params} if tag else None
        headers = {'X-Requested-With': 'XMLHttpRequest'} if typ == 'menuData' else None
        return self._checked(self.s.get(self.base + '/', params=query, timeout=TIMEOUT,
                                        headers=headers))

    @classmethod
    def _login_data(cls, response: requests.Response) -> dict:
        try:
            value = cls._checked(response).json()
        except (requests.JSONDecodeError, RecursionError):
            raise ValueError('Unexpected WEB login response') from None
        if not isinstance(value, dict):
            raise ValueError('Unexpected WEB login response')
        return value

    @staticmethod
    def token_from_page(page: str) -> str:
        match = re.search(r'var\s+_sessionTmpToken\s*=\s*"([^"\r\n]+)"', page)
        if not match:
            raise ValueError('Could not find session token in router page')
        try:
            token = codecs.decode(match.group(1), 'unicode_escape')
        except UnicodeError:
            raise ValueError('Malformed WEB session token') from None
        if not token.isascii() or not token.isprintable():
            raise ValueError('Malformed WEB session token')
        return token

    def login(self, username: str, password: str) -> str | None:
        self.get()
        entry = self.base + self.profile['login_entry']
        session = self._login_data(self.s.get(entry, timeout=TIMEOUT)).get('sess_token')
        if not isinstance(session, str) or not session:
            raise ValueError('Login token unavailable (active session or incompatible firmware)')
        challenge = self._checked(self.s.get(self.base + self.profile['login_token'], timeout=TIMEOUT))
        nonce = ''.join(parse_xml(challenge.content).itertext()).strip()
        if not nonce:
            raise ValueError('Empty login challenge')
        hashed = hashlib.sha256((password + nonce).encode('utf-8')).hexdigest()
        result = self._login_data(self.s.post(entry, data={
            'action': 'login', 'Password': hashed, 'Username': username, '_sessionTOKEN': session,
        }, timeout=TIMEOUT))
        if not result.get('login_need_refresh'):
            raise ValueError('Login rejected. Check your credentials and any open WEB sessions.')
        try:
            self.home_html = self.get().text
            self.tmp_token = self.token_from_page(self.home_html)
        except (ValueError, requests.RequestException) as exc:
            raise ValueError('Cannot read the WEB session token. Check open sessions.') from exc
        # A full administrator workflow checks the role reported by the
        # authenticated session, not merely the username typed into the UI.
        match = re.search(r'\bcurRight\s*=\s*["\'](\d+)["\']', self.home_html)
        return match.group(1) if match else None

    def _public_key(self):
        m = re.search(r'function\s+asyEncode\(srcStr\).*?\bvar\s+pubKey\s*=\s*("(?:\\.|[^"\\])*")',
                      self.home_html, re.S)
        if not m:
            raise ValueError('Cannot find current firmware RSA encryption key in web JavaScript')
        try:
            encoded = json.loads(m.group(1))
            key = serialization.load_pem_public_key(encoded.encode('ascii'))
        except (ValueError, UnsupportedAlgorithm) as exc:
            raise ValueError('Invalid WEB public key') from exc
        if not isinstance(key, rsa.RSAPublicKey):
            raise ValueError('Unsupported public key type')
        return key

    def export_backup(self, backup_password: str) -> bytes:
        page = self.get(self.profile['backup_page'], 'menuView', Menu3Location='0').text
        tok = re.search(r'<input\b[^>]*\bid="TOKEN_DOWNLOAD"[^>]*\bvalue="([^"]+)"', page, re.I)
        if not tok:
            raise ValueError('Backup page token missing; wrong permissions or firmware')
        download_token = html.unescape(tok.group(1))
        if not download_token.isascii() or not download_token.isprintable():
            raise ValueError('Malformed WEB download token')
        # Encryption exactly as in captured Vodafone 2026 page: SJCL PBKDF2-SHA256,
        # AES-128-CCM with 8-byte tag, RSA PKCS1 v1.5 wrapping of key and IV.
        salt = os.urandom(8)
        aeskey = hashlib.pbkdf2_hmac('sha256', b'webOriginVal', salt, 1000, dklen=16)
        nonce = os.urandom(12)
        ciphertext = AESCCM(aeskey, tag_length=8).encrypt(
            nonce, backup_password.encode('utf-8'), b'Additional authenticated data')
        keyinfo = base64.b64encode(aeskey).decode() + '&' + base64.b64encode(nonce).decode()
        public_key = self._public_key()
        wrapped = public_key.encrypt(keyinfo.encode('utf-8'), rsa_padding.PKCS1v15())
        # Reproduce *exactly* the JS postData string, including its leading '&'.
        # Firmware V14 has commConf.IntegCheck=true; the router verifies a
        # separate Check header: RSA_PKCS1v15(SHA256(raw_post_body).hexdigest()).
        encoded_secret = quote(base64.b64encode(ciphertext).decode('ascii'), safe="~()*!.'-")
        encoded_key = quote(base64.b64encode(wrapped).decode('ascii'), safe="~()*!.'-")
        post_body = ('&sessToken=' + download_token + '&Comment=F6600PBackup'
                     + '&Password=' + encoded_secret + '&encode=' + encoded_key
                     + '&_sessionTOKEN=' + self.tmp_token)
        headers = {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'}
        if re.search(r'"IntegCheck"\s*:\s*true', self.home_html):
            integrity = hashlib.sha256(post_body.encode('utf-8')).hexdigest()
            check = public_key.encrypt(integrity.encode('ascii'), rsa_padding.PKCS1v15())
            headers['Check'] = base64.b64encode(check).decode('ascii')
        permit = self.s.post(self.base + self.profile['prepare_backup'],
                             data=post_body.encode('ascii'), headers=headers, timeout=TIMEOUT)
        self._checked(permit)
        # Router returns an XML success envelope when it accepts the request.
        permit_xml = parse_xml(permit.content)
        p = {c.tag: (c.text or '') for c in permit_xml}
        if p.get('IF_ERRORSTR', '').upper() != 'SUCC' or p.get('IF_ERRORID', '0') != '0':
            raise ValueError('Backup preparation rejected by router')
        # HTML form named fDownload; order of fields as in browser DOM:
        # vdfCfgConfig (empty hidden input), then TOKEN_DOWNLOAD.
        # urllib3 encodes two ordinary multipart form fields (no filename).
        body, content_type = encode_multipart_formdata([
            ('vdfCfgConfig', ''), ('TOKEN_DOWNLOAD', download_token)
        ])
        response = self.s.post(self.base + self.profile['download_backup'],
                               data=body, headers={'Content-Type': content_type},
                               timeout=(5, 90), max_bytes=MAX_BACKUP_SIZE)

        self._checked(response)
        if MAGIC not in response.content or len(response.content) < 256:
            raise ValueError('Backup download failed. Check this account’s export permissions.')
        return response.content

    def logout(self) -> bool:
        try:
            if self.tmp_token:
                response = self.s.post(self.base + self.profile['logout'],
                                       data={'IF_LogOff': '1', '_sessionTOKEN': self.tmp_token},
                                       timeout=TIMEOUT)
                return response.status_code == 200
            return True
        except requests.RequestException:
            return False
        finally:
            self.s.close()


def backup_password_new() -> str:
    """Generate a strong password that fits the WEB backup form."""
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'
    return 'Zb4' + ''.join(secrets.choice(alphabet) for _ in range(21))


def _read_status(router: Router) -> dict[str, str]:
    """Optional read-only status; failure must not prevent config export."""
    result = {}
    try:
        resp = router.get(router.profile['wan_status'], 'menuData')
        root = parse_xml(resp.content)
        for group in root:
            for instance in group.findall('Instance'):
                fields = {}
                items = list(instance)
                for index, item in enumerate(items[:-1]):
                    if item.tag == 'ParaName' and items[index+1].tag == 'ParaValue':
                        fields[item.text or ''] = items[index+1].text or ''
                if fields.get('WANCName'):
                    result[fields['WANCName']] = fields.get('ConnStatus', '')
    except (ValueError, requests.RequestException):
        pass
    return result



_LOGOUT_WARNING = 'WEB logout was not acknowledged. Check open sessions.'


@dataclass(frozen=True, repr=False)
class _WebDownload:
    """Validated backup and session context, kept in memory until saved."""

    role: str | None
    xml: bytes
    blob: bytes
    status: dict[str, str]
    logged_out: bool


def _download_web(address: str, username: str, password: str, report: bool,
                  *, require_admin: bool = False, progress, cancelled) -> _WebDownload:
    """Use exactly one WEB session and always release it before returning."""
    ensure_active(cancelled)
    progress('Connecting to the WEB interface…')
    session = Router(address)
    logged_out = True
    try:
        try:
            role = session.login(username.strip(), password)
            if require_admin and role != '1':
                raise ValueError('Full export requires a confirmed WEB administrator session')
            ensure_active(cancelled)
            status = _read_status(session) if report else {}
            temporary = backup_password_new()
            ensure_active(cancelled)
            progress('Downloading WEB configuration…')
            blob = session.export_backup(temporary)
        finally:
            logged_out = session.logout()
        ensure_active(cancelled)
        progress('Decrypting and validating the WEB configuration…')
        xml = decrypt_backup(blob, temporary)
    except CancelledError as exc:
        if not logged_out:
            raise CancelledError(f'{exc} {_LOGOUT_WARNING}') from exc
        raise
    except (ValueError, OSError) as exc:
        if not logged_out:
            raise ValueError(f'{exc} {_LOGOUT_WARNING}') from exc
        raise
    return _WebDownload(role, xml, blob, status, logged_out)


def _save_download(parent: Path, download: _WebDownload, report: bool, *,
                   progress, status: dict[str, str] | None = None,
                   warning: str = '') -> Result:
    progress('Saving WEB files…')
    try:
        result = save_web(parent, download.xml, download.blob, report,
                          download.status if status is None else status)
    except (ValueError, OSError) as exc:
        if not download.logged_out:
            raise ValueError(f'{exc} {_LOGOUT_WARNING}') from exc
        raise
    return Result(result.path, ' '.join(filter(None, (
        result.warning, warning, '' if download.logged_out else _LOGOUT_WARNING,
    ))))


def _validate_export(address: str, username: str, password: str, parent: Path) -> str:
    address = private_ipv4(address)
    if not username.strip() or not password:
        raise ValueError('Enter your WEB username and password')
    if not parent.is_dir():
        raise ValueError('Choose an existing output folder')
    return address


def export_web(address: str, username: str, password: str, parent: Path,
               report: bool = False, *, require_admin: bool = False,
               progress=lambda _: None, cancelled=lambda: False) -> Result:
    """Download only the supplied WEB account's configuration."""
    address = _validate_export(address, username, password, parent)
    download = _download_web(address, username, password, report,
                             require_admin=require_admin, progress=progress,
                             cancelled=cancelled)
    try:
        ensure_active(cancelled)
    except CancelledError as exc:
        if not download.logged_out:
            raise CancelledError(f'{exc} {_LOGOUT_WARNING}') from exc
        raise
    return _save_download(parent, download, report, progress=progress)


@dataclass(frozen=True)
class FullWebResult:
    result: Result
    admin_password: str | None = field(repr=False)


def export_full_web(address: str, username: str, password: str, parent: Path,
                    report: bool = False, *, progress=lambda _: None,
                    cancelled=lambda: False) -> FullWebResult:
    """Full workflow using only this router and its explicitly authorized export.

    Start with the supplied WEB login (often the router label). If it is not
    already an administrator session, reuse the console's exact active-account
    selection from the downloaded XML, then try one administrator session on
    the very same address. No credentials from unrelated files or routers are
    accepted. The verified admin password is handed to the caller only in
    memory for the existing Telnet workflow; None means no Telnet access (the
    saved WEB export may be partial, or its logout unconfirmed). The
    intermediate backup is saved only on partial failure.
    """
    address = _validate_export(address, username, password, parent)
    username = username.strip()
    if username.lower() == 'admin':
        username = 'admin'
    first = _download_web(address, username, password, report,
                          progress=progress, cancelled=cancelled)
    def finish_admin(download: _WebDownload, administrator_password: str, *,
                     status: dict[str, str] | None = None) -> FullWebResult:
        warning = ('' if download.logged_out else
                   'The administrator WEB backup was saved, but Telnet collection was skipped because WEB logout was not confirmed.')
        result = _save_download(parent, download, report, progress=progress, status=status, warning=warning)
        return FullWebResult(result, administrator_password if download.logged_out else None)

    if first.role == '1':
        return finish_admin(first, password)

    def partial(reason: str) -> FullWebResult:
        warning = (f'{reason} Only the supplied WEB account’s configuration was saved. '
                   'The administrator and Telnet exports were not completed.')
        return FullWebResult(_save_download(parent, first, report, progress=progress, warning=warning), None)

    # Do not attempt another login when an initial administrator login failed
    # its role check, or while the previous WEB session may still be open.
    if username == 'admin':
        return partial('The supplied account did not have a confirmed administrator session.')
    if not first.logged_out:
        return partial('The initial WEB session did not confirm logout; no further login was attempted.')
    try:
        ensure_active(cancelled)
        progress('Reading the administrator account from this router’s backup…')
        admin_password = find_admin_password(records(first.xml))
    except CancelledError:
        return partial('Full export cancelled after the first WEB download.')
    except (ValueError, LookupError):
        return partial('An active administrator account was not available in the WEB backup.')
    try:
        ensure_active(cancelled)
        progress('Requesting administrator WEB configuration…')
        admin = _download_web(address, 'admin', admin_password, report,
                              require_admin=True, progress=progress, cancelled=cancelled)
    except CancelledError:
        return partial('Administrator WEB export cancelled. Check that the WEB session is closed.')
    except (ValueError, OSError, LookupError):
        # Never publish a remote error body or an authentication exception that
        # might contain the administrator credential.
        return partial('Administrator WEB export failed. Check router permissions and open WEB sessions.')
    return finish_admin(admin, admin_password, status=admin.status or first.status)
