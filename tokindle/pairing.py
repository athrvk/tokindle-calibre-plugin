"""Connect this Calibre to a toKindle account (spec sections 4.1 and 12).

Pure Python, no Calibre imports. The GUI runs run_pairing() in a worker
thread and shows the code through the on_code callback.

Flow: pair/start with purpose "calibre"; show the code and open verify_url
in the browser; poll every `interval` seconds (plus 5 s after each
slow_down, as in RFC 8628) until approved, denied or expired.
"""

import time

from .client import (
    APPROVED, DENIED, EXPIRED, PENDING, SLOW_DOWN, Aborted, CertificateError, InsecureUrl,
    NetworkError, check_api_base,
)

MAX_NETWORK_FAILURES = 5
# Contract (build/contract.md): the poll may refuse even after an approval.
DENIED_MESSAGE = 'Pairing refused: device limit reached or denied on the website.'


class PairingError(Exception):
    """Pairing ended without a token. code: denied, expired or network."""

    def __init__(self, code, message):
        self.code = code
        Exception.__init__(self, message)


class PairingResult(object):
    __slots__ = ('token', 'api_base', 'name')

    def __init__(self, token, api_base=None, name=None):
        self.token = token
        self.api_base = api_base
        self.name = name


def _wait(seconds, abort, sleep):
    end = seconds
    step = 0.25
    waited = 0.0
    while waited < end:
        if abort is not None and abort.is_set():
            raise Aborted()
        sleep(step)
        waited += step


def run_pairing(client, name, model, on_code, abort=None, sleep=time.sleep,
                clock=time.monotonic):
    """Run the device-code flow. Returns PairingResult or raises.

    on_code(PairStart) is called once the code is known.
    Raises PairingError, Aborted, CertificateError or client errors.
    """
    start = client.pair_start(name, model)
    on_code(start)
    deadline = clock() + start.expires_in
    interval = start.interval
    failures = 0
    while True:
        _wait(interval, abort, sleep)
        if clock() >= deadline:
            raise PairingError(EXPIRED, 'The code expired. Start again.')
        try:
            result = client.pair_poll(start.device_code)
        except CertificateError:
            raise
        except NetworkError:
            failures += 1
            if failures >= MAX_NETWORK_FAILURES:
                raise PairingError('network', 'Lost the connection to toKindle while waiting '
                                   'for approval. Check your internet connection and try again.')
            continue
        failures = 0
        if result.state == PENDING:
            continue
        if result.state == SLOW_DOWN:
            # The server says how long to wait now; else RFC 8628's +5 s.
            if result.interval:
                interval = max(result.interval, interval)
            else:
                interval += 5
            continue
        if result.state == DENIED:
            # Also answered after an approval if a limit was hit on claim.
            raise PairingError(DENIED, DENIED_MESSAGE)
        if result.state == EXPIRED:
            raise PairingError(EXPIRED, 'The code expired. Start again.')
        if result.state == APPROVED:
            return PairingResult(result.token, result.api_base, result.sender_name)


def adopt_api_base(current, offered, test_call):
    """Decide which API address to keep after pairing (decision D12).

    A new address is accepted only if it is https:// (never plain http, not
    even loopback) and test_call(address) succeeds. Otherwise the current
    address is kept. Returns the address to store.
    """
    if not offered:
        return current
    try:
        offered = check_api_base(offered, allow_loopback_http=False)
    except InsecureUrl:
        return current
    if offered == current:
        return current
    try:
        test_call(offered)
    except Exception:
        return current
    return offered
