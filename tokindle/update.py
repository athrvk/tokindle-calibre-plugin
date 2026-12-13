"""Is there a newer version of this plugin? Pure Python, no Calibre imports.

Calibre itself only looks for updates of plugins in its own list. Once a day
this asks GitHub for the latest release of the plugin's repository. The
request names no account, no token and no computer. A newer version is only
announced: the user downloads and installs it.
"""

import re

API_BASE = 'https://api.github.com'
LATEST_PATH = '/repos/athrvk/tokindle-calibre-plugin/releases/latest'
RELEASE_PAGE = 'https://github.com/athrvk/tokindle-calibre-plugin/releases/tag/v%s'
ASSET = 'tokindle-calibre-%s.zip'

CHECK_EVERY = 24 * 3600
RETRY_AFTER = 3600

_VERSION = re.compile(r'([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})')


def _parts(version):
    m = _VERSION.fullmatch(version) if isinstance(version, str) else None
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(version, current):
    a, b = _parts(version), _parts(current)
    return bool(a and b and a > b)


def released_version(data):
    """The version in GitHub's answer, or None if it is nothing to offer."""
    if not isinstance(data, dict) or data.get('draft') or data.get('prerelease'):
        return None
    tag, assets = data.get('tag_name'), data.get('assets')
    if not isinstance(tag, str) or not tag.startswith('v') or not _parts(tag[1:]):
        return None
    if not isinstance(assets, list):
        return None
    names = [a.get('name') for a in assets if isinstance(a, dict)]
    return tag[1:] if ASSET % tag[1:] in names else None


def release_page(version):
    """Built here, never taken from the answer."""
    return RELEASE_PAGE % version


def is_due(checked, now):
    return not checked or now < checked or now - checked >= CHECK_EVERY


def checked_at(now, failed):
    """What to store after a check: a failed one is due again in an hour."""
    return now - CHECK_EVERY + RETRY_AFTER if failed else now


def fetch_latest(client):
    """Ask through a client for API_BASE. Raises like any other request."""
    _, data = client.request_json('GET', LATEST_PATH, auth=False)
    return released_version(data)
