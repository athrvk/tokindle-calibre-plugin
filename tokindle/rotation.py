"""Token rotation: the connection's token replaces itself now and then.

Pure Python, no Calibre imports. The server says when (the answer header
X-Tokindle-Rotate: 1), and the new token takes over on its first use, so a
lost reply or a full disk never disconnects this computer:

1. After a good send or device refresh with that hint, the GUI asks for a
   new token (start_ask, at most once a day).
2. The new token goes into a second setting, token_next; token stays as it
   is. It is used only if reading the settings file back from disk shows it
   (store_next).
3. Workers try token_next first. Each worker has its own Tokens (a snapshot)
   and never writes settings. It notes what the server said, and the GUI
   thread settles the two settings from that afterwards (settle).

prefs is Calibre's JSONConfig, or any dict-like object in the tests. Setting
a key there changes it in memory first and then writes the whole file (temp
file, then replace); a failed write raises, but the new value stays in
memory.
"""

import time

ROTATE_HEADER = 'X-Tokindle-Rotate'
ASK_EVERY = 24 * 60 * 60

ACCEPTED = 'accepted'
REFUSED = 'refused'


class Tokens(object):
    """One worker's copy of the two tokens, and what the server said.

    verdict: ACCEPTED after a 2xx answer to token_next, REFUSED after
    "401 invalid_token" or "401 token_revoked" for it, else None (any other
    answer, or none at all, does not prove that the server knows it). hint: the server asked for a
    rotation.
    """

    def __init__(self, token=None, token_next=None):
        self.token = token
        self.token_next = token_next if token else None
        self.verdict = None
        self.hint = False

    def __repr__(self):
        return '<toKindle tokens>'  # never in a log

    def pick(self):
        """The token for the next request."""
        if self.token_next and self.verdict != REFUSED:
            return self.token_next
        return self.token

    def answered(self, status, code, hint):
        """Note the answer to a request sent with pick(). Returns True if the
        request must be repeated, with the old token.

        token_revoked counts like invalid_token: token_next may be left over
        from an older connection, so only the old token's answer disconnects.
        """
        trying = bool(self.token_next) and self.verdict is None
        if 200 <= status < 300:
            self.hint = self.hint or hint
            if trying:
                self.verdict = ACCEPTED
        elif trying and status == 401 and code in ('invalid_token', 'token_revoked'):
            self.verdict = REFUSED
            return True
        return False


def _save(prefs, key, value):
    try:
        prefs[key] = value
    except Exception:
        return False  # full disk or locked file
    return True


def set_connection(prefs, token):
    """Connect (a token) or disconnect (None): a new token under way belongs to
    the old connection, so it goes too, and first. Raises if the write fails."""
    _save(prefs, 'token_next', None)
    prefs['token'] = token


def is_current(prefs, tokens):
    """False if the connection was replaced or forgotten since this snapshot."""
    return bool(prefs['token']) and prefs['token'] in (tokens.token, tokens.token_next)


def settle(prefs, tokens):
    """Apply what the server said about token_next. GUI thread only.

    Jobs may finish in any order, so a result counts only while the settings
    still hold the tokens it is about. The order of the two writes matters:
    stopping between them leaves the new token in both settings.
    """
    old, new = tokens.token, tokens.token_next
    if tokens.verdict == ACCEPTED:
        if prefs['token'] == old and prefs['token_next'] in (new, None):
            _save(prefs, 'token', new)
        if prefs['token'] == new and prefs['token_next'] == new:
            _save(prefs, 'token_next', None)
    elif tokens.verdict == REFUSED:
        if prefs['token'] == old and prefs['token_next'] == new:
            _save(prefs, 'token_next', None)


def start_ask(prefs, tokens, now=None):
    """True if a new token should be asked for now. Notes the time first, so
    that a crash or a lost reply also counts as today's ask."""
    if not tokens.hint or not is_current(prefs, tokens) or prefs['token_next']:
        return False
    now = time.time() if now is None else now
    # A time in the future means the clock jumped back: do not wait for it.
    if 0 <= now - (prefs['rotate_asked_at'] or 0) < ASK_EVERY:
        return False
    return _save(prefs, 'rotate_asked_at', now)


def store_next(prefs, used, new, read_disk):
    """Keep the new token as token_next. GUI thread only.

    used: the token that asked. read_disk(): token_next as the settings file
    has it now. If it is not there, the new token is dropped, unused.
    """
    if not new or not used or prefs['token'] != used or prefs['token_next']:
        return False
    _save(prefs, 'token_next', new)
    try:
        on_disk = read_disk()
    except Exception:
        on_disk = None
    if on_disk == new:
        return True
    _save(prefs, 'token_next', None)
    return False
