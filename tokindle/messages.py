"""Plain-language messages for send results and errors (spec section 12).

Pure Python, no Calibre imports.
"""

from datetime import datetime

from .client import (
    Aborted, ApiError, CertificateError, InsecureUrl, NetworkError, ProtocolError,
)
from .pairing import PairingError
from .upload import LocalError

CONNECT_AGAIN = 'Connect again in the toKindle plugin settings.'
SERVICE_MISSING = ('This toKindle server does not offer KOReader delivery yet (HTTP 404). '
                   'Nothing was sent. Check the server address in the plugin settings, or '
                   'try again later.')


def _format_reset(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return value
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.strftime('%H:%M on %d %b')


def success_message(result, device_label=None):
    """Notice for a finished send, e.g. "Queued for Kobo Clara (1 of 2 sends left today)"."""
    name = result.device_name or device_label or 'your e-reader'
    if result.duplicate and getattr(result, 'state', None) == 'delivered':
        return ('%s already downloaded this book (in the last 24 h). Nothing new was sent.'
                % name)
    if result.duplicate:
        return 'Already waiting for %s. Nothing new was sent.' % name
    text = 'Queued for %s' % name
    # The server sends both counts on the free plan and null for premium.
    if result.remaining_today is not None:
        if result.daily_limit:
            text += ' (%d of %d sends left today)' % (result.remaining_today, result.daily_limit)
        else:
            n = result.remaining_today
            text += ' (%d send%s left today)' % (n, '' if n == 1 else 's')
    return text


class _Result(object):
    """Attribute view of a saved result dict for success_message."""

    def __init__(self, d):
        self.duplicate = False
        self.device_name = None
        self.remaining_today = None
        self.daily_limit = None
        self.__dict__.update(d or {})


def sent_message(result, label):
    """Words for a sent outbox item, from its saved result dict."""
    if (result or {}).get('emailed'):
        return mail_sent_message()
    return success_message(_Result(result), label)


# Send to Kindle email: the design's wording ("Title. Body"), exact.

MAIL_EMAILED = 'Emailed. Should reach your Kindle in a few minutes.'
MAIL_DAILY_LIMIT = ("Daily limit. You've used today's %d free sends. Retry tomorrow or go "
                    "Premium.")
UPGRADE_URL = 'https://tokindle.in/app/plan'


def mail_sent_message():
    return MAIL_EMAILED


def _mail_too_big_plan(exc):
    """'free' or 'premium' for a too-big refusal, else None."""
    if isinstance(exc, LocalError) and exc.code == 'too_large':
        return getattr(exc, 'plan', 'free')
    if isinstance(exc, ApiError) and exc.status == 413:
        from .kindlemail import FREE_MAX_MB, MIB
        mb = exc.payload.get('maxBytes') if isinstance(exc.payload, dict) else None
        if isinstance(mb, int) and not isinstance(mb, bool) and mb > FREE_MAX_MB * MIB:
            return 'premium'
        return 'free'
    return None


def describe_mail_error(exc, fmt=None):
    """(summary, details) for a failed Kindle email send."""
    from .kindlemail import needs_kindle_email, too_big
    details = str(exc)
    plan = _mail_too_big_plan(exc)
    if plan is not None:
        return (str(too_big(plan)), '' if isinstance(exc, LocalError) else details)
    if isinstance(exc, ApiError):
        s, code = exc.status, exc.code
        if s == 429 and code == 'quota':
            limit = exc.payload.get('dailyLimit') if isinstance(exc.payload, dict) else None
            if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
                limit = 2
            return (MAIL_DAILY_LIMIT % limit, details)
        if s == 400 and code == 'bad_kindle_email':
            return (str(needs_kindle_email()), details)
        if s == 400 and code == 'drm':
            return describe_error(ApiError(422, 'drm'), 'your Kindle', fmt)[0], details
        if s == 400 and code == 'unsupported':
            return ('toKindle cannot email this file type. Only EPUB and PDF are emailed.',
                    details)
    return describe_error(exc, 'your Kindle')


def mail_action(exc):
    """The button the failure message offers: 'upgrade', 'retry' or None."""
    if _mail_too_big_plan(exc) == 'free':
        return 'upgrade'
    if isinstance(exc, ApiError) and exc.status == 429 and exc.code == 'quota':
        return 'retry'
    return None


def is_token_revoked(exc):
    return isinstance(exc, ApiError) and exc.status == 401 and exc.code == 'token_revoked'


def describe_error(exc, device_label=None, fmt=None, device_chosen=False):
    """Return (summary, details) for an exception from a send or a call.

    device_chosen: the send named a device (X-Device-Id). The server then
    answers 404 device_not_found for a device removed from the account.
    """
    device = device_label or 'your e-reader'
    details = str(exc)
    if isinstance(exc, ApiError):
        s, code = exc.status, exc.code
        if 300 <= s < 400:
            return ('toKindle answered with a redirect (HTTP %d), so nothing was sent. Check the '
                    'server address in the plugin settings.' % s, details)
        if s == 401:
            if code == 'token_revoked':
                return ('This computer was disconnected from toKindle. ' + CONNECT_AGAIN, details)
            return ('toKindle did not accept this computer\'s connection. ' + CONNECT_AGAIN, details)
        if s == 403 and code == 'device_paused':
            return ('Paused: your plan allows one device. Choose it at tokindle.in.', details)
        if s == 403 and code == 'blocked':
            return ('Sending is disabled for this toKindle account. Contact toKindle support.',
                    details)
        if s == 403:
            return ('toKindle refused this send.', details)
        if s == 404 and code == 'device_not_found' and device_chosen:
            return ('%s was removed from your toKindle account. Pick another e-reader in '
                    'the toKindle menu (the list is being refreshed).' % device, details)
        if s == 404 and code == 'device_not_found':
            return ('%s is not on your toKindle account. Refresh the device list, or connect '
                    'an e-reader to your account first.' % device, details)
        if s == 404 and code == 'upload_not_found':
            return ('The upload was interrupted on the server several times. Use Retry in the '
                    'toKindle outbox.', details)
        if s == 404 and code in (None, 'not_found'):
            # The server's delivery flag is off, or a wrong server address.
            return (SERVICE_MISSING, details)
        if s == 404:
            return ('%s was not found. It may have been removed. Refresh the device list and '
                    'try again.' % device, details)
        if s == 409 and code == 'inbox_full':
            reason = exc.payload.get('reason') if isinstance(exc.payload, dict) else None
            if reason == 'held':
                # Books fetched in the last day still count for a while.
                # Room usually comes back 24 h after a fetch (sooner only when
                # the server is short of space), so no promise of an hour.
                return ('The inbox for %s has no room right now: books it fetched in the last '
                        'day still take space. Try again later, at the latest tomorrow.'
                        % device, details)
            return ('The inbox for %s is full. Let the e-reader collect the waiting books, or '
                    'remove some at tokindle.in.' % device, details)
        if s == 413:
            return ('This book is too large to send. The limit is 20 MB on the free plan and '
                    '95 MB on premium.', details)
        if s == 415:
            return ('toKindle does not accept this file type.', details)
        if s == 422 and code == 'drm':
            if (fmt or '').lower() == 'pdf':
                return ('This PDF is protected, so toKindle cannot send it.', details)
            return ('This book is DRM-protected, so toKindle cannot send it.', details)
        if s == 429 and code == 'quota':
            when = _format_reset(exc.payload.get('resetAt'))
            limit = exc.payload.get('dailyLimit')
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                text = 'You have used today\'s %d free sends.' % limit
            else:
                text = 'You have used today\'s free sends.'
            if when:
                text += ' More sends from %s.' % when
            upgrade = exc.payload.get('upgradeUrl')
            if isinstance(upgrade, str) and upgrade.startswith('https://'):
                text += ' Upgrade: %s' % upgrade
            return (text, details)
        if s == 429:
            return ('Too many requests to toKindle. Wait a little and try again.', details)
        if s == 400 and code == 'bad_meta':
            return ('toKindle could not read this book\'s details. Check for a plugin update.',
                    details)
        if s == 400 and code == 'hash_mismatch':
            return ('The file was damaged on the way to toKindle. Try again.', details)
        if s == 503 and code == 'busy' and 'from this account' in (exc.server_message or ''):
            return ('toKindle is still busy with another upload from this account. Try again '
                    'in a few minutes.', details)
        if s == 503:
            return ('toKindle is busy right now. Try again in a few minutes.', details)
        if s >= 500:
            return ('toKindle had a server problem (HTTP %d). Try again later.' % s, details)
        return ('toKindle refused this send (HTTP %d%s).' % (s, ', ' + code if code else ''),
                details)
    if isinstance(exc, CertificateError):
        return ('The secure connection to toKindle could not be verified, so nothing was sent. '
                'Check that this computer\'s date and time are right.', details)
    if isinstance(exc, NetworkError):
        return ('Could not reach toKindle. Check your internet connection and try again.',
                details)
    if isinstance(exc, Aborted):
        return ('Cancelled.', details)
    if isinstance(exc, InsecureUrl):
        return ('The toKindle server address must start with https://.', details)
    if isinstance(exc, ProtocolError):
        return ('toKindle sent an answer this plugin does not understand. Check for a plugin '
                'update.', details)
    if isinstance(exc, (LocalError, PairingError)):
        return (str(exc), '')
    return ('Sending failed: %s' % exc, details)
