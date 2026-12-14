"""HTTP client for the toKindle API (spec section 4). Standard library only.

Pure Python, no Calibre imports, so it can be unit tested with plain Python.

TLS: HTTPS always verifies certificates and host names
(ssl.create_default_context()) and never falls back to an unchecked
connection. Inside Calibre the default context uses Calibre's bundled
Mozilla CA store. Plain http is allowed only for loopback hosts, and only
when the caller asks for it (unit tests against a local server).

Proxies: pass Calibre's get_proxies() result ({'https': 'host:port'}, with
optional "user:pass@"). HTTPS goes through the proxy with a CONNECT tunnel,
and the certificate is still checked against the real API host.
"""

import base64
import http.client
import ipaddress
import json
import re
import ssl
from urllib.parse import quote, urlsplit

from .rotation import ROTATE_HEADER, Tokens

DEFAULT_API_BASE = 'https://api.tokindle.in'
DEFAULT_TIMEOUT = 60
UPLOAD_CHUNK = 64 * 1024
MAX_JSON_BYTES = 1024 * 1024

# Pairing poll states (spec section 4.1).
PENDING = 'authorization_pending'
SLOW_DOWN = 'slow_down'
DENIED = 'denied'
EXPIRED = 'expired'
APPROVED = 'approved'

# Server (routes/v1/pair.mjs): 400 {error: authorization_pending | slow_down |
# denied | expired, message}. The contract note names the RFC 8628 spellings
# access_denied and expired_token; both are accepted too.
_POLL_STATE_ALIASES = {
    'authorization_pending': PENDING,
    'slow_down': SLOW_DOWN,
    'denied': DENIED,
    'access_denied': DENIED,
    'expired': EXPIRED,
    'expired_token': EXPIRED,
}


class ApiError(Exception):
    """The server answered with an HTTP error status.

    status: HTTP status. code: the JSON "error" value, or None when the body
    was not JSON (for example a proxy error page). payload: the parsed JSON
    body, or {}. early: True when the server answered before the whole body
    was sent (it refused the upload up front).
    """

    def __init__(self, status, code=None, message=None, payload=None, early=False):
        self.status = int(status)
        self.code = code
        self.server_message = message
        self.payload = payload or {}
        self.early = early
        Exception.__init__(self, 'HTTP %d%s%s' % (
            self.status, (' ' + code) if code else '', (': ' + message) if message else ''))


class NetworkError(Exception):
    """The request did not get an HTTP answer (connection, DNS, timeout)."""


class CertificateError(Exception):
    """The server's TLS certificate could not be verified.

    Retried briefly inside the job (a hotel or airport network may break
    TLS until you sign in), then the book fails with a "check the date and
    time" message (retry.py). Never sent over an unchecked connection.
    """


class Aborted(Exception):
    """The user cancelled."""


class InsecureUrl(ValueError):
    """An API address that is not https (or not loopback http when allowed)."""


class ProtocolError(Exception):
    """The server answered 2xx with a body we cannot understand."""


def is_loopback_host(host):
    if not host:
        return False
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host.strip('[]')).is_loopback
    except ValueError:
        return False


def check_api_base(url, allow_loopback_http=False):
    """Validate and normalise an API base address. Raises InsecureUrl.

    Accepts https://host[:port][/path]. No user info, query or fragment.
    http:// is accepted only for loopback hosts when allow_loopback_http.
    """
    if not isinstance(url, str) or not url.strip():
        raise InsecureUrl('empty address')
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = parts.hostname
    if not host:
        raise InsecureUrl('no host in %r' % url)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise InsecureUrl('address must not contain user info, query or fragment')
    if scheme == 'https':
        pass
    elif scheme == 'http' and allow_loopback_http and is_loopback_host(host):
        pass
    else:
        raise InsecureUrl('address must start with https://')
    try:
        port = parts.port
    except ValueError:
        raise InsecureUrl('bad port in %r' % url)
    netloc = host if ':' not in host else '[%s]' % host
    if port:
        netloc += ':%d' % port
    path = parts.path.rstrip('/')
    return '%s://%s%s' % (scheme, netloc, path)


def parse_proxy(value):
    """Parse Calibre's proxy value 'user:pass@host:port' or 'host:port'.

    Returns (host, port, proxy_authorization_header_or_None), or None if the
    value cannot be parsed.
    """
    if not value:
        return None
    value = value.strip()
    if '://' in value:
        value = value.split('://', 1)[1]
    value = value.rstrip('/')
    auth = None
    if '@' in value:
        cred, value = value.rsplit('@', 1)
        auth = 'Basic ' + base64.b64encode(cred.encode('utf-8')).decode('ascii')
    host, sep, port = value.rpartition(':')
    if not sep or not host:
        return None
    try:
        port = int(port)
    except ValueError:
        return None
    return host.strip('[]'), port, auth


def make_ssl_context(cafile=None, capath=None):
    """A verifying TLS context.

    With cafile or capath, only that CA bundle is trusted (O33: the plugin
    pins Calibre's bundled Mozilla CA store). Without them, Python's default
    trust store is used. Verification is never turned off.
    """
    if cafile or capath:
        ctx = ssl.create_default_context(cafile=cafile or None, capath=capath or None)
    else:
        ctx = ssl.create_default_context()
    # create_default_context already sets these; state them so nobody
    # "simplifies" them away later.
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _parse_json(raw):
    if not raw:
        return None
    try:
        return json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None


def _error_from_response(status, data, early=False):
    if 300 <= status < 400:
        # http.client never follows redirects. A redirect means a wrong
        # server address or a proxy page, never success.
        return ApiError(status, 'redirect', 'unexpected redirect', {}, early=early)
    code = message = None
    payload = data if isinstance(data, dict) else {}
    if payload:
        code = payload.get('error') if isinstance(payload.get('error'), str) else None
        message = payload.get('message') if isinstance(payload.get('message'), str) else None
    return ApiError(status, code, message, payload, early=early)


class ConnectionSettings(dict):
    """Connection details (api_base, the tokens, user_agent, proxies) for a worker.

    Calibre's ThreadedJob logs its args when a job fails, and that log is
    shown to the user. The repr hides the tokens and any proxy credentials.
    """

    def __repr__(self):
        return '<toKindle connection to %s>' % self.get('api_base')

    __str__ = __repr__


class PairStart(object):
    __slots__ = ('device_code', 'user_code', 'verify_url', 'interval', 'expires_in')

    def __init__(self, device_code, user_code, verify_url, interval, expires_in):
        self.device_code = device_code
        self.user_code = user_code
        self.verify_url = verify_url
        self.interval = interval
        self.expires_in = expires_in

    @property
    def display_code(self):
        c = self.user_code
        return '%s %s' % (c[:3], c[3:]) if len(c) == 6 else c


class PollResult(object):
    __slots__ = ('state', 'token', 'api_base', 'interval', 'message', 'sender_name')

    def __init__(self, state, token=None, api_base=None, interval=None, message=None,
                 sender_name=None):
        self.state = state
        self.token = token
        self.api_base = api_base
        self.interval = interval  # new poll interval from slow_down, if given
        self.message = message
        self.sender_name = sender_name


class ApiClient(object):

    def __init__(self, api_base=DEFAULT_API_BASE, token=None, user_agent='toKindle-Calibre',
                 timeout=DEFAULT_TIMEOUT, proxies=None, ssl_context=None,
                 allow_loopback_http=False, token_next=None):
        self.api_base = check_api_base(api_base, allow_loopback_http)
        parts = urlsplit(self.api_base)
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port
        self.base_path = parts.path
        self.tokens = Tokens(token, token_next)
        self.user_agent = user_agent
        self.timeout = timeout
        self.proxies = proxies or {}
        self.ssl_context = ssl_context
        self.allow_loopback_http = allow_loopback_http

    @property
    def token(self):
        return self.tokens.token

    @token.setter
    def token(self, value):
        self.tokens = Tokens(value)

    # Connection handling

    def _connection(self):
        if self.scheme == 'https':
            ctx = self.ssl_context or make_ssl_context()
            proxy = parse_proxy(self.proxies.get('https') or self.proxies.get('http'))
            if proxy is not None:
                phost, pport, pauth = proxy
                conn = http.client.HTTPSConnection(phost, pport, timeout=self.timeout, context=ctx)
                conn.set_tunnel(self.host, self.port or 443,
                                headers={'Proxy-Authorization': pauth} if pauth else None)
                return conn
            return http.client.HTTPSConnection(self.host, self.port or 443,
                                               timeout=self.timeout, context=ctx)
        # Loopback http, tests only (check_api_base enforced this).
        return http.client.HTTPConnection(self.host, self.port or 80, timeout=self.timeout)

    def _exchange(self, once, auth=True):
        """Run once(headers), which sends one request and returns (resp, raw).

        The only place that picks a token (see rotation.py). If the server
        does not know the new token, the request is sent once more with the
        old one, so the caller never notices.
        """
        while True:
            h = {'User-Agent': self.user_agent, 'Accept': 'application/json'}
            if auth:
                token = self.tokens.pick()
                if not token:
                    raise ApiError(401, 'not_connected',
                                   'This computer is not connected to toKindle')
                h['Authorization'] = 'Bearer ' + token
            resp, raw = once(h)
            data = _parse_json(raw)
            if auth:
                code = data.get('error') if isinstance(data, dict) else None
                if self.tokens.answered(resp.status, code, resp.getheader(ROTATE_HEADER) == '1'):
                    continue
            return resp, data

    @staticmethod
    def _wrap_os_error(e):
        if isinstance(e, ssl.SSLCertVerificationError):
            return CertificateError(str(e))
        if isinstance(e, ssl.SSLError) and 'CERTIFICATE_VERIFY_FAILED' in str(e):
            return CertificateError(str(e))
        return NetworkError('%s: %s' % (type(e).__name__, e))

    def request_json(self, method, path, body=None, auth=True):
        """Send a request with an optional JSON body. Returns (status, data).

        Raises ApiError for HTTP errors, NetworkError, CertificateError.
        """
        payload, headers = None, {}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        return self._send(method, path, payload, headers, auth)

    def _send(self, method, path, payload, headers, auth=True):
        """Send a request with a small body. Returns (status, data)."""
        def once(base_headers):
            conn = self._connection()
            try:
                conn.request(method, self.base_path + path, body=payload,
                             headers=dict(base_headers, **headers))
                resp = conn.getresponse()
                return resp, resp.read(MAX_JSON_BYTES)
            except (OSError, http.client.HTTPException) as e:
                raise self._wrap_os_error(e)
            finally:
                conn.close()

        resp, data = self._exchange(once, auth)
        if resp.status >= 300:
            raise _error_from_response(resp.status, data)
        return resp.status, data

    # Pairing (spec section 4.1)

    def pair_start(self, name, model):
        status, data = self.request_json('POST', '/v1/pair/start', {
            'purpose': 'calibre', 'name': name, 'model': model}, auth=False)
        if not isinstance(data, dict):
            raise ProtocolError('pair/start: no JSON body')
        device_code = data.get('device_code')
        user_code = data.get('user_code')
        verify_url = data.get('verify_url')
        if not isinstance(device_code, str) or not device_code:
            raise ProtocolError('pair/start: no device_code')
        if not isinstance(user_code, str) or not user_code:
            raise ProtocolError('pair/start: no user_code')
        if not isinstance(verify_url, str) or not verify_url.lower().startswith('https://'):
            # Never send the user to a non-https page; they can type the code.
            verify_url = None
        try:
            interval = max(int(data.get('interval') or 5), 1)
        except (TypeError, ValueError):
            interval = 5
        try:
            expires_in = max(int(data.get('expires_in') or 600), 1)
        except (TypeError, ValueError):
            expires_in = 600
        return PairStart(device_code, user_code, verify_url, interval, expires_in)

    def pair_poll(self, device_code):
        """Return a PollResult. The state is one of the module constants.

        Server replies (routes/v1/pair.mjs): 200 {token, api_base, sender}
        once approved; otherwise 400 {error: state, message}, with
        "interval" added on slow_down. A 429 (poll rate limit) is treated as
        slow_down. The poll can answer "denied" even after the user approved.
        """
        try:
            status, data = self.request_json('POST', '/v1/pair/poll',
                                             {'device_code': device_code}, auth=False)
        except ApiError as e:
            state = _POLL_STATE_ALIASES.get(e.code)
            if state is not None:
                interval = e.payload.get('interval')
                if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
                    interval = None
                return PollResult(state, interval=interval, message=e.server_message)
            if e.status == 429:
                return PollResult(SLOW_DOWN)
            raise
        token = data.get('token') if isinstance(data, dict) else None
        if status == 200 and isinstance(token, str) and token:
            api_base = data.get('api_base')
            sender = data.get('sender') if isinstance(data.get('sender'), dict) else {}
            name = sender.get('name')
            return PollResult(APPROVED, token,
                              api_base if isinstance(api_base, str) else None,
                              sender_name=name if isinstance(name, str) else None)
        raise ProtocolError('pair/poll: unexpected reply (HTTP %d)' % status)

    def revoke_token(self):
        """POST /v1/token/revoke with this client's token (contract change 2).

        204 on success. A 401 token_revoked means it was already revoked,
        which is also success. Returns True if the token is now revoked.
        """
        try:
            self.request_json('POST', '/v1/token/revoke')
        except ApiError as e:
            if e.status == 401 and e.code == 'token_revoked':
                return True
            raise
        return True

    def rotate_token(self):
        """POST /v1/token/rotate. Returns the new token, or None if the server
        says this one is too young. Any error means: try another day."""
        status, data = self.request_json('POST', '/v1/token/rotate')
        data = data if isinstance(data, dict) else {}
        if not data.get('rotated'):
            return None
        token = data.get('token')
        # http.client quotes a bad header value in its error, so a token that
        # cannot go into a header is refused here.
        if not isinstance(token, str) or not re.fullmatch(r'[\x21-\x7e]+', token):
            raise ProtocolError('token/rotate: no usable token')
        return token

    # Devices (spec section 4.2, sender-token short form)

    def list_devices(self):
        """Return [{'id', 'name', 'isDefault'}] for the connected account.

        Server (routes/v1/devices.mjs, sender token): 200
        {devices: [{id, name, isDefault}]}. Anything else is an error.
        """
        status, data = self.request_json('GET', '/v1/devices')
        if status != 200:
            raise ProtocolError('devices: unexpected HTTP %d' % status)
        devices = data.get('devices') if isinstance(data, dict) else None
        if not isinstance(devices, list):
            raise ProtocolError('devices: the reply is not {devices: [...]}')
        out = []
        for d in devices:
            if not isinstance(d, dict) or d.get('id') in (None, ''):
                continue
            out.append({
                'id': str(d['id']),
                'name': str(d.get('name') or 'E-reader')[:80],
                'isDefault': bool(d.get('isDefault')),
            })
        return out

    # Upload sessions (contract "Wave 2", D24)

    def create_upload(self, headers):
        """POST /v1/uploads with an empty body. Returns (status, data).

        headers: from meta.build_session_headers. The server runs every
        check that needs no bytes here, and answers 201 {upload: {...}} for a
        new session, 200 {upload: {...}} for the open session of the same
        book (idempotent: this is how an upload resumes after a restart), or
        200 {duplicate: true, ...} when the book is already waiting.
        """
        return self._request('POST', '/v1/uploads', headers)

    def put_chunk(self, upload_id, path, offset, length, progress=None, abort=None):
        """PUT one piece of path (bytes offset..offset+length) to a session.

        Returns (status, data) for a 2xx answer: 200 {offset} or, for the
        last piece, the 201 inbox reply. Raises ApiError for an HTTP error
        (409 offset_mismatch carries the server's offset in its payload),
        NetworkError, CertificateError, or Aborted when abort is set.
        progress(sent_in_this_piece) is called as bytes go out.
        """
        return self._stream('PUT', self._upload_path(upload_id), path, offset, length, {
            'Content-Type': 'application/offset+octet-stream',
            'Upload-Offset': str(int(offset)),
        }, progress, abort)

    def _stream(self, method, full_path, path, offset, length, extra, progress, abort):
        """Send bytes offset..offset+length of a file as the request body.

        Returns (status, data) for a 2xx answer; raises ApiError (early=True
        when the server answered before the whole body was sent),
        NetworkError, CertificateError or Aborted.
        """
        send_error = None

        def once(headers):
            nonlocal send_error
            send_error = None
            headers.update(extra)
            headers['Content-Length'] = str(int(length))
            conn = self._connection()
            try:
                try:
                    conn.putrequest(method, full_path, skip_accept_encoding=True)
                    for k, v in headers.items():
                        conn.putheader(k, v)
                    conn.endheaders()
                except (OSError, http.client.HTTPException) as e:
                    raise self._wrap_os_error(e)
                sent = 0
                with open(path, 'rb') as f:
                    f.seek(offset)
                    while sent < length:
                        if abort is not None and abort.is_set():
                            raise Aborted()
                        chunk = f.read(min(UPLOAD_CHUNK, length - sent))
                        if not chunk:
                            raise NetworkError('the file got shorter while it was being sent')
                        try:
                            conn.send(chunk)
                        except (OSError, http.client.HTTPException) as e:
                            # The server may have refused the piece up front and
                            # closed the socket. Try to read its answer below.
                            send_error = e
                            break
                        sent += len(chunk)
                        if progress is not None:
                            progress(sent)
                try:
                    resp = conn.getresponse()
                    return resp, resp.read(MAX_JSON_BYTES)
                except (OSError, http.client.HTTPException) as e:
                    raise self._wrap_os_error(send_error or e)
            finally:
                conn.close()

        resp, data = self._exchange(once)
        if resp.status >= 300:
            raise _error_from_response(resp.status, data, early=send_error is not None)
        if send_error is not None:
            raise self._wrap_os_error(send_error)
        return resp.status, data

    def head_upload(self, upload_id):
        """HEAD /v1/uploads/:id. Returns (offset, length) as ints.

        Raises ApiError(404, 'upload_not_found') for an unknown or expired
        session (a HEAD answer has no body, so the code is filled in here).
        """
        def once(headers):
            conn = self._connection()
            try:
                conn.request('HEAD', self._upload_path(upload_id), headers=headers)
                resp = conn.getresponse()
                return resp, resp.read()
            except (OSError, http.client.HTTPException) as e:
                raise self._wrap_os_error(e)
            finally:
                conn.close()

        resp, _ = self._exchange(once)
        if resp.status == 404:
            raise ApiError(404, 'upload_not_found', 'upload session not found')
        if resp.status >= 300:
            raise _error_from_response(resp.status, None)
        try:
            return int(resp.getheader('Upload-Offset')), int(resp.getheader('Upload-Length'))
        except (TypeError, ValueError):
            raise ProtocolError('HEAD upload: no Upload-Offset/Upload-Length')

    def delete_upload(self, upload_id):
        """DELETE /v1/uploads/:id (cancel). A 404 counts as done."""
        try:
            self._request('DELETE', self._upload_path(upload_id, full=False), {})
        except ApiError as e:
            if e.status != 404:
                raise
        return True

    # Send to Kindle email (routes/v1/kindleMail.mjs, sender token)

    def get_kindle_mail(self):
        """GET /v1/kindle-mail: the account's saved Kindle address and this
        user's limits, as the server's JSON object (see kindlemail.parse_limits)."""
        status, data = self.request_json('GET', '/v1/kindle-mail')
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError('kindle-mail: unexpected reply (HTTP %d)' % status)
        return data

    def send_kindle_mail(self, path, size, headers, progress=None, abort=None):
        """POST /v1/kindle-mail with the whole file as the body.

        headers: from kindlemail.mail_headers. Only 202 {accepted: true}
        counts: anything else that looks like success raises ProtocolError,
        so a book is never reported as emailed when it was not. Returns
        {'emailed': True, 'remaining_today', 'daily_limit'}.
        """
        extra = dict(headers, **{'Content-Type': 'application/octet-stream'})
        status, data = self._stream('POST', self.base_path + '/v1/kindle-mail', path, 0, size,
                                    extra, progress, abort)
        if status != 202 or not isinstance(data, dict) or data.get('accepted') is not True:
            raise ProtocolError('kindle-mail: unexpected reply (HTTP %d)' % status)

        def count(v):
            return v if isinstance(v, int) and not isinstance(v, bool) else None
        return {'emailed': True, 'remaining_today': count(data.get('remainingToday')),
                'daily_limit': count(data.get('dailyLimit'))}

    def _upload_path(self, upload_id, full=True):
        path = '/v1/uploads/' + quote(str(upload_id), safe='')
        return self.base_path + path if full else path

    def _request(self, method, path, headers):
        """A request with no body and extra headers. Returns (status, data)."""
        return self._send(method, path, b'', dict(headers, **{'Content-Length': '0'}))
