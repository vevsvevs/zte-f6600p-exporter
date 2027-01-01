# SPDX-License-Identifier: AGPL-3.0-only
"""Authenticated WEB export with the account supplied by the device owner."""
from __future__ import annotations

import base64
import codecs
import hashlib
import html
import json
import os
import re
import secrets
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


def export_web(address: str, username: str, password: str, parent: Path,
               report: bool = False, *, require_admin: bool = False,
               progress=lambda _: None, cancelled=lambda: False) -> Result:
    """Download only the current account's backup. Never reuse secrets from the XML."""
    if not username.strip() or not password:
        raise ValueError('Enter your WEB username and password')
    if not parent.is_dir():
        raise ValueError('Choose an existing output folder')
    ensure_active(cancelled)
    progress('Connecting to the WEB interface…')
    session = Router(address)
    logged_out = True
    warning = 'WEB logout was not acknowledged. Check open sessions.'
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
        ensure_active(cancelled)
        progress('Saving WEB files…')
        result = save_web(parent, xml, blob, report, status)
    except CancelledError as exc:
        if not logged_out:
            raise CancelledError(f'{exc} {warning}') from exc
        raise
    except (ValueError, OSError) as exc:
        if not logged_out:
            raise ValueError(f'{exc} {warning}') from exc
        raise
    if not logged_out:
        result = Result(result.path, ' '.join(filter(None, (result.warning, warning))))
    return result
