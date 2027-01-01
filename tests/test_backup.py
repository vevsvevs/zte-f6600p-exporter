# SPDX-License-Identifier: AGPL-3.0-only
import base64
import struct
import unittest
import zlib
from unittest.mock import patch

import zte_backup as backup


class BackupTests(unittest.TestCase):
    def test_read_existing_format(self):
        # Synthetic fixture from the old packer at 450d624. Compression output
        # can differ by zlib version, so only the decrypted bytes must match.
        blob = base64.b64decode(
            'mZmZmURERERVVVVVqqqqqgAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
            'AAAAAAAAQAAAAAAAAgCAAAAAygAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
            'AAAAAAAAAAAAAAAAAAAAAAAAAAAEAwIBAAAAAAAAAAZGNjYwMFABAgMEAAAABgAAAAAAAAAA'
            'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABtAAAAcAAA'
            'AAAMSAieLS7ONOUPK76TOHgiFoErkPA66kHGJ+e/qH+bzcYzE6W9WXkadBIvPKFF+rl5iwik'
            'FR8TcD+J5U3JFB7S8pC7vjUatmOmepfJA4ra0/sJal16nLBZTJ4u/omorJsFmNUBRijvlgid'
            'ET5N4vFw'
        )
        self.assertEqual(backup.decrypt_backup(blob, 'example'), b'<DB><Tbl name="Sample" /></DB>')

    def test_preserve_encoding_and_outer_text(self):
        source = '<?xml version="1.0" encoding="{}"?>\r\n<DB>café &amp; té</DB>'
        for encoding in ('UTF-8', 'ISO-8859-1', 'UTF-16'):
            with self.subTest(encoding=encoding):
                xml = source.format(encoding).encode(encoding)
                blob = backup.pack_web_backup(xml, 'éxample')
                self.assertEqual(struct.unpack_from('<I', blob, 72)[0], len(blob) - 128)
                wrapped = b'Board S/N:5A54454712345678\n' + blob + b'\r\n'
                self.assertEqual(backup.decrypt_backup(wrapped, 'éxample'), xml)

    def test_chunk_boundaries(self):
        for size in (65535, 65536, 65537, 150000):
            with self.subTest(size=size):
                xml = b'<DB>' + b'x' * (size - 9) + b'</DB>'
                payload = backup.pack_zte_chunks(xml)
                self.assertEqual(struct.unpack_from('>I', payload, 24)[0], zlib.crc32(payload[:24]))
                self.assertEqual(backup.unpack_zte_chunks(payload, size), xml)
                with self.assertRaises(ValueError):
                    backup.unpack_zte_chunks(payload, size - 1)

    def test_all_truncations_and_wrong_password(self):
        blob = backup.pack_web_backup(b'<DB/>', 'example')
        for length in range(len(blob)):
            with self.subTest(length=length), self.assertRaises(ValueError):
                backup.decrypt_backup(blob[:length], 'example')
        with self.assertRaises(ValueError):
            backup.decrypt_backup(blob, 'different')

    def test_invalid_framing(self):
        blob = backup.pack_web_backup(b'<DB/>', 'example')
        # Signature magic, signature size/text, payload type and block fields.
        for offset in (128, 136, 140, 150, 206, 210, 214):
            damaged = bytearray(blob)
            damaged[offset] ^= 0x80
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                backup.decrypt_backup(bytes(damaged), 'example')

    def test_damaged_chunks(self):
        payload = backup.pack_zte_chunks(b'<DB>' + b'x' * 10000 + b'</DB>')
        for offset, value in ((8, 1), (20, 0), (60, 1), (64, 0xFFFFFFFF), (68, 1)):
            damaged = bytearray(payload)
            struct.pack_into('>I', damaged, offset, value)
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                backup.unpack_zte_chunks(bytes(damaged))
        with self.assertRaises(ValueError):
            backup.unpack_zte_chunks(payload + b'extra')

    def test_limits_before_processing(self):
        with patch.object(backup, 'MAX_CONFIG_SIZE', 4), self.assertRaises(ValueError):
            backup.pack_web_backup(b'<DB/>', 'example')
        with patch.object(backup, 'MAX_BACKUP_SIZE', 4), self.assertRaisesRegex(ValueError, 'size'):
            backup.decrypt_backup(b'12345', 'example')

    def test_invalid_database_rejected_in_both_directions(self):
        for xml in (b'<DB>', b'<Other/>', b'<?xml version="1.0" encoding="unknown"?><DB/>',
                    b'<DB>' * 129 + b'</DB>' * 129):
            with self.subTest(xml=xml):
                with self.assertRaises(ValueError):
                    backup.pack_web_backup(xml, 'example')
                with self.assertRaises(ValueError):
                    backup.unpack_zte_chunks(backup.pack_zte_chunks(xml))
        with self.assertRaisesRegex(ValueError, r'line 2, column'):
            backup.parse_database(b'<DB>\n</Other>')

    def test_dtd_rejected_by_parser(self):
        source = '<!DOCTYPE DB [<!ENTITY x "example">]><DB>&x;</DB>'
        for encoding in ('utf-8', 'utf-16'):
            with self.subTest(encoding=encoding), self.assertRaisesRegex(ValueError, 'document type'):
                backup.parse_xml(source.encode(encoding))
        root = backup.parse_xml(b'<Status><!-- <!DOCTYPE DB> -->A &amp; B</Status>')
        self.assertEqual(root.text, 'A & B')
