import hashlib
import json
import os
import unittest

import support  # noqa: F401
from tokindle.filename import MAX_LENGTH, build_filename, canonical_format

CASES = os.path.join(support.DATA, 'filename_cases.json')
# sha256 of the KOReader plugin's spec/filename_cases.json (stream B), which
# the server's test/fixtures copy also matches. Update all copies together.
CASES_SHA256 = '9a0999853d74b4de27c0533a00c4399242c2ac5ccffaaaac9b41ea6584864f47'


class SharedCases(unittest.TestCase):

    def test_file_is_the_shared_copy(self):
        with open(CASES, 'rb') as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), CASES_SHA256)

    def test_shared_cases(self):
        with open(CASES, encoding='utf-8') as f:
            doc = json.load(f)
        self.assertEqual(len(doc['cases']), 32)
        for case in doc['cases']:
            with self.subTest(case['name']):
                got = build_filename(case['title'], case['authors'], case['format'])
                self.assertEqual(got, case['expected'])


class Properties(unittest.TestCase):

    nasty = [
        ('', [], 'epub'), ('..', ['..'], 'epub'), ('a' * 500, ['b' * 500], 'epub'),
        ('x\x00y', ['\x7f'], 'pdf'), (' . . ', [' . '], 'epub'), ('/', ['\\'], 'cbz'),
        ('t' * 300, [], 'fb2.zip'),
    ]

    def test_invariants(self):
        for title, authors, ext in self.nasty:
            with self.subTest(title=title[:10]):
                name = build_filename(title, authors, ext)
                self.assertTrue(name)
                self.assertLessEqual(len(name), MAX_LENGTH)
                self.assertFalse(name.startswith('.'))
                self.assertNotIn('..', name)
                for ch in '\\/:*?"<>|':
                    self.assertNotIn(ch, name)
                self.assertFalse(any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name))

    def test_formats(self):
        self.assertEqual(canonical_format('FBZ'), 'fb2.zip')
        self.assertEqual(canonical_format('.DJV'), 'djvu')
        self.assertIsNone(canonical_format('docx'))
        self.assertIsNone(build_filename('T', [], 'docx'))

    def test_invalid_utf8_bytes_dropped(self):
        self.assertEqual(build_filename(b'A\xffB', [b'C\xfe'], 'epub'), 'C - AB.epub')


if __name__ == '__main__':
    unittest.main()
