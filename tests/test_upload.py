import hashlib
import os
import tempfile
import threading
import unittest

import support  # noqa: F401
from fakeserver import FakeApi, UploadSessions, reply
from tokindle.client import Aborted, ApiClient, ApiError, ProtocolError
from tokindle.meta import build_meta, build_session_headers, decode_meta, encode_meta
from tokindle.upload import (
    IN_JOB_WAIT, Deferred, LocalError, MAX_UPLOAD_BYTES, ProgressMeter, check_local_file,
    parse_session_reply, parse_upload_reply, progress_text, upload_book,
)

CHUNK = 64 * 1024


class SessionUpload(unittest.TestCase):
    """upload_book against the stateful session model (contract "Wave 2")."""

    def setUp(self):
        self.api = FakeApi().start()
        self.model = UploadSessions(self.api, chunk=CHUNK)
        self.client = ApiClient(self.api.base, token='t', allow_loopback_http=True, timeout=10)
        fd, self.path = tempfile.mkstemp(suffix='.epub')
        self.data = os.urandom(5 * CHUNK + 1234)
        with os.fdopen(fd, 'wb') as f:
            f.write(self.data)
        self.meta = build_meta('Война и мир', ['Лев Толстой'], 'epub', 'uuid-1', 7)
        self.sleeps = []
        self.spent = 0.0
        self.sessions = []

    def tearDown(self):
        os.remove(self.path)
        self.api.stop()

    def headers(self, device='d1'):
        return build_session_headers(len(self.data), hashlib.sha256(self.data).hexdigest(),
                                     encode_meta(self.meta), device)

    def send(self, **kw):
        kw.setdefault('sleep', self.sleeps.append)
        # Wall clock = time slept + time "spent" in requests (self.spent).
        kw.setdefault('clock', lambda: sum(self.sleeps) + self.spent)
        kw.setdefault('rand', lambda: 0.5)  # no jitter
        return upload_book(self.client, self.path, len(self.data), self.headers(),
                           on_session=self.sessions.append, **kw)

    def puts(self):
        return [r for r in self.api.requests if r.method == 'PUT']

    def test_pieces_and_result(self):
        seen = []
        r = self.send(progress=lambda done, status: seen.append(done))
        self.assertEqual((r.item_id, r.device_name, r.remaining_today, r.daily_limit,
                          r.duplicate), ('item-up1', 'Kobo Clara', 1, 2, False))
        self.assertEqual(len(self.puts()), 6)
        self.assertTrue(all(len(p.body) <= CHUNK for p in self.puts()))
        self.assertEqual(self.model.put_bytes, len(self.data))
        self.assertEqual(self.sessions, ['up1'])
        post = self.api.requests[0]
        self.assertEqual(decode_meta(post.headers['X-Meta']), self.meta)
        self.assertEqual(seen[-1], len(self.data))
        self.assertEqual(seen, sorted(x for x in seen if x is not None))

    def test_resume_after_a_drop_sends_each_byte_about_once(self):
        # The connection dies 1000 bytes into the first piece. The retry
        # asks POST again (idempotent), gets offset 1000 and goes on.
        self.model.faults.append(('put_drop', 1000))
        self.api.requests.clear()
        r = self.send()
        self.assertEqual(r.item_id, 'item-up1')
        self.assertEqual(self.model.put_bytes, len(self.data))
        offsets = [int(p.headers['Upload-Offset']) for p in self.puts()]
        self.assertEqual(offsets[:3], [0, 1000, 1000 + CHUNK])  # resumed at 1000
        self.assertEqual(sum(self.sleeps), 5.0)  # one network wait inside the job

    def test_lost_final_answer_is_sent_not_duplicate(self):
        # The last piece finished the book but its answer was lost. POST then
        # says duplicate; that is our own upload, so it counts as sent.
        self.model.faults.append(('put_lose_final',))
        r = self.send()
        self.assertFalse(r.duplicate)
        self.assertEqual(r.item_id, 'item-up1')

    def test_already_waiting_is_duplicate(self):
        self.model.finished[hashlib.sha256(self.data).hexdigest()] = {'id': 'old'}
        r = self.send()
        self.assertTrue(r.duplicate)
        self.assertEqual(self.puts(), [])

    def test_resumed_flag_makes_duplicate_sent(self):
        self.model.finished[hashlib.sha256(self.data).hexdigest()] = {'id': 'old'}
        self.assertFalse(self.send(resumed=True).duplicate)

    def test_offset_mismatch_continues_from_server_offset(self):
        self.model.faults.append(('put_status', 409, {'error': 'offset_mismatch', 'offset': 0}))
        r = self.send()
        self.assertEqual(r.item_id, 'item-up1')
        self.assertEqual(self.model.put_bytes, len(self.data))

    def test_refused_finish_is_finished_later_with_an_empty_piece(self):
        # Server: busy (or quota, full, paused) at the finish keeps the
        # complete session; an empty PUT at offset == size finishes it.
        self.model.chunk = len(self.data)  # one piece, so the fault hits the finish
        self.model.faults.append(('put_status', 503, {'error': 'busy', 'reason': 'slots',
                                                      'retryAfterSeconds': 20}))
        r = self.send()
        self.assertEqual(r.item_id, 'item-up1')
        puts = self.puts()
        self.assertEqual([len(p.body) for p in puts], [len(self.data), 0])
        self.assertEqual(puts[1].headers['Upload-Offset'], str(len(self.data)))
        self.assertEqual(self.model.put_bytes, len(self.data))

    def test_interrupted_piece_is_retried(self):
        self.model.faults.append(('put_status', 400, {'error': 'bad_request',
                                                      'message': 'the upload was interrupted'}))
        r = self.send()
        self.assertEqual(r.item_id, 'item-up1')
        self.assertEqual(sum(self.sleeps), 5.0)

    def test_bad_offset_from_server_is_protocol_error(self):
        self.model.faults.append(('put_status', 409, {'error': 'offset_mismatch',
                                                      'offset': 10 ** 9}))
        with self.assertRaises(ProtocolError):
            self.send()

    def test_expired_session_starts_again(self):
        self.model.faults.append(('expire',))
        r = self.send()
        self.assertEqual(r.item_id, 'item-up2')
        self.assertEqual(self.sessions, ['up1', 'up2'])

    def test_hash_mismatch_retried_once(self):
        self.model.faults.append(('put_corrupt',))
        r = self.send()
        self.assertEqual(r.item_id, 'item-up1')
        self.assertEqual(self.model.put_bytes, 2 * len(self.data))  # restarted at 0
        self.assertEqual(self.sleeps, [])

    def test_hash_mismatch_twice_fails(self):
        self.model.faults += [('put_corrupt',), ('put_corrupt',)]
        with self.assertRaises(ApiError) as cm:
            self.send()
        self.assertEqual(cm.exception.code, 'hash_mismatch')

    def test_short_busy_waits_inside_the_job(self):
        busy = {'error': 'busy', 'retryAfterSeconds': 20}
        self.model.faults += [('post', 503, busy), ('post', 503, busy)]
        status = []
        r = self.send(progress=lambda d, s: status.append(s) if s else None)
        self.assertEqual(r.item_id, 'item-up1')
        self.assertEqual(sum(self.sleeps), 20 + 20)  # the 20 s hint, then our 20 s step
        self.assertIn('Server busy, retrying in 20 s', status)

    def test_long_wait_ends_the_job(self):
        # Busy beyond IN_JOB_WAIT: Deferred, never a final error (review I4).
        self.model.faults += [('post', 503, {'error': 'busy'})] * 10
        with self.assertRaises(Deferred) as cm:
            self.send()
        self.assertLessEqual(sum(self.sleeps), IN_JOB_WAIT)
        self.assertGreater(cm.exception.delay, 0)
        self.assertEqual(cm.exception.exc.code, 'busy')

    def offline(self):
        # Connections that die without an answer (stopping the server works
        # too, but a refused connection takes 2 s on Windows).
        self.model.faults += [('post', 'drop', None)] * 20

    def test_offline_defers(self):
        self.offline()
        with self.assertRaises(Deferred) as cm:
            self.send()
        self.assertEqual(cm.exception.decision.family, 'network')
        self.assertEqual(sum(self.sleeps), 5.0 + 10.0 + 20.0)

    def test_certificate_error_fails_after_short_retries(self):
        # A wrong PC clock must not wait for days: retried in the job only.
        from tokindle.client import CertificateError
        calls = []
        real = self.client.create_upload

        def create(headers):
            calls.append(1)
            raise CertificateError('certificate verify failed')
        self.client.create_upload = create
        with self.assertRaises(CertificateError):
            self.send()
        self.assertEqual(sum(self.sleeps), 10 + 20)
        self.client.create_upload = real

    def test_in_job_limit_counts_wall_time(self):
        # Review M7: each failed request may block for its own timeout. The
        # 60 s limit counts that time too, not only the sleeps.
        real = self.client.create_upload

        def slow(headers):
            self.spent += 25  # a request that hung for 25 s, then dropped
            from tokindle.client import NetworkError
            raise NetworkError('timed out')
        self.client.create_upload = slow
        with self.assertRaises(Deferred):
            self.send()
        # Errors at t=25, 55, 90: waits 5 and 10, then 90-25+20 > 60. Counting
        # only sleeps it would have waited 5+10+20 in the job.
        self.assertEqual(sum(self.sleeps), 15.0)
        self.client.create_upload = real

    def test_service_missing_defers_at_once(self):
        # Review I3: the delivery flag off (or a wrong server address) gives
        # 404 not_found for every /v1 path. Not a device problem; wait long.
        for payload in ({'error': 'not_found'}, None):
            with self.subTest(payload=payload):
                self.model.faults.append(('post', 404, payload))
                with self.assertRaises(Deferred) as cm:
                    self.send()
                self.assertEqual(cm.exception.decision.family, 'service')
                self.assertEqual(cm.exception.delay, 3600.0)
                self.assertEqual(self.sleeps, [])

    def test_put_404_not_found_is_not_session_gone(self):
        # Only upload_not_found means "start a new session".
        self.model.faults.append(('put_status', 404, {'error': 'not_found'}))
        with self.assertRaises(Deferred) as cm:
            self.send()
        self.assertEqual(cm.exception.decision.family, 'service')
        self.assertEqual(len([r for r in self.api.requests if r.method == 'POST']), 1)

    def test_long_hint_is_respected(self):
        # Integration review X3: "full, 300 s" is not asked again after 10 s.
        busy = {'error': 'busy', 'reason': 'full', 'retryAfterSeconds': 300}
        self.model.faults.append(('post', 503, busy))
        with self.assertRaises(Deferred) as cm:
            self.send()
        self.assertEqual(self.sleeps, [])
        self.assertEqual(cm.exception.delay, 300.0)

    def test_short_hint_follows_our_steps(self):
        busy = {'error': 'busy', 'reason': 'locked', 'retryAfterSeconds': 5}
        self.model.faults += [('post', 503, busy)] * 2
        r = self.send()
        self.assertEqual(r.item_id, 'item-up1')
        self.assertEqual(sum(self.sleeps), 10 + 20)

    def test_start_level_from_outbox(self):
        self.offline()
        with self.assertRaises(Deferred):
            self.send(level=4)  # already waited a while: 60 s steps, ends at once
        self.assertEqual(sum(self.sleeps), 60.0)

    def test_never_retried(self):
        for status, code in ((429, 'quota'), (413, 'too_large'), (415, 'unsupported'),
                             (404, 'device_not_found'), (403, 'device_paused'),
                             (401, 'token_revoked'), (409, 'inbox_full'), (422, 'drm'),
                             (302, None)):
            with self.subTest(code=code):
                self.api.requests.clear()
                self.model.faults.append(('post', status, {'error': code} if code else None))
                with self.assertRaises(ApiError) as cm:
                    self.send()
                self.assertEqual(cm.exception.status, status)
                self.assertEqual(len(self.api.requests), 1)

    def test_busy_handler_retry_and_yield(self):
        self.model.faults.append(('post', 503, {'error': 'busy', 'upload': {'id': 'x'}}))
        calls = []

        def on_busy(e):
            calls.append(e.code)
            return 'retry'
        self.send(on_busy=on_busy)
        self.assertEqual((calls, self.sleeps), (['busy'], []))
        self.model.faults.append(('post', 503, {'error': 'busy', 'upload': {'id': 'x'}}))
        self.model.finished.clear()
        with self.assertRaises(Deferred) as cm:
            self.send(on_busy=lambda e: 'yield')
        self.assertEqual(cm.exception.delay, 0)

    def test_cancel(self):
        ev = threading.Event()

        def progress(done, status):
            if done and done > CHUNK:
                ev.set()
        with self.assertRaises(Aborted):
            self.send(progress=progress, abort=ev)
        self.assertLess(self.model.put_bytes, len(self.data))

    def test_cancel_during_wait(self):
        ev = threading.Event()
        self.model.faults.append(('post', 503, {'error': 'busy'}))
        with self.assertRaises(Aborted):
            self.send(abort=ev, sleep=lambda s: ev.set())


class Progress(unittest.TestCase):

    def test_text(self):
        mib = 1024 * 1024
        self.assertEqual(progress_text('Dune', 'Kobo Clara', 40 * mib, 95 * mib, 1.8 * mib, 30),
                         "Sending 'Dune' to Kobo Clara: 42% (40 of 95 MB), 1.8 MB/s, 30 s left")
        self.assertEqual(progress_text('D', 'K', 0, 3 * mib // 2),
                         "Sending 'D' to K: 0% (0.0 of 1.5 MB)")

    def test_meter(self):
        t = [0.0]
        m = ProgressMeter(100, clock=lambda: t[0])
        self.assertIsNone(m.rate())
        m.feed(0)
        t[0] = 2.0
        m.feed(20)
        self.assertEqual(m.rate(), 10.0)
        self.assertEqual(m.eta(), 8.0)
        t[0] = 30.0
        m.feed(40)  # old samples leave the 10 s window
        t[0] = 31.0
        m.feed(50)
        self.assertEqual(m.rate(), 10.0)


class SessionReply(unittest.TestCase):

    def test_parse(self):
        s = parse_session_reply(201, {'upload': {'id': 'u', 'offset': 0, 'size': 10,
                                                 'chunkSize': 8388608}}, 10)
        self.assertEqual((s.id, s.offset, s.chunk), ('u', 0, 8388608))
        s = parse_session_reply(200, {'upload': {'id': 'u', 'offset': 4}}, 10)
        self.assertEqual((s.offset, s.chunk), (4, 8 * 1024 * 1024))
        self.assertTrue(parse_session_reply(200, {'duplicate': True}, 10).duplicate)
        for status, data in ((201, {}), (201, {'upload': {'offset': 0}}), (204, None),
                             (201, {'upload': {'id': 'u', 'offset': 11}}),
                             (201, {'upload': {'id': 'u', 'size': 9}}), (202, {'upload': {'id': 'u'}})):
            with self.subTest(data=data):
                with self.assertRaises(ProtocolError):
                    parse_session_reply(status, data, 10)

    def test_chunk_size_is_bounded(self):
        s = parse_session_reply(201, {'upload': {'id': 'u', 'chunkSize': 1}}, 10)
        self.assertEqual(s.chunk, 64 * 1024)
        s = parse_session_reply(201, {'upload': {'id': 'u', 'chunkSize': 10 ** 12}}, 10)
        self.assertEqual(s.chunk, 32 * 1024 * 1024)


class Helpers(unittest.TestCase):

    def test_parse_reply(self):
        r = parse_upload_reply(201, {'item': {'id': 'a', 'deviceId': 'd', 'deviceName': 'K'},
                                     'remainingToday': '0', 'dailyLimit': 2})
        self.assertEqual((r.remaining_today, r.daily_limit), (0, 2))
        r = parse_upload_reply(201, {'item': {'id': 'x'}, 'remainingToday': None})
        self.assertIsNone(r.remaining_today)
        self.assertTrue(parse_upload_reply(200, {'duplicate': True}).duplicate)

    def test_parse_reply_rejects_look_alikes(self):
        # I1: nothing but 201 + item.id or 200 + duplicate counts as queued.
        for status, data in ((201, None), (201, {}), (201, {'item': {}}), (200, {}),
                             (200, {'item': {'id': 'x'}}), (200, {'duplicate': 'yes'}),
                             (204, {'duplicate': True}), (202, {'item': {'id': 'x'}}),
                             (200, b'<html>')):
            with self.subTest(status=status, data=data):
                with self.assertRaises(ProtocolError):
                    parse_upload_reply(status, data)

    def test_too_large(self):
        fd, path = tempfile.mkstemp()
        os.close(fd)
        try:
            with open(path, 'wb') as f:
                f.truncate(MAX_UPLOAD_BYTES + 1)
            with self.assertRaises(LocalError) as cm:
                check_local_file(path)
            self.assertEqual(cm.exception.code, 'too_large')
        finally:
            os.remove(path)

    def test_missing(self):
        with self.assertRaises(LocalError):
            check_local_file(os.path.join(tempfile.gettempdir(), 'no-such-file-tokindle'))


if __name__ == '__main__':
    unittest.main()
