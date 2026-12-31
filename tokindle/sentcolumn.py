"""The toKindle and Last sent columns in the book list (Calibre side; the
logic is in sentlog.py).

The record of what was sent is kept per book inside the library, with
Calibre's own data for plugins (add_custom_book_data). The columns only show
it, so nothing is lost while they are missing: Calibre shows a new column
only once the library is opened again, and the user may delete them.

`cache` is Calibre's db.new_api. GUI thread only.
"""

from datetime import datetime, timezone

from .sentlog import add, last_sent, places, renamed

LABEL = 'tokindle'
COLUMN = '#' + LABEL
DATE_LABEL = 'tokindle_sent'
DATE_COLUMN = '#' + DATE_LABEL
DATA = 'tokindle_sent'
WIDTH = 150
DATE_WIDTH = 100


def day(seconds):
    """31 Dec 2026, with the month in the user's language."""
    from calibre.utils.date import format_date
    return format_date(datetime.fromtimestamp(seconds).astimezone(), 'd MMM yyyy')


def add_columns_once(cache):
    """Add the columns to this library, each once: a column the user deleted
    stays deleted. The marks are kept in the library, so another computer
    that opens it knows too. True if one was added now."""
    there = cache.field_metadata.custom_field_metadata()
    seen = cache.pref('column_added', namespace=LABEL)
    added = False
    if not seen:
        if COLUMN not in there:
            # Short text of the "comments" kind: unlike "text", it does not
            # add a value per book to the Tag browser. Not editable by hand.
            cache.create_custom_column(
                LABEL, 'toKindle', 'comments', False, editable=False, display={
                    'interpret_as': 'short-text', 'heading_position': 'side',
                    'description': 'Where this book was sent with toKindle'})
            added = True
        cache.set_pref('column_added', True, namespace=LABEL)
    if not cache.pref('date_column_added', namespace=LABEL):
        # 0.3.0 had only the first column: whoever deleted it wants neither.
        if DATE_COLUMN not in there and (not seen or COLUMN in there):
            cache.create_custom_column(
                DATE_LABEL, 'Last sent', 'datetime', False, editable=False, display={
                    'date_format': 'dd MMM yyyy',
                    'description': 'When this book was last sent with toKindle'})
            added = True
        cache.set_pref('date_column_added', True, namespace=LABEL)
    return added


def place_once(cache, view):
    """Put the new columns after Authors, wide enough to read, the first time
    they are there. Calibre adds columns last, out of sight. After that their
    place is the user's."""
    header, columns = view.column_header, list(view.column_map)
    moved = False
    for column, mark, left, width in (
            (COLUMN, 'column_placed', 'authors', WIDTH),
            (DATE_COLUMN, 'date_column_placed', COLUMN, DATE_WIDTH)):
        if column not in columns or left not in columns or cache.pref(mark, namespace=LABEL):
            continue
        here = columns.index(column)
        now, after = header.visualIndex(here), header.visualIndex(columns.index(left))
        header.moveSection(now, after if now < after else after + 1)
        header.resizeSection(here, width)
        cache.set_pref(mark, True, namespace=LABEL)
        moved = True
    if moved:
        view.save_state()


def records(cache, book_ids, devices=()):
    """{book_id: record} for these books; {} for a book never sent."""
    found = cache.get_custom_book_data(DATA, book_ids)
    return {i: renamed(found.get(i), devices) for i in book_ids}


def remember(cache, items):
    """Add these outbox items to their books' records."""
    items = [i for i in items if i.get('book_id') and cache.has_id(i['book_id'])]
    if not items:
        return
    old = records(cache, {i['book_id'] for i in items})
    new = dict(old)
    for i in sorted(items, key=lambda i: i.get('finished') or 0):
        new[i['book_id']] = add(new[i['book_id']], i)
    changed = {k: v for k, v in new.items() if v != old[k]}
    if changed:
        cache.add_custom_book_data(DATA, changed)


def show(cache, devices):
    """Write the records into the columns, with the names the account's devices
    have now. Returns the ids of changed books.

    Only books whose value differs are written: every write changes the
    book's "Modified" date.
    """
    there = cache.field_metadata.custom_field_metadata()
    sent = {i: renamed(r, devices) for i, r in cache.get_custom_book_data(DATA).items()
            if cache.has_id(i)}
    changed = set()
    for column, kind, value in ((COLUMN, 'comments', places), (DATE_COLUMN, 'datetime', _date)):
        if there.get(column, {}).get('datatype') != kind:
            continue  # not there yet, deleted, or a column of the user's own
        values = {i: value(r) for i, r in sent.items()}
        values = {i: v for i, v in values.items() if v and v != cache.field_for(column, i)}
        if values:
            changed |= set(cache.set_field(column, values))
    return changed


def _date(record):
    at = last_sent(record)
    return at and datetime.fromtimestamp(at, timezone.utc)


def without_columns(mi):
    """Take the columns out of a book's metadata before it is written into the
    copy that is sent: where a book was sent is not the reader's business, and
    it would make every copy a different file."""
    mi.set_all_user_metadata({k: v for k, v in mi.get_all_user_metadata(False).items()
                              if k not in (COLUMN, DATE_COLUMN)})
