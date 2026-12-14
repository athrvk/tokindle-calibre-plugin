"""A tiny local toKindle API for tests (http.server on 127.0.0.1)."""

import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Recorded(object):
    def __init__(self, method, path, headers, body):
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body


class FakeApi(object):
    """Routes map (method, path) to a list of responders, used in order.

    A responder is a callable(handler, body) -> (status, payload) where payload
    is a dict (sent as JSON), bytes (sent raw), or None (empty body). The last
    responder repeats. The special status 'drop' closes the connection
    without an answer.
    """

    def __init__(self, tls=None):
        """tls: optional (certfile, keyfile) to serve HTTPS instead of HTTP."""
        self.routes = {}
        self.tls = tls
        self.requests = []
        # Paths answered before the body is read (server refuses up front).
        self.early_paths = set()
        self.lock = threading.Lock()
        # dynamic(method, path, headers, body) -> response or None: checked
        # before the fixed routes (UploadSessions uses it).
        self.dynamic = None
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get('Content-Length') or 0)
                early = self.path in api.early_paths
                body = self.rfile.read(length) if length and not early else b''
                if early:
                    self.close_connection = True
                with api.lock:
                    api.requests.append(Recorded(self.command, self.path, dict(self.headers), body))
                    seq = api.routes.get((self.command, self.path))
                    if seq and len(seq) > 1:
                        responder = seq.pop(0)
                    elif seq:
                        responder = seq[0]
                    else:
                        responder = None
                    out = None
                    if api.dynamic is not None and not seq:
                        out = api.dynamic(self.command, self.path, self.headers, body)
                if out is None:
                    out = responder(self, body) if responder else (404, {'error': 'not_found'})
                status, payload = out[0], out[1]
                extra = out[2] if len(out) > 2 else {}
                if status == 'drop':
                    self.close_connection = True
                    try:
                        self.connection.shutdown(2)
                    except OSError:
                        pass
                    return
                if isinstance(payload, dict) or isinstance(payload, list):
                    raw = json.dumps(payload).encode('utf-8')
                    ctype = 'application/json'
                elif payload is None:
                    raw = b''
                    ctype = None
                else:
                    raw = payload
                    ctype = 'text/html'
                self.send_response(status)
                if ctype:
                    self.send_header('Content-Type', ctype)
                for k, v in extra.items():
                    self.send_header(k, v)
                if self.command != 'HEAD':
                    self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_HEAD = do_DELETE = _handle

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass  # clients in tests hang up on purpose

        self.server = Server(('127.0.0.1', 0), Handler)
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(*tls)
            self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05},
                                       daemon=True)

    @property
    def base(self):
        scheme = 'https' if self.tls else 'http'
        return '%s://127.0.0.1:%d' % (scheme, self.server.server_address[1])

    def route(self, method, path, *responders):
        with self.lock:
            self.routes[(method, path)] = list(responders)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def reply(status, payload=None):
    return lambda handler, body: (status, payload)


class KindleMail(object):
    """A stateful model of GET and POST /v1/kindle-mail (Calibre to Kindle
    email, server routes/v1/kindleMail.mjs).

    mails lists what was mailed: (address, body, meta). A repeated
    Idempotency-Key answers 202 again without a second mail; the same key
    with other bytes is refused. faults are one-shot, used in order:
        ('post', status, payload[, headers])  answer the next POST with this
        ('lose_reply',)                       mail the next POST, then drop
    """

    MIB = 1024 * 1024

    def __init__(self, api, saved=None, premium=False, daily_limit=2,
                 approved='toKindle@icloud.com'):
        self.api = api
        self.saved = saved
        self.premium = premium
        self.max_bytes = (10 if premium else 3) * self.MIB
        self.daily_limit = None if premium else daily_limit
        self.used = 0
        self.approved = approved
        self.keys = {}
        self.mails = []
        self.faults = []
        # Chained after an UploadSessions model made earlier on the same api.
        self.next = api.dynamic
        api.dynamic = self.handle

    def _fault(self, kind):
        for f in self.faults:
            if f[0] == kind:
                self.faults.remove(f)
                return f
        return None

    def _remaining(self):
        return None if self.daily_limit is None else max(0, self.daily_limit - self.used)

    def handle(self, method, path, headers, body):
        import hashlib
        import re
        if path != '/v1/kindle-mail':
            return self.next(method, path, headers, body) if self.next else None
        if method == 'GET':
            return 200, {'kindleEmail': self.saved, 'plan': 'premium' if self.premium else 'free',
                         'maxBytes': self.max_bytes, 'formats': ['epub', 'pdf'],
                         'dailyLimit': self.daily_limit, 'remainingToday': self._remaining(),
                         'approvedSender': self.approved}
        if method != 'POST':
            return None
        f = self._fault('post')
        if f:
            return f[1], f[2], (f[3] if len(f) > 3 else {})
        key = headers.get('Idempotency-Key') or ''
        if not re.match(r'^[A-Za-z0-9._:-]{1,128}$', key):
            return 400, {'error': 'bad_request', 'message': 'Idempotency-Key is required'}
        sha = (headers.get('X-Upload-Sha256') or '').lower()
        if key in self.keys:
            if self.keys[key] != sha:
                return 400, {'error': 'bad_request',
                             'message': 'this Idempotency-Key was used for another file'}
            return 202, {'accepted': True, 'dailyLimit': self.daily_limit,
                         'remainingToday': self._remaining()}
        address = (headers.get('X-Kindle-Email') or self.saved or '').strip().lower()
        if not re.match(r'^[a-z0-9._%+-]+@kindle\.com$', address):
            return 400, {'error': 'bad_kindle_email', 'message': 'enter your Kindle email'}
        if int(headers.get('Content-Length') or 0) > self.max_bytes:
            return 413, {'error': 'too_large', 'message': 'too large', 'maxBytes': self.max_bytes}
        if self.daily_limit is not None and self.used >= self.daily_limit:
            return 429, {'error': 'quota', 'message': 'quota', 'dailyLimit': self.daily_limit,
                         'resetAt': '2099-01-01T00:00:00Z',
                         'upgradeUrl': 'https://tokindle.in/app/plan'}
        if hashlib.sha256(body).hexdigest() != sha:
            return 400, {'error': 'hash_mismatch', 'message': 'the file changed on the way'}
        self.keys[key] = sha
        self.used += 1
        self.mails.append((address, body, headers.get('X-Meta')))
        if self.saved is None:
            self.saved = address
        if self._fault('lose_reply'):
            return 'drop', None
        return 202, {'accepted': True, 'dailyLimit': self.daily_limit,
                     'remainingToday': self._remaining()}


class UploadSessions(object):
    """A stateful model of the upload-session routes (contract "Wave 2").

    One open session per account; POST is idempotent by sha256 + size; PUT
    appends at the server's offset; the last piece checks the sha256 and
    answers like POST /v1/inbox. faults is a list of one-shot faults,
    used in order by the request they match:
        ('post', status, payload)    answer the next POST with this
        ('put_drop', n)              keep only n bytes of the next PUT, drop
        ('put_lose_final',)          finish the next last piece, then drop
        ('put_status', status, payload)  (at the last piece: a refused finish
                                      that keeps the bytes and the session)
        ('finish_status', status, payload)  refuse the next finish (the last
                                      piece); bytes and session are kept
        ('put_corrupt',)             flip a byte of the next last piece
        ('expire',)                  forget the session before the next PUT
    deliver(sha) marks a finished book as fetched by the e-reader: a POST
    of the same bytes then answers duplicate with state 'delivered', unless
    it has X-Force-Resend: 1 (D25). forced lists the POSTs that had it.
    """

    def __init__(self, api, chunk=8 * 1024 * 1024, daily_limit=2):
        self.api = api
        self.chunk = chunk
        self.sessions = {}
        self.finished = {}
        self.faults = []
        self.deleted = []
        self.daily_limit = daily_limit
        self.remaining = daily_limit
        self.put_bytes = 0
        self.seq = 0
        self.forced = []
        api.dynamic = self.handle

    def deliver(self, sha):
        self.finished[sha]['state'] = 'delivered'

    def _fault(self, kind):
        for f in self.faults:
            if f[0] == kind:
                self.faults.remove(f)
                return f
        return None

    def _session(self, s):
        return {'upload': {'id': s['id'], 'offset': len(s['data']), 'size': s['size'],
                           'chunkSize': self.chunk, 'expiresAt': '2099-01-01T00:00:00Z'}}

    def handle(self, method, path, headers, body):
        import hashlib
        if path == '/v1/uploads' and method == 'POST':
            f = self._fault('post')
            if f:
                return f[1], f[2]
            sha = (headers.get('X-Upload-Sha256') or '').lower()
            size = int(headers.get('X-Upload-Length') or 0)
            force = headers.get('X-Force-Resend') == '1'
            if force:
                self.forced.append(sha)
            done = self.finished.get(sha)
            if done is not None and (done.get('state', 'pending') == 'pending' or not force):
                return 200, {'duplicate': True, 'item': done}
            for s in self.sessions.values():
                if s['sha'] == sha and s['size'] == size:
                    return 200, self._session(s)
            if self.sessions:
                other = next(iter(self.sessions.values()))
                return 503, {'error': 'busy', 'message': 'another book from this account is '
                             'still uploading', 'reason': 'session_open',
                             'uploadId': other['id'], 'retryAfterSeconds': 30}
            self.seq += 1
            s = {'id': 'up%d' % self.seq, 'sha': sha, 'size': size, 'data': bytearray(),
                 'meta': headers.get('X-Meta'), 'device': headers.get('X-Device-Id')}
            self.sessions[s['id']] = s
            return 201, self._session(s)
        if not path.startswith('/v1/uploads/'):
            return None
        uid = path[len('/v1/uploads/'):]
        if self._fault('expire') and uid in self.sessions and method == 'PUT':
            del self.sessions[uid]
        s = self.sessions.get(uid)
        if method == 'DELETE':
            self.deleted.append(uid)
            if s is None:
                return 404, {'error': 'upload_not_found'}
            del self.sessions[uid]
            return 204, None
        if s is None:
            return 404, {'error': 'upload_not_found', 'message': 'no such upload'}
        if method == 'HEAD':
            return 204, None, {'Upload-Offset': str(len(s['data'])),
                               'Upload-Length': str(s['size'])}
        if method != 'PUT':
            return None
        offset = int(headers.get('Upload-Offset') or -1)
        if offset != len(s['data']):
            return 409, {'error': 'offset_mismatch', 'offset': len(s['data'])}
        f = self._fault('put_status')
        if f:
            if f[1] == 200 or len(s['data']) + len(body) < s['size']:
                return f[1], f[2]
            # A refusal at the finish: the bytes stay, the session stays.
            s['data'] += body
            self.put_bytes += len(body)
            return f[1], f[2]
        if len(body) > self.chunk:
            return 413, {'error': 'too_large'}
        if len(s['data']) + len(body) >= s['size']:
            f = self._fault('finish_status')
            if f:
                s['data'] += body
                self.put_bytes += len(body)
                return f[1], f[2]
        f = self._fault('put_drop')
        if f:
            s['data'] += body[:f[1]]
            self.put_bytes += f[1]
            return 'drop', None
        if len(s['data']) + len(body) >= s['size'] and self._fault('put_corrupt') and body:
            body = bytes([body[0] ^ 0xFF]) + body[1:]
        s['data'] += body
        self.put_bytes += len(body)
        if not body and len(s['data']) < s['size']:
            return 400, {'error': 'bad_piece', 'message': 'an empty piece is only allowed at '
                         'the end of the book'}
        if len(s['data']) < s['size']:
            return 200, {'offset': len(s['data'])}
        if hashlib.sha256(bytes(s['data'])).hexdigest() != s['sha']:
            s['data'] = bytearray()
            return 400, {'error': 'hash_mismatch', 'message': 'the file changed on the way',
                         'offset': 0}
        del self.sessions[uid]
        item = {'id': 'item-' + uid, 'deviceId': s['device'] or 'd1', 'deviceName': 'Kobo Clara',
                'state': 'pending'}
        self.finished[s['sha']] = item
        self.remaining -= 1
        if self._fault('put_lose_final'):
            return 'drop', None
        return 201, {'item': item, 'remainingToday': self.remaining,
                     'dailyLimit': self.daily_limit}
