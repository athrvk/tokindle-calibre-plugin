"""Which books were sent where, for the columns in the book list.

Pure Python, no Calibre imports (the Calibre side is sentcolumn.py).

A book's record is {destination: {'name': 'Kobo', 'at': 1767200000}}, where
the destination is 'kindle-email' or the e-reader's id and 'at' is the latest
send. It says what this plugin sent, never that a book arrived: Amazon does
not tell us.
"""

from .kindlemail import KINDLE_EMAIL
from .outbox import SENT

KOREADER = 'KOReader: '


def clean(record):
    """The usable part of a stored record."""
    if not isinstance(record, dict):
        return {}
    return {k: v for k, v in record.items()
            if isinstance(v, dict) and isinstance(v.get('at'), (int, float))}


def add(record, item):
    """The record with one outbox item added. Adding it twice changes nothing."""
    record = clean(record)
    at = item.get('finished')
    if item.get('state') != SENT or not at:
        return record
    result = item.get('result') or {}
    if item.get('dest') == KINDLE_EMAIL:
        key, name = KINDLE_EMAIL, 'Kindle'
    else:
        key = result.get('device_id') or item.get('device_id')
        name = result.get('device_name') or (item.get('label') or '').replace(KOREADER, '', 1)
    if not key:
        return record
    old = record.get(key)
    if old and (result.get('duplicate') or old['at'] >= at):
        return record  # nothing new was sent, or it is known already
    record[key] = {'name': name or 'E-reader', 'at': at}
    return record


def renamed(record, devices):
    """The record with the e-readers' names as they are on the account now. An
    e-reader no longer on the account keeps the name it had."""
    names = {d.get('id'): d.get('name') for d in devices or ()}
    return {k: dict(v, name=names.get(k) or v.get('name')) for k, v in clean(record).items()}


def places(record):
    """Where the book was sent, for the toKindle column: 'Kindle, Kobo'. By
    name, so the same places sort together."""
    return ', '.join(sorted({v.get('name') or 'E-reader' for v in clean(record).values()},
                            key=str.casefold))


def last_sent(record):
    """When it was last sent anywhere, in whole seconds; None if never."""
    times = [v['at'] for v in clean(record).values()]
    return int(max(times)) if times else None


def sent_before(records, key):
    """The ids of the books in {book_id: record} already sent to this place."""
    return [i for i, record in records.items() if key and key in clean(record)]


def question(records, key, selected, day):
    """What to ask before sending to the same place again; None if nothing
    was sent there before. selected: how many books the user selected."""
    ids = sent_before(records, key)
    if not ids:
        return None
    entry = clean(records[ids[0]])[key]
    mail = key == KINDLE_EMAIL
    verb = 'emailed' if mail else 'sent'
    where = 'your Kindle' if mail else entry.get('name') or 'your e-reader'
    if len(ids) < selected:
        return 'You already %s %d of these %d books to %s.' % (verb, len(ids), selected, where)
    if selected == 1:
        return 'You %s this book to %s on %s. Send it again?' % (verb, where, day(entry['at']))
    return 'You already %s these %d books to %s. Send them again?' % (verb, selected, where)
