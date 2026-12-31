"""Settings, the Connect flow and the config widget (Calibre GUI glue).

Settings live in JSONConfig('plugins/tokindle') (spec section 12). The
sender token is stored there; it is never logged or shown. It replaces itself
now and then (rotation.py). Only the GUI thread writes settings.
"""

import os
import platform
import threading
import time
from urllib.parse import urlsplit

from qt.core import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFont, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QObject, QPushButton, Qt, QUrl, QVBoxLayout, QWidget,
    pyqtSignal,
)

from calibre.gui2 import error_dialog, info_dialog, open_url, question_dialog
from calibre.utils.config import JSONConfig

from .client import (
    DEFAULT_API_BASE, Aborted, ApiClient, ConnectionSettings, InsecureUrl, check_api_base,
    make_ssl_context,
)
from .devices import default_device, find_device
from .kindlemail import (
    APPROVED_SENDER, KINDLE_EMAIL, LABEL as KINDLE_LABEL, forget_kindle, is_valid_kindle_email,
    normalize_kindle_email, plain_sender,
)
from .devname import cached_computer_name as friendly_computer_name
from .messages import describe_error
from .pairing import adopt_api_base, run_pairing
from .rotation import set_connection, settle, store_next
from .version import version_string

PREFS_NAME = 'plugins/tokindle'
prefs = JSONConfig(PREFS_NAME)
prefs.defaults['api_base'] = DEFAULT_API_BASE
prefs.defaults['token'] = None
# The new token while a rotation is under way, and when one was last asked for.
prefs.defaults['token_next'] = None
prefs.defaults['rotate_asked_at'] = 0
prefs.defaults['connected_name'] = ''
prefs.defaults['devices'] = []
prefs.defaults['devices_fetched_at'] = 0
prefs.defaults['default_device_id'] = ''
prefs.defaults['always_epub'] = False
# Ask before a book goes to the same place again (sentlog.py).
prefs.defaults['ask_repeat'] = True
# The daily look for a newer plugin version (update.py): when it was made,
# the version it found, and the version the user was last told about.
prefs.defaults['update_check'] = True
prefs.defaults['update_checked'] = 0
prefs.defaults['update_version'] = ''
prefs.defaults['update_told'] = ''
# True once the action was put in the main toolbar and the book list menu
# on the first start (placement.py); never placed again after that.
prefs.defaults['placed_once'] = False
# Send to Kindle email: the plugin's own copy of the address (filled from the
# account the first time), the approved sender the server named, and whether
# the approved-sender line was shown again after the first accepted send.
prefs.defaults['kindle_email'] = ''
prefs.defaults['kindle_approved_sender'] = APPROVED_SENDER
prefs.defaults['kindle_sender_reminded'] = False

CONNECT_PAGE = 'https://tokindle.in/connect'
DEVICES_PAGE = 'https://tokindle.in/app/devices'
NOT_AFFILIATED = 'Not affiliated with Amazon or the KOReader project.'


def computer_name():
    return friendly_computer_name()


def client_model():
    try:
        from calibre.constants import __version__ as cver
    except ImportError:
        cver = '?'
    return ('calibre %s on %s' % (cver, platform.system() or 'unknown'))[:40]


def user_agent():
    try:
        from calibre.constants import __version__ as cver
    except ImportError:
        cver = '?'
    return 'toKindle-Calibre/%s calibre/%s' % (version_string(), cver)


def proxies():
    try:
        from calibre import get_proxies
        return get_proxies(debug=False)
    except Exception:
        return {}


def calibre_ca_bundle():
    """Calibre's bundled Mozilla CA store, as (cafile, capath) (O33).

    Calibre ships it as resources/mozilla-ca-certs.pem on some builds and as
    a hashed folder resources/mozilla-ca-certs on others (9.20 on Windows).
    Returns (None, None) if neither exists; the client then uses Python's
    default trust store. Verification stays on either way.
    """
    import os
    try:
        pem = P('mozilla-ca-certs.pem', allow_user_override=False)  # noqa: F821 (calibre builtin)
        folder = P('mozilla-ca-certs', allow_user_override=False)  # noqa: F821
    except Exception:
        return None, None
    if pem and os.path.isfile(pem):
        return pem, None
    if folder and os.path.isdir(folder) and os.listdir(folder):
        return None, folder
    return None, None


def connection_settings():
    """A snapshot for a worker thread. Its repr hides the tokens and proxy."""
    cafile, capath = calibre_ca_bundle()
    return ConnectionSettings(
        api_base=prefs['api_base'] or DEFAULT_API_BASE,
        token=prefs['token'],
        token_next=prefs['token_next'],
        user_agent=user_agent(),
        proxies=proxies(),
        cafile=cafile,
        capath=capath,
        kindle_email=prefs['kindle_email'] or '',
    )


def make_client(settings=None, token=None, api_base=None, timeout=60):
    """A client for the snapshot's connection, or for another token."""
    s = settings or connection_settings()
    token_next = None
    if token is None:
        token, token_next = s['token'], s.get('token_next')
    ctx = make_ssl_context(s.get('cafile'), s.get('capath'))
    return ApiClient(api_base or s['api_base'], token, token_next=token_next,
                     user_agent=s['user_agent'], proxies=s['proxies'], timeout=timeout,
                     ssl_context=ctx)


def keep_new_token(used, new):
    """Store the answer of a rotation and check that it reached the disk.

    A second JSONConfig reads the file itself. prefs.refresh() would read it
    too, but it empties prefs when the file cannot be read.
    """
    return store_next(prefs, used, new, lambda: JSONConfig(PREFS_NAME).get('token_next'))


def outbox_folder():
    """Where outbox.json lives: Calibre's config folder, plugins/tokindle-outbox.

    calibre.utils.config.config_dir honours CALIBRE_CONFIG_DIRECTORY.
    """
    from calibre.utils.config import config_dir
    return os.path.join(config_dir, 'plugins', 'tokindle-outbox')


def outbox_files_folder():
    """Where the exported copies live: Calibre's cache folder (on Windows
    Local AppData, not the roaming config folder, which may be synced and
    backed up), tokindle-outbox. A lost copy is exported again.

    calibre.constants.cache_dir honours CALIBRE_CACHE_DIRECTORY and portable
    installs, and falls back to the config folder if it cannot be created.
    """
    try:
        from calibre.constants import cache_dir
        return os.path.join(cache_dir(), 'tokindle-outbox')
    except Exception:
        return os.path.join(outbox_folder(), 'files')


def is_connected():
    return bool(prefs['token'])


def store_devices(devices):
    prefs['devices'] = devices or []
    prefs['devices_fetched_at'] = time.time()


def revoke_in_background(settings):
    """Best-effort POST /v1/token/revoke for the token in settings.

    Runs in a daemon thread and ignores every error: the token is forgotten
    locally either way, and it can always be removed on tokindle.in.
    """
    if not settings or not settings.get('token'):
        return

    def worker():
        try:
            make_client(settings, timeout=15).revoke_token()
        except Exception:
            pass

    threading.Thread(target=worker, name='toKindle revoke', daemon=True).start()


def forget_connection(revoke=False):
    """Forget the connection. revoke=True also asks the server to revoke it."""
    if revoke and prefs['token']:
        revoke_in_background(connection_settings())
    set_connection(prefs, None)
    prefs['connected_name'] = ''
    prefs['devices'] = []
    prefs['devices_fetched_at'] = 0
    prefs['default_device_id'] = ''
    forget_kindle(prefs)


class _PairSignals(QObject):
    # No parent: the worker thread keeps this alive even if the dialog goes.
    code_ready = pyqtSignal(object)
    paired = pyqtSignal(object)
    failed = pyqtSignal(object)


class PairingDialog(QDialog):
    """Runs the device-code flow: show the code, open the browser, poll."""

    def __init__(self, parent=None):
        QDialog.__init__(self, parent)
        self.setWindowTitle('Connect to toKindle')
        self.abort = threading.Event()
        self.start_info = None
        self.signals = _PairSignals()
        self.signals.code_ready.connect(self.on_code)
        self.signals.paired.connect(self.on_paired)
        self.signals.failed.connect(self.on_failed)

        l = QVBoxLayout(self)
        self.intro = QLabel('Asking toKindle for a connection code...')
        self.intro.setWordWrap(True)
        l.addWidget(self.intro)
        self.code_label = QLabel('')
        f = QFont(self.code_label.font())
        f.setPointSize(f.pointSize() * 2)
        f.setBold(True)
        self.code_label.setFont(f)
        self.code_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.code_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        l.addWidget(self.code_label)
        self.url_label = QLabel('')
        self.url_label.setWordWrap(True)
        self.url_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        l.addWidget(self.url_label)
        self.status = QLabel('')
        self.status.setWordWrap(True)
        l.addWidget(self.status)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.open_button = bb.addButton('Open in browser', QDialogButtonBox.ButtonRole.ActionRole)
        self.copy_button = bb.addButton('Copy code', QDialogButtonBox.ButtonRole.ActionRole)
        self.retry_button = bb.addButton('Start again', QDialogButtonBox.ButtonRole.ActionRole)
        self.open_button.clicked.connect(self.open_browser)
        self.copy_button.clicked.connect(self.copy_code)
        self.retry_button.clicked.connect(self.start)
        bb.rejected.connect(self.reject)
        for b in (self.open_button, self.copy_button, self.retry_button):
            b.setEnabled(False)
        self.retry_button.setVisible(False)
        l.addWidget(bb)
        self.resize(460, 260)
        self.start()

    def start(self):
        self.abort = threading.Event()
        self.start_info = None
        self.retry_button.setVisible(False)
        self.code_label.setText('')
        self.url_label.setText('')
        self.status.setText('')
        self.intro.setText('Asking toKindle for a connection code...')
        settings = connection_settings()
        settings['token'] = settings['token_next'] = None
        t = threading.Thread(target=self._run, args=(settings, self.abort, self.signals),
                             name='toKindle pairing', daemon=True)
        t.start()

    @staticmethod
    def _run(settings, abort, signals):
        try:
            client = make_client(settings, token=None)
            res = run_pairing(client, computer_name(), client_model(), signals.code_ready.emit,
                              abort=abort)
            api_base = adopt_api_base(
                client.api_base, res.api_base,
                lambda base: make_client(settings, token=res.token, api_base=base,
                                         timeout=20).list_devices())
            try:
                devices = make_client(settings, token=res.token, api_base=api_base,
                                      timeout=20).list_devices()
            except Exception:
                devices = None
            if abort.is_set():
                # Cancelled after the approval: do not leave a live token.
                try:
                    make_client(settings, token=res.token, api_base=api_base,
                                timeout=15).revoke_token()
                except Exception:
                    pass
                return
            signals.paired.emit({'token': res.token, 'api_base': api_base, 'name': res.name,
                                 'devices': devices})
        except Aborted:
            pass
        except Exception as e:
            if not abort.is_set():
                signals.failed.emit(e)

    def on_code(self, start):
        self.start_info = start
        self.intro.setText('Your browser should open tokindle.in. Sign in if asked, check that '
                           'it shows this code, then click Approve:')
        self.code_label.setText(start.display_code)
        address = CONNECT_PAGE
        if start.verify_url:
            parts = urlsplit(start.verify_url)
            address = '%s://%s%s' % (parts.scheme, parts.netloc, parts.path)
        self.url_label.setText('If the browser does not open, go to %s and type the code.'
                               % address)
        self.status.setText('Waiting for approval...')
        self.open_button.setEnabled(True)
        self.copy_button.setEnabled(True)
        self.open_browser()

    def open_browser(self):
        url = (self.start_info and self.start_info.verify_url) or CONNECT_PAGE
        try:
            open_url(QUrl(url))
        except Exception:
            pass

    def copy_code(self):
        if self.start_info:
            QApplication.clipboard().setText(self.start_info.user_code)

    def on_paired(self, data):
        if self.abort.is_set():
            # Cancelled while the approval came in: do not keep this token.
            revoke_in_background(ConnectionSettings(connection_settings(), token=data['token'],
                                                    token_next=None, api_base=data['api_base']))
            return
        old = connection_settings() if prefs['token'] and prefs['token'] != data['token'] \
            else None
        set_connection(prefs, data['token'])
        # A new connection may be another person's account: never mail to
        # the last one's Kindle (token rotation does not come here).
        forget_kindle(prefs)
        prefs['api_base'] = data['api_base']
        prefs['connected_name'] = data.get('name') or computer_name()
        if old is not None:
            # "Connect again" replaced an older connection: revoke it.
            revoke_in_background(old)
        if data.get('devices') is not None:
            store_devices(data['devices'])
        self.accept()

    def on_failed(self, exc):
        summary, details = describe_error(exc)
        self.status.setText(summary)
        self.retry_button.setVisible(True)
        self.retry_button.setEnabled(True)

    def reject(self):
        self.abort.set()
        QDialog.reject(self)


def run_connect(parent):
    """Show the pairing dialog. Returns True when this Calibre got a token."""
    d = PairingDialog(parent)
    return d.exec() == QDialog.DialogCode.Accepted


class ConfigWidget(QWidget):

    # Newer Calibre runs validate() before closing, so a bad address keeps the dialog open.
    validate_before_accept = True

    def __init__(self, action=None):
        QWidget.__init__(self)
        self.action = action
        self._declined = False
        l = QVBoxLayout(self)

        g = QGroupBox('Connection')
        gl = QVBoxLayout(g)
        self.status = QLabel('')
        self.status.setWordWrap(True)
        gl.addWidget(self.status)
        row = QHBoxLayout()
        self.connect_button = QPushButton('Connect...')
        self.disconnect_button = QPushButton('Disconnect')
        self.connect_button.clicked.connect(self.do_connect)
        self.disconnect_button.clicked.connect(self.do_disconnect)
        row.addWidget(self.connect_button)
        row.addWidget(self.disconnect_button)
        row.addStretch(1)
        gl.addLayout(row)
        l.addWidget(g)

        g = QGroupBox('Sending')
        fl = QFormLayout(g)
        drow = QHBoxLayout()
        self.device_box = QComboBox()
        self.refresh_button = QPushButton('Refresh')
        self.refresh_button.clicked.connect(self.do_refresh)
        drow.addWidget(self.device_box, 1)
        drow.addWidget(self.refresh_button)
        fl.addRow('Default device:', drow)
        self.always_epub = QCheckBox('Always convert to EPUB (PDF, DjVu and comics are still '
                                     'sent as they are)')
        self.always_epub.setChecked(bool(prefs['always_epub']))
        fl.addRow(self.always_epub)
        self.ask_repeat = QCheckBox('Ask before sending a book to the same place again')
        self.ask_repeat.setChecked(bool(prefs['ask_repeat']))
        fl.addRow(self.ask_repeat)
        self.kindle_email = QLineEdit(prefs['kindle_email'] or '')
        self.kindle_email.setPlaceholderText('name@kindle.com')
        self.kindle_email.setToolTip(KINDLE_EMAIL_HELP)
        self.kindle_email.setMinimumWidth(300)
        fl.addRow('Kindle email:', self.kindle_email)
        l.addWidget(g)

        g = QGroupBox('Advanced')
        fl = QFormLayout(g)
        arow = QHBoxLayout()
        self.api_base = QLineEdit(prefs['api_base'] or DEFAULT_API_BASE)
        # Locked unless the user clicks Change... and accepts the warning.
        self.api_base.setReadOnly(True)
        self.api_base.setToolTip('The toKindle server. Leave it as it is unless toKindle '
                                 'support asks you to change it.')
        self.change_base_button = QPushButton('Change...')
        self.change_base_button.clicked.connect(self.unlock_api_base)
        self.default_base_button = QPushButton('Use default')
        self.default_base_button.setToolTip('Go back to https://api.tokindle.in. Changing it '
                                            'disconnects this computer.')
        self.default_base_button.clicked.connect(self.reset_api_base)
        self.api_base.textChanged.connect(self._sync_base_buttons)
        arow.addWidget(self.api_base, 1)
        arow.addWidget(self.change_base_button)
        arow.addWidget(self.default_base_button)
        fl.addRow('Server address:', arow)
        self._sync_base_buttons()
        self.update_check = QCheckBox('Tell me when a newer version of this plugin is available')
        self.update_check.setToolTip('Asks GitHub once a day. Nothing about you or your books '
                                     'is sent.')
        self.update_check.setChecked(bool(prefs['update_check']))
        fl.addRow(self.update_check)
        l.addWidget(g)

        foot = QLabel(NOT_AFFILIATED)
        foot.setEnabled(False)
        l.addWidget(foot)
        l.addStretch(1)
        self.refresh_ui()

    def refresh_ui(self):
        connected = is_connected()
        if connected:
            n = len(prefs['devices'] or [])
            self.status.setText('Connected as "%s". %d device%s on your account.' % (
                prefs['connected_name'] or computer_name(), n, '' if n == 1 else 's'))
        else:
            self.status.setText('Not connected. Click Connect, then approve this computer on '
                                'tokindle.in.')
        self.connect_button.setText('Connect again...' if connected else 'Connect...')
        self.disconnect_button.setEnabled(connected)
        self.refresh_button.setEnabled(connected)
        self.device_box.clear()
        self.device_box.addItem('Account default (set at tokindle.in)', '')
        chosen = prefs['default_device_id'] or ''
        for d in prefs['devices'] or []:
            label = d['name'] + (' (account default)' if d.get('isDefault') else '')
            self.device_box.addItem(label, d['id'])
        # Offered whenever connected, also with no KOReader device.
        self.device_box.addItem(KINDLE_LABEL, KINDLE_EMAIL)
        idx = self.device_box.findData(chosen)
        self.device_box.setCurrentIndex(idx if idx >= 0 else 0)
        self.device_box.setEnabled(connected)

    def _sync_base_buttons(self, *args):
        text = self.api_base.text().strip()
        try:
            custom = bool(text) and check_api_base(text) != DEFAULT_API_BASE
        except InsecureUrl:
            custom = True
        self.default_base_button.setVisible(custom)

    def unlock_api_base(self):
        if not question_dialog(
                self, 'Change server address',
                'Only change this if toKindle support asked you to.\n\n'
                'With a wrong address your books are not delivered. Changing it also '
                'disconnects this computer from toKindle.\n\nChange it anyway?',
                default_yes=False):
            return
        self.api_base.setReadOnly(False)
        self.change_base_button.setEnabled(False)
        self.api_base.setFocus()
        self.api_base.selectAll()

    def reset_api_base(self):
        self.api_base.setText(DEFAULT_API_BASE)

    def _relock_api_base(self, text):
        self.api_base.setText(text)
        self.api_base.setReadOnly(True)
        self.change_base_button.setEnabled(True)

    def _apply_api_base(self):
        """Save a changed server address. Returns False if it is invalid or
        the user backs out of a non-default address."""
        text = self.api_base.text().strip() or DEFAULT_API_BASE
        try:
            base = check_api_base(text)
        except InsecureUrl as e:
            error_dialog(self, 'Server address', 'The server address must start with https://.',
                         det_msg=str(e), show=True)
            return False
        self._declined = False
        current = prefs['api_base'] or DEFAULT_API_BASE
        if base != current and base != DEFAULT_API_BASE and not question_dialog(
                self, 'Change server address',
                'Send books through %s instead of the toKindle server?\n\n'
                'This disconnects this computer from toKindle.' % base,
                default_yes=False):
            self._relock_api_base(current)
            self._declined = True
            return False
        if base != prefs['api_base']:
            if is_connected():
                forget_connection(revoke=True)
            prefs['api_base'] = base
            self.refresh_ui()
            if self.action is not None:
                self.action.settings_changed()
        self._relock_api_base(base)
        return True

    def do_connect(self):
        if not self._apply_api_base():
            return
        if run_connect(self):
            self.refresh_ui()
            if self.action is not None:
                self.action.settings_changed()

    def do_disconnect(self):
        if not question_dialog(self, 'Disconnect',
                               'Forget the toKindle connection on this computer?'):
            return
        forget_connection(revoke=True)
        self.refresh_ui()
        if self.action is not None:
            self.action.settings_changed()
        info_dialog(self, 'Disconnected',
                    'This computer no longer sends to toKindle, and toKindle was asked to remove '
                    'the connection from your account. If this computer was offline, check %s.'
                    % DEVICES_PAGE,
                    show=True)

    def do_refresh(self):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        tokens = None
        try:
            client = make_client(timeout=20)
            tokens = client.tokens
            devices = client.list_devices()
        except Exception as e:
            QApplication.restoreOverrideCursor()
            if tokens is not None:
                settle(prefs, tokens)
            summary, details = describe_error(e)
            error_dialog(self, 'Refresh failed', summary, det_msg=details, show=True)
            if self.action is not None:
                self.action.handle_api_error(e, tokens)
            self.refresh_ui()
            return
        QApplication.restoreOverrideCursor()
        settle(prefs, tokens)
        store_devices(devices)
        self.refresh_ui()
        if self.action is not None:
            self.action.rotate_if_asked(tokens)
            self.action.settings_changed()

    def validate(self):
        text = self.kindle_email.text().strip()
        if text and not is_valid_kindle_email(text):
            error_dialog(self, 'Kindle email', KINDLE_EMAIL_INVALID, show=True)
            return False
        # Declining a new address keeps the old one but still saves the other settings.
        return self._apply_api_base() or self._declined

    def save_settings(self):
        prefs['always_epub'] = self.always_epub.isChecked()
        prefs['ask_repeat'] = self.ask_repeat.isChecked()
        prefs['update_check'] = self.update_check.isChecked()
        prefs['default_device_id'] = self.device_box.currentData() or ''
        text = self.kindle_email.text().strip()
        if not text or is_valid_kindle_email(text):
            prefs['kindle_email'] = normalize_kindle_email(text)


KINDLE_EMAIL_HELP = ('Find it on Amazon: Manage Your Content and Devices > Preferences > '
                     'Personal Document Settings.')
KINDLE_EMAIL_INVALID = 'Enter your Kindle email, the one that ends in @kindle.com.'


def approved_sender_line(sender=None):
    return ("Add %s to your Approved Senders on Amazon, or your Kindle won't get books."
            % plain_sender(sender or prefs['kindle_approved_sender']))


class KindleEmailDialog(QDialog):
    """First send with no address: "Your Kindle email" (design, exact wording)."""

    def __init__(self, parent=None, current='', sender=None):
        QDialog.__init__(self, parent)
        self.setWindowTitle('Your Kindle email')
        self.sender_address = plain_sender(sender or prefs['kindle_approved_sender'])
        l = QVBoxLayout(self)
        title = QLabel('Your Kindle email')
        f = QFont(title.font())
        f.setBold(True)
        title.setFont(f)
        l.addWidget(title)
        self.field = QLineEdit(current or '')
        self.field.setPlaceholderText('name@kindle.com')
        l.addWidget(self.field)
        help_line = QLabel(KINDLE_EMAIL_HELP)
        help_line.setWordWrap(True)
        l.addWidget(help_line)
        row = QHBoxLayout()
        approved = QLabel(approved_sender_line(self.sender_address))
        approved.setWordWrap(True)
        approved.setTextFormat(Qt.TextFormat.PlainText)
        approved.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(approved, 1)
        copy = QPushButton('Copy')
        copy.setToolTip('Copy the address')
        copy.clicked.connect(self.copy_sender)
        row.addWidget(copy)
        l.addLayout(row)
        self.error = QLabel('')
        self.error.setWordWrap(True)
        self.error.setStyleSheet('color: red')
        self.error.setVisible(False)
        l.addWidget(self.error)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.save)
        bb.rejected.connect(self.reject)
        l.addWidget(bb)
        self.resize(480, 220)

    def copy_sender(self):
        QApplication.clipboard().setText(self.sender_address)

    def save(self):
        text = self.field.text()
        if not is_valid_kindle_email(text):
            self.error.setText(KINDLE_EMAIL_INVALID)
            self.error.setVisible(True)
            return
        prefs['kindle_email'] = normalize_kindle_email(text)
        self.accept()


def kindle_is_default():
    """The settings chose Kindle (email) as the default destination. Never
    overridden by the account's default e-reader on tokindle.in."""
    return prefs['default_device_id'] == KINDLE_EMAIL


def chosen_device():
    """The e-reader picked in the plugin settings, or None: the account's default."""
    return find_device(prefs['devices'] or [], prefs['default_device_id'])


def chosen_default_device():
    return default_device(prefs['devices'] or [], prefs['default_device_id'])
