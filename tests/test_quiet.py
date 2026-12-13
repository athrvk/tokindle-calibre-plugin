import os
import re
import unittest

SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tokindle')


class Quiet(unittest.TestCase):

    def test_no_message_becomes_a_desktop_notification(self):
        # Calibre's show_message also raises one unless told not to.
        calls = []
        for name in sorted(os.listdir(SOURCE)):
            if name.endswith('.py'):
                with open(os.path.join(SOURCE, name), encoding='utf-8') as f:
                    calls += re.findall(r'\.show_message\(.*', f.read())
        self.assertEqual(calls, ['.show_message(text, ms, show_notification=False)'])


if __name__ == '__main__':
    unittest.main()
