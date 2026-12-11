import threading
import unittest

import support  # noqa: F401
from tokindle.client import (
    APPROVED, DENIED, EXPIRED, PENDING, SLOW_DOWN, Aborted, CertificateError, NetworkError,
    PairStart, PollResult,
)
from tokindle.pairing import PairingError, adopt_api_base, run_pairing


class Clock(object):
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t


class FakeClient(object):
    def __init__(self, polls, interval=5, expires_in=600):
        self.polls = list(polls)
        self.start = PairStart('dc', '123456', 'https://tokindle.in/connect?code=123456',
                               interval, expires_in)
        self.poll_times = []
        self.clock = None

    def pair_start(self, name, model):
        self.started = (name, model)
        return self.start

    def pair_poll(self, device_code):
        assert device_code == 'dc'
        self.poll_times.append(self.clock.t)
        item = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if isinstance(item, Exception):
            raise item
        return item


class RunPairing(unittest.TestCase):

    def run_flow(self, polls, abort=None, **kw):
        clock = Clock()
        cl = FakeClient(polls, **kw)
        cl.clock = clock
        codes = []
        try:
            return run_pairing(cl, 'PC', 'calibre', codes.append, abort=abort,
                               sleep=clock.sleep, clock=clock.now), cl, codes
        finally:
            self.assertEqual(codes, [cl.start])

    def test_approved_after_pending_and_slow_down(self):
        res, cl, _ = self.run_flow([PollResult(PENDING), PollResult(SLOW_DOWN),
                                    PollResult(PENDING),
                                    PollResult(APPROVED, 'TOKEN', 'https://api.tokindle.in')])
        self.assertEqual((res.token, res.api_base), ('TOKEN', 'https://api.tokindle.in'))
        self.assertEqual(cl.started, ('PC', 'calibre'))
        self.assertEqual(cl.poll_times, [5, 10, 20, 30])  # +5 s after slow_down

    def test_server_interval_on_slow_down(self):
        res, cl, _ = self.run_flow([PollResult(SLOW_DOWN, interval=10), PollResult(PENDING),
                                    PollResult(APPROVED, 'T', sender_name='MSI')])
        self.assertEqual(cl.poll_times, [5, 15, 25])
        self.assertEqual(res.name, 'MSI')

    def test_denied(self):
        # Contract: denied can come even after an approval (limit on claim).
        with self.assertRaises(PairingError) as cm:
            self.run_flow([PollResult(DENIED)])
        self.assertEqual(cm.exception.code, DENIED)
        self.assertEqual(str(cm.exception),
                         'Pairing refused: device limit reached or denied on the website.')

    def test_expired_by_server(self):
        with self.assertRaises(PairingError) as cm:
            self.run_flow([PollResult(EXPIRED)])
        self.assertEqual(cm.exception.code, EXPIRED)

    def test_expired_by_clock(self):
        with self.assertRaises(PairingError) as cm:
            self.run_flow([PollResult(PENDING)], expires_in=12)
        self.assertEqual(cm.exception.code, EXPIRED)

    def test_network_blips_tolerated(self):
        res, _, _ = self.run_flow([NetworkError('x'), NetworkError('y'),
                                   PollResult(APPROVED, 'T')])
        self.assertEqual(res.token, 'T')

    def test_network_gives_up(self):
        with self.assertRaises(PairingError) as cm:
            self.run_flow([NetworkError('x')])
        self.assertEqual(cm.exception.code, 'network')

    def test_certificate_error_stops(self):
        with self.assertRaises(CertificateError):
            self.run_flow([CertificateError('bad cert')])

    def test_abort(self):
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Aborted):
            self.run_flow([PollResult(PENDING)], abort=ev)


class AdoptApiBase(unittest.TestCase):
    CUR = 'https://api.tokindle.in'

    def test_keeps_current_when_none(self):
        self.assertEqual(adopt_api_base(self.CUR, None, lambda b: None), self.CUR)

    def test_accepts_https_that_answers(self):
        calls = []
        got = adopt_api_base(self.CUR, 'https://api2.tokindle.in/', calls.append)
        self.assertEqual(got, 'https://api2.tokindle.in')
        self.assertEqual(calls, ['https://api2.tokindle.in'])

    def test_rejects_http_even_loopback(self):
        for bad in ('http://127.0.0.1:8080', 'http://api.tokindle.in', 'ftp://x', 'https://u:p@h'):
            with self.subTest(bad=bad):
                calls = []
                self.assertEqual(adopt_api_base(self.CUR, bad, calls.append), self.CUR)
                self.assertEqual(calls, [])

    def test_rejects_when_test_call_fails(self):
        def boom(base):
            raise NetworkError('down')
        self.assertEqual(adopt_api_base(self.CUR, 'https://new.tokindle.in', boom), self.CUR)


if __name__ == '__main__':
    unittest.main()
