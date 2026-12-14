"""Send to Kindle email (D19, M6). Pure Python, no Calibre imports.

The plugin posts the whole book to POST /v1/kindle-mail and the server
emails it, as it is, to the user's @kindle.com address. Free: EPUB or PDF
up to 3 MB, inside the 2 sends a day shared by every send. Premium: up to
10 MB, no daily limit. The server answers 202 only after every check; the
plugin never says "Delivered" (Amazon's own refusals never reach us).

An outbox item with dest == KINDLE_EMAIL goes here and never to the upload
sessions of sender.run_item; items without dest are e-reader sends, as
before. The Kindle address is the plugin's own copy (Settings, "Kindle
email"), read when the book is sent; it is never written to a log.

Idempotency-Key: "<outbox item id>.<first 16 hex of the file's sha256>".
A retry of the same bytes (lost reply, restart) is answered from the first
send and mails nothing more; a re-exported copy with other bytes gets a
new key, so it never collides with the old one.
"""

import re
import time

from .client import Aborted, ApiError
from .formats import (
    NEVER_CONVERT_FROM, TARGET, Choice, NoUsableFormat, _normalise, guard_conversion,
)
from .meta import encode_meta
from .retry import RETRY, RETRY_ONCE, backoff, classify
from .upload import IN_JOB_WAIT, Deferred, LocalError, _wait, wait_reason

KINDLE_EMAIL = 'kindle-email'      # outbox item dest, and the default-destination id
LABEL = 'Kindle (email)'
APPROVED_SENDER = 'toKindle@icloud.com'
FORMATS = ('EPUB', 'PDF')
MIB = 1024 * 1024
FREE_MAX_MB = 3
PREMIUM_MAX_MB = 10

# Same rule as the server (utils/kindleEmail.mjs). It also keeps line
# breaks and other header tricks out of X-Kindle-Email.
_PATTERN = re.compile(r'[a-z0-9._%+-]+@kindle\.com')   # used with fullmatch
# The approved sender is shown on screen: a plain address only, nothing that
# a label could read as rich text.
_SENDER = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}')


def normalize_kindle_email(value):
    """Trim, lowercase, drop one trailing dot (as the server does)."""
    if not isinstance(value, str):
        return ''
    value = value.strip().lower()
    return value[:-1] if value.endswith('.') else value


def is_valid_kindle_email(value):
    return bool(_PATTERN.fullmatch(normalize_kindle_email(value)))


def plain_sender(value):
    """The server's approvedSender if it is a plain address, else ours."""
    if isinstance(value, str) and _SENDER.fullmatch(value):
        return value
    return APPROVED_SENDER


def forget_kindle(prefs):
    """Disconnect or a new connection: the next person on this computer must
    not mail to the last one's Kindle."""
    prefs['kindle_email'] = ''
    prefs['kindle_approved_sender'] = APPROVED_SENDER
    prefs['kindle_sender_reminded'] = False


def idempotency_key(item_id, sha256_hex):
    return '%s.%s' % (item_id, sha256_hex.lower()[:16])


def mail_headers(item, kindle_email):
    """Headers for POST /v1/kindle-mail, without Content-Length and
    Content-Type (the client sets them) and without Authorization."""
    return {
        'X-Kindle-Email': normalize_kindle_email(kindle_email),
        'X-Meta': encode_meta(item['meta']),
        'X-Upload-Sha256': item['sha256'].lower(),
        'Idempotency-Key': idempotency_key(item['id'], item['sha256']),
    }


def parse_limits(data):
    """GET /v1/kindle-mail -> {kindle_email, plan, max_bytes, daily_limit,
    remaining_today, approved_sender}. A saved address the server would not
    take reads as None."""
    data = data if isinstance(data, dict) else {}

    def count(v):
        return v if isinstance(v, int) and not isinstance(v, bool) else None
    saved = data.get('kindleEmail')
    return {
        'kindle_email': normalize_kindle_email(saved) if is_valid_kindle_email(saved) else None,
        'plan': 'premium' if data.get('plan') == 'premium' else 'free',
        'max_bytes': count(data.get('maxBytes')),
        'daily_limit': count(data.get('dailyLimit')),
        'remaining_today': count(data.get('remainingToday')),
        'approved_sender': plain_sender(data.get('approvedSender')),
    }


# Format (the design's "Plugin" section): EPUB or PDF as they are, anything
# else converted to EPUB by Calibre. The e-reader rule (formats.py, D16)
# stays as it is.

def choose_kindle_format(available, convertible=None):
    have = _normalise(available)
    for f in FORMATS:
        if f in have:
            return Choice(f)
    conv =None if convertible is None else _normalise(convertible)
    if any(f not in NEVER_CONVERT_FROM and (conv is None or f in conv) for f in have):
        return Choice(TARGET, convert=True)
    raise NoUsableFormat(have)


def guard_kindle_conversion(choice, available, calibre_input=None):
    """guard_conversion, but a DjVu or comic fallback cannot be emailed."""
    out = guard_conversion(choice, available, calibre_input)
    if out.fmt not in FORMATS:
        raise NoUsableFormat(_normalise(available))
    return out


# Errors found before the upload

def too_big(plan):
    if plan == 'premium':
        text = ('Too big. Email takes up to %d MB. Send it to your e-reader instead.'
                % PREMIUM_MAX_MB)
    else:
        text = ('Too big. Free sends up to %d MB. Premium sends up to %d MB.'
                % (FREE_MAX_MB, PREMIUM_MAX_MB))
    e = LocalError('too_large', text)
    e.plan = plan
    return e


def needs_kindle_email():
    return LocalError('kindle_email', 'Needs Kindle email. Add your Kindle email to send.')


# The send, with the same waits as an upload (upload.upload_book)

def mail_book(client, path, size, headers, progress=None, abort=None, log=None, level=0,
              sleep=time.sleep, clock=time.monotonic, rand=None):
    """Check the size against the plan, then post the book. Returns
    {'emailed': True, 'remaining_today', 'daily_limit'}.

    progress(done_bytes, status) as in upload_book. Short waits (a lost
    answer, "busy, in progress") are retried here with the same
    Idempotency-Key; longer ones raise Deferred. Raises Aborted, LocalError
    (too big) or the error that ends the item.
    """
    say = log or (lambda msg: None)
    limits = None
    first_error = None
    hash_retries = 0
    while True:
        try:
            if abort is not None and abort.is_set():
                raise Aborted()
            if limits is None:
                limits = parse_limits(client.get_kindle_mail())
            if limits['max_bytes'] is not None and size > limits['max_bytes']:
                raise too_big(limits['plan'])
            if progress:
                progress(0, None)
            return client.send_kindle_mail(
                path, size, headers,
                progress=(lambda sent: progress(sent, None)) if progress else None, abort=abort)
        except (Aborted, LocalError):
            raise
        except Exception as e:
            d = classify(e)
            if d.kind == RETRY_ONCE and hash_retries < 1:
                hash_retries += 1
                say('The server reported a damaged file; sending it again')
                continue
            if d.kind != RETRY:
                raise
            now = clock()
            if first_error is None:
                first_error = now
            delay = backoff(d, level, rand) if rand else backoff(d, level)
            level += 1
            if d.family == 'service' or now - first_error + delay > IN_JOB_WAIT:
                if d.family == 'certificate':
                    raise
                raise Deferred(delay, e, d)
            say('%s; retrying in %d s' % (_safe(e), delay))
            if progress:
                progress(None, '%s, retrying in %d s' % (wait_reason(e), delay))
            _wait(delay, abort, sleep)


def _safe(exc):
    """The error for the job log. The server's messages never repeat the
    address, but the log line is cut to the status and code to be sure."""
    if isinstance(exc, ApiError):
        return 'HTTP %d%s' % (exc.status, (' ' + exc.code) if exc.code else '')
    return str(exc)
