"""Pick which format of a book to send (decision D16, spec section 7).

Pure Python, no Calibre imports.

D16: send the best format the book already has; convert only when KOReader
cannot read it. Order of preference: EPUB, then AZW3/MOBI/FB2. PDF, DjVu and
CBZ/CBR always go as they are and are never converted. Everything else
(DOCX, RTF, TXT, HTML, ...) is converted to EPUB by Calibre. An optional
setting forces "always EPUB" (fixed-layout formats are still sent as-is).
"""

# Formats KOReader reads well, best first.
PREFERRED = ('EPUB', 'AZW3', 'MOBI', 'FB2', 'FBZ')
# Fixed-layout formats: sent as-is, never converted, never used as a source.
AS_IS = ('PDF', 'DJVU', 'DJV', 'CBZ', 'CBR')
# Other comic or fixed-layout containers we never feed to the converter.
NEVER_CONVERT_FROM = frozenset(AS_IS + ('CB7', 'CBC'))

TARGET = 'EPUB'

# Calibre format name -> the lowercase "format" value sent in X-Meta.
SERVER_FORMAT = {
    'EPUB': 'epub',
    'AZW3': 'azw3',
    'MOBI': 'mobi',
    'FB2': 'fb2',
    'FBZ': 'fb2.zip',  # Calibre's name for FB2.ZIP; the server accepts both
    'PDF': 'pdf',
    'DJVU': 'djvu',
    'DJV': 'djvu',
    'CBZ': 'cbz',
    'CBR': 'cbr',
}


class NoUsableFormat(Exception):
    """The book has no format we can send or convert."""

    def __init__(self, available):
        self.available = tuple(sorted(available))
        if self.available:
            msg = 'No format that toKindle can send or convert (has: %s)' % ', '.join(self.available)
        else:
            msg = 'This book has no files'
        Exception.__init__(self, msg)


class Choice(object):
    """What to do with one book.

    fmt: the Calibre format to export (after conversion, if convert is True).
    convert: True when Calibre must first convert the book to EPUB.
    """

    __slots__ = ('fmt', 'convert')

    def __init__(self, fmt, convert=False):
        self.fmt = fmt
        self.convert = convert

    @property
    def server_format(self):
        return SERVER_FORMAT[self.fmt]

    def __eq__(self, other):
        return isinstance(other, Choice) and (self.fmt, self.convert) == (other.fmt, other.convert)

    def __repr__(self):
        return 'Choice(%r, convert=%r)' % (self.fmt, self.convert)


def _normalise(formats):
    out = set()
    for f in formats or ():
        f = (f or '').strip().upper()
        if not f or f.startswith('ORIGINAL_'):
            continue
        out.add(f)
    return out


def choose_format(available, always_epub=False, convertible=None):
    """Return a Choice for a book that has the given formats.

    available: the book's Calibre formats (any case).
    always_epub: the "always convert to EPUB" setting.
    convertible: formats Calibre can convert from (its input formats), or
        None to accept any format that is not fixed-layout.
    Raises NoUsableFormat.
    """
    have = _normalise(available)
    conv = None if convertible is None else _normalise(convertible)

    if TARGET in have:
        return Choice(TARGET)

    sources = sorted(
        f for f in have
        if f not in NEVER_CONVERT_FROM and (conv is None or f in conv)
    )

    if always_epub and sources:
        return Choice(TARGET, convert=True)

    for f in PREFERRED[1:]:
        if f in have:
            return Choice(f)
    for f in AS_IS:
        if f in have:
            return Choice(f)
    if sources:
        return Choice(TARGET, convert=True)
    raise NoUsableFormat(have)


def guard_conversion(choice, available, calibre_input=None):
    """Make sure a conversion never starts from a fixed-layout file (D16).

    Calibre picks the conversion input itself (the book's saved choice, then
    its input_format_order, where PDF comes before TXT). calibre_input is the
    format Calibre would use (from get_input_format_for_book), or None when
    that could not be found out.

    Returns the choice unchanged when the conversion is safe. Otherwise the
    book's best as-is format is sent instead (PDF, DjVu, CBZ, CBR), even with
    "always EPUB". Raises NoUsableFormat if there is none.
    """
    if not choice.convert:
        return choice
    have = _normalise(available)
    as_is = [f for f in AS_IS if f in have]
    src = (calibre_input or '').strip().upper()
    if src and src not in NEVER_CONVERT_FROM:
        return choice
    if not src and not as_is:
        # Unknown input, but nothing fixed-layout to pick from: safe.
        return choice
    if as_is:
        return Choice(as_is[0])
    raise NoUsableFormat(have)
