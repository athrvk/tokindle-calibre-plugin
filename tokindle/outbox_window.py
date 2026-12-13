"""The outbox window (D23): every book waiting, sending, sent or failed,
with Retry, Cancel and Clear finished. Opened from the toKindle menu.
"""

from qt.core import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from . import outbox as O
from .outbox import status_text
from .upload import format_mb

COLUMNS = ('Book', 'Send to', 'Status', 'Size')


class OutboxWindow(QDialog):

    def __init__(self, parent, action):
        QDialog.__init__(self, parent)
        self.action = action
        self.setWindowTitle('toKindle outbox')
        self.resize(820, 420)
        layout = QVBoxLayout(self)
        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.table = QTableWidget(0, len(COLUMNS), self)
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.table)
        row = QHBoxLayout()
        self.retry_button = QPushButton('&Retry', self)
        self.retry_button.setToolTip('Send the selected failed or cancelled books again, '
                                     'or try waiting books now')
        self.retry_button.clicked.connect(self.retry)
        self.cancel_button = QPushButton('&Cancel sending', self)
        self.cancel_button.setToolTip('Stop sending the selected books')
        self.cancel_button.clicked.connect(self.cancel)
        self.resend_button = QPushButton('Send &again anyway', self)
        self.resend_button.setToolTip('Send the selected books again although the e-reader '
                                      'downloaded them in the last 24 hours (counts as a new '
                                      'send)')
        self.resend_button.clicked.connect(self.resend)
        self.clear_button = QPushButton('Clear &finished', self)
        self.clear_button.setToolTip('Remove sent, failed and cancelled books from this list. '
                                     'Books still waiting or sending stay.')
        self.clear_button.clicked.connect(self.clear_finished)
        for b in (self.retry_button, self.resend_button, self.cancel_button, self.clear_button):
            row.addWidget(b)
        row.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        bb.rejected.connect(self.reject)
        row.addWidget(bb)
        layout.addLayout(row)
        self.ids = []

    def selected(self):
        rows = sorted(set(i.row() for i in self.table.selectedIndexes()))
        return [self.ids[r] for r in rows if r < len(self.ids)]

    def refresh(self):
        items, _, _, live = self.action.outbox.snapshot()
        held = self.action.outbox.held()
        keep = set(self.selected())
        self.ids = [i['id'] for i in items]
        self.table.setRowCount(len(items))
        for r, item in enumerate(items):
            size = item.get('size') or item.get('size_estimate')
            values = (item['title'], item.get('label') or '',
                      status_text(item, live.get(item['id']), held),
                      ('%s MB' % format_mb(size)) if size else '')
            for c, v in enumerate(values):
                cell = self.table.item(r, c)
                if cell is None:
                    cell = QTableWidgetItem()
                    self.table.setItem(r, c, cell)
                if cell.text() != v:
                    cell.setText(v)
                if c == 2:
                    cell.setToolTip(item.get('details') or v)
        self.table.clearSelection()
        for r, iid in enumerate(self.ids):
            if iid in keep:
                self.table.selectRow(r)
        counts = self.action.outbox.counts()
        active = sum(counts.get(s, 0) for s in O.ACTIVE)
        text = '%d book(s) to send, %d sent, %d failed.' % (
            active, counts.get(O.SENT, 0), counts.get(O.FAILED, 0))
        if active and held is not None:
            text += ' Waiting: %s. toKindle will continue automatically.' % held[0]
        elif active:
            text += ' Books are sent one at a time, also after Calibre restarts.'
        self.summary.setText(text)
        self.clear_button.setEnabled(any(i['state'] in O.FINAL for i in items))
        self.update_buttons()

    def chosen(self):
        items = {i['id']: i for i in self.action.outbox.snapshot()[0]}
        return [items[i] for i in self.selected() if i in items]

    def update_buttons(self):
        chosen = self.chosen()
        states = [i['state'] for i in chosen]
        # A book that failed before a format was chosen must be sent again
        # from the library (review M6).
        self.retry_button.setEnabled(any(O.Outbox.can_retry(i) for i in chosen))
        self.resend_button.setEnabled(any(O.Outbox.can_resend(i) for i in chosen))
        self.cancel_button.setEnabled(any(s in O.ACTIVE for s in states))

    def retry(self):
        for iid in self.selected():
            self.action.retry_item(iid)
        self.refresh()

    def resend(self):
        self.action.resend_items(self.selected())
        self.refresh()

    def cancel(self):
        for iid in self.selected():
            self.action.cancel_item(iid)
        self.refresh()

    def clear_finished(self):
        self.action.clear_finished()
        self.refresh()
