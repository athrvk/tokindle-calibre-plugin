"""Upload one prepared book through an upload session (D24). Pure Python.

The Calibre job exports the book into the outbox, writes its metadata into
the copy, hashes it, then calls upload_book() on that copy.

Protocol (build/contract.md, "Wave 2"): POST /v1/uploads opens a session
(or returns the open one for the same book, which is how an upload resumes
after a drop or a restart), then PUT /v1/uploads/:id sends pieces of at most
chunkSize bytes at the server's offset. The last piece answers with the
same 201 body as POST /v1/inbox. A session whose bytes are all there but
whose finish was refused for a passing reason (busy, quota, full inbox,
paused) is finished later with an empty piece at offset == size. Checked
against the server's routes/v1/uploads.mjs (backend commit 445a450, plus
the X-Force-Resend header of D25).

Errors are sorted by retry.classify. Short waits (under IN_JOB_WAIT
seconds in all) happen inside the running job with a status such as
"Server busy, retrying in 20 s". A longer wait raises Deferred: the job
ends, the outbox records the wait, and a new job continues later.
"""

import os
import time

from .client import Aborted, ApiError, CertificateError, NetworkError, ProtocolError
from .retry import RETRY, RETRY_ONCE, backoff, classify

MIB = 1024 * 1024
# Largest file any plan accepts (premium, D18/O30). The server checks the
# real cap per plan; this only avoids pushing a hopeless upload.
MAX_UPLOAD_BYTES = 95 * MIB
DEFAULT_CHUNK = 8 * MIB
MIN_CHUNK = 64 * 1024
MAX_CHUNK = 32 * MIB
# Longest total wait inside one running job; longer waits end the job.
IN_JOB_WAIT = 60
MAX_SESSION_RESTARTS = 3
MAX_OFFSET_FIXES = 5


class Deferred(Exception):
    """Stop this job and try again later. delay: seconds. exc: the cause."""

    def __init__(self, delay, exc, decision):
        self.delay = delay
        self.exc = exc
        self.decision = decision
        Exception.__init__(self, 'try again in %d s: %s' % (delay, exc))


class LocalError(Exception):
    """A problem found on this computer before anything was sent."""

    def __init__(self, code, message):
        self.code = code
        Exception.__init__(self, message)


class SendResult(object):
    __slots__ = ('duplicate', 'item_id', 'device_id', 'device_name',
                 'remaining_today', 'daily_limit', 'state')

    def __init__(self, duplicate=False, item_id=None, device_id=None, device_name=None,
                 remaining_today=None, daily_limit=None, state=None):
        self.duplicate = duplicate
        # The server item's state for a duplicate: 'pending' (still waiting
        # on the e-reader) or 'delivered' (fetched in the last 24 h).
        self.state = state
        self.item_id = item_id
        self.device_id = device_id
        self.device_name = device_name
        self.remaining_today = remaining_today
        self.daily_limit = daily_limit

    def to_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}


def _int_or_none(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def parse_upload_reply(status, data):
    """Turn a 200/201 reply into a SendResult. Anything else is an error.

    201 {item:{id, deviceId, deviceName}, remainingToday}
    200 {duplicate: true, item: {id, state: 'pending' | 'delivered'}}
    A page that only looks like success (an HTML 200, a 204, an empty
    object) raises ProtocolError, so a book is never reported as queued
    when it was not.
    """
    if not isinstance(data, dict):
        raise ProtocolError('upload: HTTP %d without a JSON object' % status)
    item = data.get('item') if isinstance(data.get('item'), dict) else {}
    if status == 200 and data.get('duplicate') is True:
        pass
    elif status == 201 and item.get('id') not in (None, ''):
        pass
    else:
        raise ProtocolError('upload: unexpected reply (HTTP %d)' % status)
    return SendResult(
        duplicate=bool(data.get('duplicate')),
        item_id=item.get('id'),
        device_id=item.get('deviceId'),
        device_name=item.get('deviceName'),
        remaining_today=_int_or_none(data.get('remainingToday')),
        daily_limit=_int_or_none(data.get('dailyLimit')),
        state=item.get('state') if isinstance(item.get('state'), str) else None,
    )


def check_local_file(path):
    try:
        size = os.path.getsize(path)
    except OSError as e:
        raise LocalError('missing', 'The book file could not be read: %s' % e)
    if size <= 0:
        raise LocalError('empty', 'The book file is empty.')
    if size > MAX_UPLOAD_BYTES:
        raise LocalError('too_large', 'This book is %.1f MB. toKindle accepts at most 95 MB '
                         '(20 MB on the free plan).' % (size / float(MIB)))
    return size


class Session(object):
    __slots__ = ('id', 'offset', 'size', 'chunk')

    def __init__(self, id, offset, size, chunk):
        self.id = id
        self.offset = offset
        self.size = size
        self.chunk = chunk


def parse_session_reply(status, data, size):
    """POST /v1/uploads reply: a Session, or a SendResult for a duplicate."""
    if not isinstance(data, dict):
        raise ProtocolError('uploads: HTTP %d without a JSON object' % status)
    if status == 200 and data.get('duplicate') is True:
        return parse_upload_reply(200, data)
    up = data.get('upload')
    if status not in (200, 201) or not isinstance(up, dict) or up.get('id') in (None, ''):
        raise ProtocolError('uploads: unexpected reply (HTTP %d)' % status)
    offset = _int_or_none(up.get('offset'))
    if offset is None:
        offset = 0
    if not 0 <= offset <= size:
        raise ProtocolError('uploads: offset %r outside the file' % up.get('offset'))
    declared = _int_or_none(up.get('size'))
    if declared is not None and declared != size:
        raise ProtocolError('uploads: the server has %d bytes for this session, not %d'
                            % (declared, size))
    chunk = _int_or_none(up.get('chunkSize')) or DEFAULT_CHUNK
    chunk = min(max(chunk, MIN_CHUNK), MAX_CHUNK)
    return Session(str(up['id']), offset, size, chunk)


def _offset_from(exc, size):
    off = _int_or_none(exc.payload.get('offset')) if isinstance(exc.payload, dict) else None
    if off is None or not 0 <= off <= size:
        raise ProtocolError('offset_mismatch without a usable offset')
    return off


def upload_book(client, path, size, headers, progress=None, abort=None, log=None,
                on_session=None, resumed=False, on_busy=None, level=0,
                sleep=time.sleep, clock=time.monotonic, rand=None):
    """Upload path through a session. Returns SendResult.

    headers: from meta.build_session_headers. progress(done_bytes, status)
    is called as bytes go out, and with a status text during waits.
    on_session(upload_id) is called when the server gives a session id.
    on_busy(exc) is called for "503 busy" (one open session per account):
    'retry' (it removed a stale session of ours: try at once), 'yield'
    (another book of ours holds the session: end this job so that book
    goes first) or None (just wait).
    resumed: True if an earlier job opened a session for these same bytes;
    then a "duplicate" answer means our own earlier upload finished (its
    reply was lost), not that the book was already waiting. It becomes
    True here once this job has a session.
    level: back-off step to start from (the outbox's hold level).
    Waits inside the job end after IN_JOB_WAIT seconds of wall time from
    the first error (a request may block for its own timeout as well).
    Raises Deferred for a long wait, Aborted, or the final error.
    """
    say = log or (lambda msg: None)
    state = {'resumed': resumed}
    first_error = None
    hash_retries = 0
    restarts = 0
    busy_fixes = 0
    while True:
        try:
            result = _one_pass(client, path, size, headers, progress, abort, on_session, state)
        except Aborted:
            raise
        except _SessionGone as e:
            restarts += 1
            if restarts > MAX_SESSION_RESTARTS:
                raise e.exc
            say('The upload session expired; starting a new one')
            continue
        except Exception as e:
            d = classify(e)
            if on_busy is not None and isinstance(e, ApiError) and e.code == 'busy':
                what = on_busy(e)
                if what == 'retry' and busy_fixes < 2:
                    busy_fixes += 1
                    continue
                if what == 'yield':
                    raise Deferred(0, e, d)
            if d.kind == RETRY_ONCE and hash_retries < 1:
                hash_retries += 1
                say('The server reported a damaged file; sending it again')
                continue
            if d.kind == RETRY:
                now = clock()
                if first_error is None:
                    first_error = now
                delay = backoff(d, level, rand) if rand else backoff(d, level)
                level += 1
                if d.family == 'service' or now - first_error + delay > IN_JOB_WAIT:
                    if d.family == 'certificate':
                        raise e  # see retry.py: fail, do not wait for days
                    raise Deferred(delay, e, d)
                say('%s; retrying in %d s' % (e, delay))
                if progress:
                    progress(None, '%s, retrying in %d s' % (wait_reason(e), delay))
                _wait(delay, abort, sleep)
                continue
            raise
        return result


class _SessionGone(Exception):
    def __init__(self, exc):
        self.exc = exc
        Exception.__init__(self, str(exc))


SERVICE_MISSING = 'This server does not offer KOReader delivery yet'


def wait_reason(exc):
    """Short words for a status line while waiting."""
    if isinstance(exc, ApiError) and exc.status == 404:
        return SERVICE_MISSING
    if isinstance(exc, ApiError) and exc.code == 'busy' and \
            (exc.payload or {}).get('reason') in ('session_open', 'account'):
        return 'Another upload from this account is running (maybe on another computer)'
    if isinstance(exc, NetworkError):
        return 'No connection'
    if isinstance(exc, CertificateError):
        return 'Secure connection failed'
    if isinstance(exc, ApiError) and exc.status == 429:
        return 'Too many requests'
    if isinstance(exc, ApiError) and exc.code == 'busy':
        return 'Server busy'
    return 'Server problem'


def _one_pass(client, path, size, headers, progress, abort, on_session, state):
    if abort is not None and abort.is_set():
        raise Aborted()
    status, data = client.create_upload(headers)
    got = parse_session_reply(status, data, size)
    if isinstance(got, SendResult):
        if state['resumed']:
            # The last piece reached the server but its answer was lost: the
            # book was queued by our own upload. Not "nothing new was sent".
            got.duplicate = False
        return got
    if on_session:
        on_session(got.id)
    state['resumed'] = True
    offset = got.offset
    fixes = 0
    finish_tries = 0
    if progress:
        progress(offset, None)
    while True:
        if abort is not None and abort.is_set():
            raise Aborted()
        if offset >= size:
            # Every byte is there but the finish did not happen or was
            # refused for a reason that may have passed (busy, quota, inbox
            # full, paused: the server keeps the session). An empty piece at
            # offset == size tries the finish again (routes/v1/uploads.mjs).
            finish_tries += 1
            if finish_tries > 1:
                raise ProtocolError('uploads: all bytes sent but no final answer')
        n = min(got.chunk, size - offset)
        base = offset
        try:
            status, data = client.put_chunk(
                got.id, path, offset, n,
                progress=(lambda sent: progress(base + sent, None)) if progress else None,
                abort=abort)
        except ApiError as e:
            if e.status == 409 and e.code == 'offset_mismatch':
                fixes += 1
                if fixes > MAX_OFFSET_FIXES:
                    raise ProtocolError('uploads: the offset keeps changing')
                offset = _offset_from(e, size)
                if progress:
                    progress(offset, None)
                continue
            if e.status == 404 and e.code == 'upload_not_found':
                raise _SessionGone(e)
            if e.status == 400 and e.code == 'bad_request' and \
                    'interrupted' in (e.server_message or ''):
                # "the upload was interrupted": the server saw the piece stall
                # or break off (PC asleep, network gone). Not the book's
                # fault: ask POST for the offset again.
                raise NetworkError('the server reports an interrupted piece: %s' % e)
            raise
        if status == 201 or (isinstance(data, dict) and isinstance(data.get('item'), dict)):
            # 201 queued, or 200 duplicate (the finish found the same book
            # already waiting on that device).
            return parse_upload_reply(status, data)
        new = _int_or_none(data.get('offset')) if isinstance(data, dict) else None
        if status != 200 or new is None or not offset < new <= size or n == 0:
            raise ProtocolError('uploads: unexpected answer to a piece (HTTP %d)' % status)
        offset = new
        fixes = 0


def _wait(seconds, abort, sleep):
    """Sleep in short steps so a cancel is noticed quickly."""
    left = float(seconds)
    while left > 0:
        if abort is not None and abort.is_set():
            raise Aborted()
        step = min(1.0, left)
        sleep(step)
        left -= step


class ProgressMeter(object):
    """Speed and time left over the last WINDOW seconds (monotonic clock)."""

    WINDOW = 10.0

    def __init__(self, total, clock=time.monotonic):
        self.total = total
        self.clock = clock
        self.samples = []

    def feed(self, done):
        now = self.clock()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.WINDOW:
            self.samples.pop(0)

    def rate(self):
        if len(self.samples) < 2:
            return None
        (t0, d0), (t1, d1) = self.samples[0], self.samples[-1]
        if t1 - t0 < 0.5 or d1 <= d0:
            return None
        return (d1 - d0) / (t1 - t0)

    def eta(self):
        r = self.rate()
        if not r or not self.samples:
            return None
        return max(0.0, (self.total - self.samples[-1][1]) / r)


def format_mb(n):
    mb = n / float(MIB)
    return '%.0f' % mb if mb >= 10 else '%.1f' % mb


def format_duration(seconds):
    s = int(round(seconds))
    if s < 60:
        return '%d s' % s
    if s < 3600:
        return '%d min' % ((s + 30) // 60)
    return '%d h %d min' % (s // 3600, (s % 3600) // 60)


def progress_text(title, label, done, total, rate=None, eta=None):
    """Sending 'Title' to Kobo Clara: 42% (40 of 95 MB), 1.8 MB/s, 30 s left"""
    pct = int(100 * done / total) if total else 0
    text = 'Sending \'%s\' to %s: %d%% (%s of %s MB)' % (
        title, label, pct, format_mb(done), format_mb(total))
    if rate:
        text += ', %.1f MB/s' % (rate / MIB)
    if eta is not None and rate:
        text += ', %s left' % format_duration(eta)
    return text
