"""The friendly computer name sent when Calibre connects (devname.py)."""

import os
import subprocess
import tempfile
import unittest

import support  # noqa: F401
from tokindle.devname import computer_name, host_name, linux_pretty_name, mac_computer_name


class Result:
    def __init__(self, stdout='', returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class TestDevname(unittest.TestCase):
    def test_mac_uses_the_computer_name_from_settings(self):
        name = computer_name('darwin', mac=lambda: "Sam's MacBook Pro",
                             host=lambda: 'Sams-MacBook-Pro')
        self.assertEqual(name, "Sam's MacBook Pro")

    def test_mac_falls_back_to_host_name(self):
        self.assertEqual(computer_name('darwin', mac=lambda: '', host=lambda: 'mbp'), 'mbp')

    def test_mac_reader_runs_scutil_and_survives_failure(self):
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            return Result("Sam's MacBook Pro\n")
        self.assertEqual(mac_computer_name(run), "Sam's MacBook Pro")
        self.assertEqual(seen, [['/usr/sbin/scutil', '--get', 'ComputerName']])
        self.assertEqual(mac_computer_name(lambda *a, **k: Result('', 1)), '')

        def boom(*a, **k):
            raise subprocess.TimeoutExpired('scutil', 3)
        self.assertEqual(mac_computer_name(boom), '')

        def missing(*a, **k):
            raise FileNotFoundError('scutil')
        self.assertEqual(mac_computer_name(missing), '')

    def test_windows_uses_the_pc_name(self):
        self.assertEqual(computer_name('win32', mac=lambda: 'X', linux=lambda: 'Y',
                                       host=lambda: 'SAM-PC'), 'SAM-PC')

    def test_linux_pretty_name(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'machine-info')
            with open(p, 'w', encoding='utf-8') as f:
                f.write('CHASSIS=laptop\nPRETTY_HOSTNAME="Sam\'s Laptop"\n')
            self.assertEqual(linux_pretty_name(p), "Sam's Laptop")
            self.assertEqual(linux_pretty_name(os.path.join(d, 'missing')), '')
        self.assertEqual(computer_name('linux', linux=lambda: '', host=lambda: 'thinkpad'), 'thinkpad')

    def test_host_name_drops_dot_local_and_errors(self):
        self.assertEqual(host_name(lambda: 'Sams-MacBook-Pro.local'), 'Sams-MacBook-Pro')

        def fail():
            raise OSError('no')
        self.assertEqual(host_name(fail), '')

    def test_last_resort_and_length(self):
        self.assertEqual(computer_name('win32', host=lambda: ''), 'Calibre')
        self.assertEqual(len(computer_name('win32', host=lambda: 'x' * 80)), 40)


if __name__ == '__main__':
    unittest.main()
