import base64
import hashlib
import os
import tempfile
import threading
import unittest

import support  # noqa: F401
from tokindle.meta import (
    AUTHORS_MAX, TITLE_MAX, build_meta, build_session_headers, cap_authors, decode_meta,
    encode_meta, sha256_file,
)

TITLE_RU = 'Преступление и наказание'
AUTHOR_RU = 'Фёдор Достоевский'


class Meta(unittest.TestCase):

    def test_fields(self):
        m = build_meta('T', ['A', 'B'], 'EPUB', 'uuid-1', '42')
        self.assertEqual(m, {'title': 'T', 'authors': ['A', 'B'], 'format': 'epub',
                             'calibreUuid': 'uuid-1', 'calibreBookId': 42})

    def test_cyrillic_round_trip(self):
        m = build_meta(TITLE_RU, [AUTHOR_RU], 'epub', 'u', 1)
        enc = encode_meta(m)
        enc.encode('ascii')  # header-safe
        self.assertNotIn('=', enc)
        self.assertNotIn('+', enc)
        self.assertNotIn('/', enc)
        self.assertEqual(decode_meta(enc), m)
        # Same bytes as standard base64url with padding, minus the padding.
        raw = base64.urlsafe_b64decode(enc + '=' * (-len(enc) % 4))
        self.assertIn(TITLE_RU.encode('utf-8'), raw)

    def test_title_cap(self):
        self.assertEqual(len(build_meta('x' * 1000, [], 'pdf')['title']), TITLE_MAX)
        self.assertEqual(len(build_meta(TITLE_RU * 50, [], 'pdf')['title']), TITLE_MAX)

    def test_authors_cap(self):
        many = ['Author Number %03d' % i for i in range(100)]
        capped = cap_authors(many)
        self.assertLessEqual(len(' & '.join(capped)), AUTHORS_MAX)
        self.assertGreater(len(capped), 5)
        self.assertEqual(cap_authors(['z' * 400]), ['z' * AUTHORS_MAX])
        self.assertEqual(cap_authors('Solo'), ['Solo'])
        self.assertEqual(cap_authors(['', '  ', 'X']), ['X'])
        self.assertEqual(cap_authors(None), [])

    def test_missing_ids(self):
        m = build_meta('T', [], 'pdf')
        self.assertIsNone(m['calibreUuid'])
        self.assertIsNone(m['calibreBookId'])

    def test_headers(self):
        h = build_session_headers(123, 'ABCDEF', 'meta', 'dev1')
        self.assertEqual(h['X-Upload-Length'], '123')
        self.assertEqual(h['X-Upload-Sha256'], 'abcdef')
        self.assertEqual(h['X-Meta'], 'meta')
        self.assertEqual(h['X-Device-Id'], 'dev1')
        self.assertNotIn('X-Device-Id', build_session_headers(1, 'a', 'm'))
        self.assertNotIn('X-Force-Resend', build_session_headers(1, 'a', 'm'))
        self.assertEqual(build_session_headers(1, 'a', 'm', force_resend=True)['X-Force-Resend'],
                         '1')
        self.assertNotIn('Authorization', h)


class Sha(unittest.TestCase):

    def test_sha_and_abort(self):
        fd, path = tempfile.mkstemp()
        try:
            data = os.urandom(3 * 1024 * 1024 + 7)
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            self.assertEqual(sha256_file(path), hashlib.sha256(data).hexdigest())
            ev = threading.Event()
            ev.set()
            with self.assertRaises(InterruptedError):
                sha256_file(path, abort=ev)
        finally:
            os.remove(path)


if __name__ == '__main__':
    unittest.main()
