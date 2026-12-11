"""Device list helpers for the Send to menu. Pure Python, no Calibre imports.

Devices come from GET /v1/devices (sender-token short form):
[{'id', 'name', 'isDefault'}].
"""

import time

# Refresh the cached list when the menu opens and the cache is older than this.
CACHE_SECONDS = 10 * 60


def find_device(devices, device_id):
    if not device_id:
        return None
    for d in devices or ():
        if d.get('id') == device_id:
            return d
    return None


def default_device(devices, preferred_id=None):
    """The device the top menu item sends to.

    The device chosen in the plugin settings if it still exists, else the
    account's default device, else the only device. None means "let the
    server pick its default" (no X-Device-Id header).
    """
    d = find_device(devices, preferred_id)
    if d is not None:
        return d
    for d in devices or ():
        if d.get('isDefault'):
            return d
    if devices and len(devices) == 1:
        return devices[0]
    return None


def device_label(device):
    """Destination label, following D19: "KOReader: <device>"."""
    if not device:
        return 'KOReader: default device'
    return 'KOReader: %s' % (device.get('name') or 'E-reader')


def cache_is_stale(fetched_at, now=None, max_age=CACHE_SECONDS):
    now = time.time() if now is None else now
    return not fetched_at or (now - fetched_at) > max_age
