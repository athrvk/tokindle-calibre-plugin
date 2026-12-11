import unittest

import support  # noqa: F401
from tokindle.client import Aborted, ApiError, CertificateError, NetworkError
from tokindle.messages import describe_error, is_token_revoked, success_message
from tokindle.pairing import PairingError
from tokindle.upload import LocalError, SendResult


class Success(unittest.TestCase):

    def test_spec_wording(self):
        # Server 201: remainingToday and dailyLimit (both null on premium).
        r = SendResult(device_name='Kobo Clara', remaining_today=1, daily_limit=2)
        self.assertEqual(success_message(r), 'Queued for Kobo Clara (1 of 2 sends left today)')
        self.assertEqual(success_message(SendResult(device_name='K', remaining_today=1)),
                         'Queued for K (1 send left today)')

    def test_server_limit_and_premium(self):
        self.assertEqual(success_message(SendResult(device_name='K', remaining_today=4,
                                                    daily_limit=5)),
                         'Queued for K (4 of 5 sends left today)')
        self.assertEqual(success_message(SendResult(device_name='K')), 'Queued for K')

    def test_fallback_name_and_duplicate(self):
        self.assertEqual(success_message(SendResult(), 'Kindle'), 'Queued for Kindle')
        self.assertIn('Already waiting for Kindle', success_message(SendResult(duplicate=True),
                                                                    'Kindle'))

    def test_duplicate_states(self):
        # Integration review X1: the server says whether the twin still waits
        # or was already fetched in the last 24 h.
        self.assertEqual(success_message(SendResult(duplicate=True, state='pending'), 'K'),
                         'Already waiting for K. Nothing new was sent.')
        self.assertEqual(success_message(SendResult(duplicate=True, state='delivered'), 'K'),
                         'K already downloaded this book (in the last 24 h). Nothing new was '
                         'sent.')
        # Not a duplicate: the state does not matter.
        self.assertEqual(success_message(SendResult(state='pending'), 'K'), 'Queued for K')


class Errors(unittest.TestCase):

    def summary(self, exc, **kw):
        return describe_error(exc, **kw)[0]

    def test_api_errors(self):
        expect = [
            (ApiError(401, 'token_revoked'), 'disconnected'),
            (ApiError(401, 'bad_token'), 'Connect again'),
            (ApiError(403, 'device_paused'), 'Paused: your plan allows one device. Choose it at tokindle.in.'),
            (ApiError(404, 'not_found'), 'does not offer KOReader delivery yet'),
            (ApiError(404), 'Check the server address'),
            (ApiError(404, 'upload_not_found'), 'Use Retry'),
            (ApiError(404, 'something_else'), 'was not found'),
            (ApiError(409, 'inbox_full'), 'is full'),
            (ApiError(409, 'inbox_full', payload={'reason': 'count'}), 'is full'),
            (ApiError(409, 'inbox_full', payload={'reason': 'bytes'}), 'is full'),
            (ApiError(409, 'inbox_full', payload={'reason': 'held'}),
             'at the latest tomorrow'),
            (ApiError(413, 'too_large'), 'too large'),
            (ApiError(415, 'unsupported'), 'file type'),
            (ApiError(422, 'drm'), 'DRM'),
            (ApiError(429, 'quota', payload={'resetAt': '2026-12-12T00:00:00Z',
                                             'upgradeUrl': 'https://tokindle.in/app/plan'}),
             'free sends'),
            (ApiError(429, 'rate_limited'), 'Too many requests'),
            (ApiError(400, 'hash_mismatch'), 'damaged'),
            (ApiError(503, 'busy'), 'busy'),
            (ApiError(502), 'server problem (HTTP 502)'),
            (ApiError(418, 'teapot'), 'HTTP 418, teapot'),
            (ApiError(302, 'redirect'), 'redirect (HTTP 302)'),
            (ApiError(403, 'blocked'), 'disabled for this toKindle account'),
            (ApiError(404, 'device_not_found'), 'is not on your toKindle account'),
            (ApiError(400, 'bad_meta'), 'could not read this book'),
            (ApiError(503, 'busy', 'another book from this account is still uploading'),
             'another upload from this account'),
            (ApiError(503, 'busy', 'the inbox is busy, try again later'), 'busy right now'),
        ]
        for exc, text in expect:
            with self.subTest(code=exc.code):
                self.assertIn(text, self.summary(exc, device_label='Kobo'))

    def test_removed_device(self):
        # A send to a chosen device that was removed on the website: 404
        # device_not_found (the server used to answer 403 device_paused).
        text = self.summary(ApiError(404, 'device_not_found'), device_label='Kobo',
                            device_chosen=True)
        self.assertIn('Kobo was removed from your toKindle account', text)
        self.assertIn('Pick another e-reader', text)
        self.assertNotIn('plan', text)
        # No device named (the default): no e-reader on the account yet.
        self.assertIn('connect an e-reader',
                      self.summary(ApiError(404, 'device_not_found'), device_label='Kobo'))

    def test_quota_details(self):
        s = self.summary(ApiError(429, 'quota', payload={
            'resetAt': '2026-12-12T00:00:00Z', 'upgradeUrl': 'https://tokindle.in/app/plan'}))
        self.assertIn('Upgrade: https://tokindle.in/app/plan', s)
        self.assertIn('More sends from', s)
        s2 = self.summary(ApiError(429, 'quota', payload={'dailyLimit': 2}))
        self.assertIn('today\'s 2 free sends', s2)
        s = self.summary(ApiError(429, 'quota', payload={'upgradeUrl': 'javascript:x'}))
        self.assertNotIn('javascript', s)

    def test_pdf_drm(self):
        self.assertIn('This PDF is protected', self.summary(ApiError(422, 'drm'), fmt='pdf'))

    def test_other_errors(self):
        self.assertIn('date and time', self.summary(CertificateError('x')))
        self.assertIn('internet connection', self.summary(NetworkError('x')))
        self.assertEqual(self.summary(Aborted()), 'Cancelled.')
        self.assertEqual(self.summary(LocalError('empty', 'The book file is empty.')),
                         'The book file is empty.')
        self.assertEqual(self.summary(PairingError('denied', 'Denied.')), 'Denied.')
        self.assertIn('boom', self.summary(RuntimeError('boom')))

    def test_token_revoked(self):
        self.assertTrue(is_token_revoked(ApiError(401, 'token_revoked')))
        self.assertFalse(is_token_revoked(ApiError(401, 'other')))
        # Contract corrections, item 2: never clear the token on these.
        self.assertFalse(is_token_revoked(ApiError(401, 'invalid_token')))
        self.assertFalse(is_token_revoked(ApiError(401, 'unauthorized')))
        self.assertFalse(is_token_revoked(ApiError(503, 'token_revoked')))


if __name__ == '__main__':
    unittest.main()
