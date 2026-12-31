"""The persistent outbox (D23). Pure Python, no Calibre imports.

Every book the user sends becomes an outbox item, saved in outbox.json in
the plugin's folder (Calibre's config folder, plugins/tokindle-outbox).
The outbox survives closing Calibre, PC sleep and being offline; the
plugin works through it one book at a time and continues on its own.

Item states:
    converting  waiting for Calibre to convert the book to EPUB
    queued      not exported yet (the export needs its Calibre library)
    waiting     exported copy ready; waits for its turn or a retry
    sending     a job is exporting or uploading it now
    sent        done (the server queued it, or it was already waiting)
    failed      cannot succeed without the user (quota, too large ...)
    cancelled   the user cancelled it

The exported copy (<files folder>/<item id>.<ext>; Calibre's cache folder,
not the roaming config folder) is kept until the item is sent,
cancelled or failed, so an upload resumes from the same bytes (the server
finds the session by sha256). The next item picked is one that already has
a copy, so normally only one copy exists. COPY_CAP bounds the copies.

Errors about the account or the network (retry.RETRY) hold the whole
outbox (hold_until), not one item, so nothing else is exported and failed
in turn while offline. A 401 sets needs_connect until the user connects.

Thread safety: one RLock. The GUI thread and one job thread use it.
Saving is atomic (write a temporary file, then os.replace).
"""

import json
import os
import threading
import time
import uuid

from .devices import device_label
from .kindlemail import KINDLE_EMAIL

VERSION = 1

CONVERTING = 'converting'
QUEUED = 'queued'
WAITING = 'waiting'
SENDING = 'sending'
SENT = 'sent'
FAILED = 'failed'
CANCELLED = 'cancelled'
ACTIVE = (CONVERTING, QUEUED, WAITING, SENDING)
FINAL = (SENT, FAILED, CANCELLED)

MIB = 1024 * 1024
COPY_CAP = 1024 * MIB            # exported copies kept for resume, in all
MAX_AGE = 7 * 24 * 3600          # 7 days of trying (Calibre running) and it fails
MAX_DETAILS = 4096
SESSION_TTL = 24 * 3600          # the server drops an upload session after 24 h
KEEP_FINISHED = 30 * 24 * 3600   # finished items are dropped after 30 days
MAX_FINISHED = 500
MAX_LISTED = 5

STATE_WORDS = {
    CONVERTING: 'Converting to EPUB',
    QUEUED: 'Waiting',
    WAITING: 'Waiting',
    SENDING: 'Sending',
    SENT: 'Sent',
    FAILED: 'Failed',
    CANCELLED: 'Cancelled',
}


def _replace(src, dst, tries=5, sleep=time.sleep):
    # On Windows an antivirus scan can hold the target open for a moment.
    for n in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if n == tries - 1:
                raise
            sleep(0.05 * (n + 1))


class Outbox(object):

    def __init__(self, folder, files=None, clock=time.time, copy_cap=COPY_CAP,
                 max_age=MAX_AGE):
        self.folder = folder
        self.files = files or os.path.join(folder, 'files')
        self.path = os.path.join(folder, 'outbox.json')
        self.clock = clock
        self.copy_cap = copy_cap
        self.max_age = max_age
        self.lock = threading.RLock()
        self.listeners = []
        self.items = []
        self.batches = {}
        self.hold = {'until': 0.0, 'reason': '', 'level': 0}
        self.needs_connect = False
        # Kindle email items wait on their own (busy mail queue, route
        # missing): kept in memory, so a restart tries them again.
        self.mail_hold_until = 0.0
        self.stale_sessions = []  # session ids of removed items, to DELETE
        self.live = {}
        self._seq = 0
        os.makedirs(self.folder, exist_ok=True)
        os.makedirs(self.files, exist_ok=True)
        self._load()
        legacy = os.path.join(folder, 'files')
        if os.path.normcase(os.path.abspath(legacy)) != os.path.normcase(
                os.path.abspath(self.files)) and os.path.isdir(legacy):
            # Copies made by 0.1.0 Wave 2 builds lived in the config folder.
            import shutil
            shutil.rmtree(legacy, ignore_errors=True)

    # Persistence

    def _load(self):
        with self.lock:
            data = None
            try:
                with open(self.path, 'rb') as f:
                    data = json.loads(f.read().decode('utf-8'))
            except FileNotFoundError:
                pass
            except (OSError, ValueError, UnicodeDecodeError):
                # Keep the damaged file for inspection; start empty.
                try:
                    _replace(self.path, self.path + '.bad-%d' % int(self.clock()))
                except OSError:
                    pass
            if isinstance(data, dict) and data.get('version') == VERSION:
                self.items = [i for i in data.get('items') or [] if isinstance(i, dict)
                              and i.get('id')]
                self.batches = data.get('batches') or {}
                hold = data.get('hold') or {}
                self.hold = {'until': float(hold.get('until') or 0),
                             'reason': str(hold.get('reason') or ''),
                             'level': int(hold.get('level') or 0)}
                self.needs_connect = bool(data.get('needs_connect'))
                self.stale_sessions = [s for s in data.get('stale_sessions') or []
                                       if isinstance(s, str)][-50:]
            self._seq = max([i.get('seq', 0) for i in self.items] + [0])
            now = self.clock()
            for i in self.items:
                if i['state'] == SENDING:
                    # Calibre closed or crashed during the upload.
                    i['state'] = WAITING
                if i['state'] in (QUEUED, WAITING) and not self._copy_ok(i):
                    i['copy'] = None
                    i['state'] = QUEUED
                if i['state'] == FAILED and i.get('copy') and not self._copy_ok(i):
                    i['copy'] = None
            self.items = [i for i in self.items if not (
                i['state'] in FINAL and now - (i.get('finished') or now) > KEEP_FINISHED)]
            finished = [i for i in self.items if i['state'] in FINAL]
            if len(finished) > MAX_FINISHED:
                drop = set(id(i) for i in finished[:len(finished) - MAX_FINISHED])
                self.items = [i for i in self.items if id(i) not in drop]
            live_batches = set(i.get('batch') for i in self.items)
            self.batches = {k: v for k, v in self.batches.items() if k in live_batches}
            self._remove_orphan_files()
            self._save()

    def _copy_ok(self, item):
        c = item.get('copy')
        return bool(c) and os.path.isfile(os.path.join(self.files, c))

    def _remove_orphan_files(self):
        keep = set(i.get('copy') for i in self.items
                   if i['state'] in ACTIVE + (FAILED,) and i.get('copy'))
        try:
            names = os.listdir(self.files)
        except OSError:
            return
        for name in names:
            if name not in keep:
                try:
                    os.remove(os.path.join(self.files, name))
                except OSError:
                    pass

    def _save(self):
        data = {'version': VERSION, 'items': self.items, 'batches': self.batches,
                'hold': self.hold, 'needs_connect': self.needs_connect,
                'stale_sessions': self.stale_sessions}
        raw = json.dumps(data, ensure_ascii=False, indent=1).encode('utf-8')
        tmp = self.path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        _replace(tmp, self.path)

    def _changed(self, live=False):
        for fn in list(self.listeners):
            try:
                fn(live)
            except Exception:
                pass

    def _find(self, item_id):
        for i in self.items:
            if i['id'] == item_id:
                return i
        raise KeyError(item_id)

    def _mutate(self, fn):
        with self.lock:
            out = fn()
            self._save()
        self._changed()
        return out

    # Adding

    def new_batch(self, label):
        return self._mutate(lambda: self._new_batch(label))

    def _new_batch(self, label):
        bid = uuid.uuid4().hex[:12]
        self.batches[bid] = {'label': label, 'created': self.clock(), 'reported': False}
        return bid

    def add_many(self, batch, entries):
        """Add several books with one save. entries: (title, state, fields)."""
        ids = []
        with self.lock:
            for title, state, fields in entries:
                ids.append(self._add(batch, title, state, fields))
            self._save()
        self._changed()
        return ids

    def add(self, batch, title, state=QUEUED, **fields):
        """Add one book. fields: library_id, book_id, fmt, device_id, label,
        size_estimate, error, details, dest ('kindle-email' for Send to
        Kindle email; None, or absent in older files, for an e-reader)."""
        return self._mutate(lambda: self._add(batch, title, state, fields))

    def _add(self, batch, title, state, fields):
        iid = uuid.uuid4().hex[:12]
        self._seq += 1
        item = {
            'id': iid, 'seq': self._seq, 'batch': batch, 'title': title, 'state': state,
            'created': self.clock(), 'finished': None, 'library_id': None,
            'book_id': None, 'fmt': None, 'device_id': None, 'label': '',
            'size_estimate': None, 'size': None, 'sha256': None, 'meta': None,
            'copy': None, 'upload_id': None, 'session_sha': None, 'tried_for': 0,
            'force_resend': False, 'dest': None,
            'priority': False, 'error': '', 'action': None,
            'details': '', 'result': None, 'tries': 0,
        }
        item.update(fields)
        if state in FINAL:
            item['finished'] = self.clock()
        self.items.append(item)
        return iid

    # Reading

    def get(self, item_id):
        with self.lock:
            try:
                return dict(self._find(item_id))
            except KeyError:
                return None

    def snapshot(self):
        with self.lock:
            return ([dict(i) for i in self.items], dict(self.hold), self.needs_connect,
                    {k: dict(v) for k, v in self.live.items()})

    def counts(self):
        with self.lock:
            out = {}
            for i in self.items:
                out[i['state']] = out.get(i['state'], 0) + 1
            return out

    def active_count(self):
        with self.lock:
            return sum(1 for i in self.items if i['state'] in ACTIVE)

    def copies_bytes(self):
        with self.lock:
            total = 0
            for i in self.items:
                if i['state'] in ACTIVE + (FAILED,) and i.get('copy'):
                    try:
                        total += os.path.getsize(os.path.join(self.files, i['copy']))
                    except OSError:
                        pass
            return total

    def copy_path(self, item_id, ext):
        return os.path.join(self.files, '%s.%s' % (item_id, ext))

    def held(self):
        """(reason, seconds left) while the outbox waits, else None."""
        with self.lock:
            if self.needs_connect:
                return ('Connect to toKindle to continue', None)
            left = self.hold['until'] - self.clock()
            if left > 0:
                return (self.hold['reason'], left)
            return None

    def owner_of_upload(self, upload_id):
        """The item that opened this session, or {'id': None, 'state': 'cancelled'}
        for a session of an item already cleared from the list."""
        with self.lock:
            for i in self.items:
                if upload_id and i.get('upload_id') == upload_id:
                    return dict(i)
            if upload_id and upload_id in self.stale_sessions:
                return {'id': None, 'state': CANCELLED}
            return None

    # Scheduling

    def next_item(self, library_id):
        """The id of the next item to work on, or None."""
        with self.lock:
            if self.needs_connect or self.clock() < self.hold['until']:
                return None
            mail_held = self.clock() < self.mail_hold_until
            cands = [i for i in self.items if i['state'] in (QUEUED, WAITING) and not (
                mail_held and i.get('dest') == KINDLE_EMAIL)]
            cands.sort(key=lambda i: (not i.get('priority'),
                                      not (i.get('copy') or i.get('upload_id')), i['seq']))
            used = None
            for i in cands:
                if not i.get('copy'):
                    if i.get('library_id') != library_id:
                        continue
                    if used is None:
                        used = self.copies_bytes()
                    if used and used + (i.get('size_estimate') or 0) > self.copy_cap:
                        continue
                return i['id']
            return None

    def start(self, item_id):
        def fn():
            i = self._find(item_id)
            i['state'] = SENDING
            i['tries'] = i.get('tries', 0) + 1
            i['priority'] = False
            i['error'] = ''
        self._mutate(fn)

    def update(self, item_id, **fields):
        def fn():
            self._find(item_id).update(fields)
        self._mutate(fn)

    def set_live(self, item_id, done=None, total=None, text=None):
        """Progress of the sending item. Kept in memory only."""
        with self.lock:
            cur = self.live.setdefault(item_id, {'done': 0, 'total': 0, 'text': ''})
            if done is not None:
                cur['done'] = done
            if total is not None:
                cur['total'] = total
            if text is not None:
                cur['text'] = text
        self._changed(live=True)

    # Finishing

    def _drop_copy(self, i):
        if i.get('copy'):
            try:
                os.remove(os.path.join(self.files, i['copy']))
            except OSError:
                pass
        i['copy'] = None
        self.live.pop(i['id'], None)

    def finish_sent(self, item_id, result):
        def fn():
            i = self._find(item_id)
            i.update(state=SENT, result=result, finished=self.clock(), error='',
                     force_resend=False)
            if result.get('device_name'):
                i['label'] = device_label({'name': result['device_name']})
            self._drop_copy(i)
            self.hold = {'until': 0.0, 'reason': '', 'level': 0}
        self._mutate(fn)

    def finish_failed(self, item_id, summary, details='', keep_session=False):
        """keep_session: the server kept the upload session (quota, full
        inbox, paused device). The copy is kept too, within the copy cap, so
        Retry only redoes the finish (integration review X4)."""
        def fn():
            i = self._find(item_id)
            d = details or ''
            if len(d) > MAX_DETAILS:
                d = d[:MAX_DETAILS // 2] + '\n[...]\n' + d[-MAX_DETAILS // 2:]
            i.update(state=FAILED, error=summary, details=d, finished=self.clock())
            if not (keep_session and self._copy_ok(i) and self.copies_bytes() <= self.copy_cap):
                self._drop_copy(i)
        self._mutate(fn)

    def resumable(self, item):
        """A failed item whose copy and server session were kept."""
        return (item['state'] == FAILED and self._copy_ok(item) and bool(item.get('upload_id'))
                and bool(item.get('sha256')) and item.get('session_sha') == item['sha256'])

    def finish_cancelled(self, item_id):
        """Returns the item's upload session id (to DELETE), if any."""
        def fn():
            i = self._find(item_id)
            up = i.get('upload_id')
            # upload_id is kept: if the DELETE fails, a later "busy" answer
            # naming this session shows it is ours and may be deleted.
            i.update(state=CANCELLED, finished=self.clock(), force_resend=False)
            self._drop_copy(i)
            return up
        return self._mutate(fn)

    def back_to_waiting(self, item_id, note=''):
        def fn():
            i = self._find(item_id)
            if i['state'] in FINAL:
                return
            i['state'] = WAITING if self._copy_ok(i) else QUEUED
            if i['state'] == QUEUED:
                i['copy'] = None
            i['error'] = note
            self.live.pop(item_id, None)
        self._mutate(fn)

    def hold_for(self, delay, reason):
        """The whole outbox waits delay seconds (network, busy, 5xx)."""
        def fn():
            self.hold = {'until': self.clock() + delay, 'reason': reason,
                         'level': self.hold['level'] + 1}
        self._mutate(fn)

    def hold_mail(self, delay, reason):
        """Only Kindle email items wait delay seconds; e-reader sends go on."""
        with self.lock:
            self.mail_hold_until = self.clock() + delay
        self._changed()

    @property
    def hold_level(self):
        with self.lock:
            return self.hold['level']

    def clear_hold(self):
        """Try again now (network back, Retry, Calibre start). Keeps the level."""
        def fn():
            self.hold['until'] = 0.0
            self.mail_hold_until = 0.0
        self._mutate(fn)

    def set_needs_connect(self, value):
        def fn():
            self.needs_connect = bool(value)
        self._mutate(fn)

    def credit(self, seconds, library_id, save=False):
        """Count seconds of trying time for the books the plugin could try.

        Called by the GUI timer while Calibre runs and is connected. Time
        while Calibre is closed, disconnected, or the book's library is not
        open is not counted (review I2). Kept in memory; saved with the
        next change, or now when save is True.
        """
        with self.lock:
            if self.needs_connect:
                return
            for i in self.items:
                if i['state'] in (QUEUED, WAITING, SENDING) and (
                        i.get('copy') or i.get('library_id') == library_id):
                    i['tried_for'] = (i.get('tried_for') or 0) + seconds
            if save:
                self._save()

    def expire(self):
        """Fail items tried for longer than max_age. Returns their ids."""
        def due(i):
            return i['state'] in (QUEUED, WAITING) and (i.get('tried_for') or 0) > self.max_age

        def old_copy(i, now):
            # A failed book's kept copy is useful only while the server keeps
            # its session.
            return i['state'] == FAILED and i.get('copy') and \
                now - (i.get('finished') or now) > SESSION_TTL
        with self.lock:
            now = self.clock()
            if not any(due(i) or old_copy(i, now) for i in self.items):
                return []

        def fn():
            now = self.clock()
            out = []
            for i in self.items:
                if old_copy(i, now):
                    self._drop_copy(i)
                elif due(i):
                    i.update(state=FAILED, finished=now,
                             error='Not sent after %d days of trying, so toKindle stopped. '
                                   'Use Retry to try again.' % (self.max_age // 86400))
                    self._drop_copy(i)
                    out.append(i['id'])
            return out
        return self._mutate(fn)

    # User actions (outbox window)

    @staticmethod
    def can_retry(item):
        """A book that failed before a format was chosen must be sent again."""
        return bool(item.get('server_fmt')) and item['state'] in (FAILED, CANCELLED, QUEUED,
                                                                  WAITING)

    def retry(self, item_id):
        """Failed or cancelled: start again. Waiting: try now. Returns False
        for a book that cannot be retried (no format: send it again)."""
        def fn():
            i = self._find(item_id)
            if not self.can_retry(i):
                return False
            if self.resumable(i):
                # The server kept the session with all bytes: Retry redoes
                # only the finish (an empty piece), from the same copy.
                i.update(state=WAITING, error='', details='', finished=None, result=None,
                         tried_for=0)
                b = self.batches.get(i['batch'])
                if b is not None:
                    b['reported'] = False
            elif i['state'] in (FAILED, CANCELLED):
                self._drop_copy(i)
                if i.get('upload_id'):
                    # A new export may give other bytes: the old session is
                    # ours and stale (review M2).
                    self.stale_sessions = (self.stale_sessions + [i['upload_id']])[-50:]
                i.update(state=QUEUED, error='', details='', finished=None, result=None,
                         created=self.clock(), copy=None, upload_id=None, session_sha=None,
                         tried_for=0)
                b = self.batches.get(i['batch'])
                if b is not None:
                    b['reported'] = False
            self.hold['until'] = 0.0
            self.mail_hold_until = 0.0
            return True
        return self._mutate(fn)

    @staticmethod
    def can_resend(item):
        """D25: a book the e-reader already downloaded in the last 24 h."""
        r = item.get('result') or {}
        return (item['state'] == SENT and bool(r.get('duplicate')) and
                r.get('state') == 'delivered' and bool(item.get('server_fmt')))

    def resend(self, item_ids):
        """D25 "Send again anyway": re-queue already downloaded books in a
        new batch, with X-Force-Resend for that one send. Returns the ids
        re-queued."""
        def fn():
            out = []
            bid = None
            for iid in item_ids:
                try:
                    i = self._find(iid)
                except KeyError:
                    continue
                if not self.can_resend(i):
                    continue
                if bid is None:
                    bid = self._new_batch(i.get('label') or '')
                i.update(state=QUEUED, batch=bid, result=None, finished=None, error='',
                         details='', created=self.clock(), copy=None, upload_id=None,
                         session_sha=None, tried_for=0, force_resend=True, priority=False)
                out.append(iid)
            if out:
                self.hold['until'] = 0.0
            return out
        return self._mutate(fn)

    def sent_from(self, library_id):
        """The sent books of one Calibre library, for the columns in the book list."""
        with self.lock:
            return [dict(i) for i in self.items
                    if i['state'] == SENT and i.get('library_id') == library_id]

    def delivered_in_batch(self, bid):
        """Ids of the batch's books the e-reader had already downloaded."""
        with self.lock:
            return [i['id'] for i in self.items
                    if i.get('batch') == bid and self.can_resend(i)]

    def cancel(self, item_id):
        """Cancel a book that is not sending. Returns (was_sending, upload_id)."""
        with self.lock:
            i = self._find(item_id)
            if i['state'] == SENDING:
                return True, None
            if i['state'] in FINAL:
                return False, None
        return False, self.finish_cancelled(item_id)

    def clear_finished(self):
        """Remove sent, cancelled and failed items from the list. Returns the
        upload sessions kept for a Retry of the failed ones (to DELETE)."""
        def fn():
            kept = []
            for i in self.items:
                if i['state'] not in FINAL:
                    continue
                if i['state'] != SENT and i.get('upload_id'):
                    self.stale_sessions = (self.stale_sessions + [i['upload_id']])[-50:]
                if self.resumable(i):
                    kept.append(i['upload_id'])
                self._drop_copy(i)
            self.items = [i for i in self.items if i['state'] not in FINAL]
            live_batches = set(i.get('batch') for i in self.items)
            self.batches = {k: v for k, v in self.batches.items() if k in live_batches}
            return kept
        return self._mutate(fn)

    # Batches: one click on Send to is one batch, reported once

    def batch_items(self, bid):
        with self.lock:
            return [dict(i) for i in self.items if i.get('batch') == bid]

    def batch_progress(self, bid):
        """(number of the book being sent, count, bytes done, bytes total)."""
        with self.lock:
            items = [i for i in self.items if i.get('batch') == bid]
            counted = [i for i in items if i['state'] not in (FAILED, CANCELLED)]
            total = sum(i.get('size') or i.get('size_estimate') or 0 for i in counted)
            done = 0
            for i in counted:
                if i['state'] == SENT:
                    done += i.get('size') or i.get('size_estimate') or 0
                elif i['id'] in self.live:
                    done += self.live[i['id']].get('done') or 0
            finished = sum(1 for i in items if i['state'] in FINAL)
            return min(finished + 1, len(items)), len(items), done, total

    def unreported_batches(self):
        """Batches whose books are all finished and not yet reported."""
        with self.lock:
            out = []
            for bid, b in self.batches.items():
                if b.get('reported'):
                    continue
                items = [i for i in self.items if i.get('batch') == bid]
                if items and all(i['state'] in FINAL for i in items):
                    out.append(bid)
            return out

    def mark_reported(self, bid):
        def fn():
            if bid in self.batches:
                self.batches[bid]['reported'] = True
        self._mutate(fn)

    def batch_label(self, bid):
        with self.lock:
            return (self.batches.get(bid) or {}).get('label') or 'your e-reader'

    def batch_report(self, bid, sent_message=None):
        """(kind, summary, details) for a finished batch.

        kind 'ok': a status line (summary). kind 'error': one dialog.
        kind None: nothing to say (only cancellations).
        sent_message(result_dict, label) words a sent book.
        """
        items = self.batch_items(bid)
        label = self.batch_label(bid)
        sent = [i for i in items if i['state'] == SENT]
        failed = [i for i in items if i['state'] == FAILED]
        cancelled = [i for i in items if i['state'] == CANCELLED]
        total = len(items)

        def msg(i):
            if sent_message is None:
                return 'Sent'
            return sent_message(i.get('result') or {}, i.get('label') or label)
        fetched = [i for i in sent if self.can_resend(i)]
        new = len(sent) - len(fetched)
        if not failed:
            if not sent:
                return None, '', ''
            if total == 1:
                return 'ok', 'toKindle: "%s": %s' % (sent[0]['title'], msg(sent[0])), ''
            text = 'toKindle: %d of %d book(s) sent to %s' % (new, total, label)
            if fetched:
                text += '; %d already downloaded in the last 24 h, not sent again' % len(fetched)
            return 'ok', text, ''
        lines = []
        if total == 1:
            lines.append('Could not send "%s".' % failed[0]['title'])
            lines.append(failed[0]['error'])
        else:
            text = '%d of %d book(s) were sent to %s.' % (new, total, label)
            if fetched:
                text += (' %d had already been downloaded in the last 24 h and were not sent '
                         'again.' % len(fetched))
            lines.append(text)
            for i in failed[:MAX_LISTED]:
                lines.append('"%s": %s' % (i['title'], i['error']))
            if len(failed) > MAX_LISTED:
                lines.append('%d more failed; see the details.' % (len(failed) - MAX_LISTED))
        lines.append('Failed books stay in the toKindle outbox, where you can retry them.')
        details = []
        for i in failed:
            details.append('Failed: "%s": %s%s' % (
                i['title'], i['error'], ('\n' + i['details']) if i.get('details') else ''))
        for i in cancelled:
            details.append('Cancelled: "%s"' % i['title'])
        for i in sent:
            details.append('Sent: "%s": %s' % (i['title'], msg(i)))
        return 'error', '\n\n'.join(lines), '\n\n'.join(details)


def status_text(item, live, held):
    """The Status column of the outbox window. held: (reason, seconds left)
    or None."""
    from .upload import format_duration
    state = item['state']
    if state == SENDING:
        text = (live or {}).get('text') or 'Sending'
        prefix = "Sending '%s' to %s: " % (item['title'], item.get('label') or '')
        return text[len(prefix):] if text.startswith(prefix) else text
    if state in (QUEUED, WAITING):
        if held is not None:
            reason, left = held
            if left is None:
                return 'Waiting: %s' % reason
            return 'Waiting: %s; trying again in %s' % (reason or 'paused',
                                                         format_duration(left))
        return 'Waiting'
    if state == FAILED:
        return 'Failed: %s' % item.get('error')
    if state == SENT:
        r = item.get('result') or {}
        if r.get('emailed'):
            return 'Emailed'
        if r.get('duplicate') and r.get('state') == 'delivered':
            return ('Not sent again: the e-reader already downloaded it in the last 24 h '
                    '(use Send again anyway)')
        if r.get('duplicate'):
            return 'Not sent again: already waiting on the e-reader'
        return 'Sent'
    return STATE_WORDS.get(state, state)
