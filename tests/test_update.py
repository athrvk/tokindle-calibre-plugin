import unittest

import support  # noqa: F401
from fakeserver import FakeApi
from tokindle import update as U
from tokindle.client import ApiClient, ApiError


def release(**changes):
    r = {'tag_name': 'v0.2.0', 'draft': False, 'prerelease': False,
         'html_url': 'https://example.com/elsewhere',
         'assets': [{'name': 'tokindle-calibre-0.2.0.zip'}]}
    r.update(changes)
    return r


class Versions(unittest.TestCase):

    def test_is_newer(self):
        self.assertTrue(U.is_newer('0.2.0', '0.1.4'))
        self.assertTrue(U.is_newer('0.1.10', '0.1.9'))
        self.assertFalse(U.is_newer('0.1.4', '0.1.4'))
        self.assertFalse(U.is_newer('0.1.3', '0.1.4'))

    def test_anything_odd_is_not_newer(self):
        for odd in (None, '', 'v0.2.0', '0.2', '0.2.0-beta', '0.2.0.1', '9' * 10 + '.0.0', 7):
            self.assertFalse(U.is_newer(odd, '0.1.4'), odd)


class Answer(unittest.TestCase):

    def test_a_good_release(self):
        self.assertEqual(U.released_version(release()), '0.2.0')

    def test_not_a_release_to_offer(self):
        for data in (None, [], {}, release(draft=True), release(prerelease=True),
                     release(tag_name='0.2.0'), release(tag_name='v0.2.0-beta'),
                     release(tag_name=None), release(assets=None), release(assets=[]),
                     release(assets=['x', {'name': 'other.zip'}])):
            self.assertIsNone(U.released_version(data), data)

    def test_the_page_is_ours_whatever_the_answer_says(self):
        self.assertEqual(
            U.release_page('0.2.0'),
            'https://github.com/athrvk/tokindle-calibre-plugin/releases/tag/v0.2.0')


class When(unittest.TestCase):

    def test_once_a_day(self):
        self.assertTrue(U.is_due(0, 1000000))
        self.assertFalse(U.is_due(1000000, 1000000 + 86399))
        self.assertTrue(U.is_due(1000000, 1000000 + 86400))

    def test_a_clock_set_back_does_not_stop_the_checks(self):
        self.assertTrue(U.is_due(2000000, 1000000))

    def test_a_failed_check_is_tried_again_after_an_hour(self):
        checked = U.checked_at(1000000, failed=True)
        self.assertFalse(U.is_due(checked, 1000000 + 3599))
        self.assertTrue(U.is_due(checked, 1000000 + 3600))
        self.assertEqual(U.checked_at(1000000, failed=False), 1000000)


class Request(unittest.TestCase):

    def setUp(self):
        self.api = FakeApi().start()
        self.addCleanup(self.api.stop)

    def client(self):
        # A token on the client must not matter: the check never sends one.
        return ApiClient(self.api.base, 'tks_secret', allow_loopback_http=True)

    def test_asks_without_the_token(self):
        self.api.routes[('GET', U.LATEST_PATH)] = [lambda h, b: (200, release())]
        self.assertEqual(U.fetch_latest(self.client()), '0.2.0')
        request, = self.api.requests
        self.assertNotIn('Authorization', request.headers)
        self.assertNotIn('tks_secret', str(request.headers))

    def test_no_release_is_an_error(self):
        with self.assertRaises(ApiError):
            U.fetch_latest(self.client())


if __name__ == '__main__':
    unittest.main()
