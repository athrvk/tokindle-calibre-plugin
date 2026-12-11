"""Build the upload metadata and headers for POST /v1/inbox (spec section 4.3).

Pure Python, no Calibre imports.

X-Meta is base64url of a UTF-8 JSON object
{title, authors, format, calibreUuid, calibreBookId}. Plain headers cannot
carry Cyrillic or other non-Latin titles, so everything goes in this one
header. Title is capped at 300 characters, authors at 300.

Choices to confirm with the backend (stream A):
- authors is sent as a JSON array of strings; the 300 cap applies to the
  authors joined with " & ";
- base64url is sent without "=" padding (the form Node's "base64url"
  encoder produces);
- X-Sha256 is lowercase hex.
"""

import base64
import hashlib
import json

TITLE_MAX = 300
AUTHORS_MAX = 300
AUTHOR_JOINER = ' & '
HASH_CHUNK = 1024 * 1024


def _clip(text, limit):
    text = (text or '').strip()
    return text[:limit]


def cap_authors(authors, limit=AUTHORS_MAX):
    """Keep whole authors while " & ".join(authors) fits in the limit.

    If even the first author is too long, it is cut to the limit.
    """
    if authors is None:
        return []
    if isinstance(authors, str):
        authors = [authors]
    out = []
    used = 0
    for a in authors:
        a = (a or '').strip()
        if not a:
            continue
        extra = len(a) + (len(AUTHOR_JOINER) if out else 0)
        if used + extra > limit:
            if not out:
                out.append(a[:limit])
            break
        out.append(a)
        used += extra
    return out


def build_meta(title, authors, fmt, calibre_uuid=None, calibre_book_id=None):
    meta = {
        'title': _clip(title, TITLE_MAX),
        'authors': cap_authors(authors),
        'format': (fmt or '').lower(),
        'calibreUuid': calibre_uuid or None,
        'calibreBookId': int(calibre_book_id) if calibre_book_id is not None else None,
    }
    return meta


def encode_meta(meta):
    raw = json.dumps(meta, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def decode_meta(value):
    """Inverse of encode_meta (used by tests); accepts padded or unpadded."""
    value = value.strip()
    value += '=' * (-len(value) % 4)
    return json.loads(base64.urlsafe_b64decode(value.encode('ascii')).decode('utf-8'))


def sha256_file(path, abort=None, chunk_size=HASH_CHUNK):
    """Lowercase hex sha256 of a file. Stops early if abort is set."""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            if abort is not None and abort.is_set():
                raise InterruptedError('aborted')
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_session_headers(size, sha256_hex, meta_b64, device_id=None, force_resend=False):
    """Headers for POST /v1/uploads (contract "Wave 2"), without
    Authorization and User-Agent, which the API client adds itself.

    force_resend: X-Force-Resend: 1 (D25), for a book the e-reader already
    fetched in the last 24 h that the user chose to send again.
    """
    headers = {
        'X-Upload-Length': str(int(size)),
        'X-Upload-Sha256': sha256_hex.lower(),
        'X-Meta': meta_b64,
    }
    if device_id:
        headers['X-Device-Id'] = str(device_id)
    if force_resend:
        headers['X-Force-Resend'] = '1'
    return headers
