# SPDX-License-Identifier: AGPL-3.0-only
"""ZTE F6600P WEB containers, native databases and the shared XML payload."""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC = bytes.fromhex('999999994444444455555555aaaaaaaa')
ZTE_IV = b'ZTE%FN$GponNJ025'
PAYLOAD_MAGIC = 0x01020304
SIG_MAGIC = 0x04030201
MAX_CONFIG_SIZE = 32_000_000
# Leave room for deflate overhead, headers and the optional board serial.
MAX_BACKUP_SIZE = MAX_CONFIG_SIZE + 1024 * 1024
MAX_CONFIG_CHUNKS = 1024

_HEADER = struct.Struct('>15I')
_BLOCK = struct.Struct('>III')


class _ConfigTree(ET.TreeBuilder):
    """Bound tree growth independently of the size of the input bytes."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.elements = 0

    def doctype(self, name, pubid, system):
        # Expat calls this before reading entity definitions, including in UTF-16.
        raise ValueError('XML document types and entity declarations are not supported')

    def start(self, tag, attrs):
        self.depth += 1
        self.elements += 1
        if self.depth > 128 or self.elements > 1_000_000:
            raise ValueError('XML tree exceeds the nesting or element limit')
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def parse_xml(xml: bytes | bytearray) -> ET.Element:
    """Parse bounded router XML with no DTD or custom entity expansion."""
    if len(xml) > MAX_CONFIG_SIZE:
        raise ValueError('XML exceeds the configuration size limit')
    try:
        return ET.fromstring(xml, parser=ET.XMLParser(target=_ConfigTree()))
    except ET.ParseError as exc:
        raise ValueError(f'Invalid XML: {exc}') from exc
    except (LookupError, UnicodeError) as exc:
        raise ValueError('Unsupported XML encoding') from exc


def parse_database(xml: bytes | bytearray) -> ET.Element:
    root = parse_xml(xml)
    if root.tag != 'DB':
        raise ValueError('Expected a ZTE XML database with a DB root element')
    return root


def unpack_zte_chunks(inner: bytes, max_size: int = MAX_CONFIG_SIZE) -> bytes:
    """Check the data CRC, compressed framing and declared XML size."""
    if len(inner) < _HEADER.size + _BLOCK.size:
        raise ValueError('Decrypted ZTE payload is too short')
    if len(inner) > MAX_BACKUP_SIZE:
        raise ValueError('ZTE payload exceeds the size limit')
    header = _HEADER.unpack_from(inner)
    if header[:2] != (PAYLOAD_MAGIC, 0):
        raise ValueError('Incorrect password or unsupported ZTE encryption variant')
    expected = header[2]
    if expected > min(max_size, MAX_CONFIG_SIZE):
        raise ValueError('Decompressed configuration exceeds size limit')

    # Read sequentially. Metadata such as the chunk offsets and header CRC
    # written by this packer are not required to match across firmware versions.
    pos, crc, output = _HEADER.size, 0, bytearray()
    for _ in range(MAX_CONFIG_CHUNKS):
        if pos + _BLOCK.size > len(inner):
            raise ValueError('Truncated compressed ZTE chunk')
        n_plain, n_z, cont = _BLOCK.unpack_from(inner, pos)
        pos += _BLOCK.size
        if n_plain > expected - len(output) or n_z > len(inner) - pos:
            raise ValueError('Invalid ZTE chunk length')
        compressed = memoryview(inner)[pos:pos + n_z]
        pos += n_z
        try:
            dec = zlib.decompressobj()
            plain = dec.decompress(compressed, n_plain + 1)
        except zlib.error as exc:
            raise ValueError('Invalid compressed configuration') from exc
        if dec.unconsumed_tail or not dec.eof or dec.unused_data:
            raise ValueError('Invalid compressed chunk framing')
        if len(plain) != n_plain:
            raise ValueError('ZTE chunk size mismatch')
        output += plain
        crc = zlib.crc32(compressed, crc)
        if not cont:
            break
    else:
        raise ValueError('Too many compressed ZTE chunks')

    if pos != len(inner) or crc != header[5] or len(output) != expected:
        raise ValueError('ZTE payload checksum or length mismatch')
    parse_database(output)
    return bytes(output)


def web_backup_cipher(password: str) -> Cipher:
    key = hashlib.sha256(password.encode('utf-8')).digest()
    iv = hashlib.sha256(ZTE_IV).digest()[:16]
    return Cipher(algorithms.AES(key), modes.CBC(iv))


def decrypt_backup(blob: bytes, backup_password: str) -> bytes:
    """Read the declared WEB payload, allowing firmware-specific outer text."""
    if len(blob) > MAX_BACKUP_SIZE:
        raise ValueError('WEB backup exceeds the size limit')
    start = blob.find(MAGIC)
    if start < 0:
        raise ValueError('Type 6 ZTE container not found')
    data = memoryview(blob)[start:]
    offset = 128
    if len(data) < offset + _BLOCK.size:
        raise ValueError('Truncated ZTE container header')
    sigmagic, _, siglen = _BLOCK.unpack_from(data, offset)
    if sigmagic != SIG_MAGIC or not 3 <= siglen <= 128:
        raise ValueError('Unknown signature block')
    offset += _BLOCK.size
    if len(data) < offset + siglen + _HEADER.size + _BLOCK.size:
        raise ValueError('Truncated ZTE payload header')
    if not re.fullmatch(rb'[A-Za-z0-9_.-]+', data[offset:offset + siglen]):
        raise ValueError('Unexpected ZTE signature')
    offset += siglen
    if _HEADER.unpack_from(data, offset)[:2] != (PAYLOAD_MAGIC, 6):
        raise ValueError('Expected ZTE Type 6 payload')
    offset += _HEADER.size
    origlen, cipherlen, next_chunk = _BLOCK.unpack_from(data, offset)
    offset += _BLOCK.size
    if (next_chunk or cipherlen % 16 or cipherlen > len(data) - offset
            or not _HEADER.size + _BLOCK.size <= origlen <= cipherlen):
        raise ValueError('Unexpected ciphertext layout')
    dec = web_backup_cipher(backup_password).decryptor()
    inner = (dec.update(data[offset:offset + cipherlen]) + dec.finalize())[:origlen]
    return unpack_zte_chunks(inner)


def decrypt_native(blob: bytes, serial: str, mac: str) -> bytes:
    """Decrypt the native Type 6 DB using its own serial and MAC1.

    The native database uses the same inner container as the WEB backup, but
    has different encryption key material and no WEB wrapper. Keep the same
    parser, size and checksum checks for both formats.
    """
    offset = _HEADER.size + _BLOCK.size
    if not offset + 16 <= len(blob) <= MAX_BACKUP_SIZE:
        raise ValueError('Unexpected native database size')
    if _HEADER.unpack_from(blob)[:2] != (PAYLOAD_MAGIC, 6):
        raise ValueError('Internal file is not a raw Type 6 ZTE database')
    origlen, cipherlen, following = _BLOCK.unpack_from(blob, _HEADER.size)
    if (following or cipherlen % 16 or cipherlen != len(blob) - offset
            or not offset <= origlen <= cipherlen):
        raise ValueError('Unexpected native ciphertext layout')

    serial = serial.strip().upper()
    if re.fullmatch(r'[A-Z]{4}[0-9A-F]{8}', serial):
        serial = serial[4:]
    if not re.fullmatch(r'[0-9A-F]{8}', serial):
        raise ValueError('Enter the GPON serial or its eight hexadecimal digits')
    mac_text = mac.strip().replace(':', '').replace('-', '')
    if not re.fullmatch(r'[0-9A-Fa-f]{12}', mac_text):
        raise ValueError('Enter the six-byte router MAC1 address')
    material = serial + bytes.fromhex(mac_text)[::-1].hex()
    key = hashlib.sha256(material.encode('ascii')).digest()
    iv = hashlib.sha256(ZTE_IV).digest()[:16]
    decoder = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    inner = (decoder.update(blob[offset:]) + decoder.finalize())[:origlen]
    return unpack_zte_chunks(inner)


def pack_zte_chunks(xml: bytes) -> bytes:
    """Compress the XML in Type-0 chunks with data and header CRCs."""
    if not xml or len(xml) > MAX_CONFIG_SIZE:
        raise ValueError('Invalid XML size')
    chunk_size = 64 * 1024
    crc, payload = 0, bytearray()
    last_start = _HEADER.size
    for start in range(0, len(xml), chunk_size):
        block = xml[start:start + chunk_size]
        compressed = zlib.compress(block, level=9)
        last_start = _HEADER.size + len(payload)
        next_offset = last_start + _BLOCK.size + len(compressed)
        if start + len(block) == len(xml):
            next_offset = 0
        payload.extend(_BLOCK.pack(len(block), len(compressed), next_offset))
        payload.extend(compressed)
        crc = zlib.crc32(compressed, crc)

    fields = struct.pack('>6I', PAYLOAD_MAGIC, 0, len(xml), last_start, chunk_size, crc)
    return fields + struct.pack('>I', zlib.crc32(fields)) + bytes(32) + payload


def pack_web_backup(xml: bytes, password: str) -> bytes:
    """Validate the database and pack the original bytes without re-encoding."""
    parse_database(xml)
    packed = pack_zte_chunks(xml)
    enc = web_backup_cipher(password).encryptor()
    ciphertext = enc.update(packed + bytes(-len(packed) % 16)) + enc.finalize()
    signature = b'F6600P'
    signature_block = _BLOCK.pack(SIG_MAGIC, 0, len(signature)) + signature
    type6_header = struct.pack('>II', PAYLOAD_MAGIC, 6) + bytes(52)
    block_header = _BLOCK.pack(len(packed), len(ciphertext), 0)
    signed_size = len(signature_block) + len(type6_header) + len(block_header) + len(ciphertext)

    outer = bytearray(MAGIC + bytes(112))
    # ZTE's 128-byte outer header uses little-endian fields on this model.
    struct.pack_into('<I', outer, 24, 4)
    struct.pack_into('<IIII', outer, 60, 64, 2 << 16, len(outer), signed_size)
    return bytes(outer) + signature_block + type6_header + block_header + ciphertext
