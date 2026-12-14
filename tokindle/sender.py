"""Work on one outbox item: export if needed, then upload (D23, D24).

Pure Python, no Calibre imports: the Calibre job passes an exporter
function that copies the book out of the library. run_item() runs in the
job's worker thread; state changes that end the item (sent, failed,
cancelled, back to waiting) are made by the GUI in the job's callback.

probe() is the cheap check made without a native job while the outbox is
held (offline, busy): only when it gets through does a new job start, so
the Jobs panel does not fill with one entry per try while offline.
"""

import os
import shutil
import time

from .client import Aborted, ApiError
from .kindlemail import KINDLE_EMAIL, is_valid_kindle_email, mail_book, mail_headers, needs_kindle_email
from .meta import build_session_headers, encode_meta, sha256_file
from .outbox import FINAL
from .retry import CONNECT, RETRY, Decision, backoff, classify
from .upload import (
    Deferred, LocalError, ProgressMeter, SendResult, check_local_file, parse_session_reply,
    progress_text, upload_book, wait_reason,
)

MIB = 1024 * 1024
FREE_DISK_MARGIN = 200 * MIB
DISK_WAIT = 600
UI_INTERVAL = 0.25


def open_session_id(exc):
    """The open session named by a "503 busy" answer, if any."""
    p = exc.payload if isinstance(exc.payload, dict) else {}
    up = p.get('upload')
    for v in ((up or {}).get('id') if isinstance(up, dict) else None, p.get('uploadId'),
              p.get('openUploadId')):
        if isinstance(v, str) and v:
            return v
    return None


def busy_handler(outbox, item_id, client, log=None):
    """on_busy for upload_book (one open session per account)."""
    def on_busy(exc):
        uid = open_session_id(exc)
        if not uid:
            return None
        owner = outbox.owner_of_upload(uid)
        if owner is None:
            return None  # not ours (another computer?): wait
        if owner['id'] == item_id or owner['state'] in FINAL or not owner.get('copy'):
            # Ours and stale: an older copy of this book, a book that was
            # cancelled or failed while the DELETE could not get through, or
            # a book whose copy is gone (a new export may differ, so those
            # bytes cannot be resumed; and waiting for it could loop with no
            # delay, review M8).
            try:
                client.delete_upload(uid)
            except Exception:
                return None
            if owner['id'] and owner['id'] != item_id:
                # Its session is gone: a later "duplicate" for it must not
                # read as its own finished upload (review M2).
                outbox.update(owner['id'], upload_id=None, session_sha=None)
            if log:
                log('Removed an unfinished upload session of ours (%s)' % uid)
            return 'retry'
        # Another book of ours with its copy ready: it goes first (next_item
        # picks priority items with a copy before anything else).
        outbox.update(owner['id'], priority=True)
        return 'yield'
    return on_busy


def headers_for(item):
    return build_session_headers(item['size'], item['sha256'], encode_meta(item['meta']),
                                 item.get('device_id'),
                                 force_resend=bool(item.get('force_resend')))


def keeps_session(exc):
    """True for refusals after which the server keeps the upload session
    (contract "Wave 2 as built"): quota, a full inbox, a paused device. The
    plugin keeps the copy and the session, so Retry only redoes the finish
    (integration review X4)."""
    if not isinstance(exc, ApiError):
        return False
    return ((exc.status == 429 and exc.code == 'quota') or
            (exc.status == 409 and exc.code == 'inbox_full') or
            (exc.status == 403 and exc.code == 'device_paused'))


def resumed_session(item):
    """True if an earlier job opened a session for these same bytes (review
    M2): only then does a "duplicate" answer mean our own upload finished."""
    return bool(item.get('upload_id')) and bool(item.get('sha256')) and \
        item.get('session_sha') == item['sha256']


def is_mail(item):
    """An item for Send to Kindle email (kindlemail.py), not an e-reader."""
    return (item or {}).get('dest') == KINDLE_EMAIL


def run_item(outbox, item_id, client, exporter=None, notify=None, abort=None, log=None,
             sleep=time.sleep, clock=time.monotonic, kindle_email=None):
    """Export (if needed) and upload one item. Returns a dict:

    {'state': 'sent', 'result': SendResult dict}
    {'state': 'waiting', 'delay': s, 'reason': text, 'family': f,
    }                                                     (long wait: end job)
    Raises Aborted, or the error that ends the item (see retry.classify).
    A Kindle email item (is_mail) is posted to /v1/kindle-mail to
    kindle_email instead, and never opens an upload session.
    """
    say = log or (lambda msg: None)
    item = outbox.get(item_id)
    title, label = item['title'], item.get('label') or 'your e-reader'
    if is_mail(item) and not is_valid_kindle_email(kindle_email):
        raise needs_kindle_email()

    def tell(frac, text):
        if notify is not None:
            notify(frac, text)
        outbox.set_live(item_id, text=text)

    try:
        if not item.get('copy'):
            item = _export(outbox, item, exporter, tell, abort)
        path = os.path.join(outbox.files, item['copy'])
        size = check_local_file(path)
        if size != item['size']:
            raise LocalError('changed', 'The exported copy changed on disk; send the book '
                             'again.')
    except Deferred as d:
        return {'state': 'waiting', 'delay': d.delay, 'reason': str(d.exc),
                'family': d.decision.family}

    meter = ProgressMeter(size, clock=clock)
    last = [0.0]

    def progress(done, status):
        now = clock()
        if done is not None:
            meter.feed(done)
            outbox.set_live(item_id, done=done, total=size)
            if now - last[0] < UI_INTERVAL and done < size:
                return
            last[0] = now
            tell(done / float(size), progress_text(title, label, done, size, meter.rate(),
                                                   meter.eta()))
        else:
            done = meter.samples[-1][1] if meter.samples else 0
            tell(done / float(size), 'Sending \'%s\' to %s: %s' % (title, label, status))

    tell(0.0, 'Sending \'%s\' to %s: connecting' % (title, label))
    if is_mail(item):
        try:
            result = mail_book(client, path, size, mail_headers(item, kindle_email),
                               progress=progress, abort=abort, log=say,
                               level=outbox.hold_level, sleep=sleep, clock=clock)
        except Deferred as d:
            return {'state': 'waiting', 'delay': d.delay, 'reason': wait_reason(d.exc),
                    'family': d.decision.family}
        tell(1.0, 'Emailed \'%s\' to %s' % (title, label))
        return {'state': 'sent', 'result': result}
    try:
        result = upload_book(
            client, path, size, headers_for(item), progress=progress, abort=abort, log=say,
            on_session=lambda uid: outbox.update(item_id, upload_id=uid,
                                                 session_sha=item['sha256']),
            resumed=resumed_session(item),
            on_busy=busy_handler(outbox, item_id, client, say),
            level=outbox.hold_level, sleep=sleep)
    except Deferred as d:
        return {'state': 'waiting', 'delay': d.delay, 'reason': wait_reason(d.exc),
                'family': d.decision.family}
    if result.duplicate and result.state == 'delivered':
        tell(1.0, '%s already downloaded \'%s\'' % (label, title))
    elif result.duplicate:
        tell(1.0, '\'%s\' was already waiting on %s' % (title, label))
    else:
        tell(1.0, 'Sent \'%s\' to %s' % (title, label))
    return {'state': 'sent', 'result': result.to_dict()}


def _export(outbox, item, exporter, tell, abort):
    ext = item.get('server_fmt')
    if not ext:
        # Failed before a format was chosen (review M6); Retry is not offered
        # for these, this is only a guard.
        raise LocalError('format', 'No format was chosen for this book; send it again.')
    path = outbox.copy_path(item['id'], ext)
    need = (item.get('size_estimate') or 0) + FREE_DISK_MARGIN
    try:
        free = shutil.disk_usage(outbox.files).free
    except OSError:
        free = None
    if free is not None and free < need:
        raise Deferred(DISK_WAIT, LocalError('disk', 'Not enough free disk space'),
                       Decision(RETRY, 'server'))
    if exporter is None:
        raise LocalError('library', 'Open the Calibre library this book is in to send it.')
    tell(0.0, 'Exporting \'%s\'' % item['title'])
    try:
        meta = exporter(item, path)
        size = check_local_file(path)
        tell(0.0, 'Checking \'%s\'' % item['title'])
        try:
            sha = sha256_file(path, abort=abort)
        except InterruptedError:
            raise Aborted()
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    outbox.update(item['id'], copy=os.path.basename(path), size=size, sha256=sha, meta=meta)
    return outbox.get(item['id'])


def probe(outbox, item_id, client, rand=None):
    """One cheap request while the outbox is held. Returns:

    'go': the server answered; start a job.
    ('wait', delay, reason): still offline or busy; hold again.
    """
    item = outbox.get(item_id)
    try:
        if is_mail(item):
            # Never an upload session for a Kindle email item.
            client.get_kindle_mail()
        elif item and item.get('copy') and item.get('sha256'):
            # Idempotent: opens (or finds) this book's session; the job
            # then gets the same session back.
            status, data = client.create_upload(headers_for(item))
            got = parse_session_reply(status, data, item['size'])
            if not isinstance(got, SendResult):
                outbox.update(item_id, upload_id=got.id, session_sha=item['sha256'])
        else:
            client.list_devices()
    except Exception as e:
        d = classify(e)
        if d.kind == RETRY and d.family != 'certificate':
            if isinstance(e, ApiError) and e.code == 'busy':
                on_busy = busy_handler(outbox, item_id, client)
                if on_busy(e) in ('retry', 'yield'):
                    return 'go'
            level = outbox.hold_level
            delay = backoff(d, level, rand) if rand else backoff(d, level)
            return ('wait', delay, wait_reason(e))
        return 'go'  # any other answer: let the job deal with it
    return 'go'


def after_failure(exc):
    """What the GUI does with an item whose job ended with exc. Returns:

    ('wait', delay, reason): back to waiting, hold the outbox (a retryable
        error outside the upload loop, which is rare).
    ('connect',): fail this one, hold the rest until Connect.
    ('fail',): fail it with messages.describe_error.
    Certificate errors fail (review I1): upload_book already retried them
    for about 30 s, and only the user can fix the PC's date and time.
    """
    d = classify(exc)
    if d.kind == RETRY and d.family != 'certificate':
        if d.family == 'service':
            return ('wait', backoff(d, 0), wait_reason(exc))
        return ('wait', 60, 'Server problem')
    if d.kind == CONNECT:
        return ('connect',)
    return ('fail',)


def job_outcome(result, killed, failed, exc=None, cancel_set=False, quitting=False):
    """Pure decision for a finished job (review C1). Returns one of
    'sent', 'waiting', 'cancelled', 'requeue' (Calibre is closing) or
    'failed' (then see after_failure).

    A job stopped in the Jobs panel returns {'state': 'cancelled'} instead of
    raising, so that Calibre calls the callback at all; it may also have
    finished the upload just before the Stop took effect.
    """
    state = (result or {}).get('state') if not failed or killed else None
    if state == 'sent':
        return 'sent'
    if quitting and not cancel_set:
        return 'requeue'  # Calibre is closing (it may kill the job): keep it
    if killed or cancel_set or state == 'cancelled' or isinstance(exc, Aborted):
        return 'cancelled'
    if failed:
        return 'failed'
    if state == 'waiting':
        return 'waiting'
    return 'sent'

