import hashlib
import json
import os
import ssl
import tempfile
import threading
import unittest

import support  # noqa: F401
from fakeserver import FakeApi, reply
from tokindle import client as C
from tokindle.client import (
    APPROVED, DENIED, EXPIRED, PENDING, SLOW_DOWN, ApiClient, ApiError, InsecureUrl, NetworkError,
    ProtocolError, check_api_base, parse_proxy,
)
from tokindle.meta import build_meta, build_session_headers, decode_meta, encode_meta


class Urls(unittest.TestCase):

    def test_https_only(self):
        self.assertEqual(check_api_base('https://api.tokindle.in/'), 'https://api.tokindle.in')
        self.assertEqual(check_api_base('HTTPS://api.example.com:8443/base/'),
                         'https://api.example.com:8443/base')
        for bad in ('http://api.tokindle.in', 'ftp://x', '', None, 'https://',
                    'https://u:p@api.tokindle.in', 'https://a.b/?q=1', 'https://a.b/#f',
                    'javascript:alert(1)'):
            with self.subTest(bad=bad), self.assertRaises(InsecureUrl):
                check_api_base(bad)

    def test_loopback_http_only_when_allowed(self):
        with self.assertRaises(InsecureUrl):
            check_api_base('http://127.0.0.1:8000')
        self.assertEqual(check_api_base('http://127.0.0.1:8000', True), 'http://127.0.0.1:8000')
        self.assertEqual(check_api_base('http://localhost:1', True), 'http://localhost:1')
        with self.assertRaises(InsecureUrl):
            check_api_base('http://example.com', True)
        with self.assertRaises(InsecureUrl):
            ApiClient('http://127.0.0.1:1')

    def test_settings_repr_hides_secrets(self):
        cs = C.ConnectionSettings(api_base='https://api.tokindle.in', token='SECRET-TOKEN',
                                  user_agent='ua', proxies={'https': 'user:pw123@proxy:3128'})
        for text in (repr(cs), str(cs), str((cs, 1)), repr([cs]), '%s %r' % (cs, cs)):
            self.assertNotIn('SECRET-TOKEN', text)
            self.assertNotIn('pw123', text)
        self.assertEqual(cs['token'], 'SECRET-TOKEN')

    def test_proxy_parse(self):
        self.assertEqual(parse_proxy('proxy.local:3128'), ('proxy.local', 3128, None))
        host, port, auth = parse_proxy('user:p@ss@proxy:8080')
        self.assertEqual((host, port), ('proxy', 8080))
        self.assertTrue(auth.startswith('Basic '))
        self.assertEqual(parse_proxy('http://proxy:80/'), ('proxy', 80, None))
        self.assertIsNone(parse_proxy('garbage'))
        self.assertIsNone(parse_proxy(''))

    def test_tls_context_verifies(self):
        ctx = C.make_ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_https_connection_uses_verifying_context(self):
        cl = ApiClient('https://api.tokindle.in', 'tok')
        conn = cl._connection()
        self.assertEqual(conn._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(conn._context.check_hostname)
        self.assertEqual(conn.host, 'api.tokindle.in')

    def test_proxy_tunnel_keeps_real_host(self):
        cl = ApiClient('https://api.tokindle.in', 'tok', proxies={'https': 'u:p@proxy:3128'})
        conn = cl._connection()
        self.assertEqual((conn.host, conn.port), ('proxy', 3128))
        self.assertEqual(conn._tunnel_host, 'api.tokindle.in')
        self.assertEqual(conn._tunnel_port, 443)
        self.assertIn('Proxy-Authorization', conn._tunnel_headers)


class WithServer(unittest.TestCase):

    def setUp(self):
        self.api = FakeApi().start()
        self.client = ApiClient(self.api.base, token='sekret', allow_loopback_http=True,
                                user_agent='test-agent', timeout=10)

    def tearDown(self):
        self.api.stop()


class Pairing(WithServer):

    def test_start(self):
        self.api.route('POST', '/v1/pair/start', reply(200, {
            'device_code': 'dc', 'user_code': '123456',
            'verify_url': 'https://tokindle.in/connect?code=123456',
            'interval': 5, 'expires_in': 600}))
        s = self.client.pair_start('PC', 'calibre 9')
        self.assertEqual((s.device_code, s.user_code, s.interval, s.expires_in),
                         ('dc', '123456', 5, 600))
        self.assertEqual(s.display_code, '123 456')
        req = self.api.requests[-1]
        self.assertEqual(json.loads(req.body), {'purpose': 'calibre', 'name': 'PC',
                                                'model': 'calibre 9'})
        self.assertNotIn('Authorization', req.headers)

    def test_start_rejects_non_https_verify_url(self):
        self.api.route('POST', '/v1/pair/start', reply(200, {
            'device_code': 'dc', 'user_code': '123456', 'verify_url': 'http://evil/'}))
        s = self.client.pair_start('PC', 'm')
        self.assertIsNone(s.verify_url)
        self.assertEqual((s.interval, s.expires_in), (5, 600))

    def test_start_rate_limited(self):
        self.api.route('POST', '/v1/pair/start', reply(429, {'error': 'rate_limited'}))
        with self.assertRaises(ApiError) as cm:
            self.client.pair_start('PC', 'm')
        self.assertEqual(cm.exception.status, 429)

    def test_poll_shapes(self):
        # The server's shapes (routes/v1/pair.mjs), plus the RFC 8628
        # spellings the contract note uses, plus the poll rate limit.
        cases = [
            (reply(400, {'error': 'authorization_pending', 'message': 'm'}), PENDING),
            (reply(400, {'error': 'slow_down', 'message': 'm', 'interval': 10}), SLOW_DOWN),
            (reply(400, {'error': 'denied', 'message': 'm'}), DENIED),
            (reply(400, {'error': 'expired', 'message': 'm'}), EXPIRED),
            (reply(400, {'error': 'access_denied'}), DENIED),
            (reply(400, {'error': 'expired_token'}), EXPIRED),
            (reply(429, {'error': 'rate_limited'}), SLOW_DOWN),
        ]
        for responder, state in cases:
            with self.subTest(state=state):
                self.api.route('POST', '/v1/pair/poll', responder)
                self.assertEqual(self.client.pair_poll('dc').state, state)

    def test_poll_slow_down_interval(self):
        self.api.route('POST', '/v1/pair/poll', reply(400, {'error': 'slow_down', 'interval': 10}))
        self.assertEqual(self.client.pair_poll('dc').interval, 10)
        self.api.route('POST', '/v1/pair/poll', reply(400, {'error': 'slow_down'}))
        self.assertIsNone(self.client.pair_poll('dc').interval)

    def test_poll_approved(self):
        # Server: 200 {token, api_base, sender: {id, name}} for Calibre.
        self.api.route('POST', '/v1/pair/poll', reply(200, {
            'token': 'T', 'api_base': 'https://api2.tokindle.in',
            'sender': {'id': 's1', 'name': 'MSI'}}))
        r = self.client.pair_poll('dc')
        self.assertEqual((r.state, r.token, r.api_base, r.sender_name),
                         (APPROVED, 'T', 'https://api2.tokindle.in', 'MSI'))
        self.assertEqual(json.loads(self.api.requests[-1].body), {'device_code': 'dc'})

    def test_poll_unknown(self):
        for payload in ({'what': 1}, {'status': 'authorization_pending'}):
            self.api.route('POST', '/v1/pair/poll', reply(200, payload))
            with self.assertRaises(ProtocolError):
                self.client.pair_poll('dc')
        self.api.route('POST', '/v1/pair/poll', reply(500, b'<html>oops</html>'))
        with self.assertRaises(ApiError):
            self.client.pair_poll('dc')


class Devices(WithServer):

    def test_list_shape(self):
        # Server, sender token: 200 {devices: [{id, name, isDefault}]}.
        devs = [{'id': 'a', 'name': 'Kobo Clara', 'isDefault': True},
                {'id': 'b', 'name': 'Kindle', 'isDefault': False},
                {'name': 'no id is skipped'}]
        self.api.route('GET', '/v1/devices', reply(200, {'devices': devs}))
        self.assertEqual(self.client.list_devices(),
                         [{'id': 'a', 'name': 'Kobo Clara', 'isDefault': True},
                          {'id': 'b', 'name': 'Kindle', 'isDefault': False}])
        req = self.api.requests[-1]
        self.assertEqual(req.headers['Authorization'], 'Bearer sekret')
        self.assertEqual(req.headers['User-Agent'], 'test-agent')

    def test_non_list_answers_are_errors(self):
        # I1: a page that is not a device list is an error, not "no devices".
        for responder in (reply(200, b'<html>hi</html>'), reply(204, None), reply(200, {}),
                          reply(200, {'devices': 'x'}), reply(201, []),
                          reply(200, [{'id': 'a', 'name': 'bare list'}]),
                          reply(200, {'items': []})):
            self.api.route('GET', '/v1/devices', responder)
            with self.assertRaises(ProtocolError):
                self.client.list_devices()
        for status in (301, 302, 307):
            self.api.route('GET', '/v1/devices', reply(status, None))
            with self.assertRaises(ApiError) as cm:
                self.client.list_devices()
            self.assertEqual((cm.exception.status, cm.exception.code), (status, 'redirect'))
        self.api.route('GET', '/v1/devices', reply(200, {'devices': []}))
        self.assertEqual(self.client.list_devices(), [])

    def test_revoke_token(self):
        # Contract change 2: POST /v1/token/revoke, 204; again gives 401.
        self.api.route('POST', '/v1/token/revoke', reply(204, None))
        self.assertTrue(self.client.revoke_token())
        req = self.api.requests[-1]
        self.assertEqual(req.headers['Authorization'], 'Bearer sekret')
        self.api.route('POST', '/v1/token/revoke', reply(401, {'error': 'token_revoked'}))
        self.assertTrue(self.client.revoke_token())
        self.api.route('POST', '/v1/token/revoke', reply(401, {'error': 'invalid_token'}))
        with self.assertRaises(ApiError):
            self.client.revoke_token()

    def test_revoked(self):
        self.api.route('GET', '/v1/devices', reply(401, {'error': 'token_revoked',
                                                         'message': 'revoked'}))
        with self.assertRaises(ApiError) as cm:
            self.client.list_devices()
        self.assertEqual((cm.exception.status, cm.exception.code), (401, 'token_revoked'))

    def test_non_json_error_page(self):
        self.api.route('GET', '/v1/devices', reply(502, b'<html>Bad gateway</html>'))
        with self.assertRaises(ApiError) as cm:
            self.client.list_devices()
        self.assertEqual(cm.exception.status, 502)
        self.assertIsNone(cm.exception.code)

    def test_no_token(self):
        cl = ApiClient(self.api.base, token=None, allow_loopback_http=True)
        with self.assertRaises(ApiError) as cm:
            cl.list_devices()
        self.assertEqual(cm.exception.code, 'not_connected')
        self.assertEqual(self.api.requests, [])

    def test_connection_refused(self):
        self.api.stop()
        with self.assertRaises(NetworkError):
            self.client.list_devices()
        self.api = FakeApi().start()  # for tearDown


def _temp_book(size=200000):
    fd, path = tempfile.mkstemp(suffix='.epub')
    data = os.urandom(size)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    return path, data


class Sessions(WithServer):

    def setUp(self):
        WithServer.setUp(self)
        self.path, self.data = _temp_book()

    def tearDown(self):
        os.remove(self.path)
        WithServer.tearDown(self)

    def headers(self, device='dev1'):
        meta = encode_meta(build_meta('Тест', ['Автор'], 'epub', 'uuid-9', 9))
        return build_session_headers(len(self.data), hashlib.sha256(self.data).hexdigest(),
                                     meta, device)

    def test_create_upload_headers(self):
        self.api.route('POST', '/v1/uploads', reply(201, {'upload': {'id': 'u1', 'offset': 0}}))
        status, data = self.client.create_upload(self.headers())
        self.assertEqual((status, data['upload']['id']), (201, 'u1'))
        h = self.api.requests[-1].headers
        self.assertEqual(h['Authorization'], 'Bearer sekret')
        self.assertEqual(h['Content-Length'], '0')
        self.assertEqual(h['X-Upload-Length'], str(len(self.data)))
        self.assertEqual(h['X-Upload-Sha256'], hashlib.sha256(self.data).hexdigest())
        self.assertEqual(h['X-Device-Id'], 'dev1')
        self.assertEqual(decode_meta(h['X-Meta'])['title'], 'Тест')
        self.assertEqual(self.api.requests[-1].body, b'')

    def test_put_chunk_sends_the_range(self):
        self.api.route('PUT', '/v1/uploads/u%201', reply(200, {'offset': 1100}))
        seen = []
        status, data = self.client.put_chunk('u 1', self.path, 100, 1000,
                                             progress=seen.append)
        self.assertEqual((status, data), (200, {'offset': 1100}))
        req = self.api.requests[-1]
        self.assertEqual(req.body, self.data[100:1100])
        self.assertEqual(req.headers['Upload-Offset'], '100')
        self.assertEqual(req.headers['Content-Length'], '1000')
        self.assertEqual(seen[-1], 1000)

    def test_put_errors(self):
        for status, code in ((409, 'offset_mismatch'), (404, 'upload_not_found'),
                             (422, 'hash_mismatch'), (503, 'busy'), (429, 'quota')):
            with self.subTest(code=code):
                self.api.route('PUT', '/v1/uploads/u1', reply(status, {'error': code, 'offset': 5}))
                with self.assertRaises(ApiError) as cm:
                    self.client.put_chunk('u1', self.path, 0, 10)
                self.assertEqual((cm.exception.status, cm.exception.code), (status, code))

    def test_head_and_delete(self):
        self.api.route('HEAD', '/v1/uploads/u1',
                       lambda h, b: (204, None, {'Upload-Offset': '7', 'Upload-Length': '9'}))
        self.assertEqual(self.client.head_upload('u1'), (7, 9))
        self.api.route('HEAD', '/v1/uploads/u2', reply(404, None))
        with self.assertRaises(ApiError) as cm:
            self.client.head_upload('u2')
        self.assertEqual(cm.exception.code, 'upload_not_found')
        self.api.route('DELETE', '/v1/uploads/u1', reply(204, None))
        self.assertTrue(self.client.delete_upload('u1'))
        self.api.route('DELETE', '/v1/uploads/u1', reply(404, {'error': 'upload_not_found'}))
        self.assertTrue(self.client.delete_upload('u1'))

    def test_abort(self):
        self.api.route('PUT', '/v1/uploads/u1', reply(200, {'offset': 10}))
        ev = threading.Event()
        ev.set()
        with self.assertRaises(C.Aborted):
            self.client.put_chunk('u1', self.path, 0, 10, abort=ev)


if __name__ == '__main__':
    unittest.main()
