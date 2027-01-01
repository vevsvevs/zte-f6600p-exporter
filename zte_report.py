# SPDX-License-Identifier: AGPL-3.0-only
"""Plain-text report for the owner's local WEB export."""
from __future__ import annotations

import re

from zte_backup import MAGIC, parse_database


def records(xml: bytes) -> dict[str, list[dict]]:
    """Parse ZTE rows, preserving the firmware's defval attributes.

    The val attribute is the configured value. The defval attribute is the
    firmware-provided default; it is not inferred from external password lists.
    """
    root = parse_database(xml)
    result: dict[str, list[dict]] = {}
    row_count = 0
    for table in root.findall('Tbl'):
        name = table.get('name')
        if not name:
            continue
        table_rows = result.setdefault(name, [])
        for row in table.findall('Row'):
            row_count += 1
            if row_count > 50_000:
                raise ValueError('Too many rows for a text report')
            values = {el.attrib['name']: el.attrib.get('val', el.text or '')
                      for el in row if 'name' in el.attrib}
            values['_defaults'] = {
                el.attrib['name']: el.attrib['defval']
                for el in row if 'name' in el.attrib and 'defval' in el.attrib
            }
            table_rows.append(values)
    return result


def extract_serial_from_header(blob: bytes) -> str | None:
    """Board S/N is 4 vendor ASCII bytes followed by 4 serial bytes."""
    pos = blob.find(MAGIC)
    header = blob[:pos] if pos >= 0 else b''
    m = re.search(rb'Board S/N\s*:\s*([0-9A-Fa-f]{16})', header)
    if not m:
        return None
    try:
        value = bytes.fromhex(m.group(1).decode('ascii'))
        if all(32 <= c < 127 for c in value[:4]):
            return value[:4].decode('ascii') + value[4:].hex().upper()
    except (ValueError, UnicodeError):
        pass
    return None


def display(v: object) -> str:
    """Stable one-line representation in TXT (no tab/newline injection)."""
    if v is None or v == '':
        return '(not provided)'
    if len(str(v)) > 4096:
        raise ValueError('Report field exceeds the display limit')
    return str(v).replace('\\', '\\\\').replace('\r', '\\r').replace('\n', '\\n').replace('\t', '\\t')


def default_password_lines(row: dict, field: str, label: str = 'Default password') -> list[str]:
    """Read the default of this exact password field from its DM defval.

    Missing or empty defaults are never guessed or replaced with vendor-wide
    credentials. Keep the configured value and its default adjacent.
    """
    default = row.get('_defaults', {}).get(field)
    if default is None or default == '':
        return []
    return ['  ' + label + ': ' + display(default)]


def enabled_label(value: str | None) -> str:
    return {'1': 'Enabled', '0': 'Disabled'}.get(str(value), display(value))


def extract_router_mac(data: dict[str, list[dict]]) -> str | None:
    """Extract the device's base MAC from its own Ethernet interface tables.

    Never fall back to client, bridge-neighbor, or Wi-Fi station MACs.
    User-only backups may omit these tables entirely.
    """
    for table in ('EthLink', 'EthPortConfProduct'):
        for row in data.get(table, []):
            value = str(row.get('MACAddress') or '').strip()
            if re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', value):
                if value.lower() not in ('00:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff'):
                    return value.lower()
    return None


def make_credentials_text(xml: bytes, blob: bytes,
                          statuses: dict | None = None) -> str:
    data = records(xml)
    lines = []
    gpon = extract_serial_from_header(blob)
    mac = extract_router_mac(data)
    if gpon:
        lines.append('GPON Serial Number: ' + display(gpon))
    if mac:
        lines.append('Router MAC Address: ' + mac)
    elif gpon:
        lines.append('Router MAC Address: (not provided)')
    if lines:
        lines.append('')

    sections: dict[str, list[list[str]]] = {}

    def section(name: str, rows: list[list[str]]) -> None:
        if rows:
            sections[name] = rows

    vlan_by_id = {x.get('ViewName'): x for x in data.get('EthVlan', []) if x.get('ViewName')}
    ppp_by_id = {x.get('ViewName'): x for x in data.get('PPPIF', []) if x.get('ViewName')}
    wan_rows: list[list[str]] = []
    current_statuses = statuses or {}
    wan = sorted(data.get('WANCPPP', []), key=lambda x: (
        current_statuses.get(x.get('WANCName', ''), '') != 'Connected',
        x.get('WANCName', '')))
    for w in wan:
        p = ppp_by_id.get(w.get('PPPInterface'), {})
        v = vlan_by_id.get(w.get('EthVlan') or p.get('LowerLayers'), {})
        row = [f'Profile: {display(w.get("WANCName"))}',
               f'  PPPoE username: {display(p.get("Username"))}',
               f'  PPPoE password: {display(p.get("Password"))}']
        row.extend(default_password_lines(p, 'Password'))
        row.append('  VLAN ID: ' + display(v.get('VLANID')))
        if '8021Priority' in v:
            row.append('  VLAN priority: ' + display(v['8021Priority']))
        if w.get('WANCName') in current_statuses:
            row.append('  Connection status: ' + display(current_statuses[w['WANCName']]))
        wan_rows.append(row)
    if not wan_rows:
        for i, p in enumerate(data.get('PPPIF', []), 1):
            v = vlan_by_id.get(p.get('LowerLayers'), {})
            row = [f'PPPoE interface {i}:',
                   '  Username: ' + display(p.get('Username')),
                   '  Password: ' + display(p.get('Password'))]
            row.extend(default_password_lines(p, 'Password'))
            row.append('  VLAN ID: ' + display(v.get('VLANID')))
            wan_rows.append(row)
    section('INTERNET / PPPoE / VLAN', wan_rows)

    account_rows: list[list[str]] = []
    accounts = sorted(data.get('DevAuthInfo', []), key=lambda row: (
        row.get('Enable') != '1', row.get('Level') != '1', row.get('User', '')))
    for i, a in enumerate(accounts, 1):
        row = [f'Account {i}: {display(a.get("User"))}',
               '  Password: ' + display(a.get('Pass'))]
        row.extend(default_password_lines(a, 'Pass'))
        row.extend(['  Access level: ' + display(a.get('Level')),
                    '  Status: ' + enabled_label(a.get('Enable'))])
        if a.get('AppID'):
            row.append('  AppID: ' + display(a['AppID']))
        account_rows.append(row)
    section('ROUTER ACCOUNTS', account_rows)

    ssh_rows: list[list[str]] = []
    for r in data.get('SSHCfg', []):
        row = ['SSH:',
               '  Username: ' + display(r.get('SSH_UserName')),
               '  Password: ' + display(r.get('SSH_PassWord'))]
        row.extend(default_password_lines(r, 'SSH_PassWord'))
        row.extend(['  Port: ' + display(r.get('SSH_Port')),
                    '  Status: ' + enabled_label(r.get('SSH_Enable'))])
        ssh_rows.append(row)
    for r in data.get('TelnetCfg', []):
        row = ['Telnet:',
               '  Username: ' + display(r.get('TS_UName')),
               '  Password: ' + display(r.get('TS_UPwd'))]
        row.extend(default_password_lines(r, 'TS_UPwd'))
        row.extend(['  Port: ' + display(r.get('TS_Port')),
                    '  LAN: ' + enabled_label(r.get('Lan_Enable'))])
        ssh_rows.append(row)
    section('SSH / TELNET', ssh_rows)

    acs_rows: list[list[str]] = []
    for r in data.get('MgtServer', []):
        row = ['ACS / TR-069:',
               '  URL: ' + display(r.get('URL')),
               '  Username: ' + display(r.get('UserName')),
               '  Password: ' + display(r.get('Password'))]
        row.extend(default_password_lines(r, 'Password'))
        row.extend(['  Connection request username: ' + display(r.get('ConnectionRequestUsername')),
                    '  Connection request password: ' + display(r.get('ConnectionRequestPassword'))])
        row.extend(default_password_lines(r, 'ConnectionRequestPassword',
                                          label='Connection request default password'))
        if r.get('PKCS12PassWord'):
            row.append('  PKCS#12 password: ' + display(r['PKCS12PassWord']))
            row.extend(default_password_lines(r, 'PKCS12PassWord',
                                              label='Default PKCS#12 password'))
        acs_rows.append(row)
    section('REMOTE MANAGEMENT', acs_rows)

    sip_rows: list[list[str]] = []
    for i, a in enumerate(data.get('VoIPSIPLine', []), 1):
        if not any(a.get(k) for k in ('AuthUserName', 'AuthPassword', 'DigestUserName')):
            continue
        row = [f'SIP line {i}:',
               '  Username: ' + display(a.get('AuthUserName')),
               '  Password: ' + display(a.get('AuthPassword'))]
        row.extend(default_password_lines(a, 'AuthPassword'))
        for key in ('DigestUserName', 'AuthUserName3', 'DisplayName'):
            if a.get(key):
                row.append('  ' + key + ': ' + display(a[key]))
        sip_rows.append(row)
    for a in data.get('VoIPSIPServer', []):
        server = [f'  {key}: {display(a[key])}' for key in (
            'ProxyServer1', 'ProxyServerPort1', 'RegistrarServer1',
            'RegistrarServerPort1', 'OutboundProxy1', 'OutboundProxyPort1') if a.get(key)]
        if server:
            sip_rows.append(['SIP servers:'] + server)
    section('VOIP / SIP', sip_rows)

    extras: list[list[str]] = []
    for table, u, pw in (
        ('FTPUser', 'Username', 'Password'),
        ('SambaUser', 'UserName', 'PassWord'),
        ('DDNSClient', 'Username', 'Password'),
    ):
        for i, r in enumerate(data.get(table, []), 1):
            if not r.get(u) and not r.get(pw):
                continue
            row = [f'{table} {i}:',
                   '  Username: ' + display(r.get(u)),
                   '  Password: ' + display(r.get(pw))]
            row.extend(default_password_lines(r, pw))
            extras.append(row)
    section('FTP / SAMBA / DDNS', extras)

    wifi_by_id = {r.get('ViewName'): r for r in data.get('WLANCfg', []) if r.get('ViewName')}
    wifi_rows: list[list[str]] = []
    for p in data.get('WLANPSK', []):
        w = wifi_by_id.get(p.get('WLANViewName'), {})
        if w.get('Enable') != '1':
            continue
        secret_field = 'KeyPassphrase' if p.get('KeyPassphrase') else 'PreSharedKey'
        secret = p.get(secret_field)
        if not secret:
            continue
        row = ['SSID: ' + display(w.get('ESSID')),
               '  Wi-Fi password: ' + display(secret)]
        row.extend(default_password_lines(p, secret_field))
        wifi_rows.append(row)
    section('WI-FI', wifi_rows)

    order = ('ROUTER ACCOUNTS', 'SSH / TELNET', 'INTERNET / PPPoE / VLAN',
             'REMOTE MANAGEMENT', 'VOIP / SIP', 'FTP / SAMBA / DDNS', 'WI-FI')
    for name in order:
        rows = sections.get(name, [])
        if not rows:
            continue
        lines.append('=== ' + name + ' ===')
        for row in rows:
            lines.extend(row)
            lines.append('')
    if not sections:
        lines.append('No supported account or network sections found.')
    return '\n'.join(lines).rstrip('\n') + '\n'
