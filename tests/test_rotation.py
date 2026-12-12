"""Token rotation: the plugin side of the contract, against a model server."""

import json
import os
import shutil
import tempfile
import unittest

import support  # noqa: F401
from fakeserver import FakeApi, UploadSessions, reply
from tokindle.client import ApiClient, ApiError, NetworkError, ProtocolError
from tokindle.meta import build_meta
from tokindle.outbox import Outbox
from tokindle.rotation import (
    ACCEPTED, ASK_EVERY, REFUSED, Tokens, is_current, set_connection, settle, start_ask,
    store_next,
)
from tokindle.sender import run_item

DAY = ASK_EVERY


class Prefs(dict):
    """Like Calibre's JSONConfig: each set changes memory, then writes the file."""

    def __init__(self, path, **values):
        dict.__init__(self, token=None, token_next=None, rotate_asked_at=0)
        self.path = path
        self.full = False      # the write fails with an error
        self.lies = False      # the write seems fine but does not reach the disk
        for k, v in values.items():
            self[k] = v

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        if self.full:
            raise OSError(28, 'No space left on device')
        if not self.lies:
            with open(self.path, 'w') as f:
                json.dump(self, f)

    def disk(self):
        with open(self.path) as f:
            return json.load(f)

    def slots(self):
        return self['token'], self['token_next']


class TokenServer(object):
    """The server half of the contract for one connection."""

    def __init__(self, api, current):
        self.api = api
        self.current, self.next, self.previous = current, None, []
        self.revoked = False
        self.due = True
        self.asks = 0
        self.lose_reply = False
        self.seen = []
        self.override = None   # (status, payload) instead of any answer
        self.inner = api.dynamic
        api.dynamic = self.handle

    def handle(self, method, path, headers, body):
        token = (headers.get('Authorization') or '')[len('Bearer '):]
        self.seen.append(token)
        if self.override:
            return self.override
        if self.revoked:
            return 401, {'error': 'token_revoked'}
        if token == self.next:
            self.previous.append(self.current)
            self.current, self.next, self.due = token, None, False
        if token != self.current and token not in self.previous:
            return 401, {'error': 'invalid_token'}
        if path == '/v1/token/revoke':
            self.revoked = True
            return 204, None
        if path == '/v1/token/rotate':
            self.asks += 1
            if token in self.previous:
                return 409, {'error': 'stale_token'}
            if not self.due:
                return 200, {'rotated': False}
            self.next = 'N%d' % self.asks
            if self.lose_reply:
                return 'drop', None
            return 200, {'rotated': True, 'token': self.next}
        out = (200, {'devices': []}) if path == '/v1/devices' else \
            self.inner and self.inner(method, path, headers, body)
        if out and self.due and out[0] != 'drop' and out[0] < 300:
            extra = dict(out[2]) if len(out) > 2 else {}
            extra['X-Tokindle-Rotate'] = '1'
            out = (out[0], out[1], extra)
        return out


class Base(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.api = FakeApi().start()
        self.uploads = UploadSessions(self.api, chunk=64 * 1024)
        self.server = TokenServer(self.api, 'T0')
        self.prefs = Prefs(os.path.join(self.dir, 'tokindle.json'), token='T0')
        self.now = 1000 * DAY

    def tearDown(self):
        self.api.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self, base=None):
        """A worker's client, made from a snapshot of the settings."""
        return ApiClient(base or self.api.base, token=self.prefs['token'],
                         token_next=self.prefs['token_next'], allow_loopback_http=True, timeout=5)

    def check(self, client=None):
        """A device refresh, as the GUI runs it."""
        c = client or self.client()
        try:
            c.list_devices()
        finally:
            settle(self.prefs, c.tokens)
        return c.tokens

    def ask(self, tokens):
        """rotate_if_asked + its worker + rotated (action.py)."""
        if not start_ask(self.prefs, tokens, self.now):
            return None
        used = self.prefs['token']
        try:
            new = self.client().rotate_token()
        except Exception:
            new = None
        return store_next(self.prefs, used, new, lambda: self.prefs.disk().get('token_next'))

    def rotate(self):
        self.assertTrue(self.ask(self.check()))


class WholeRotation(Base):

    def test_hint_leads_to_one_ask_and_the_new_token_takes_over(self):
        tokens = self.check()
        self.assertTrue(tokens.hint)
        self.assertTrue(self.ask(tokens))
        self.assertEqual(self.prefs.slots(), ('T0', 'N1'))
        self.assertEqual(self.prefs.disk()['token_next'], 'N1')
        # Still due, but one is under way: no second ask, not even days later.
        self.now += 5 * DAY
        self.assertIsNone(self.ask(tokens))
        self.assertEqual(self.server.asks, 1)
        self.check()
        self.assertEqual(self.prefs.slots(), ('N1', None))
        self.assertEqual(self.prefs.disk()['token'], 'N1')
        self.assertIsNone(self.prefs.disk()['token_next'])
        self.check()
        self.assertEqual(self.server.seen[-2:], ['N1', 'N1'])

    def test_no_hint_no_ask(self):
        self.server.due = False
        self.assertIsNone(self.ask(self.check()))
        self.assertEqual(self.server.asks, 0)

    def test_hint_only_counts_on_success(self):
        self.api.route('GET', '/v1/devices',
                       lambda h, b: (503, {'error': 'busy'}, {'X-Tokindle-Rotate': '1'}))
        c = self.client()
        with self.assertRaises(ApiError):
            c.list_devices()
        self.assertFalse(c.tokens.hint)

    def test_lost_reply_then_again_next_day(self):
        self.server.lose_reply = True
        self.assertFalse(self.ask(self.check()))
        self.assertEqual(self.prefs.slots(), ('T0', None))
        self.assertIsNone(self.ask(self.check()))      # same day
        self.now += DAY
        self.server.lose_reply = False
        self.assertTrue(self.ask(self.check()))
        self.assertEqual(self.prefs.slots(), ('T0', 'N2'))
        self.check()
        self.assertEqual(self.prefs.slots(), ('N2', None))

    def test_ask_refused_or_unanswered_changes_nothing(self):
        tokens = self.check()
        for answer in ((404, {'error': 'not_found'}), (404, b'<html>'),
                       (409, {'error': 'stale_token'}),
                       (429, {}), (500, {}), (200, {'rotated': False}), (200, b'<html>'),
                       (200, {'rotated': True}), (200, {'rotated': True, 'token': 'a\nb'}),
                       (401, {'error': 'token_revoked'}), ('drop', None)):
            with self.subTest(answer=answer):
                self.server.override = answer
                self.now += DAY
                self.assertFalse(self.ask(tokens))
                self.assertEqual(self.prefs.slots(), ('T0', None))
        self.server.override = None
        self.check()

    def test_bad_token_is_not_in_the_error(self):
        self.server.override = (200, {'rotated': True, 'token': 'SECRET\r\nX: y'})
        with self.assertRaises(ProtocolError) as cm:
            self.client().rotate_token()
        self.assertNotIn('SECRET', str(cm.exception))

    def test_rotate_request_is_post_with_an_empty_body(self):
        self.client().rotate_token()
        r = self.api.requests[-1]
        self.assertEqual((r.method, r.path, r.body), ('POST', '/v1/token/rotate', b''))
        self.assertEqual(r.headers.get('Authorization'), 'Bearer T0')


class Disk(Base):

    def test_full_disk_drops_the_new_token(self):
        tokens = self.check()
        self.assertTrue(start_ask(self.prefs, tokens, self.now))
        self.prefs.full = True
        self.assertFalse(store_next(self.prefs, 'T0', 'N1',
                                    lambda: self.prefs.disk().get('token_next')))
        self.assertEqual(self.prefs.slots(), ('T0', None))
        self.check()
        self.assertEqual(self.server.seen[-1], 'T0')

    def test_write_that_did_not_arrive_drops_the_new_token(self):
        tokens = self.check()
        self.prefs.lies = True
        self.assertFalse(self.ask(tokens))
        self.assertEqual(self.prefs.slots(), ('T0', None))

    def test_unreadable_file_drops_the_new_token(self):
        def broken():
            raise ValueError('bad json')
        self.assertFalse(store_next(self.prefs, 'T0', 'N1', broken))
        self.assertEqual(self.prefs.slots(), ('T0', None))

    def test_no_ask_when_the_time_cannot_be_saved(self):
        tokens = self.check()
        self.prefs.full = True
        self.assertIsNone(self.ask(tokens))
        self.assertEqual(self.server.asks, 0)

    def test_disk_full_when_the_new_token_takes_over(self):
        self.rotate()
        self.prefs.full = True
        self.check()
        self.assertEqual(self.prefs.slots(), ('N1', None))
        # Calibre closes: the file still has both, and that is enough.
        self.prefs = Prefs(os.path.join(self.dir, 'again.json'), **self.prefs.disk())
        self.assertEqual(self.prefs.slots(), ('T0', 'N1'))
        self.check()
        self.assertEqual(self.prefs.slots(), ('N1', None))

    def test_stopped_between_the_two_writes(self):
        self.rotate()
        self.prefs['token'] = 'N1'     # token_next is still N1
        self.check()
        self.assertEqual(self.prefs.slots(), ('N1', None))


class FirstUse(Base):

    def setUp(self):
        Base.setUp(self)
        self.rotate()

    def test_unknown_new_token_falls_back_at_once(self):
        self.server.next = None        # replaced or restored from a backup
        n = len(self.api.requests)
        tokens = self.check()          # does not raise
        self.assertEqual(self.server.seen[-2:], ['N1', 'T0'])
        self.assertEqual(len(self.api.requests), n + 2)
        self.assertEqual(tokens.verdict, REFUSED)
        self.assertEqual(self.prefs.slots(), ('T0', None))

    def test_both_unknown_is_an_error_after_one_retry(self):
        self.server.next, self.server.current = None, 'X'
        n = len(self.api.requests)
        with self.assertRaises(ApiError) as cm:
            self.check()
        self.assertEqual((cm.exception.status, cm.exception.code), (401, 'invalid_token'))
        self.assertEqual(len(self.api.requests), n + 2)

    def test_other_answers_change_nothing(self):
        for answer in ((429, {'error': 'rate_limited'}), (500, {}), (502, b'<html>bad gateway'),
                       (401, b'<html>proxy login'), (401, {'error': 'unauthorized'}),
                       (403, {'error': 'blocked'}), (302, None), ('drop', None)):
            with self.subTest(answer=answer):
                self.server.override = answer
                with self.assertRaises((ApiError, NetworkError)):
                    self.check()
                self.assertEqual(self.server.seen[-1], 'N1')
                self.assertEqual(self.prefs.slots(), ('T0', 'N1'))

    def test_offline_changes_nothing(self):
        with self.assertRaises(NetworkError):
            self.check(self.client(base='http://127.0.0.1:1'))
        self.assertEqual(self.prefs.slots(), ('T0', 'N1'))

    def test_revoked_is_believed_only_for_the_old_token(self):
        self.server.revoked = True
        c = self.client()
        with self.assertRaises(ApiError) as cm:
            self.check(c)
        self.assertEqual(cm.exception.code, 'token_revoked')
        self.assertEqual(self.server.seen[-2:], ['N1', 'T0'])
        self.assertTrue(is_current(self.prefs, c.tokens))   # so the GUI forgets it

    def test_new_token_of_an_older_connection_does_not_disconnect(self):
        # Left over from before a downgrade and a new connection.
        t = Tokens('T0', 'OLD')
        self.assertEqual(t.pick(), 'OLD')
        self.assertTrue(t.answered(401, 'token_revoked', False))
        self.assertEqual((t.pick(), t.verdict), ('T0', REFUSED))

    def test_an_accepted_token_stays_accepted(self):
        t = Tokens('T0', 'N1')
        t.answered(200, None, False)
        self.assertFalse(t.answered(401, 'invalid_token', False))
        self.assertEqual((t.pick(), t.verdict), ('N1', ACCEPTED))


class Sending(Base):

    def setUp(self):
        Base.setUp(self)
        self.data = os.urandom(150 * 1024)
        self.ob = Outbox(self.dir)

    def send(self, client):
        bid = self.ob.new_batch('KOReader: Kobo')
        iid = self.ob.add(bid, 'Dune', library_id='L', book_id=3, fmt='EPUB', server_fmt='epub',
                          label='KOReader: Kobo', device_id='d1', size_estimate=len(self.data))

        def exporter(item, path):
            with open(path, 'wb') as f:
                f.write(self.data)
            return build_meta('Dune', ['A'], 'epub', 'uuid', 3)
        return run_item(self.ob, iid, client, exporter=exporter, sleep=lambda s: None)

    def test_send_reports_the_hint(self):
        c = self.client()
        self.assertEqual(self.send(c)['state'], 'sent')
        self.assertTrue(c.tokens.hint)

    def test_send_goes_through_when_the_new_token_is_unknown(self):
        self.rotate()
        self.server.next = None
        c = self.client()
        self.assertEqual(self.send(c)['state'], 'sent')
        self.assertEqual(self.server.seen.count('N1'), 1)   # tried once, then the old one
        settle(self.prefs, c.tokens)
        self.assertEqual(self.prefs.slots(), ('T0', None))

    def test_a_piece_is_sent_again_with_the_old_token(self):
        # The first answer that calls the new token unknown may come on a PUT.
        path = os.path.join(self.dir, 'b')
        with open(path, 'wb') as f:
            f.write(b'x' * 1000 + self.data)
        self.prefs['token_next'] = 'N9'
        self.api.route('PUT', '/v1/uploads/u', reply(401, {'error': 'invalid_token'}),
                       reply(200, {'offset': 3}))
        c = self.client()
        self.assertEqual(c.put_chunk('u', path, 1000, 70000), (200, {'offset': 3}))
        a, b = self.api.requests[-2:]
        self.assertEqual((a.headers['Authorization'], b.headers['Authorization']),
                         ('Bearer N9', 'Bearer T0'))
        self.assertEqual(b.body, self.data[:70000])
        self.assertEqual(b.headers['Upload-Offset'], '1000')

    def test_waiting_job_keeps_both(self):
        self.rotate()
        self.server.override = (503, {'error': 'busy', 'retryAfterSeconds': 300})
        c = self.client()
        self.assertEqual(self.send(c)['state'], 'waiting')
        settle(self.prefs, c.tokens)
        self.assertEqual(self.prefs.slots(), ('T0', 'N1'))


class AtTheSameTime(Base):

    def tokens(self, token, token_next=None, verdict=None):
        t = Tokens(token, token_next)
        t.verdict = verdict
        return t

    def test_two_jobs_finish_in_either_order(self):
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                self.prefs['token'], self.prefs['token_next'] = 'T0', 'N1'
                jobs = [self.tokens('T0'), self.tokens('T0', 'N1', ACCEPTED)]
                for i in order:
                    settle(self.prefs, jobs[i])
                self.assertEqual(self.prefs.slots(), ('N1', None))

    def test_accepted_wins_over_refused_in_either_order(self):
        jobs = [self.tokens('T0', 'N1', ACCEPTED), self.tokens('T0', 'N1', REFUSED)]
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                self.prefs['token'], self.prefs['token_next'] = 'T0', 'N1'
                for i in order:
                    settle(self.prefs, jobs[i])
                self.assertEqual(self.prefs.slots(), ('N1', None))

    def test_late_result_never_overwrites_a_newer_token(self):
        for slots in (('N2', None), ('N1', 'N2'), ('T0', 'N2'), ('other', None), (None, None)):
            for verdict in (ACCEPTED, REFUSED, None):
                with self.subTest(slots=slots, verdict=verdict):
                    self.prefs['token'], self.prefs['token_next'] = slots
                    settle(self.prefs, self.tokens('T0', 'N1', verdict))
                    self.assertEqual(self.prefs.slots(), slots)

    def test_late_revoked_answer_is_not_about_the_new_connection(self):
        old = self.tokens('T0', 'N1')
        self.prefs['token'], self.prefs['token_next'] = 'other', None
        self.assertFalse(is_current(self.prefs, old))
        self.prefs['token'] = None
        self.assertFalse(is_current(self.prefs, old))

    def test_connect_again_or_disconnect_while_asking(self):
        for token in ('other', None):
            with self.subTest(token=token):
                self.prefs['token'], self.prefs['token_next'] = token, None
                self.assertFalse(store_next(self.prefs, 'T0', 'N1', self.fail))
                self.assertEqual(self.prefs.slots(), (token, None))

    def test_connect_again_and_disconnect_clear_both(self):
        late = [self.tokens('T0', 'N1', ACCEPTED), self.tokens('T0', 'N1', REFUSED)]
        for token in ('other', None):
            with self.subTest(token=token):
                self.prefs['token'], self.prefs['token_next'] = 'T0', 'N1'
                set_connection(self.prefs, token)
                for tokens in late:
                    settle(self.prefs, tokens)
                self.assertEqual(self.prefs.slots(), (token, None))
                disk = self.prefs.disk()
                self.assertEqual((disk['token'], disk['token_next']), (token, None))

    def test_disconnect_with_a_full_disk(self):
        self.prefs['token_next'] = 'N1'
        self.prefs.full = True
        with self.assertRaises(OSError):
            set_connection(self.prefs, None)
        self.assertEqual(self.prefs.slots(), (None, None))

    def test_disconnect_revokes_whichever_token_is_live(self):
        for promoted, known in ((False, True), (True, True), (False, False)):
            with self.subTest(promoted=promoted, known=known):
                self.server.current, self.server.next, self.server.previous = 'T0', 'N1', []
                self.server.revoked = False
                self.prefs['token'], self.prefs['token_next'] = 'T0', 'N1'
                if promoted:
                    self.client().list_devices()     # used, but not settled yet
                if not known:
                    self.server.next = None
                self.assertTrue(self.client().revoke_token())
                self.assertTrue(self.server.revoked)

    def test_no_next_without_a_token(self):
        self.assertIsNone(Tokens(None, 'N1').pick())

    def test_repr_hides_the_tokens(self):
        t = Tokens('SECRET', 'SECRET2')
        self.assertNotIn('SECRET', '%r %s' % (t, {'tokens': t}))


class Pacing(Base):

    def hint(self):
        t = Tokens('T0')
        t.hint = True
        return t

    def test_once_a_day_and_kept_on_disk(self):
        self.assertTrue(start_ask(self.prefs, self.hint(), self.now))
        self.assertEqual(self.prefs.disk()['rotate_asked_at'], self.now)
        self.assertFalse(start_ask(self.prefs, self.hint(), self.now + DAY - 1))
        self.assertTrue(start_ask(self.prefs, self.hint(), self.now + DAY))

    def test_clock_jumping_back_does_not_block(self):
        self.assertTrue(start_ask(self.prefs, self.hint(), self.now + 9999 * DAY))
        self.assertTrue(start_ask(self.prefs, self.hint(), self.now))
        self.assertFalse(start_ask(self.prefs, self.hint(), self.now + 60))

    def test_hint_for_an_older_connection_is_ignored(self):
        self.prefs['token'] = 'other'
        self.assertFalse(start_ask(self.prefs, self.hint(), self.now))


if __name__ == '__main__':
    unittest.main()
