"""Build the "Authors - Title.ext" file name (spec section 7).

Pure Python, no Calibre imports. The server (services/inbox/filename.mjs),
the KOReader plugin and this file share one set of rules and cases:
tests/data/filename_cases.json is a byte-for-byte copy of the KOReader
plugin's spec/filename_cases.json. A character is one Unicode code point.

Rules (numbered as in the case file):
1. Invalid UTF-8 bytes are dropped (bytes input only; str is already text).
2. Tab, LF, VT, FF and CR become a space. Every other control character
   (U+0000-U+001F, U+007F-U+009F) is removed.
3. The characters \\ / : * ? " < > | are removed.
4. Runs of spaces become one space.
5. Each part (authors, title) on its own: runs of two or more dots become
   one dot, then leading and trailing dots and spaces are stripped.
6. Authors: a list is joined with " & " (each cleaned first, empty ones
   skipped); a plain string is one author. Non-empty parts are joined as
   "Authors - Title".
7. The whole name, extension included, is capped at 120 characters; the
   cut is made in the base only, then trailing dots and spaces are
   stripped again.
8. An empty base becomes "Book".
9. The extension comes from an allowlist: epub, pdf, azw3, azw, mobi, fb2,
   fb2.zip (also fbz), djvu (also djv), cbz, cbr; case-insensitive, a
   leading dot is ignored. Anything else is refused (None).
"""

import re

MAX_LENGTH = 120
FALLBACK_BASE = 'Book'
AUTHOR_JOINER = ' & '

FORMATS = {
    'epub': 'epub',
    'pdf': 'pdf',
    'azw3': 'azw3',
    'azw': 'azw',
    'mobi': 'mobi',
    'fb2': 'fb2',
    'fb2.zip': 'fb2.zip',
    'fbz': 'fb2.zip',
    'djvu': 'djvu',
    'djv': 'djvu',
    'cbz': 'cbz',
    'cbr': 'cbr',
}

_WS_CONTROLS = re.compile('[\t\n\x0b\x0c\r]')
_CONTROLS = re.compile('[\x00-\x1f\x7f-\x9f]')
_FORBIDDEN = re.compile(r'[\\/:*?"<>|]')
_SPACE_RUNS = re.compile(' {2,}')
_DOT_RUNS = re.compile(r'\.{2,}')
_EDGES = re.compile(r'^[. ]+|[. ]+$')
_TRAILING = re.compile(r'[. ]+$')


def _text(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'ignore')  # rule 1
    return value if isinstance(value, str) else None


def canonical_format(fmt):
    """The canonical extension for a format, or None if it is not accepted."""
    fmt = _text(fmt)
    if fmt is None:
        return None
    key = fmt.strip().lower()
    if key.startswith('.'):
        key = key[1:]
    return FORMATS.get(key)


def clean_text(value):
    """Rules 2-4."""
    value = _WS_CONTROLS.sub(' ', value)
    value = _CONTROLS.sub('', value)
    value = _FORBIDDEN.sub('', value)
    return _SPACE_RUNS.sub(' ', value)


def clean_part(value):
    """Rule 5, for one part (one author, or the title)."""
    return _EDGES.sub('', _DOT_RUNS.sub('.', clean_text(value)))


def join_authors(authors):
    """Rule 6, the authors part."""
    if isinstance(authors, (str, bytes)):
        authors = [authors]
    elif not isinstance(authors, (list, tuple)):
        return ''
    parts = []
    for a in authors:
        a = _text(a)
        if a is None:
            continue
        a = clean_part(a)
        if a:
            parts.append(a)
    return AUTHOR_JOINER.join(parts)


def build_filename(title, authors, fmt, max_length=MAX_LENGTH):
    """Return "Authors - Title.ext", or None when the format is not accepted."""
    ext = canonical_format(fmt)
    if not ext:
        return None
    author_part = join_authors(authors)
    title = _text(title)
    title_part = clean_part(title) if title is not None else ''
    base = ' - '.join(p for p in (author_part, title_part) if p)
    room = max_length - len('.' + ext)
    if len(base) > room:
        base = _TRAILING.sub('', base[:room])
    return '%s.%s' % (base or FALLBACK_BASE, ext)
