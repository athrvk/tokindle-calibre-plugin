"""The toolbar button, Send to menu and outbox runner (Calibre GUI glue).

Send flow (spec section 12, D23, D24):
1. Each click is one batch. Every selected book becomes an item in the
   persistent outbox (outbox.py): saved on disk, it survives closing
   Calibre, sleep and going offline.
2. The format follows the D16 rules (formats.choose_format). A book that
   needs EPUB is converted by Calibre's Convert Books action (one book per
   call, so Calibre shows no bulk dialog); the item waits as "converting"
   until gui.book_converted(book_id, 'EPUB').
3. The runner works through the outbox one book at a time. Each book gets
   one native Calibre job (ThreadedJob) while it is exporting or uploading,
   with a progress bar and a status such as "Sending 'Dune' to Kobo Clara:
   42% (40 of 95 MB), 1.8 MB/s, 30 s left". The job's Stop button cancels
   the book. Short waits (under a minute) stay inside the job ("Server
   busy, retrying in 20 s"); a longer wait ends the job, the book stays in
   the outbox, and the outbox is held. While held, a cheap probe without a
   job checks every so often (at most every minute when offline); when it
   gets through, a new job continues the upload from the server's offset.
4. The runner wakes on Calibre start, on a 15 s timer, when Qt reports the
   network is back, after Connect, and after each job.
5. A batch is reported once, when all its books are finished: a status
   line, or one error dialog listing the failed books. The outbox window
   (toKindle menu, Outbox...) lists every book with Retry and Cancel.

D16 guard: Calibre picks the conversion input itself, so before converting
the plugin asks which input Calibre would use (get_input_format_for_book).
If that is a PDF, DjVu or comic, the book is sent as it is instead.
"""

import sys
import threading
import time
import traceback

from qt.core import QMenu, QTimer, QToolButton, QUrl

from calibre.gui2 import Dispatcher, error_dialog, open_url
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.threaded_jobs import ThreadedJob

from . import PLUGIN_NAME
from . import outbox as O
from .client import Aborted
from .config import (
    KindleEmailDialog, approved_sender_line, chosen_default_device, chosen_device,
    connection_settings, forget_connection, is_connected, keep_new_token, kindle_is_default,
    make_client, outbox_files_folder, outbox_folder, prefs, run_connect, store_devices,
)
from .devices import cache_is_stale, default_device, default_moved, device_label
from .formats import SERVER_FORMAT, NoUsableFormat, choose_format, guard_conversion
from .kindlemail import (
    KINDLE_EMAIL, LABEL as KINDLE_LABEL, choose_kindle_format, guard_kindle_conversion,
    is_valid_kindle_email, parse_limits,
)
from .messages import (
    UPGRADE_URL, describe_error, describe_mail_error, is_token_revoked, mail_action, sent_message,
)
from .meta import build_meta
from .rotation import is_current, settle, start_ask
from .sentcolumn import (
    add_columns_once, day, place_once as place_columns_once, records, remember, show,
    without_columns,
)
from .sentlog import question, sent_before
from .sender import after_failure, is_mail, job_outcome, keeps_session, probe, run_item
from .update import (
    API_BASE as UPDATE_API, checked_at, fetch_latest, is_due, is_newer, release_page,
)
from .upload import format_mb
from .version import version_string

CONVERSION_TIMEOUT = 30 * 60
TICK_MS = 15000
SAVE_CREDIT_TICKS = 20   # save the trying time every 5 minutes
FIRST_KICK_MS = 5000
UI_MS = 1000


class _EitherEvent(object):
    """is_set() when any of the events is set."""

    def __init__(self, *events):
        self.events = [e for e in events if e is not None]

    def is_set(self):
        return any(e.is_set() for e in self.events)


def export_book(db, item, path):
    """Copy the book out of the library and write its metadata into the copy.

    Runs in the job's worker thread. Returns the X-Meta dict. Like Calibre's
    own send-to-device, a metadata write failure is not fatal; the library's
    own file is never touched.
    """
    from calibre.ebooks.metadata.meta import set_metadata
    book_id, fmt = item['book_id'], item['fmt']
    mi = db.get_metadata(book_id, get_cover=True, cover_as_data=True)
    without_columns(mi)
    title = mi.title or item['title'] or ''
    authors = list(mi.authors or [])
    uuid = db.field_for('uuid', book_id) or getattr(mi, 'uuid', None)
    if not db.copy_format_to(book_id, fmt, path):
        raise RuntimeError('The %s file of this book is missing from the library.' % fmt)
    try:
        with open(path, 'r+b') as stream:
            set_metadata(stream, mi, fmt.lower())
    except Exception:
        pass
    return build_meta(title, authors, item['server_fmt'], uuid, book_id)


def outbox_job(outbox, item_id, db, settings, cancel, ctx, notifications=None, abort=None,
               log=None):
    """The ThreadedJob function for one outbox item.

    Never raises Aborted (review C1): when the job is stopped in the Jobs
    panel, Calibre's kill() has already cleaned up the job, and if this
    function then raises, Calibre never calls the callback, so the runner
    would wait for it forever. Returning {'state': 'cancelled'} makes the
    callback arrive (Calibre still shows the job as Stopped). ctx['started']
    and ctx['ended'] let the GUI timer close a stopped job whose callback
    does not come anyway (stopped before it started).
    """
    ctx['started'] = True
    try:
        return _outbox_job(outbox, item_id, db, settings, cancel, ctx, notifications, abort,
                           log)
    finally:
        ctx['ended'] = True


def _outbox_job(outbox, item_id, db, settings, cancel, ctx, notifications, abort, log):
    def notify(frac, text):
        if notifications is not None:
            notifications.put((frac if frac is not None else 0.0, text))

    exporter = (lambda item, path: export_book(db, item, path)) if db is not None else None
    job = ctx.get('job')
    client = make_client(settings)
    ctx['tokens'] = client.tokens  # what the server says about them, for job_done
    try:
        # The Kindle address comes from the settings snapshot, whose repr
        # (shown in a failed job's log) hides it.
        out = run_item(outbox, item_id, client, exporter=exporter, notify=notify,
                       abort=_EitherEvent(abort, cancel), log=log,
                       kindle_email=settings.get('kindle_email'))
    except Aborted:
        if job is not None:
            job.description = 'toKindle: "%s": cancelled' % ctx.get('title')
        return {'state': 'cancelled'}
    if out['state'] == 'waiting':
        if job is not None:
            # A finished job shows only "Finished" in the Jobs panel, so say
            # it in the job's name too.
            job.description = 'toKindle: "%s": waiting (%s); will continue automatically' % (
                ctx.get('title'), _lower_first(out['reason']))
    return out


def _log_error(text):
    """Print to Calibre's debug log (stderr); never raises."""
    try:
        print(text, file=sys.stderr)
    except Exception:
        pass


def _lower_first(text):
    return text[:1].lower() + text[1:] if text else text


class ToKindleAction(InterfaceAction):

    name = 'toKindle'
    action_spec = ('toKindle', None,
                   'toKindle: send the selected books to the Inbox on your e-reader', None)
    action_type = 'current'
    popup_type = QToolButton.ToolButtonPopupMode.MenuButtonPopup
    dont_add_to = frozenset(['context-menu-device', 'toolbar-device'])

    def genesis(self):
        self.place_on_first_start()
        self.menu = QMenu(self.gui)
        self.qaction.setMenu(self.menu)
        self.qaction.setIcon(get_icons('images/icon.png', PLUGIN_NAME))  # noqa: F821 (calibre builtin)
        self.qaction.triggered.connect(self.send_to_default)
        self.menu.aboutToShow.connect(self.about_to_show_menu)

        self.outbox = O.Outbox(outbox_folder(), files=outbox_files_folder())
        self.outbox_dispatcher = Dispatcher(self.outbox_changed)
        self.outbox.listeners.append(lambda live: self.outbox_dispatcher(live))
        self.window = None
        self.current = None      # (item_id, job, cancel event) of the running job
        self.probing = False
        self.probe_ok = False
        self.rotating = False
        self.quitting = False
        self.ui_dirty = False
        self.pending = {}        # book_id -> (item_id, info) while converting
        self.error_dialogs = []
        self.service_warned = False
        self.credit_ticks = 0
        self.new_columns = set()  # libraries that must be reopened to show it

        self.job_done_dispatcher = Dispatcher(self.job_done)
        self.probe_dispatcher = Dispatcher(self.probe_done)
        self.devices_loaded_dispatcher = Dispatcher(self.devices_loaded)
        self.rotated_dispatcher = Dispatcher(self.rotated)
        self.gui.book_converted.connect(self.on_book_converted)
        self.refreshing = False
        self.menu_dirty = False
        self.update_dispatcher = Dispatcher(self.update_answered)
        self.checking_update = False

        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(TICK_MS)
        self.tick_timer.timeout.connect(self.tick)
        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(UI_MS)
        self.ui_timer.timeout.connect(self.refresh_ui)
        self.ui_timer.start()
        self.watch_network()
        self.rebuild_menu()

    def place_on_first_start(self):
        """Decision 2026-12-12: main toolbar and book list menu, once.

        Runs in genesis(): Calibre calls every genesis() before it builds
        the toolbars and the book list menu from gprefs, so no rebuild is
        needed. Never touches the device toolbar or device menu, and never
        re-adds the action after the user removed it (see placement.py).
        """
        try:
            from calibre.gui2 import gprefs
            from .placement import place_once
            place_once(gprefs, prefs, self.name, log=_log_error)
        except Exception:
            _log_error('toKindle: could not add the toolbar button and book list menu '
                       'item:\n' + traceback.format_exc())

    def initialization_complete(self):
        self.reconcile_conversions()
        self.tick_timer.start()
        QTimer.singleShot(FIRST_KICK_MS, self.start_up)

    def start_up(self):
        self.outbox.clear_hold()  # Calibre start: try at once
        self.update_column()
        self.show_new_column()  # before a send starts
        self.report_batches()
        self.kick()
        self.look_for_update()

    def watch_network(self):
        """Wake the runner when Qt says the network is back (a hint only)."""
        try:
            from qt.core import QNetworkInformation
            if not QNetworkInformation.loadDefaultBackend():
                return
            ni = QNetworkInformation.instance()
            if ni is None:
                return
            online = QNetworkInformation.Reachability.Online

            def changed(reach):
                if reach == online and self.outbox.held():
                    self.outbox.clear_hold()
                    self.kick()
            ni.reachabilityChanged.connect(changed)
            self._network_changed = changed
        except Exception:
            pass

    # Location and settings

    def location_selected(self, loc):
        self.qaction.setEnabled(loc == 'library')

    def library_id(self):
        try:
            return self.gui.current_db.new_api.library_id
        except Exception:
            return None

    def library_changed(self, db):
        for book_id, (iid, _) in list(self.pending.items()):
            self.outbox.finish_failed(iid, 'The library changed before the conversion '
                                      'finished, so the book was not sent.')
        self.pending.clear()
        self.reconcile_conversions()
        self.update_column()
        self.report_batches()
        self.kick()

    def apply_settings(self):
        self.settings_changed()

    def settings_changed(self):
        if is_connected() and self.outbox.needs_connect:
            self.outbox.set_needs_connect(False)
            self.outbox.clear_hold()
        self.update_column()
        self.rebuild_menu()
        self.kick()

    def show_settings(self):
        self.interface_action_base_plugin.do_user_config(self.gui)

    # Menu

    def about_to_show_menu(self):
        self.rebuild_menu()
        if is_connected() and cache_is_stale(prefs['devices_fetched_at']):
            self.refresh_devices()

    def outbox_menu_text(self):
        n = self.outbox.active_count()
        failed = self.outbox.counts().get(O.FAILED, 0)
        parts = []
        if n:
            parts.append('%d waiting' % n)
        if failed:
            parts.append('%d failed' % failed)
        return 'Outbox...' + (' (%s)' % ', '.join(parts) if parts else '')

    def rebuild_menu(self):
        m = self.menu
        m.clear()
        connected = is_connected()
        devices = prefs['devices'] or []
        if connected:
            if kindle_is_default():
                top = m.addAction('Send to %s' % KINDLE_LABEL)
            else:
                top = m.addAction('Send to %s' % device_label(chosen_default_device()))
            top.triggered.connect(self.send_to_default)
        else:
            top = m.addAction('Connect to toKindle...')
            top.triggered.connect(self.connect_now)
        sub = m.addMenu('Send to')
        if connected:
            kindle = kindle_is_default()
            for d in devices:
                ac = sub.addAction(device_label(d) + (
                    ' (default)' if d.get('isDefault') and not kindle else ''))
                ac.triggered.connect(lambda checked=False, dev=d: self.send_to(dev))
            if not devices:
                ac = sub.addAction('No devices yet: pair one from KOReader')
                ac.setEnabled(False)
        sub.addSeparator()
        ke = sub.addAction(KINDLE_LABEL + (' (default)' if kindle_is_default() else ''))
        ke.setEnabled(connected)
        ke.triggered.connect(self.send_to_kindle)
        m.addSeparator()
        ac = m.addAction(self.outbox_menu_text())
        ac.triggered.connect(self.show_outbox)
        if connected:
            ac = m.addAction('Refresh device list')
            ac.triggered.connect(lambda checked=False: self.refresh_devices(report=True))
        ac = m.addAction('Settings...')
        ac.triggered.connect(self.show_settings)
        new = prefs['update_version']
        if is_newer(new, version_string()):
            ac = m.addAction('Update to %s...' % new)
            ac.triggered.connect(lambda checked=False: self.open_release(new))
        self.menu_dirty = False

    # A newer version of the plugin (update.py)

    def look_for_update(self):
        if self.quitting or self.checking_update or not prefs['update_check'] or \
                not is_due(prefs['update_checked'], time.time()):
            return
        self.checking_update = True
        settings = connection_settings()
        dispatcher = self.update_dispatcher

        def worker():
            try:
                new, failed = fetch_latest(make_client(settings, token='', api_base=UPDATE_API,
                                                       timeout=20)), False
            except Exception:
                new, failed = None, True  # offline, or GitHub said no: later
            dispatcher(new, failed)
        threading.Thread(target=worker, name='toKindle update check', daemon=True).start()

    def update_answered(self, new, failed):
        self.checking_update = False
        if self.quitting:
            return
        prefs['update_checked'] = checked_at(time.time(), failed)
        if failed:
            return
        prefs['update_version'] = new or ''
        if self.menu.isVisible():
            self.menu_dirty = True
        else:
            self.rebuild_menu()
        if prefs['update_check'] and is_newer(new, version_string()) and \
                prefs['update_told'] != new:
            prefs['update_told'] = new
            self.tell_update(new)

    def tell_update(self, new):
        from qt.core import QMessageBox
        box = QMessageBox(QMessageBox.Icon.Information, 'toKindle', (
            'Version %s of the toKindle plugin is available. You have %s.\n\n'
            'Download the zip file, then open Preferences, Plugins, Load plugin from file, '
            'and restart Calibre. Your connection and settings stay.' % (new, version_string())),
            QMessageBox.StandardButton.Close, self.gui)
        page = box.addButton('Open the download page', QMessageBox.ButtonRole.AcceptRole)
        box.setModal(False)
        box.buttonClicked.connect(lambda button: button is page and self.open_release(new))
        self.error_dialogs = [x for x in self.error_dialogs if x.isVisible()] + [box]
        box.show()

    @staticmethod
    def open_release(version):
        open_url(QUrl(release_page(version)))

    # Device list

    def refresh_devices(self, report=False):
        if self.refreshing or not is_connected():
            return
        self.refreshing = True
        settings = connection_settings()
        dispatcher = self.devices_loaded_dispatcher

        def worker():
            client = None
            try:
                client = make_client(settings, timeout=20)
                devices = client.list_devices()
            except Exception as e:
                dispatcher(None, e, report, client and client.tokens)
            else:
                dispatcher(devices, None, report, client.tokens)

        threading.Thread(target=worker, name='toKindle devices', daemon=True).start()

    def devices_loaded(self, devices, exc, report, tokens=None):
        self.refreshing = False
        if tokens is not None:
            settle(prefs, tokens)
        if exc is not None:
            self.handle_api_error(exc, tokens)
            if report:
                summary, details = describe_error(exc)
                error_dialog(self.gui, 'toKindle', summary, det_msg=details, show=True)
            return
        store_devices(devices)
        self.update_column()  # an e-reader may have a new name
        self.rotate_if_asked(tokens)
        if self.menu.isVisible():
            self.menu_dirty = True
        else:
            self.rebuild_menu()
        if report:
            self.say('toKindle: %d device(s) on your account' % len(devices), 5000)

    def handle_api_error(self, exc, tokens=None):
        """Shared reaction to errors from any call. tokens: what it used."""
        if is_token_revoked(exc):
            if tokens is None or is_current(prefs, tokens):
                forget_connection()
                self.rebuild_menu()
        elif getattr(exc, 'status', None) == 404 and \
                getattr(exc, 'code', None) == 'device_not_found':
            self.refresh_devices()

    # Token rotation (rotation.py)

    def rotate_if_asked(self, tokens):
        """Ask for a new token if the server said so.

        Never while a job or probe runs, and kick() starts none until the
        answer is stored. A job that knows only the old token could otherwise
        use it long after another request started the new one (the PC slept
        in between), and the server would take that for a stolen copy.
        """
        if self.quitting or self.current is not None or self.probing or self.rotating:
            return
        if tokens is None or not start_ask(prefs, tokens):
            return
        self.rotating = True
        settings = connection_settings()
        dispatcher = self.rotated_dispatcher

        def worker():
            try:
                new = make_client(settings, timeout=20).rotate_token()
            except Exception:
                new = None  # offline, refused, an old server: try another day
            dispatcher(settings, new)
        threading.Thread(target=worker, name='toKindle rotate', daemon=True).start()

    def rotated(self, settings, new):
        self.rotating = False
        keep_new_token(settings['token'], new)
        self.kick()

    # Sending: adding books to the outbox

    def connect_now(self):
        if run_connect(self.gui):
            self.settings_changed()

    def send_to_default(self):
        if not is_connected():
            self.connect_now()
            return
        if kindle_is_default():
            self.send_to_kindle()
            return
        # Not the default of the saved list, which can be old (devices.py).
        self.send_to(chosen_device())

    def send_to_kindle(self):
        if not is_connected():
            self.connect_now()
            return
        if not list(self.gui.library_view.get_selected_ids()):
            error_dialog(self.gui, 'toKindle', 'Select one or more books first.', show=True)
            return
        if self.ensure_kindle_email():
            self.send_to(None, kindle=True)

    def ensure_kindle_email(self):
        """The plugin's Kindle address, filled from the account the first
        time, else asked for ("Your Kindle email"). False when cancelled."""
        if is_valid_kindle_email(prefs['kindle_email']):
            return True
        from qt.core import QApplication, Qt
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        tokens = None
        try:
            client = make_client(timeout=20)
            tokens = client.tokens
            limits = parse_limits(client.get_kindle_mail())
        except Exception as e:
            limits = None
            self.handle_api_error(e, tokens)
        finally:
            QApplication.restoreOverrideCursor()
            if tokens is not None:
                settle(prefs, tokens)
        if limits is not None:
            prefs['kindle_approved_sender'] = limits['approved_sender']
            if limits['kindle_email']:
                prefs['kindle_email'] = limits['kindle_email']
                return True
        if not is_connected():
            return False  # the GET found the connection revoked
        d = KindleEmailDialog(self.gui)
        return d.exec() == d.DialogCode.Accepted

    def send_to(self, device, kindle=False):
        if not is_connected():
            self.connect_now()
            return
        ids = list(self.gui.library_view.get_selected_ids())
        if not ids:
            error_dialog(self.gui, 'toKindle', 'Select one or more books first.', show=True)
            return
        label = KINDLE_LABEL if kindle else device_label(device)
        device_id = device['id'] if device else None
        legacy_db = self.gui.current_db
        db = legacy_db.new_api
        target = KINDLE_EMAIL if kindle else device_id or (
            default_device(prefs['devices']) or {}).get('id')
        ids, again = self.ask_before_repeat(db, ids, target)
        if not ids:
            return
        try:
            from calibre.ebooks.conversion.plumber import supported_input_formats
            convertible = supported_input_formats()
        except Exception:
            convertible = None
        always_epub = bool(prefs['always_epub'])
        bid = self.outbox.new_batch(label)
        common = {'library_id': self.library_id(), 'device_id': device_id, 'label': label}
        if kindle:
            common['dest'] = KINDLE_EMAIL
        entries, convert = [], []

        def add(title, state, **fields):
            fields.update(common, force_resend=fields.get('book_id') in again)
            entries.append((title, state, fields))
        for book_id in ids:
            title = db.field_for('title', book_id) or 'Unknown'
            try:
                available = db.formats(book_id)
                if kindle:
                    # EPUB or PDF as they are, anything else to EPUB.
                    choice = choose_kindle_format(available, convertible)
                    guard = guard_kindle_conversion
                else:
                    choice = choose_format(available, always_epub, convertible)
                    guard = guard_conversion
                if choice.convert:
                    choice = guard(choice, available, self.conversion_input(legacy_db, book_id))
            except NoUsableFormat as e:
                add(title, O.FAILED, book_id=book_id, error=str(e) + '.')
                continue
            if choice.convert:
                if book_id in self.pending or book_id in [b for b, _ in convert]:
                    add(title, O.FAILED, book_id=book_id,
                        error='This book is already being converted for an earlier send. '
                        'Try again when that send is done.')
                    continue
                convert.append((book_id, len(entries)))
                add(title, O.CONVERTING, book_id=book_id, fmt='EPUB', server_fmt='epub')
            else:
                add(title, O.QUEUED, book_id=book_id, fmt=choice.fmt,
                    server_fmt=SERVER_FORMAT.get(choice.fmt.upper(), choice.fmt.lower()),
                    size_estimate=self.format_size(db, book_id, choice.fmt))
        iids = self.outbox.add_many(bid, entries)
        for book_id, index in convert:
            self.start_conversion(book_id, iids[index])
        queued = sum(1 for _, state, _ in entries if state != O.FAILED)
        if queued:
            held = self.outbox.held()
            msg = 'toKindle: %d book(s) added to the outbox for %s' % (queued, label)
            if held:
                msg += '; waiting (%s), will continue automatically' % held[0].lower()
            self.say(msg, 5000)
        self.report_batches()
        self.kick()

    @staticmethod
    def format_size(db, book_id, fmt):
        try:
            return int(db.format_metadata(book_id, fmt).get('size') or 0) or None
        except Exception:
            return None

    @staticmethod
    def conversion_input(legacy_db, book_id):
        """The input format Calibre would convert this book from, or None."""
        try:
            from calibre.ebooks.conversion.config import get_input_format_for_book
            fmt, _ = get_input_format_for_book(legacy_db, book_id, None)
        except Exception:
            return None
        return fmt or None

    # The runner

    def tick(self):
        self.watchdog()
        if is_connected() and not self.quitting:
            # Count trying time only while Calibre runs (review I2).
            self.credit_ticks += 1
            self.outbox.credit(TICK_MS / 1000.0, self.library_id(),
                               save=self.credit_ticks % SAVE_CREDIT_TICKS == 0)
        if self.outbox.expire():
            self.report_batches()
        self.check_conversions()
        self.show_new_column()
        self.kick()
        self.look_for_update()

    def watchdog(self):
        """Close a job stopped in the Jobs panel whose callback never comes.

        Calibre calls no callback for a job stopped before it started, and
        none if the function raised after kill() (outbox_job no longer
        raises, but this cannot miss). kill() sets start_time even for a job
        that never ran, so use the job's own started/ended flags. One tick
        of grace lets a callback already on its way arrive first.
        """
        if self.current is None:
            return
        iid, job, _ = self.current
        ctx = getattr(job, 'tokindle_context', {})
        if not getattr(job, 'killed', False) or (ctx.get('started') and not ctx.get('ended')):
            return
        if not ctx.get('watchdog_seen'):
            ctx['watchdog_seen'] = True
            return
        ctx['closed'] = True
        self.current = None
        if self.outbox.get(iid) is not None:
            self.delete_session(self.outbox.finish_cancelled(iid))
        self.report_batches()
        QTimer.singleShot(0, self.kick)

    def kick(self):
        """Start the next job (or a probe while held), if nothing runs."""
        if self.quitting or self.current is not None or self.probing or self.rotating:
            return
        if not is_connected():
            return
        iid = self.outbox.next_item(self.library_id())
        if iid is None:
            return
        if self.outbox.hold_level > 0 and not self.probe_ok:
            self.start_probe(iid)
            return
        self.probe_ok = False
        self.start_job(iid)

    def start_probe(self, iid):
        self.probing = True
        settings = connection_settings()
        outbox, dispatcher = self.outbox, self.probe_dispatcher

        def worker():
            client = None
            try:
                client = make_client(settings, timeout=30)
                out = probe(outbox, iid, client)
            except Exception:
                out = 'go'
            dispatcher(out, client and client.tokens)
        threading.Thread(target=worker, name='toKindle probe', daemon=True).start()

    def probe_done(self, out, tokens=None):
        self.probing = False
        if tokens is not None:
            settle(prefs, tokens)
        if out == 'go':
            self.probe_ok = True
            self.kick()
        else:
            _, delay, reason = out
            self.outbox.hold_for(delay, reason)

    def start_job(self, iid):
        item = self.outbox.get(iid)
        db = None
        if item.get('library_id') == self.library_id():
            db = self.gui.current_db.new_api
        cancel = threading.Event()
        ctx = {'item': iid, 'title': item['title']}
        job = ThreadedJob(
            'tokindle_send', 'toKindle: send "%s" to %s' % (item['title'], item['label']),
            outbox_job, (self.outbox, iid, db, connection_settings(), cancel, ctx), {},
            self.job_done_dispatcher, max_concurrent_count=1, killable=True)
        ctx['job'] = job
        job.tokindle_context = ctx
        self.outbox.start(iid)
        self.current = (iid, job, cancel)
        self.gui.job_manager.run_threaded_job(job)

    def job_done(self, job):
        ctx = getattr(job, 'tokindle_context', {})
        tokens = ctx.get('tokens')
        if tokens is not None:
            settle(prefs, tokens)
        if ctx.get('closed'):
            return  # the watchdog already closed it
        ctx['closed'] = True
        iid = ctx.get('item')
        cancel = None
        if self.current is not None and self.current[1] is job:
            cancel = self.current[2]
            self.current = None
        if iid is None or self.outbox.get(iid) is None:
            QTimer.singleShot(0, self.kick)
            return
        killed = getattr(job, 'killed', False)
        exc = (getattr(job, 'exception', None) or RuntimeError('Unknown error')) \
            if job.failed and not killed else None
        out = getattr(job, 'result', None) or {}
        what = job_outcome(out, killed, job.failed, exc,
                           cancel_set=cancel is not None and cancel.is_set(),
                           quitting=self.quitting)
        if what == 'sent':
            result = out.get('result') or {}
            item = self.outbox.get(iid) or {}
            named = item.get('device_id') or is_mail(item)
            self.outbox.finish_sent(iid, result)
            self.update_column()
            self.service_warned = False
            self.rotate_if_asked(tokens)  # before the next job starts
            if not named and default_moved(prefs['devices'], result.get('device_id')):
                self.refresh_devices()
        elif what == 'requeue':
            self.outbox.back_to_waiting(iid)
        elif what == 'cancelled':
            self.delete_session(self.outbox.finish_cancelled(iid))
        elif what == 'failed':
            self.item_failed(iid, exc, job)
        else:
            self.item_waits(iid, out.get('delay') or 0, out.get('reason') or '',
                            out.get('family'))
        self.report_batches()
        QTimer.singleShot(0, self.kick)

    def item_waits(self, iid, delay, reason, family):
        if is_mail(self.outbox.get(iid)):
            # A busy mail queue or a missing route holds only Kindle email
            # items; e-reader sends go on.
            self.outbox.back_to_waiting(iid, reason)
            self.outbox.hold_mail(delay, reason)
            return
        self.outbox.back_to_waiting(iid, reason)
        self.outbox.hold_for(delay, reason)
        if family == 'service':
            # Review I3: the server does not offer KOReader delivery (its
            # flag is off) or the address is wrong. Every book would get the
            # same answer: hold them all and say it once.
            if not self.service_warned:
                self.service_warned = True
                from .messages import SERVICE_MISSING
                text = SERVICE_MISSING
                waiting = self.outbox.active_count()
                if waiting:
                    text += ('\n\n%d book(s) wait in the toKindle outbox; toKindle tries again '
                             'every hour.' % waiting)
                d = error_dialog(self.gui, 'toKindle', text, show=False)
                self.error_dialogs = [x for x in self.error_dialogs if x.isVisible()] + [d]
                d.show()
            return
        held = self.outbox.held()
        if held:
            self.say(
                'toKindle: %s. %d book(s) waiting; will continue automatically.'
                % (held[0], self.outbox.active_count()), 10000)

    def item_failed(self, iid, exc, job):
        item = self.outbox.get(iid)
        what = after_failure(exc)
        tokens = getattr(job, 'tokindle_context', {}).get('tokens')
        if what[0] == 'connect' and tokens is not None and is_connected() and \
                not is_current(prefs, tokens):
            # Connected again while this book was going out: the refusal is
            # about the old connection. Send it through the new one.
            self.outbox.back_to_waiting(iid)
            return
        if what[0] == 'wait':
            # A retryable error outside the upload loop (rare): wait.
            self.outbox.back_to_waiting(iid, str(exc))
            self.outbox.hold_for(what[1], what[2])
            return
        self.handle_api_error(exc, tokens)
        mail = is_mail(item)
        if mail:
            summary, details = describe_mail_error(exc, item.get('server_fmt'))
            self.outbox.update(iid, action=mail_action(exc))
        else:
            summary, details = describe_error(exc, item.get('label'), item.get('fmt'),
                                              device_chosen=bool(item.get('device_id')))
        try:
            log = job.details
        except Exception:
            log = ''
        # Upload sessions belong to e-reader sends only.
        keep = keeps_session(exc) and not mail
        self.outbox.finish_failed(iid, summary, '\n\n'.join(x for x in (details, log) if x),
                                  keep_session=keep)
        if what[0] == 'connect':
            # Hold the rest until this computer is connected again, and say
            # so now: the batch cannot finish while its books wait.
            self.outbox.set_needs_connect(True)
            self.rebuild_menu()
            waiting = self.outbox.active_count()
            text = summary
            if waiting:
                text += ('\n\n%d book(s) wait in the toKindle outbox and continue after you '
                         'connect again.' % waiting)
            d = error_dialog(self.gui, 'toKindle', text, det_msg=details, show=False)
            self.error_dialogs = [x for x in self.error_dialogs if x.isVisible()] + [d]
            d.show()
        if not keep:
            # Integration review X4: after quota, a full inbox or a paused
            # device the server keeps the finished session, so Retry only
            # redoes the finish. Other failures drop ours.
            self.delete_session(item.get('upload_id'))

    def delete_session(self, upload_id):
        """Best-effort DELETE of an upload session we no longer need."""
        if not upload_id or not is_connected():
            return
        settings = connection_settings()

        def worker():
            try:
                make_client(settings, timeout=20).delete_upload(upload_id)
            except Exception:
                pass
        threading.Thread(target=worker, name='toKindle cancel', daemon=True).start()

    def cancel_item(self, iid):
        """Cancel from the outbox window."""
        was_sending, upload_id = self.outbox.cancel(iid)
        if was_sending:
            if self.current is not None and self.current[0] == iid:
                self.current[2].set()  # the job stops; job_done marks it cancelled
            else:
                self.delete_session(self.outbox.finish_cancelled(iid))
        else:
            self.delete_session(upload_id)
            self.drop_pending(iid)
        self.report_batches()

    def clear_finished(self):
        """Clear finished in the outbox window."""
        for upload_id in self.outbox.clear_finished():
            self.delete_session(upload_id)

    def resend_items(self, iids):
        """D25: send books the e-reader already downloaded again anyway."""
        done = self.outbox.resend(list(iids))
        if done:
            self.say(
                'toKindle: sending %d book(s) again' % len(done), 5000)
            self.kick()
        return done

    def retry_item(self, iid):
        if not self.outbox.retry(iid):
            self.say(
                'toKindle: this book has no format to send; select it and send it again.', 8000)
            return
        self.kick()

    # The toKindle column

    def update_column(self):
        """Bring the open library's record and column up to date with the
        outbox. Never raises: a book is sent with or without the column."""
        library = self.library_id()
        if library is None or not is_connected():
            return
        try:
            db = self.gui.current_db.new_api
            # First: the outbox forgets, whatever happens to the column.
            remember(db, self.outbox.sent_from(library))
            if add_columns_once(db):
                self.new_columns.add(library)
            place_columns_once(db, self.gui.library_view)
            changed = show(db, prefs['devices'])
            if changed:
                self.gui.library_view.model().refresh_ids(changed)
        except Exception:
            _log_error('toKindle: could not update the toKindle column:\n' +
                       traceback.format_exc())

    def show_new_column(self):
        """Reopen the library so the column just added shows without a
        restart, the way Calibre itself does after its "Check library".
        Only while Calibre is idle, else at a later tick; the next start
        of Calibre shows the column anyway."""
        library = self.library_id()
        if library not in self.new_columns or self.quitting or self.busy():
            return
        self.new_columns.discard(library)  # one try
        view = self.gui.library_view
        try:
            selected = view.get_selected_ids()
            view.save_state()  # else the layout goes back to the last start's
            self.gui.library_moved(self.gui.current_db.library_path)
            if selected:
                view.select_rows(selected, using_ids=True)
            self.say('toKindle: new columns show where and when you sent your books.', 15000)
        except Exception:
            _log_error('toKindle: the toKindle column shows after a restart:\n' +
                       traceback.format_exc())

    def busy(self):
        """Whether reopening the library now could disturb the user: work in
        progress, an open dialog, menu or cell, or a search or virtual library
        that reopening would clear."""
        from qt.core import QAbstractItemView, QApplication
        gui, db = self.gui, self.gui.current_db
        return bool(
            self.current is not None or self.pending or gui.job_manager.unfinished_jobs() or
            QApplication.activeModalWidget() or QApplication.activePopupWidget() or
            gui.library_view.state() == QAbstractItemView.State.EditingState or
            gui.search.currentText().strip() or db.data.get_search_restriction_name() or
            db.data.get_base_restriction_name() not in (
                '', db.new_api.pref('virtual_lib_on_startup') or ''))

    def ask_before_repeat(self, db, ids, target):
        """Ask when books already went to this place, unless the user turned
        the question off. Returns (the books to send, the ones that go there
        again on purpose: X-Force-Resend, so nothing asks a second time)."""
        try:
            sent = records(db, ids, prefs['devices'])
            repeats = sent_before(sent, target)
            text = question(sent, target, len(ids), day)
        except Exception:
            _log_error('toKindle: could not read what was sent before:\n' +
                       traceback.format_exc())
            return ids, ()
        if not text or not prefs['ask_repeat']:
            return ids, repeats
        from qt.core import QCheckBox, QMessageBox, Qt
        new = [i for i in ids if i not in repeats]
        box = QMessageBox(QMessageBox.Icon.Question, 'toKindle', text,
                          QMessageBox.StandardButton.Cancel, self.gui)
        box.setTextFormat(Qt.TextFormat.PlainText)
        role = QMessageBox.ButtonRole.AcceptRole
        only_new = box.addButton('Send only the new ones', role) if new else None
        everything = box.addButton('Send all' if new else 'Send again', role)
        box.setDefaultButton(only_new or everything)
        tick = QCheckBox('Don\'t ask again')
        box.setCheckBox(tick)
        box.exec()
        clicked = box.clickedButton()
        if clicked is None or clicked not in (only_new, everything):
            return [], ()
        if tick.isChecked():
            prefs['ask_repeat'] = False
        return (new, ()) if clicked is only_new else (ids, repeats)

    # Reporting

    def report_batches(self):
        for bid in self.outbox.unreported_batches():
            kind, summary, details = self.outbox.batch_report(bid, sent_message)
            self.outbox.mark_reported(bid)
            fetched = self.outbox.delivered_in_batch(bid)
            items = self.outbox.batch_items(bid)
            failed = [i for i in items if i['state'] == O.FAILED]
            emailed = [i for i in items if i['state'] == O.SENT and is_mail(i)]
            if kind == 'error' and len(failed) == 1 and is_mail(failed[0]) and \
                    failed[0].get('action'):
                self.offer_mail_action(failed[0], summary, details)
            elif kind == 'ok' and emailed and not prefs['kindle_sender_reminded']:
                # Design: after the first accepted send, the approved-sender
                # line once more, then never.
                prefs['kindle_sender_reminded'] = True
                self.remind_approved_sender(summary)
            elif fetched:
                # D25: offer to send them again anyway (one dialog per batch).
                self.offer_resend(fetched, kind, summary, details)
            elif kind == 'ok':
                self.say(summary, 10000)
            elif kind == 'error':
                d = error_dialog(self.gui, 'toKindle', summary, det_msg=details, show=False)
                self.error_dialogs = [x for x in self.error_dialogs if x.isVisible()] + [d]
                d.show()

    def offer_resend(self, iids, kind, summary, details):
        from qt.core import QMessageBox
        n = len(iids)
        text = summary.replace('toKindle: ', '', 1) if summary.startswith('toKindle: ') \
            else summary
        text += ('\n\nSend %s again anyway? It counts as a new send.'
                 % ('it' if n == 1 else 'the %d already downloaded books' % n))
        icon = QMessageBox.Icon.Warning if kind == 'error' else QMessageBox.Icon.Information
        box = QMessageBox(icon, 'toKindle', text,
                          QMessageBox.StandardButton.Close, self.gui)
        again = box.addButton('Send again anyway', QMessageBox.ButtonRole.AcceptRole)
        if details:
            box.setDetailedText(details)
        box.setModal(False)

        def done(button):
            if button is again:
                self.resend_items(iids)
        box.buttonClicked.connect(done)
        self.error_dialogs = [x for x in self.error_dialogs if x.isVisible()] + [box]
        box.show()

    def _box(self, icon, text, details=''):
        from qt.core import QMessageBox
        from qt.core import Qt
        box = QMessageBox(icon, 'toKindle', text, QMessageBox.StandardButton.Close, self.gui)
        box.setTextFormat(Qt.TextFormat.PlainText)
        if details:
            box.setDetailedText(details)
        box.setModal(False)
        self.error_dialogs = [x for x in self.error_dialogs if x.isVisible()] + [box]
        return box

    def offer_mail_action(self, item, summary, details):
        """A failed Kindle email with the design's button: Upgrade (too
        big on the free plan) or Retry (daily limit)."""
        from qt.core import QMessageBox
        box = self._box(QMessageBox.Icon.Warning, summary, details)
        if item.get('action') == 'upgrade':
            button = box.addButton('Upgrade', QMessageBox.ButtonRole.AcceptRole)
            act = lambda: open_url(QUrl(UPGRADE_URL))  # noqa: E731
        else:
            button = box.addButton('Retry', QMessageBox.ButtonRole.AcceptRole)
            act = lambda: self.retry_item(item['id'])  # noqa: E731
        box.buttonClicked.connect(lambda b: b is button and act())
        box.show()
        return box

    def remind_approved_sender(self, summary):
        from qt.core import QApplication, QMessageBox
        text = summary.replace('toKindle: ', '', 1) + '\n\n' + approved_sender_line()
        box = self._box(QMessageBox.Icon.Information, text)
        copy = box.addButton('Copy', QMessageBox.ButtonRole.ActionRole)
        from .kindlemail import plain_sender
        sender = plain_sender(prefs['kindle_approved_sender'])
        box.buttonClicked.connect(
            lambda b: b is copy and QApplication.clipboard().setText(sender))
        box.show()
        return box

    def say(self, text, ms):
        """One line in Calibre's status bar, never a desktop notification."""
        self.gui.status_bar.show_message(text, ms, show_notification=False)

    def outbox_changed(self, live):
        self.ui_dirty = True

    def refresh_ui(self):
        if not self.ui_dirty:
            return
        self.ui_dirty = False
        if self.window is not None and self.window.isVisible():
            self.window.refresh()
        if self.current is not None:
            item = self.outbox.get(self.current[0])
            if item is not None:
                n, total, done, size = self.outbox.batch_progress(item['batch'])
                text = 'toKindle: sending %d of %d' % (n, total)
                if size:
                    text += ', %s of %s MB' % (format_mb(done), format_mb(size))
                self.say(text, 3000)
        if self.menu_dirty and not self.menu.isVisible():
            self.rebuild_menu()

    def show_outbox(self):
        if self.window is None:
            from .outbox_window import OutboxWindow
            self.window = OutboxWindow(self.gui, self)
        self.window.refresh()
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    # Conversion (spec section 12, step 2)

    def _convert_action(self):
        return self.gui.iactions['Convert Books']

    @staticmethod
    def _conversion_jobs(conv):
        # Internal Calibre attribute (dict of job -> args). Optional: without
        # it, a failed conversion is only noticed by the 30 minute timeout.
        jobs = getattr(conv, 'conversion_jobs', None)
        return jobs if isinstance(jobs, dict) else None

    def start_conversion(self, book_id, iid):
        conv = self._convert_action()
        before = self._conversion_jobs(conv)
        before = set(before) if before is not None else None
        self.pending[book_id] = (iid, {'deadline': time.monotonic() + CONVERSION_TIMEOUT,
                                       'jobs': None})
        # One book per call: more than one id takes Calibre's bulk path,
        # which shows the bulk conversion dialog.
        conv.convert_ebooks_to_format([book_id], 'EPUB')
        after = self._conversion_jobs(conv)
        if book_id not in self.pending:
            return  # already converted (signal arrived during the call)
        if before is not None and after is not None:
            new = [j for j in after if j not in before]
            if not new:
                del self.pending[book_id]
                self.outbox.finish_failed(iid, 'Calibre could not start converting this book '
                                          'to EPUB, so it was not sent.')
                return
            self.pending[book_id][1]['jobs'] = new

    def drop_pending(self, iid):
        for book_id, (pid, _) in list(self.pending.items()):
            if pid == iid:
                del self.pending[book_id]

    def on_book_converted(self, book_id, fmt):
        if (fmt or '').upper() != 'EPUB':
            return
        p = self.pending.pop(book_id, None)
        if p is None:
            return
        iid = p[0]
        item = self.outbox.get(iid)
        if item is None or item['state'] != O.CONVERTING:
            return
        self.outbox.update(iid, state=O.QUEUED, size_estimate=self.format_size(
            self.gui.current_db.new_api, book_id, 'EPUB'))
        self.kick()

    def check_conversions(self):
        now = time.monotonic()
        active = self._conversion_jobs(self._convert_action())
        for book_id, (iid, p) in list(self.pending.items()):
            if now > p['deadline']:
                del self.pending[book_id]
                self.outbox.finish_failed(iid, 'The conversion to EPUB did not finish within '
                                          '30 minutes, so the book was not sent.')
            elif p['jobs'] is not None and active is not None and not any(
                    j in active for j in p['jobs']):
                # The convert job ended without book_converted: it failed or
                # was stopped. Calibre shows its own error for the job.
                del self.pending[book_id]
                self.outbox.finish_failed(iid, 'The conversion to EPUB failed, so the book was '
                                          'not sent. See Calibre\'s job list for details.')
        self.report_batches()

    def reconcile_conversions(self):
        """Items left "converting" by an earlier session of Calibre."""
        lib = self.library_id()
        try:
            db = self.gui.current_db.new_api
        except Exception:
            return
        waiting = set(iid for iid, _ in self.pending.values())
        items = self.outbox.snapshot()[0]
        for item in items:
            if item['state'] != O.CONVERTING or item['id'] in waiting:
                continue
            if item.get('library_id') != lib:
                continue
            try:
                has_epub = 'EPUB' in [f.upper() for f in db.formats(item['book_id'])]
            except Exception:
                has_epub = False
            if has_epub:
                self.outbox.update(item['id'], state=O.QUEUED, size_estimate=self.format_size(
                    db, item['book_id'], 'EPUB'))
            else:
                self.outbox.finish_failed(item['id'], 'Calibre was closed before the '
                                          'conversion to EPUB finished. Send the book again.')

    def shutting_down(self):
        self.quitting = True
        self.tick_timer.stop()
        self.ui_timer.stop()
        self.pending.clear()
        return True
