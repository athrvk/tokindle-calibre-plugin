import unittest

import support  # noqa: F401
from tokindle.client import ApiError, CertificateError, NetworkError, ProtocolError
from tokindle.retry import CONNECT, FAIL, RETRY, RETRY_ONCE, backoff, classify
from tokindle.upload import LocalError


class Classify(unittest.TestCase):

    def test_table(self):
        cases = [
            (NetworkError('x'), RETRY, 'network'),
            (CertificateError('x'), RETRY, 'certificate'),
            (ApiError(503, 'busy'), RETRY, 'server'),
            (ApiError(500), RETRY, 'server'),
            (ApiError(502, None), RETRY, 'server'),
            (ApiError(429, 'rate_limited'), RETRY, 'server'),
            (ApiError(408), RETRY, 'network'),
            (ApiError(400, 'hash_mismatch'), RETRY_ONCE, None),
            (ApiError(422, 'hash_mismatch'), RETRY_ONCE, None),
            (ApiError(401, 'token_revoked'), CONNECT, None),
            (ApiError(401, 'invalid_token'), CONNECT, None),
            (ApiError(429, 'quota'), FAIL, None),
            (ApiError(413, 'too_large'), FAIL, None),
            (ApiError(415, 'unsupported'), FAIL, None),
            (ApiError(404, 'device_not_found'), FAIL, None),
            (ApiError(403, 'device_paused'), FAIL, None),
            (ApiError(403, 'blocked'), FAIL, None),
            (ApiError(409, 'inbox_full'), FAIL, None),
            (ApiError(422, 'drm'), FAIL, None),
            (ApiError(400, 'bad_meta'), FAIL, None),
            (ApiError(302, 'redirect'), FAIL, None),
            (ProtocolError('x'), FAIL, None),
            (LocalError('missing', 'x'), FAIL, None),
            (RuntimeError('x'), FAIL, None),
        ]
        for exc, kind, family in cases:
            with self.subTest(exc=repr(exc)):
                d = classify(exc)
                self.assertEqual((d.kind, d.family), (kind, family))

    def test_hint(self):
        self.assertEqual(classify(ApiError(503, 'busy', payload={'retryAfterSeconds': 300})).hint,
                         300)
        self.assertIsNone(classify(ApiError(503, 'busy', payload={'retryAfterSeconds': True})).hint)


class Backoff(unittest.TestCase):

    def no_jitter(self):
        return 0.5

    def test_network_steps_stay_short(self):
        d = classify(NetworkError('x'))
        self.assertEqual([backoff(d, n, self.no_jitter) for n in range(8)],
                         [5, 10, 20, 40, 60, 60, 60, 60])

    def test_server_steps_and_hint(self):
        d = classify(ApiError(503, 'busy'))
        self.assertEqual([backoff(d, n, self.no_jitter) for n in range(8)],
                         [10, 20, 40, 80, 160, 300, 300, 300])
        # Integration review X3: the hint is a floor, never shortened.
        d = classify(ApiError(503, 'busy', payload={'retryAfterSeconds': 300}))
        self.assertEqual([backoff(d, n, self.no_jitter) for n in range(3)], [300, 300, 300])
        self.assertEqual(backoff(d, 0, lambda: 0.0), 300)  # jitter never goes below it
        # A short hint follows our growing steps.
        d = classify(ApiError(503, 'busy', payload={'reason': 'locked', 'retryAfterSeconds': 5}))
        self.assertEqual([backoff(d, n, self.no_jitter) for n in range(3)], [10, 20, 40])

    def test_jitter_bounds(self):
        d = classify(NetworkError('x'))
        self.assertEqual(backoff(d, 0, lambda: 0.0), 4.0)
        self.assertEqual(backoff(d, 0, lambda: 1.0), 6.0)


if __name__ == '__main__':
    unittest.main()
