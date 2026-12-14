"""Send to Kindle email: address rules, format choice, the client calls,
the send loop, the outbox item and the on-screen wording."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import unittest

import support  # noqa: F401
from fakeserver import FakeApi, KindleMail, UploadSessions
from tokindle import outbox as O
from tokindle.client import Aborted, ApiClient, ApiError, NetworkError, ProtocolError
from tokindle.formats import Choice, NoUsableFormat
from tokindle.kindlemail import (
    KINDLE_EMAIL, LABEL, choose_kindle_format, guard_kindle_conversion, idempotency_key,
    is_valid_kindle_email, mail_book, mail_headers, normalize_kindle_email, parse_limits,
)
from tokindle.messages import describe_mail_error, mail_action, mail_sent_message
from tokindle.meta import build_meta, decode_meta, encode_meta
from tokindle.outbox import Outbox, status_text
from tokindle.sender import probe, run_item
from tokindle.upload import Deferred, LocalError

MIB = 1024 * 1024
SERVER_KEY = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')


class Address(unittest.TestCase):

    def test_normalised_like_the_server(self):
        self.assertEqual(normalize_kindle_email('  Name_1@Kindle.COM. '), 'name_1@kindle.com')
        self.assertEqual(normalize_kindle_email(None), '')

    def test_only_kindle_com_is_valid(self):
        self.assertTrue(is_valid_kindle_email('a.b+c@kindle.com'))
        for bad in ('', None, 'a@kindle.cn', 'a@gmail.com', '@kindle.com', 'a b@kindle.com',
                    'a@kindle.com\r\nBcc: x@y.z', 'a@kindle.com.evil'):
            self.assertFalse(is_valid_kindle_email(bad), bad)


class Key(unittest.TestCase):

    def test_item_id_and_first_16_hex_of_the_sha(self):
        sha = hashlib.sha256(b'x').hexdigest()
        key = idempotency_key('abc123def456', sha)
        self.assertEqual(key, 'abc123def456.' + sha[:16])
        self.assertTrue(SERVER_KEY.match(key))

    def test_other_bytes_give_another_key(self):
        a = idempotency_key('i1', hashlib.sha256(b'a').hexdigest())
        b = idempotency_key('i1', hashlib.sha256(b'b').hexdigest())
        self.assertNotEqual(a, b)


class Format(unittest.TestCase):

    def test_epub_then_pdf_as_they_are(self):
        self.assertEqual(choose_kindle_format(['EPUB', 'PDF', 'AZW3']), Choice('EPUB'))
        self.assertEqual(choose_kindle_format(['pdf', 'MOBI']), Choice('PDF'))

    def test_anything_else_is_converted_to_epub(self):
        for have in (['AZW3'], ['MOBI', 'FB2'], ['DOCX'], ['TXT']):
            self.assertEqual(choose_kindle_format(have), Choice('EPUB', convert=True), have)

    def test_fixed_layout_without_pdf_is_refused(self):
        for have in (['DJVU'], ['CBZ'], ['CBR'], []):
            with self.assertRaises(NoUsableFormat):
                choose_kindle_format(have)

    def test_convertible_list_is_respected(self):
        with self.assertRaises(NoUsableFormat):
            choose_kindle_format(['XYZ'], convertible=['DOCX'])

    def test_conversion_from_a_comic_is_refused_not_sent_as_comic(self):
        choice = Choice('EPUB', convert=True)
        with self.assertRaises(NoUsableFormat):
            guard_kindle_conversion(choice, ['CBZ', 'TXT'], 'CBZ')
        self.assertEqual(guard_kindle_conversion(choice, ['TXT'], 'TXT'), choice)


class Api(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.api = FakeApi().start()
        self.mail = KindleMail(self.api, saved='me@kindle.com')

    def tearDown(self):
        self.api.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self, **kw):
        return ApiClient(self.api.base, token='t', allow_loopback_http=True, timeout=10, **kw)

    def book(self, data=b'PK' + os.urandom(5000)):
        path = os.path.join(self.dir, 'b.epub')
        with open(path, 'wb') as f:
            f.write(data)
        return path, len(data), hashlib.sha256(data).hexdigest()

    def headers(self, sha, address='me@kindle.com', iid='item1'):
        item = {'id': iid, 'sha256': sha,
                'meta': build_meta('Dune', ['Frank Herbert'], 'epub', 'u', 3)}
        return mail_headers(item, address)


class Client(Api):

    def test_get_reads_the_saved_address_and_limits(self):
        limits = parse_limits(self.client().get_kindle_mail())
        self.assertEqual(limits['kindle_email'], 'me@kindle.com')
        self.assertEqual(limits['plan'], 'free')
        self.assertEqual(limits['max_bytes'], 3 * MIB)
        self.assertEqual(limits['approved_sender'], 'toKindle@icloud.com')
        r = self.api.requests[-1]
        self.assertEqual((r.method, r.path), ('GET', '/v1/kindle-mail'))
        self.assertEqual(r.headers['Authorization'], 'Bearer t')

    def test_get_with_a_bad_saved_address_gives_none(self):
        limits = parse_limits({'kindleEmail': 'x@gmail.com', 'plan': 'free', 'maxBytes': 5})
        self.assertIsNone(limits['kindle_email'])

    def test_post_sends_the_raw_file_with_the_contract_headers(self):
        path, size, sha = self.book()
        done = []
        out = self.client().send_kindle_mail(path, size, self.headers(sha),
                                             progress=done.append)
        self.assertEqual(out['remaining_today'], 1)
        self.assertEqual(out['daily_limit'], 2)
        r = self.api.requests[-1]
        self.assertEqual((r.method, r.path), ('POST', '/v1/kindle-mail'))
        with open(path, 'rb') as f:
            self.assertEqual(r.body, f.read())
        self.assertEqual(r.headers['Content-Type'], 'application/octet-stream')
        self.assertEqual(r.headers['Content-Length'], str(size))
        self.assertEqual(r.headers['X-Kindle-Email'], 'me@kindle.com')
        self.assertEqual(r.headers['X-Upload-Sha256'], sha)
        self.assertEqual(r.headers['Idempotency-Key'], 'item1.' + sha[:16])
        self.assertEqual(decode_meta(r.headers['X-Meta'])['format'], 'epub')
        self.assertEqual(done[-1], size)
        self.assertEqual(len(self.mail.mails), 1)

    def test_success_is_only_202_accepted(self):
        path, size, sha = self.book()
        for status, payload in ((200, {'accepted': True}), (202, {'accepted': False}),
                                (202, b'<html>ok</html>'), (204, None)):
            self.mail.faults.append(('post', status, payload))
            with self.assertRaises(ProtocolError, msg=str((status, payload))):
                self.client().send_kindle_mail(path, size, self.headers(sha))

    def test_refusal_is_an_api_error_with_its_code(self):
        path, size, sha = self.book()
        with self.assertRaises(ApiError) as cm:
            self.client().send_kindle_mail(path, size, self.headers(sha, address='x@gmail.com'))
        self.assertEqual((cm.exception.status, cm.exception.code), (400, 'bad_kindle_email'))

    def test_token_goes_only_to_the_api_base(self):
        self.client().get_kindle_mail()
        for r in self.api.requests:
            self.assertTrue(r.path.startswith('/v1/'))


class MailBook(Api):

    def go(self, path, size, sha, **kw):
        kw.setdefault('sleep', lambda s: None)
        return mail_book(self.client(), path, size, self.headers(sha), **kw)

    def test_sends_once(self):
        path, size, sha = self.book()
        out = self.go(path, size, sha)
        self.assertEqual(out['remaining_today'], 1)
        self.assertEqual(len(self.mail.mails), 1)
        self.assertEqual(self.mail.mails[0][0], 'me@kindle.com')

    def test_lost_reply_is_retried_with_the_same_key_and_mails_once(self):
        path, size, sha = self.book()
        self.mail.faults.append(('lose_reply',))
        out = self.go(path, size, sha)
        self.assertTrue(out['emailed'])
        self.assertEqual(len(self.mail.mails), 1)
        self.assertEqual(self.mail.used, 1)
        keys = [r.headers['Idempotency-Key'] for r in self.api.requests if r.method == 'POST']
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])

    def test_busy_in_progress_retries_inside_the_job(self):
        path, size, sha = self.book()
        self.mail.faults.append(('post', 503, {'error': 'busy', 'reason': 'in_progress',
                                               'retryAfterSeconds': 5}, {'Retry-After': '5'}))
        waits = []
        out = self.go(path, size, sha, sleep=waits.append)
        self.assertTrue(out['emailed'])
        self.assertGreaterEqual(sum(waits), 5)

    def test_busy_mail_backlog_waits_outside_the_job(self):
        path, size, sha = self.book()
        self.mail.faults.append(('post', 503, {'error': 'busy', 'reason': 'mail',
                                               'retryAfterSeconds': 300}))
        with self.assertRaises(Deferred) as cm:
            self.go(path, size, sha)
        self.assertGreaterEqual(cm.exception.delay, 300)
        self.assertEqual(self.mail.mails, [])

    def test_offline_for_long_defers(self):
        path, size, sha = self.book()
        self.mail.faults += [('post', 'drop', None)] * 30
        with self.assertRaises(Deferred) as cm:
            self.go(path, size, sha, clock=iter(range(0, 10 ** 6, 20)).__next__)
        self.assertIsInstance(cm.exception.exc, NetworkError)

    def test_quota_fails(self):
        path, size, sha = self.book()
        self.mail.used = 2
        with self.assertRaises(ApiError) as cm:
            self.go(path, size, sha)
        self.assertEqual(cm.exception.code, 'quota')

    def test_too_big_is_checked_before_uploading(self):
        path, size, sha = self.book(b'PK' + b'x' * (3 * MIB))
        with self.assertRaises(LocalError) as cm:
            self.go(path, size, sha)
        self.assertEqual(cm.exception.code, 'too_large')
        self.assertEqual(str(cm.exception),
                         'Too big. Free sends up to 3 MB. Premium sends up to 10 MB.')
        self.assertEqual([r.method for r in self.api.requests], ['GET'])

    def test_too_big_for_premium_says_so(self):
        self.mail.premium, self.mail.max_bytes = True, 10 * MIB
        path, size, sha = self.book(b'PK' + b'x' * (10 * MIB))
        with self.assertRaises(LocalError) as cm:
            self.go(path, size, sha)
        self.assertEqual(str(cm.exception),
                         'Too big. Email takes up to 10 MB. Send it to your e-reader instead.')

    def test_damaged_on_the_way_is_sent_once_more(self):
        path, size, sha = self.book()
        self.mail.faults.append(('post', 400, {'error': 'hash_mismatch'}))
        self.assertTrue(self.go(path, size, sha)['emailed'])

    def test_cancel(self):
        path, size, sha = self.book()
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Aborted):
            self.go(path, size, sha, abort=stop)
        self.assertEqual(self.mail.mails, [])


class Item(unittest.TestCase):
    """An outbox item with dest 'kindle-email' through sender.run_item."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.api = FakeApi().start()
        self.uploads = UploadSessions(self.api, chunk=64 * 1024)
        self.mail = KindleMail(self.api)
        self.data = b'PK' + os.urandom(20000)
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

    def add(self, dest=KINDLE_EMAIL, **kw):
        label = LABEL if dest == KINDLE_EMAIL else 'KOReader: Kobo'
        bid = self.ob.new_batch(label)
        fields = dict(library_id='L', book_id=3, fmt='EPUB', server_fmt='epub', label=label,
                      size_estimate=len(self.data))
        if dest:
            fields['dest'] = dest
        fields.update(kw)
        return self.ob.add(bid, 'Dune', **fields)

    def send(self, iid, address='me@kindle.com', ob=None, **kw):
        kw.setdefault('sleep', lambda s: None)
        return run_item(ob or self.ob, iid, self.client(), exporter=self.exporter,
                        kindle_email=address, **kw)

    def paths(self):
        return [r.path for r in self.api.requests]

    def test_kindle_item_is_emailed_and_never_uploaded(self):
        iid = self.add()
        notes = []
        out = self.send(iid, notify=lambda f, t: notes.append(t))
        self.assertEqual(out['state'], 'sent')
        self.assertTrue(out['result']['emailed'])
        self.assertEqual(len(self.mail.mails), 1)
        self.assertEqual(self.mail.mails[0][1], self.data)
        self.assertFalse(any(p.startswith('/v1/uploads') for p in self.paths()))
        self.assertEqual(notes[-1], "Emailed 'Dune' to Kindle (email)")

    def test_device_item_never_reaches_kindle_mail(self):
        iid = self.add(dest=None, device_id='d1')
        out = self.send(iid)
        self.assertEqual(out['state'], 'sent')
        self.assertEqual(self.mail.mails, [])
        self.assertFalse(any('kindle-mail' in p for p in self.paths()))

    def test_no_address_fails_without_sending(self):
        iid = self.add()
        with self.assertRaises(LocalError) as cm:
            self.send(iid, address='')
        self.assertEqual(str(cm.exception), 'Needs Kindle email. Add your Kindle email to send.')
        self.assertEqual(self.mail.mails, [])
        self.assertFalse(any(r.method == 'POST' for r in self.api.requests))

    def test_address_is_not_in_the_progress_text_or_log(self):
        iid = self.add()
        said, notes = [], []
        self.mail.faults.append(('lose_reply',))
        self.send(iid, log=said.append, notify=lambda f, t: notes.append(t))
        self.assertTrue(said)
        self.assertFalse([t for t in said + notes if 'me@kindle.com' in t])

    def test_restart_after_a_lost_reply_mails_once(self):
        iid = self.add()
        self.ob.start(iid)
        self.mail.faults.append(('lose_reply',))
        self.mail.faults += [('post', 'drop', None)] * 30  # then offline
        out = self.send(iid, clock=iter(range(0, 10 ** 6, 20)).__next__)
        self.assertEqual(out['state'], 'waiting')
        ob2 = Outbox(self.dir)  # Calibre closed and started again
        self.assertEqual(ob2.get(iid)['state'], O.WAITING)
        self.assertEqual(ob2.get(iid)['dest'], KINDLE_EMAIL)
        self.mail.faults = []
        out = self.send(iid, ob=ob2)
        self.assertEqual(out['state'], 'sent')
        self.assertEqual(len(self.mail.mails), 1)
        self.assertEqual(self.mail.used, 1)
        self.assertEqual(self.exports, [iid])

    def test_probe_of_a_kindle_item_never_opens_an_upload(self):
        iid2 = self.add()  # a held item whose copy is ready
        path = self.ob.copy_path(iid2, 'epub')
        with open(path, 'wb') as f:
            f.write(self.data)
        self.ob.update(iid2, copy=os.path.basename(path), size=len(self.data),
                       sha256=hashlib.sha256(self.data).hexdigest(),
                       meta=build_meta('Dune', ['A'], 'epub'))
        self.api.requests.clear()
        self.assertEqual(probe(self.ob, iid2, self.client()), 'go')
        self.assertEqual([(r.method, r.path) for r in self.api.requests],
                         [('GET', '/v1/kindle-mail')])

    def test_old_outbox_file_loads_items_as_device_sends(self):
        old = {'version': O.VERSION, 'batches': {'b': {'label': 'KOReader: Kobo'}},
               'items': [{'id': 'old1', 'seq': 1, 'batch': 'b', 'title': 'Old', 'state': 'queued',
                          'library_id': 'L', 'book_id': 1, 'fmt': 'EPUB', 'server_fmt': 'epub',
                          'device_id': 'd1', 'label': 'KOReader: Kobo'}]}
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, 'outbox.json'), 'w') as f:
                json.dump(old, f)
            ob = Outbox(d)
            self.assertEqual(ob.get('old1')['state'], O.QUEUED)
            out = run_item(ob, 'old1', self.client(), exporter=self.exporter,
                           kindle_email='me@kindle.com', sleep=lambda s: None)
            self.assertEqual(out['state'], 'sent')
            self.assertEqual(self.mail.mails, [])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Wording(unittest.TestCase):

    def test_sent(self):
        self.assertEqual(mail_sent_message(),
                         'Emailed. Should reach your Kindle in a few minutes.')
        item = {'state': O.SENT, 'title': 'Dune', 'result': {'emailed': True}}
        self.assertEqual(status_text(item, None, None), 'Emailed')

    def test_batch_report_for_one_emailed_book(self):
        from tokindle.messages import sent_message
        d = tempfile.mkdtemp()
        try:
            ob = Outbox(d)
            bid = ob.new_batch(LABEL)
            iid = ob.add(bid, 'Dune', dest=KINDLE_EMAIL, label=LABEL)
            ob.finish_sent(iid, {'emailed': True, 'remaining_today': 1, 'daily_limit': 2})
            kind, text, _ = ob.batch_report(bid, sent_message)
            self.assertEqual(kind, 'ok')
            self.assertEqual(text, 'toKindle: "Dune": Emailed. Should reach your Kindle '
                                   'in a few minutes.')
            self.assertEqual(sent_message({'device_name': 'Kobo', 'remaining_today': 1,
                                           'daily_limit': 2}, 'x'),
                             'Queued for Kobo (1 of 2 sends left today)')
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_errors(self):
        quota = ApiError(429, 'quota', 'x', {'dailyLimit': 2, 'upgradeUrl': 'https://x'})
        cases = [
            (quota, "Daily limit. You've used today's 2 free sends. Retry tomorrow or go "
                    "Premium.", 'retry'),
            (ApiError(413, 'too_large', 'x', {'maxBytes': 3 * MIB}),
             'Too big. Free sends up to 3 MB. Premium sends up to 10 MB.', 'upgrade'),
            (ApiError(413, 'too_large', 'x', {'maxBytes': 10 * MIB}),
             'Too big. Email takes up to 10 MB. Send it to your e-reader instead.', None),
            (ApiError(400, 'bad_kindle_email', 'x'),
             'Needs Kindle email. Add your Kindle email to send.', None),
        ]
        for exc, text, action in cases:
            self.assertEqual(describe_mail_error(exc)[0], text)
            self.assertEqual(mail_action(exc), action)
        self.assertIn('DRM', describe_mail_error(ApiError(400, 'drm', 'x'))[0])
        self.assertIn('file type', describe_mail_error(ApiError(400, 'unsupported', 'x'))[0])
        self.assertIn('Connect again',
                      describe_mail_error(ApiError(401, 'token_revoked', 'x'))[0])

    def test_local_too_big_offers_upgrade_only_on_free(self):
        free = LocalError('too_large', 'Too big. Free sends up to 3 MB. Premium sends up to '
                          '10 MB.')
        free.plan = 'free'
        self.assertEqual(mail_action(free), 'upgrade')
        self.assertEqual(describe_mail_error(free)[0], str(free))


if __name__ == '__main__':
    unittest.main()


class Review(unittest.TestCase):
    """Security review fixes (2026-12-14)."""

    def test_trailing_newline_is_not_valid(self):
        from tokindle.kindlemail import _PATTERN
        self.assertIsNone(_PATTERN.fullmatch('a@kindle.com\n'))
        self.assertFalse(is_valid_kindle_email('a@kindle.com\n.'))

    def test_approved_sender_must_be_a_plain_address(self):
        from tokindle.kindlemail import APPROVED_SENDER, plain_sender
        self.assertEqual(plain_sender('help@tokindle.in'), 'help@tokindle.in')
        for bad in ('<b>x</b>@y.com', 'a@b.com<img src=x>', 'a@b.com\n', 'a b@c.com',
                    '<a href="https://evil">x@y.z</a>', None, 5, 'a@b'):
            self.assertEqual(plain_sender(bad), APPROVED_SENDER, bad)
        self.assertEqual(parse_limits({'approvedSender': '<i>a</i>@b.com'})['approved_sender'],
                         APPROVED_SENDER)

    def test_forget_clears_the_kindle_settings(self):
        from tokindle.kindlemail import APPROVED_SENDER, forget_kindle
        prefs = {'kindle_email': 'first@kindle.com', 'kindle_approved_sender': 'x@y.com',
                 'kindle_sender_reminded': True, 'token': 't'}
        forget_kindle(prefs)
        self.assertEqual(prefs, {'kindle_email': '', 'kindle_approved_sender': APPROVED_SENDER,
                                 'kindle_sender_reminded': False, 'token': 't'})


class MailHold(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.now = [1000.0]
        self.ob = Outbox(self.dir, clock=lambda: self.now[0])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_mail_wait_holds_only_mail_items(self):
        bid = self.ob.new_batch('x')
        mail = self.ob.add(bid, 'M', dest=KINDLE_EMAIL, library_id='L', server_fmt='epub')
        dev = self.ob.add(bid, 'D', library_id='L', server_fmt='epub')
        self.ob.hold_mail(300, 'Server busy')
        self.assertIsNone(self.ob.held())
        self.assertEqual(self.ob.next_item('L'), dev)
        self.ob.cancel(dev)
        self.assertIsNone(self.ob.next_item('L'))
        self.now[0] += 301
        self.assertEqual(self.ob.next_item('L'), mail)

    def test_clear_hold_also_clears_the_mail_hold(self):
        bid = self.ob.new_batch('x')
        mail = self.ob.add(bid, 'M', dest=KINDLE_EMAIL, library_id='L', server_fmt='epub')
        self.ob.hold_mail(300, 'Server busy')
        self.ob.clear_hold()
        self.assertEqual(self.ob.next_item('L'), mail)
