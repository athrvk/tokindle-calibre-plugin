"""Upload over real TLS against a local HTTPS server.

tests/data/test-only-localhost-*.pem is a self-signed certificate for
localhost and 127.0.0.1, made only for these tests. It protects nothing.
"""

import hashlib
import os
import shutil
import ssl
import tempfile
import unittest

import support
from fakeserver import FakeApi, UploadSessions, reply
from tokindle.client import ApiClient, CertificateError, make_ssl_context
from tokindle.meta import build_meta, build_session_headers, encode_meta
from tokindle.upload import upload_book

CERT = os.path.join(support.DATA, 'test-only-localhost-cert.pem')
KEY = os.path.join(support.DATA, 'test-only-localhost-key.pem')
# OpenSSL subject hash of CERT (openssl x509 -noout -subject_hash).
CERT_SUBJECT_HASH = 'ce275665'


class Tls(unittest.TestCase):

    def setUp(self):
        self.api = FakeApi(tls=(CERT, KEY)).start()
        fd, self.path = tempfile.mkstemp(suffix='.epub')
        self.data = os.urandom(6 * 1024 * 1024 + 123)
        with os.fdopen(fd, 'wb') as f:
            f.write(self.data)

    def tearDown(self):
        os.remove(self.path)
        self.api.stop()

    def test_multi_megabyte_upload_over_tls(self):
        # Several 2 MiB pieces through an upload session, over real TLS.
        model = UploadSessions(self.api, chunk=2 * 1024 * 1024)
        ctx = ssl.create_default_context(cafile=CERT)
        client = ApiClient(self.api.base, 'tok', ssl_context=ctx, timeout=20)
        self.assertTrue(client.api_base.startswith('https://'))
        r = upload_book(client, self.path, len(self.data), self.headers(), sleep=lambda s: None)
        self.assertEqual(r.item_id, 'item-up1')
        puts = [x for x in self.api.requests if x.method == 'PUT']
        self.assertEqual(len(puts), 4)
        self.assertEqual(b''.join(x.body for x in puts), self.data)
        self.assertEqual(model.put_bytes, len(self.data))

    def headers(self):
        return build_session_headers(len(self.data), hashlib.sha256(self.data).hexdigest(),
                                     encode_meta(build_meta('T', ['A'], 'epub')))

    def test_pinned_cafile(self):
        # G3/O33: a context pinned to one CA bundle trusts only that bundle.
        self.api.route('GET', '/v1/devices', reply(200, {'devices': []}))
        ctx = make_ssl_context(cafile=CERT)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ApiClient(self.api.base, 'tok', ssl_context=ctx).list_devices(), [])

    def test_pinned_capath(self):
        # Calibre 9.20 on Windows ships its CA store as a hashed folder.
        folder = tempfile.mkdtemp()
        try:
            shutil.copy(CERT, os.path.join(folder, CERT_SUBJECT_HASH + '.0'))
            self.api.route('GET', '/v1/devices', reply(200, {'devices': []}))
            ctx = make_ssl_context(capath=folder)
            self.assertEqual(ApiClient(self.api.base, 'tok', ssl_context=ctx).list_devices(), [])
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_pinned_bundle_without_our_ca_fails_closed(self):
        folder = tempfile.mkdtemp()  # an empty pinned store trusts nothing
        try:
            self.api.route('GET', '/v1/devices', reply(200, {'devices': []}))
            ctx = make_ssl_context(capath=folder)
            with self.assertRaises(CertificateError):
                ApiClient(self.api.base, 'tok', ssl_context=ctx).list_devices()
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_untrusted_certificate_fails_closed(self):
        self.api.route('GET', '/v1/devices', reply(200, {'devices': []}))
        client = ApiClient(self.api.base, 'tok', timeout=20)  # default trust store
        with self.assertRaises(CertificateError):
            client.list_devices()
        with self.assertRaises(CertificateError):
            client.create_upload(self.headers())
        self.assertEqual([r for r in self.api.requests if r.path.startswith('/v1/uploads')], [])


if __name__ == '__main__':
    unittest.main()
