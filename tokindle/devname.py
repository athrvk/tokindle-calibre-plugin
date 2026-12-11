"""The computer name Calibre sends when it connects (shown on the Devices page
and in the "Calibre was connected" email).

Each system's friendly name when it has one:
- macOS: the Computer Name from System Settings ("Sam's MacBook Pro"),
  via `scutil --get ComputerName`; the network name is often
  "Sams-MacBook-Pro.local".
- Linux: PRETTY_HOSTNAME in /etc/machine-info, when set.
- Windows: the PC name from Settings, which is the host name.
Otherwise the host name, then 'Calibre'. No Qt or Calibre imports, so the
tests run in plain Python.
"""

import re
import socket
import subprocess
import sys

MAX = 40


def _clean(value):
    if not isinstance(value, str):
        return ''
    return re.sub(r'\s+', ' ', value).strip()


def mac_computer_name(run=subprocess.run):
    try:
        res = run(['/usr/sbin/scutil', '--get', 'ComputerName'], capture_output=True,
                  text=True, timeout=3)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ''
    if getattr(res, 'returncode', 1) != 0:
        return ''
    return _clean(res.stdout)


def linux_pretty_name(path='/etc/machine-info'):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read(4096)
    except OSError:
        return ''
    for line in text.splitlines():
        m = re.match(r'\s*PRETTY_HOSTNAME\s*=\s*(.*)$', line)
        if m:
            value = m.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            return _clean(value.replace('\\', ''))
    return ''


def host_name(gethostname=socket.gethostname):
    try:
        name = gethostname()
    except OSError:
        return ''
    name = _clean(name)
    # The .local suffix macOS adds is noise in a name meant for people.
    return re.sub(r'\.local$', '', name, flags=re.IGNORECASE)


_cache = []


def cached_computer_name():
    """computer_name() once per Calibre run: it can be asked from the GUI
    thread, and scutil should not run on every refresh."""
    if not _cache:
        _cache.append(computer_name())
    return _cache[0]


def computer_name(platform=None, mac=mac_computer_name, linux=linux_pretty_name,
                  host=host_name):
    platform = platform or sys.platform
    friendly = ''
    if platform == 'darwin':
        friendly = mac()
    elif platform.startswith('linux'):
        friendly = linux()
    name = friendly or host() or 'Calibre'
    return name[:MAX].strip()
