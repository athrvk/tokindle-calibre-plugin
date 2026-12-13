import unittest

import support  # noqa: F401
from tokindle.devices import (
    cache_is_stale, default_device, default_moved, device_label, find_device,
)

DEVS = [
    {'id': 'a', 'name': 'Kobo Clara', 'isDefault': False},
    {'id': 'b', 'name': 'Kindle', 'isDefault': True},
]


class Devices(unittest.TestCase):

    def test_find(self):
        self.assertEqual(find_device(DEVS, 'a')['name'], 'Kobo Clara')
        self.assertIsNone(find_device(DEVS, 'zzz'))
        self.assertIsNone(find_device(DEVS, ''))
        self.assertIsNone(find_device(None, 'a'))

    def test_default(self):
        self.assertEqual(default_device(DEVS, 'a')['id'], 'a')
        self.assertEqual(default_device(DEVS, 'gone')['id'], 'b')
        self.assertEqual(default_device(DEVS)['id'], 'b')
        self.assertEqual(default_device([DEVS[0]])['id'], 'a')
        self.assertIsNone(default_device([]))
        self.assertIsNone(default_device([dict(DEVS[0]), {'id': 'c', 'name': 'X'}]))

    def test_default_moved(self):
        # The book went to another e-reader than the saved list calls the default.
        self.assertTrue(default_moved(DEVS, 'a'))
        self.assertTrue(default_moved(DEVS, 'new'))
        self.assertTrue(default_moved([], 'a'))
        self.assertFalse(default_moved(DEVS, 'b'))
        self.assertFalse(default_moved(DEVS, None))

    def test_label(self):
        self.assertEqual(device_label(DEVS[0]), 'KOReader: Kobo Clara')
        self.assertEqual(device_label(None), 'KOReader: default device')

    def test_stale(self):
        self.assertTrue(cache_is_stale(0, now=100))
        self.assertFalse(cache_is_stale(100, now=150))
        self.assertTrue(cache_is_stale(100, now=100 + 61))


if __name__ == '__main__':
    unittest.main()
