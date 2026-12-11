import os
import shutil
import tempfile
import threading
import unittest

import support  # noqa: F401
from fakeserver import FakeApi, UploadSessions
from tokindle import outbox as O
from tokindle.client import Aborted, ApiClient, ApiError
from tokindle.meta import build_meta
from tokindle.outbox import Outbox
from tokindle.sender import (
    after_failure, busy_handler, job_outcome, keeps_session, open_session_id, probe,
    resumed_session, run_item,
)

CHUNK = 64 * 1024


class Base(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.api = FakeApi().start()
        self.model = UploadSessions(self.api, chunk=CHUNK)
        self.data = os.urandom(10 * CHUNK + 77)
        self.exports = []
        self.ob = Outbox(self.dir)

    def tearDown(self):
        self.api.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self):
        return ApiClient(self.api.base, token='t', allow_loopback_http=True, timeout=10)

    def exporter(self, item, path):
        self.exports.append(item['id'])
        with open(path, 'wb') as f:
            f.write(self.data)
        return build_meta(item['title'], ['A'], item['server_fmt'], 'uuid', item['book_id'])

    def add(self, title='Dune', **kw):
        bid = self.ob.new_batch('KOReader: Kobo')
        return self.ob.add(bid, title, library_id='L', book_id=3, fmt='EPUB', server_fmt='epub',
                           label='KOReader: Kobo', device_id='d1', size_estimate=len(self.data),
                           **kw)

    def run_item(self, iid, ob=None, **kw):
        kw.setdefault('sleep', lambda s: None)
        return run_item(ob or self.ob, iid, self.client(), exporter=self.exporter, **kw)


class RunItem(Base):

    def test_export_then_upload_with_progress(self):
        iid = self.add()
        notes = []
        out = self.run_item(iid, notify=lambda f, t: notes.append((f, t)))
        self.assertEqual(out['state'], 'sent')
        self.assertEqual(out['result']['item_id'], 'item-up1')
        item = self.ob.get(iid)
        self.assertEqual((item['size'], item['upload_id']), (len(self.data), 'up1'))
        self.assertEqual(self.model.put_bytes, len(self.data))
        texts = [t for f, t in notes]
        self.assertTrue(texts[0].startswith("Exporting 'Dune'"))
        self.assertTrue(any(t.startswith("Sending 'Dune' to KOReader: Kobo: ") and '% (' in t
                            for t in texts))
        self.assertEqual(notes[-1], (1.0, "Sent 'Dune' to KOReader: Kobo"))
        fracs = [f for f, t in notes if f is not None]
        self.assertEqual(fracs, sorted(fracs))

    def test_resume_after_restart_mid_file(self):
        # The job is stopped (Calibre closed) halfway; a new Outbox and a new
        # client on the same folder continue from the server's offset.
        iid = self.add()
        self.ob.start(iid)
        stop = threading.Event()

        def notify(frac, text):
            if frac and frac > 0.5:
                stop.set()
        ticks = iter(range(10 ** 6))
        with self.assertRaises(Aborted):
            self.run_item(iid, notify=notify, abort=stop, clock=lambda: next(ticks))
        sent_before = self.model.put_bytes
        self.api.requests.clear()
        self.assertGreater(sent_before, 0)
        self.assertLess(sent_before, len(self.data))

        ob2 = Outbox(self.dir)  # Calibre starts again
        self.assertEqual(ob2.get(iid)['state'], O.WAITING)
        self.assertEqual(ob2.next_item('other library'), iid)  # has its copy
        ob2.start(iid)
        out = self.run_item(iid, ob=ob2)
        self.assertEqual(out['state'], 'sent')
        self.assertFalse(out['result']['duplicate'])
        self.assertEqual(self.exports, [iid])  # exported once, not again
        self.assertLess(self.model.put_bytes, len(self.data) + CHUNK)
        first_put = [r for r in self.api.requests if r.method == 'PUT'][0]
        self.assertEqual(int(first_put.headers['Upload-Offset']), sent_before)

    def test_restart_after_last_piece_answer_lost(self):
        iid = self.add()
        self.model.faults.append(('put_lose_final',))
        self.model.faults += [('post', 'drop', None)] * 10  # then offline
        out = self.run_item(iid)
        self.assertEqual(out['state'], 'waiting')
        self.model.faults = []
        out = self.run_item(iid, ob=Outbox(self.dir))
        self.assertEqual(out['state'], 'sent')
        self.assertFalse(out['result']['duplicate'])  # our own upload finished

    def test_long_wait_returns_waiting(self):
        iid = self.add()
        self.model.faults += [('post', 503, {'error': 'busy'})] * 20
        out = self.run_item(iid)
        self.assertEqual(out['state'], 'waiting')
        self.assertEqual(out['reason'], 'Server busy')
        self.assertTrue(self.ob.get(iid)['copy'])  # kept for later

    def test_no_library_no_export(self):
        iid = self.add()
        with self.assertRaises(Exception) as cm:
            run_item(self.ob, iid, self.client(), exporter=None)
        self.assertEqual(getattr(cm.exception, 'code', None), 'library')

    def test_failed_export_leaves_no_file(self):
        iid = self.add()

        def bad(item, path):
            with open(path, 'wb') as f:
                f.write(b'half')
            raise RuntimeError('library file missing')
        with self.assertRaises(RuntimeError):
            run_item(self.ob, iid, self.client(), exporter=bad)
        self.assertEqual(os.listdir(self.ob.files), [])


class Busy(Base):

    def test_stale_session_of_ours_is_deleted(self):
        old = self.add('Old')
        self.ob.update(old, upload_id='upX')
        self.ob.finish_cancelled(old)
        self.model.sessions['upX'] = {'id': 'upX', 'sha': 'zz', 'size': 5, 'data': bytearray(),
                                      'meta': None, 'device': None}
        iid = self.add()
        out = self.run_item(iid)
        self.assertEqual(out['state'], 'sent')
        self.assertEqual(self.model.deleted, ['upX'])

    def test_session_of_another_waiting_book_goes_first(self):
        other = self.add('Other')
        path = self.ob.copy_path(other, 'epub')
        with open(path, 'wb') as f:
            f.write(b'12345')
        self.ob.update(other, upload_id='upY', copy=os.path.basename(path), size=5)
        self.model.sessions['upY'] = {'id': 'upY', 'sha': 'zz', 'size': 5, 'data': bytearray(),
                                      'meta': None, 'device': None}
        iid = self.add()
        out = self.run_item(iid)
        self.assertEqual((out['state'], out['delay']), ('waiting', 0))
        self.assertTrue(self.ob.get(other)['priority'])
        self.assertEqual(self.model.deleted, [])
        self.assertEqual(self.ob.next_item('nope'), other)  # it really goes next

    def test_session_of_a_book_without_copy_is_removed(self):
        # Review M8: yielding to a book that cannot resume (no copy) looped
        # with no delay. Its bytes cannot be resumed anyway: remove it.
        other = self.add('Other')
        self.ob.update(other, upload_id='upY')
        self.model.sessions['upY'] = {'id': 'upY', 'sha': 'zz', 'size': 5, 'data': bytearray(),
                                      'meta': None, 'device': None}
        iid = self.add()
        out = self.run_item(iid)
        self.assertEqual(out['state'], 'sent')
        self.assertEqual(self.model.deleted, ['upY'])
        self.assertFalse(self.ob.get(other)['priority'])
        self.assertIsNone(self.ob.get(other)['upload_id'])

    def test_unknown_session_is_never_deleted(self):
        # Maybe another computer of this account is uploading: just wait.
        on_busy = busy_handler(self.ob, 'x', self.client())
        self.assertIsNone(on_busy(ApiError(503, 'busy', payload={'upload': {'id': 'zzz'}})))
        self.assertIsNone(on_busy(ApiError(503, 'busy')))
        self.assertEqual(self.model.deleted, [])

    def test_open_session_id_shapes(self):
        for p in ({'upload': {'id': 'a'}}, {'uploadId': 'a'}, {'openUploadId': 'a'}):
            self.assertEqual(open_session_id(ApiError(503, 'busy', payload=p)), 'a')


class Duplicate(Base):

    def test_already_waiting_is_not_called_sent(self):
        # Review M2: an old session id from before Retry, or a retry inside
        # the job before any session opened, must not turn "already
        # waiting" into "Sent".
        iid = self.add()
        self.run_item(iid)
        self.ob.finish_sent(iid, {})
        again = self.add()
        self.ob.update(again, upload_id='old')  # a session of other bytes
        notes = []
        out = self.run_item(again, notify=lambda f, t: notes.append(t))
        self.assertTrue(out['result']['duplicate'])
        self.assertIn("'Dune' was already waiting on KOReader: Kobo", notes[-1])

    def test_resumed_needs_same_bytes(self):
        self.assertFalse(resumed_session({'upload_id': 'u', 'sha256': 'a'}))
        self.assertFalse(resumed_session({'upload_id': 'u', 'sha256': 'a', 'session_sha': 'b'}))
        self.assertTrue(resumed_session({'upload_id': 'u', 'sha256': 'a', 'session_sha': 'a'}))

    def test_lost_final_answer_still_sent(self):
        iid = self.add()
        self.model.faults.append(('put_lose_final',))
        out = self.run_item(iid)
        self.assertEqual(out['state'], 'sent')
        self.assertFalse(out['result']['duplicate'])


class ForceResend(Base):
    """D25 and integration review X1, against the fake server."""

    def sha(self):
        import hashlib
        return hashlib.sha256(self.data).hexdigest()

    def test_fetched_duplicate_then_send_again_anyway(self):
        first = self.add()
        self.assertEqual(self.run_item(first)['state'], 'sent')
        self.ob.finish_sent(first, {})
        self.model.deliver(self.sha())        # the e-reader fetched it
        again = self.add()
        notes = []
        out = self.run_item(again, notify=lambda f, t: notes.append(t))
        r = out['result']
        self.assertEqual((r['duplicate'], r['state']), (True, 'delivered'))
        self.assertEqual(notes[-1], "KOReader: Kobo already downloaded 'Dune'")
        self.ob.finish_sent(again, r)
        self.assertTrue(O.Outbox.can_resend(self.ob.get(again)))
        self.assertEqual(self.ob.delivered_in_batch(self.ob.get(again)['batch']), [again])
        self.assertEqual(self.model.forced, [])

        self.assertEqual(self.ob.resend([again]), [again])
        item = self.ob.get(again)
        self.assertEqual((item['state'], item['force_resend']), (O.QUEUED, True))
        out = self.run_item(again)
        self.assertEqual(out['state'], 'sent')
        self.assertFalse(out['result']['duplicate'])
        self.assertEqual(self.model.forced, [self.sha()])
        # The flag is for that one send only.
        self.ob.finish_sent(again, out['result'])
        self.assertFalse(self.ob.get(again)['force_resend'])
        self.assertFalse(O.Outbox.can_resend(self.ob.get(again)))

    def test_force_does_not_skip_a_waiting_twin(self):
        first = self.add()
        self.run_item(first)
        again = self.add()
        self.ob.update(again, force_resend=True)
        out = self.run_item(again)
        self.assertEqual((out['result']['duplicate'], out['result']['state']), (True, 'pending'))


class KeptSession(Base):
    """Integration review X4: a finish refused for quota or a full inbox keeps
    the session; Retry redoes only the finish."""

    def test_keeps_session(self):
        self.assertTrue(keeps_session(ApiError(429, 'quota')))
        self.assertTrue(keeps_session(ApiError(409, 'inbox_full')))
        self.assertTrue(keeps_session(ApiError(403, 'device_paused')))
        for e in (ApiError(429, 'rate_limited'), ApiError(413, 'too_large'),
                  ApiError(404, 'device_not_found'), RuntimeError('x')):
            self.assertFalse(keeps_session(e))

    def test_retry_redoes_only_the_finish(self):
        iid = self.add()
        self.model.faults.append(('finish_status', 429, {'error': 'quota'}))
        with self.assertRaises(ApiError) as cm:
            self.run_item(iid)
        self.assertEqual(self.model.put_bytes, len(self.data))
        self.ob.finish_failed(iid, 'quota', keep_session=keeps_session(cm.exception))
        item = self.ob.get(iid)
        self.assertTrue(item['copy'])
        self.assertTrue(self.ob.resumable(item))
        self.assertTrue(self.ob.retry(iid))
        self.assertEqual(self.ob.get(iid)['state'], O.WAITING)
        before = self.model.put_bytes
        exports = len(self.exports)
        out = self.run_item(iid)
        self.assertEqual(out['state'], 'sent')
        self.assertFalse(out['result']['duplicate'])
        self.assertEqual(self.model.put_bytes, before)   # nothing uploaded again
        self.assertEqual(len(self.exports), exports)      # not exported again

    def test_other_failures_drop_the_copy(self):
        iid = self.add()
        self.run_item(iid)
        self.ob.finish_failed(iid, 'x')
        self.assertIsNone(self.ob.get(iid)['copy'])


class AfterJob(unittest.TestCase):
    """The GUI's decisions for a finished job (review C1, I1)."""

    def test_certificate_fails(self):
        from tokindle.client import CertificateError
        self.assertEqual(after_failure(CertificateError('x')), ('fail',))

    def test_other_cases(self):
        from tokindle.client import NetworkError
        self.assertEqual(after_failure(NetworkError('x'))[:3:2], ('wait', 'Server problem'))
        self.assertEqual(after_failure(ApiError(401, 'token_revoked')), ('connect',))
        self.assertEqual(after_failure(ApiError(413, 'too_large')), ('fail',))
        what = after_failure(ApiError(404, 'not_found'))
        self.assertEqual(what[0], 'wait')
        self.assertGreaterEqual(what[1], 2880)

    def test_outcomes(self):
        sent = {'state': 'sent', 'result': {}}
        wait = {'state': 'waiting', 'delay': 30}
        cancelled = {'state': 'cancelled'}
        # Stop in the Jobs panel: Calibre sets failed and killed, the
        # function returned "cancelled".
        self.assertEqual(job_outcome(cancelled, True, True), 'cancelled')
        self.assertEqual(job_outcome(None, True, True), 'cancelled')
        # Stop came too late: the book was sent.
        self.assertEqual(job_outcome(sent, True, True), 'sent')
        self.assertEqual(job_outcome(cancelled, False, False, cancel_set=True), 'cancelled')
        self.assertEqual(job_outcome(wait, False, False), 'waiting')
        self.assertEqual(job_outcome(sent, False, False), 'sent')
        self.assertEqual(job_outcome(None, False, True, RuntimeError('x')), 'failed')
        self.assertEqual(job_outcome(None, False, True, Aborted()), 'cancelled')
        # Calibre closing (it may kill the job): keep the book.
        self.assertEqual(job_outcome(cancelled, True, True, quitting=True), 'requeue')
        self.assertEqual(job_outcome(None, False, True, RuntimeError(), quitting=True),
                         'requeue')


class Probe(Base):

    def test_go_when_reachable(self):
        iid = self.add()
        self.api.route('GET', '/v1/devices', lambda h, b: (200, {'devices': []}))
        self.assertEqual(probe(self.ob, iid, self.client()), 'go')
        self.run_item(iid)  # copy, sha now known
        self.model.finished.clear()
        self.assertEqual(probe(self.ob, iid, self.client()), 'go')
        self.assertTrue(self.model.sessions)  # the job will get the same session
        self.assertEqual(self.ob.get(iid)['upload_id'], next(iter(self.model.sessions)))

    def test_wait_when_offline_or_busy(self):
        iid = self.add()
        self.api.route('GET', '/v1/devices', lambda h, b: ('drop', None))
        kind, delay, reason = probe(self.ob, iid, self.client(), rand=lambda: 0.5)
        self.assertEqual((kind, delay, reason), ('wait', 5, 'No connection'))
        self.api.route('GET', '/v1/devices', lambda h, b: (503, {'error': 'busy'}))
        self.assertEqual(probe(self.ob, iid, self.client(), rand=lambda: 0.5)[2], 'Server busy')

    def test_certificate_error_lets_the_job_report(self):
        from tokindle.client import CertificateError
        iid = self.add()
        client = self.client()

        def bad():
            raise CertificateError('x')
        client.list_devices = bad
        self.assertEqual(probe(self.ob, iid, client), 'go')

    def test_other_errors_let_the_job_report(self):
        iid = self.add()
        self.api.route('GET', '/v1/devices', lambda h, b: (401, {'error': 'token_revoked'}))
        self.assertEqual(probe(self.ob, iid, self.client()), 'go')


if __name__ == '__main__':
    unittest.main()
