import json
import os
import shutil
import tempfile
import unittest

import support  # noqa: F401
from tokindle import outbox as O
from tokindle.outbox import Outbox


class Clock(object):
    def __init__(self):
        self.t = 1000000.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.clock = Clock()
        self.ob = self.open()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def open(self, **kw):
        return Outbox(self.dir, clock=self.clock, **kw)

    def add(self, title='T', state=O.QUEUED, lib='L1', batch=None, **kw):
        batch = batch or self.ob.new_batch('Kobo')
        return self.ob.add(batch, title, state=state, library_id=lib, book_id=1, fmt='EPUB',
                           server_fmt='epub', label='KOReader: Kobo', **kw)

    def give_copy(self, iid, data=b'x' * 100):
        path = self.ob.copy_path(iid, 'epub')
        with open(path, 'wb') as f:
            f.write(data)
        self.ob.update(iid, copy=os.path.basename(path), size=len(data), sha256='ab')
        return path


class Persistence(Base):

    def test_survives_reopen(self):
        a = self.add('A')
        self.give_copy(a)
        self.ob.update(a, upload_id='up1')
        ob2 = self.open()
        item = ob2.get(a)
        self.assertEqual((item['title'], item['state'], item['upload_id']), ('A', 'queued', 'up1'))
        self.assertTrue(item['copy'])

    def test_sending_becomes_waiting_after_a_crash(self):
        a = self.add()
        self.give_copy(a)
        self.ob.start(a)
        self.assertEqual(self.open().get(a)['state'], O.WAITING)

    def test_missing_copy_means_export_again(self):
        a = self.add()
        path = self.give_copy(a)
        self.ob.start(a)
        os.remove(path)
        item = self.open().get(a)
        self.assertEqual((item['state'], item['copy']), (O.QUEUED, None))

    def test_orphan_files_removed(self):
        stray = os.path.join(self.ob.files, 'stray.epub')
        with open(stray, 'wb') as f:
            f.write(b'x')
        self.open()
        self.assertFalse(os.path.exists(stray))

    def test_damaged_file_kept_aside(self):
        with open(self.ob.path, 'w') as f:
            f.write('{not json')
        ob2 = self.open()
        self.assertEqual(ob2.items, [])
        self.assertTrue(any(n.startswith('outbox.json.bad-') for n in os.listdir(self.dir)))

    def test_no_token_in_file(self):
        self.add()
        with open(self.ob.path, encoding='utf-8') as f:
            text = f.read()
        self.assertNotIn('token', text.lower())
        self.assertEqual(json.loads(text)['version'], O.VERSION)

    def test_old_finished_items_pruned(self):
        a = self.add()
        self.ob.finish_sent(a, {})
        self.clock.t += O.KEEP_FINISHED + 1
        self.assertIsNone(self.open().get(a))


class SentTo(Base):

    def test_a_sent_book_names_the_e_reader_it_went_to(self):
        a = self.add('A')
        self.ob.update(a, label='KOReader: default device')
        self.ob.finish_sent(a, {'device_id': 'b', 'device_name': 'Kindle'})
        self.assertEqual(self.ob.get(a)['label'], 'KOReader: Kindle')

    def test_an_answer_without_a_name_keeps_the_label(self):
        a = self.add('A')
        self.ob.finish_sent(a, {'device_id': 'b', 'device_name': None})
        self.assertEqual(self.ob.get(a)['label'], 'KOReader: Kobo')


class Scheduling(Base):

    def test_fifo_and_copy_first(self):
        a = self.add('A')
        b = self.add('B')
        self.assertEqual(self.ob.next_item('L1'), a)
        self.give_copy(b)
        self.assertEqual(self.ob.next_item('L1'), b)  # resume the started one first

    def test_other_library_waits(self):
        a = self.add('A', lib='L2')
        self.assertIsNone(self.ob.next_item('L1'))
        self.assertEqual(self.ob.next_item('L2'), a)
        self.give_copy(a)
        self.assertEqual(self.ob.next_item('L1'), a)  # has its copy: any library

    def test_hold_blocks_everything(self):
        self.add()
        self.ob.hold_for(60, 'No connection')
        self.assertIsNone(self.ob.next_item('L1'))
        self.assertEqual(self.ob.held()[0], 'No connection')
        self.clock.t += 61
        self.assertIsNotNone(self.ob.next_item('L1'))
        self.assertEqual(self.ob.hold_level, 1)

    def test_clear_hold_and_success_resets_level(self):
        a = self.add()
        self.ob.hold_for(60, 'x')
        self.ob.clear_hold()
        self.assertEqual((self.ob.next_item('L1'), self.ob.hold_level), (a, 1))
        self.ob.finish_sent(a, {})
        self.assertEqual(self.ob.hold_level, 0)

    def test_needs_connect(self):
        self.add()
        self.ob.set_needs_connect(True)
        self.assertIsNone(self.ob.next_item('L1'))
        self.ob.set_needs_connect(False)
        self.assertIsNotNone(self.ob.next_item('L1'))

    def test_copy_cap(self):
        self.ob = self.open(copy_cap=150)
        a = self.add('A')
        b = self.add('B', size_estimate=100)
        self.give_copy(a)               # 100 bytes kept for resume
        self.ob.finish_failed(a, 'x')   # failed: copy removed
        self.assertEqual(self.ob.next_item('L1'), b)
        c = self.add('C', size_estimate=100)
        self.give_copy(b)
        self.ob.back_to_waiting(b)
        self.ob.hold_for(0, '')
        # b has a copy and goes first; c would push the copies over the cap.
        self.assertEqual(self.ob.next_item('L1'), b)
        self.ob.update(b, state=O.SENDING)
        self.assertIsNone(self.ob.next_item('L1'))
        self.ob.finish_sent(b, {})
        self.assertEqual(self.ob.next_item('L1'), c)

    def test_priority(self):
        a = self.add('A')
        b = self.add('B')
        self.ob.update(b, priority=True)
        self.assertEqual(self.ob.next_item('L1'), b)
        self.ob.start(b)
        self.assertEqual(self.ob.next_item('L1'), a)

    def test_expire(self):
        a = self.add()
        self.give_copy(a)
        self.ob.credit(O.MAX_AGE + 1, 'L1')
        self.assertEqual(self.ob.expire(), [a])
        item = self.ob.get(a)
        self.assertEqual(item['state'], O.FAILED)
        self.assertIn('7 days', item['error'])
        self.assertEqual(os.listdir(self.ob.files), [])

    def test_time_while_closed_does_not_count(self):
        # Review I2: 8 days with Calibre closed, then started: nothing fails
        # untried.
        a = self.add()
        b = self.add()
        self.ob.credit(3600, 'L1', save=True)
        self.clock.t += 8 * 86400
        ob = self.open()
        self.assertEqual(ob.expire(), [])
        self.assertEqual(ob.get(a)['tried_for'], 3600)
        ob.credit(O.MAX_AGE - 3600 + 1, 'L1')
        self.assertEqual(sorted(ob.expire()), sorted([a, b]))

    def test_credit_only_when_it_could_try(self):
        a = self.add(lib='L1')
        b = self.add(lib='L2')       # its library is not open, no copy
        c = self.add(lib='L2')
        self.give_copy(c)            # exported: can be sent from any library
        self.ob.credit(100, 'L1')
        self.assertEqual([self.ob.get(x)['tried_for'] for x in (a, b, c)], [100, 0, 100])
        self.ob.set_needs_connect(True)
        self.ob.credit(100, 'L1')
        self.assertEqual(self.ob.get(a)['tried_for'], 100)

    def test_retry_resets_trying_time_and_session(self):
        a = self.add()
        self.ob.update(a, upload_id='u1', session_sha='s')
        self.ob.credit(O.MAX_AGE + 1, 'L1')
        self.ob.expire()
        self.assertTrue(self.ob.retry(a))
        item = self.ob.get(a)
        self.assertEqual((item['state'], item['tried_for'], item['upload_id']),
                         (O.QUEUED, 0, None))
        self.assertEqual(self.ob.owner_of_upload('u1')['state'], O.CANCELLED)  # stale: DELETE

    def test_no_retry_without_format(self):
        # Review M6: failed before a format was chosen.
        bid = self.ob.new_batch('Kobo')
        a = self.ob.add(bid, 'T', state=O.FAILED, library_id='L1', book_id=1,
                        error='No usable format.')
        self.assertFalse(Outbox.can_retry(self.ob.get(a)))
        self.assertFalse(self.ob.retry(a))
        self.assertEqual(self.ob.get(a)['state'], O.FAILED)

    def test_details_capped(self):
        a = self.add()
        self.ob.finish_failed(a, 'x', 'y' * 100000)
        self.assertLessEqual(len(self.ob.get(a)['details']), O.MAX_DETAILS + 20)


class Folders(Base):

    def test_copies_in_separate_folder(self):
        files = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, files, True)
        ob = Outbox(self.dir, files=files, clock=self.clock)
        a = ob.add(ob.new_batch('K'), 'T', library_id='L1', book_id=1, fmt='EPUB',
                   server_fmt='epub')
        self.assertEqual(os.path.dirname(ob.copy_path(a, 'epub')), files)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, 'outbox.json')))

    def test_old_copies_folder_removed(self):
        # Copies of earlier builds lived in <config>/plugins/tokindle-outbox/files.
        a = self.add()
        self.give_copy(a)
        files = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, files, True)
        ob = Outbox(self.dir, files=files, clock=self.clock)
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'files')))
        self.assertEqual((ob.get(a)['state'], ob.get(a)['copy']), (O.QUEUED, None))


class Finishing(Base):

    def test_copy_removed_when_done(self):
        for finish in ('sent', 'failed', 'cancelled'):
            with self.subTest(finish):
                a = self.add()
                self.give_copy(a)
                if finish == 'sent':
                    self.ob.finish_sent(a, {'item_id': 'x'})
                elif finish == 'failed':
                    self.ob.finish_failed(a, 'Too large', 'det')
                else:
                    self.ob.finish_cancelled(a)
                self.assertEqual(os.listdir(self.ob.files), [])
                self.assertIsNone(self.ob.get(a)['copy'])

    def test_back_to_waiting_keeps_copy(self):
        a = self.add()
        self.give_copy(a)
        self.ob.start(a)
        self.ob.back_to_waiting(a, 'No connection')
        item = self.ob.get(a)
        self.assertEqual((item['state'], item['error']), (O.WAITING, 'No connection'))
        self.assertEqual(len(os.listdir(self.ob.files)), 1)

    def test_cancel(self):
        a = self.add()
        self.ob.update(a, upload_id='up9')
        self.assertEqual(self.ob.cancel(a), (False, 'up9'))
        self.assertEqual(self.ob.get(a)['state'], O.CANCELLED)
        # the session id stays known, so a stale session can be cleaned up
        self.assertEqual(self.ob.owner_of_upload('up9')['id'], a)
        b = self.add()
        self.ob.start(b)
        self.assertEqual(self.ob.cancel(b), (True, None))  # the GUI stops the job

    def test_retry(self):
        a = self.add()
        self.ob.finish_failed(a, 'Quota')
        bid = self.ob.get(a)['batch']
        self.ob.mark_reported(bid)
        self.ob.retry(a)
        item = self.ob.get(a)
        self.assertEqual((item['state'], item['error']), (O.QUEUED, ''))
        self.assertFalse(self.ob.batches[bid]['reported'])

    def test_cleared_cancelled_session_stays_known(self):
        a = self.add()
        self.ob.update(a, upload_id='upZ')
        self.ob.finish_cancelled(a)
        self.ob.clear_finished()
        self.assertEqual(self.open().owner_of_upload('upZ'), {'id': None, 'state': O.CANCELLED})
        self.assertIsNone(self.ob.owner_of_upload('other'))

    def test_add_many_saves_once(self):
        saves = []
        real = self.ob._save
        self.ob._save = lambda: (saves.append(1), real())
        bid = self.ob.new_batch('K')
        saves.clear()
        ids = self.ob.add_many(bid, [('A', O.QUEUED, {'library_id': 'L1'}),
                                     ('B', O.FAILED, {'error': 'No usable format.'})])
        self.assertEqual(len(saves), 1)
        self.assertEqual([self.ob.get(i)['state'] for i in ids], [O.QUEUED, O.FAILED])
        self.assertIsNotNone(self.ob.get(ids[1])['finished'])

    def test_expire_without_work_does_not_save(self):
        self.add()
        saves = []
        self.ob._save = lambda: saves.append(1)
        self.assertEqual(self.ob.expire(), [])
        self.assertEqual(saves, [])

    def test_clear_finished(self):
        a, b, c = self.add('A'), self.add('B'), self.add('C')
        d, e, f = self.add('D'), self.add('E', state=O.CONVERTING), self.add('F')
        self.ob.finish_sent(a, {})
        self.ob.finish_cancelled(b)
        self.ob.finish_failed(c, 'No usable format.')
        self.ob.start(d)
        self.ob.clear_finished()
        self.assertEqual([i['id'] for i in self.ob.items], [d, e, f])
        self.assertEqual([i['title'] for i in self.open().items], ['D', 'E', 'F'])

    def test_clearing_a_failed_book_drops_its_copy_and_session(self):
        a, b = self.add('A'), self.add('B')
        for iid, up in ((a, 'upA'), (b, 'upB')):
            self.give_copy(iid)
            self.ob.update(iid, upload_id=up, sha256='s', session_sha='s', size=100)
        self.ob.finish_failed(a, 'quota', keep_session=True)
        self.assertEqual(self.ob.clear_finished(), ['upA'])
        self.assertEqual(os.listdir(self.ob.files), [self.ob.get(b)['copy']])
        self.assertEqual(self.ob.owner_of_upload('upA'), {'id': None, 'state': O.CANCELLED})
        self.assertEqual(self.ob.owner_of_upload('upB')['id'], b)


class Batches(Base):

    def test_progress_and_report(self):
        bid = self.ob.new_batch('KOReader: Kobo')
        a = self.add('A', batch=bid, size_estimate=100)
        b = self.add('B', batch=bid, size_estimate=300)
        c = self.add('C', batch=bid, size_estimate=50)
        self.assertEqual(self.ob.batch_progress(bid), (1, 3, 0, 450))
        self.ob.finish_sent(a, {})
        self.ob.start(b)
        self.ob.set_live(b, done=120, total=300)
        self.assertEqual(self.ob.batch_progress(bid), (2, 3, 220, 450))
        self.assertEqual(self.ob.unreported_batches(), [])
        self.ob.finish_sent(b, {})
        self.ob.finish_failed(c, 'You have used today\'s free sends.')
        self.assertEqual(self.ob.unreported_batches(), [bid])
        kind, summary, details = self.ob.batch_report(bid)
        self.assertEqual(kind, 'error')
        self.assertIn('2 of 3 book(s) were sent to KOReader: Kobo.', summary)
        self.assertIn('"C": You have used today\'s free sends.', summary)
        self.assertIn('retry', summary)
        self.ob.mark_reported(bid)
        self.assertEqual(self.ob.unreported_batches(), [])

    def test_all_sent_is_a_status_line(self):
        bid = self.ob.new_batch('KOReader: Kobo')
        a = self.add('A', batch=bid)
        self.ob.finish_sent(a, {'remaining_today': 1})
        kind, summary, _ = self.ob.batch_report(
            bid, sent_message=lambda r, label: 'Queued (%d left)' % r['remaining_today'])
        self.assertEqual((kind, summary), ('ok', 'toKindle: "A": Queued (1 left)'))

    def test_downloaded_duplicates_in_report(self):
        # D25: books the e-reader already fetched are not counted as sent,
        # and the batch knows them (the GUI then offers Send again anyway).
        bid = self.ob.new_batch('KOReader: Kobo')
        a = self.add('A', batch=bid)
        b = self.add('B', batch=bid)
        c = self.add('C', batch=bid)
        self.ob.finish_sent(a, {})
        self.ob.finish_sent(b, {'duplicate': True, 'state': 'delivered'})
        self.ob.finish_sent(c, {'duplicate': True, 'state': 'pending'})
        kind, summary, _ = self.ob.batch_report(bid)
        self.assertEqual((kind, summary), (
            'ok', 'toKindle: 2 of 3 book(s) sent to KOReader: Kobo; 1 already downloaded in '
                  'the last 24 h, not sent again'))
        self.assertEqual(self.ob.delivered_in_batch(bid), [b])

    def test_resend(self):
        bid = self.ob.new_batch('KOReader: Kobo')
        a = self.add('A', batch=bid)
        b = self.add('B', batch=bid)
        self.ob.finish_sent(a, {'duplicate': True, 'state': 'delivered'})
        self.ob.finish_sent(b, {'duplicate': True, 'state': 'pending'})
        self.ob.mark_reported(bid)
        self.assertEqual(self.ob.resend([a, b, 'gone']), [a])   # only fetched books
        item = self.ob.get(a)
        self.assertEqual((item['state'], item['force_resend'], item['result']),
                         (O.QUEUED, True, None))
        self.assertNotEqual(item['batch'], bid)                 # reported as its own send
        self.assertEqual(self.ob.batch_label(item['batch']), 'KOReader: Kobo')
        self.assertEqual(self.ob.next_item('L1'), a)
        self.assertTrue(self.open().get(a)['force_resend'])     # survives a restart
        self.ob.finish_cancelled(a)
        self.assertFalse(self.ob.get(a)['force_resend'])

    def test_status_texts(self):
        def text(state, **kw):
            item = {'id': 'x', 'title': 'T', 'label': 'K', 'state': state}
            item.update(kw)
            return O.status_text(item, None, None)
        self.assertEqual(text(O.SENT, result={}), 'Sent')
        self.assertEqual(text(O.SENT, result={'duplicate': True, 'state': 'pending'}),
                         'Not sent again: already waiting on the e-reader')
        self.assertIn('already downloaded it in the last 24 h',
                      text(O.SENT, result={'duplicate': True, 'state': 'delivered'}))
        self.assertEqual(text(O.FAILED, error='x'), 'Failed: x')

    def test_kept_copy_of_failed_book(self):
        # X4: a refused finish keeps the copy (within the cap), across a
        # restart, and for at most the server's 24 h session life.
        a = self.add()
        self.give_copy(a)
        self.ob.update(a, upload_id='u', sha256='s', session_sha='s', size=100)
        self.ob.finish_failed(a, 'quota', keep_session=True)
        self.assertTrue(self.ob.resumable(self.ob.get(a)))
        ob = self.open()
        self.assertTrue(ob.get(a)['copy'])
        self.assertEqual(len(os.listdir(ob.files)), 1)
        self.clock.t += O.SESSION_TTL + 1
        ob.expire()
        self.assertIsNone(ob.get(a)['copy'])
        self.assertEqual(os.listdir(ob.files), [])
        self.assertTrue(ob.retry(a))
        self.assertEqual(ob.get(a)['state'], O.QUEUED)          # export again

    def test_kept_copy_respects_cap(self):
        ob = self.open(copy_cap=50)
        a = ob.add(ob.new_batch('K'), 'T', library_id='L1', book_id=1, fmt='EPUB',
                   server_fmt='epub')
        path = ob.copy_path(a, 'epub')
        with open(path, 'wb') as f:
            f.write(b'x' * 100)
        ob.update(a, copy=os.path.basename(path))
        ob.finish_failed(a, 'quota', keep_session=True)
        self.assertIsNone(ob.get(a)['copy'])

    def test_only_cancelled_is_quiet(self):
        bid = self.ob.new_batch('K')
        self.ob.finish_cancelled(self.add(batch=bid))
        self.assertEqual(self.ob.batch_report(bid)[0], None)

    def test_reported_flag_survives_restart(self):
        bid = self.ob.new_batch('K')
        a = self.add(batch=bid)
        self.ob.finish_failed(a, 'x')
        self.assertEqual(self.open().unreported_batches(), [bid])
        self.ob.mark_reported(bid)
        self.assertEqual(self.open().unreported_batches(), [])


if __name__ == '__main__':
    unittest.main()
