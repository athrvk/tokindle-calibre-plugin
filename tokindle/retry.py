"""What to do after an upload error (D23). Pure Python, no Calibre imports.

classify(exc) gives one Decision:

- RETRY: try again later, with back-off. Network errors, every 5xx
  including "503 busy" (contract corrections, item 4), and a 429
  that is not the daily quota. These errors are about the account or the
  network, not the book, so the whole outbox waits (outbox.hold), and the
  wait never gives up (load review I4). Certificate errors are RETRY
  with family 'certificate': retried only inside the job (a hotel or
  airport network may break TLS until you sign in), then they fail, so a
  wrong PC clock is reported at once instead of waiting for days.
- RETRY_ONCE: "hash_mismatch" (the file was damaged on the way). The
  server restarts the session at 0; one more try, then FAIL.
- RETRY, family 'service': a plain 404 (no code, or "not_found"). The
  server does not offer KOReader delivery (its delivery flag is off) or
  the server address is wrong. The outbox waits an hour at a time and the
  user is told once; the books are kept, not failed one by one.
- CONNECT: any 401. The book fails and the outbox waits until this
  computer is connected again. Only "token_revoked" also forgets the token
  (contract corrections, item 2).
- FAIL: everything that another try cannot fix: the daily quota, too
  large, unsupported type, removed device, paused device, full inbox, DRM,
  blocked account, bad metadata, a redirect, a reply we cannot read, and
  problems with the local file. The book becomes a failed outbox item
  with a clear message and a Retry button.
"""

import random

from .client import ApiError, CertificateError, NetworkError

RETRY = 'retry'
RETRY_ONCE = 'retry_once'
CONNECT = 'connect'
FAIL = 'fail'

# Back-off steps in seconds. Network waits stay short (at most a minute) so
# a returning connection is noticed quickly; each try costs one small
# request. Server waits grow to 5 minutes.
NETWORK_STEPS = (5, 10, 20, 40, 60)
SERVER_STEPS = (10, 20, 40, 80, 160, 300)
SERVICE_STEPS = (3600,)
JITTER = 0.2


class Decision(object):
    __slots__ = ('kind', 'family', 'hint')

    def __init__(self, kind, family=None, hint=None):
        self.kind = kind
        self.family = family  # 'network', 'server', 'certificate' or 'service'
        self.hint = hint      # server's suggested wait in seconds, if any

    def __repr__(self):
        return 'Decision(%s, %s, %s)' % (self.kind, self.family, self.hint)


def _hint(exc):
    v = exc.payload.get('retryAfterSeconds') if isinstance(exc.payload, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        return None
    return float(v)


def classify(exc):
    if isinstance(exc, NetworkError):
        return Decision(RETRY, 'network')
    if isinstance(exc, CertificateError):
        return Decision(RETRY, 'certificate')
    if not isinstance(exc, ApiError):
        return Decision(FAIL)
    s, code = exc.status, exc.code
    if s == 401:
        return Decision(CONNECT)
    if 300 <= s < 400:
        return Decision(FAIL)
    if s == 429:
        if code == 'quota':
            return Decision(FAIL)
        return Decision(RETRY, 'server', _hint(exc))
    if s >= 500:
        return Decision(RETRY, 'server', _hint(exc))
    if s == 408:
        return Decision(RETRY, 'network')
    if s == 404 and code in (None, 'not_found'):
        return Decision(RETRY, 'service')
    if code == 'hash_mismatch':
        return Decision(RETRY_ONCE)
    return Decision(FAIL)


def backoff(decision, level, rand=random.random):
    """Seconds to wait before try number level+1 (level 0 = first wait).

    A server hint (Retry-After, retryAfterSeconds) is respected: the wait
    is never shorter than the hint (integration review X3), so "full, 300 s"
    waits 300 s, while a short hint such as "locked, 5 s" still follows our
    own growing steps.
    """
    if decision.family == 'network':
        steps = NETWORK_STEPS
    elif decision.family == 'service':
        steps = SERVICE_STEPS
    else:
        steps = SERVER_STEPS
    base = steps[min(max(level, 0), len(steps) - 1)]
    wait = base * (1 + JITTER * (2 * rand() - 1))
    if decision.hint is not None:
        wait = max(wait, float(decision.hint))
    return max(1.0, wait)
