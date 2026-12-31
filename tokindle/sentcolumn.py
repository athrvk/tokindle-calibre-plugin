"""The toKindle column in the book list (Calibre side; the logic is in
sentlog.py).

The record of what was sent is kept per book inside the library, with
Calibre's own data for plugins (add_custom_book_data). The column only shows
it, so nothing is lost while the column is missing: Calibre shows a new
column only once the library is opened again, and the user may delete it.

`cache` is Calibre's db.new_api. GUI thread only.
"""

from datetime import datetime

from .sentlog import add, column_text, renamed

LABEL = 'tokindle'
COLUMN = '#' + LABEL
DATA = 'tokindle_sent'
WIDTH = 210  # one place and its date


def day(seconds):
    """31 Dec 2026, with the month in the user's language."""
    from calibre.utils.date import format_date
    return format_date(datetime.fromtimestamp(seconds).astimezone(), 'd MMM yyyy')


def add_column_once(cache):
    """Add the column to this library, once: a column the user deleted stays
    deleted. The mark is kept in the library, so another computer that opens
    it knows too. True if the column was added now."""
    if cache.pref('column_added', namespace=LABEL):
        return False
    new = COLUMN not in cache.field_metadata.custom_field_metadata()
    if new:
        # Short text of the "comments" kind: unlike "text", it does not add
        # a value per book to the Tag browser. Not editable by hand.
        cache.create_custom_column(LABEL, 'toKindle', 'comments', False, editable=False, display={
            'interpret_as': 'short-text', 'heading_position': 'side',
            'description': 'Where this book was sent with toKindle, and when'})
    cache.set_pref('column_added', True, namespace=LABEL)
    return new


def place_once(cache, view):
    """Put the new column after Authors, wide enough to read, the first time
    it is there. Calibre adds columns last and narrow, out of sight. After
    that its place is the user's."""
    if COLUMN not in view.column_map or cache.pref('column_placed', namespace=LABEL):
        return
    header, columns = view.column_header, list(view.column_map)
    here = columns.index(COLUMN)
    now, after = header.visualIndex(here), header.visualIndex(columns.index('authors'))
    header.moveSection(now, after if now < after else after + 1)
    header.resizeSection(here, WIDTH)
    view.save_state()
    cache.set_pref('column_placed', True, namespace=LABEL)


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
    """Write the records into the column, with the names the account's devices
    have now. Returns the ids of changed books.

    Only books whose text differs are written: every write changes the
    book's "Modified" date.
    """
    meta = cache.field_metadata.custom_field_metadata().get(COLUMN)
    if not meta or meta.get('datatype') != 'comments':
        return set()  # not there yet, deleted, or a column of the user's own
    texts = {i: column_text(renamed(r, devices), day) for i, r in cache.get_custom_book_data(DATA).items()
             if cache.has_id(i)}
    texts = {i: t for i, t in texts.items() if t and t != cache.field_for(COLUMN, i)}
    return set(cache.set_field(COLUMN, texts)) if texts else set()


def without_column(mi):
    """Take the column out of a book's metadata before it is written into the
    copy that is sent: where a book was sent is not the reader's business, and
    it would make every copy a different file."""
    mi.set_all_user_metadata({k: v for k, v in mi.get_all_user_metadata(False).items()
                              if k != COLUMN})
