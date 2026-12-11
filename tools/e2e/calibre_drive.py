"""Drive the Calibre plugin's real client + upload code against the local
e2e server. LOCAL ONLY: never point it at a real account.
Usage: python -I calibre_drive.py <plugin repo> <work dir>
<work dir> must hold session.txt (the harness web-session cookie value) and
is where the 40 MB test book is written (deleted at the end).
Env: E2E_BASE (default http://127.0.0.1:3000), E2E_ORIGIN (default http://localhost:3001)."""
import hashlib, json, os, sys, threading, time, zipfile, urllib.request, urllib.error

repo, work = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo)
from tokindle.client import ApiClient, ApiError, Aborted
from tokindle.upload import upload_book
from tokindle import meta as M

BASE = os.environ.get('E2E_BASE', 'http://127.0.0.1:3000')
ORIGIN = os.environ.get('E2E_ORIGIN', 'http://localhost:3001')
COOKIE = 'tk_session=' + open(os.path.join(work, 'session.txt')).read().strip()
ok = True


def check(name, cond, extra=''):
    global ok
    ok = ok and bool(cond)
    print(('PASS ' if cond else 'FAIL ') + name + (('  ' + str(extra)) if extra else ''))


def http(method, path, body=None, headers=None):
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h['Content-Type'] = 'application/json'
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, raw, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def approve(user_code):
    web = {'Cookie': COOKIE, 'Origin': ORIGIN}
    s, _, _ = http('POST', '/v1/pair/approve', {'user_code': user_code, 'decision': 'approve'}, web)
    return s


# 1. KOReader device (raw HTTP, as the Lua plugin would).
s, raw, _ = http('POST', '/v1/pair/start', {'purpose': 'device', 'name': 'e2e kindle', 'model': 'kindle'})
d = json.loads(raw)
check('device pair start', s == 200)
check('device approve', approve(d['user_code']) == 200)
s, raw, _ = http('POST', '/v1/pair/poll', {'device_code': d['device_code']})
dev_token = json.loads(raw)['token']
check('device poll -> token', s == 200)
DEV = {'Authorization': 'Bearer ' + dev_token}

# 2. Calibre pairs through the plugin's own client.
client = ApiClient(BASE, allow_loopback_http=True)
ps = client.pair_start('e2e laptop', 'calibre 8')
check('calibre pair_start', ps.user_code)
before = client.pair_poll(ps.device_code)
check('poll before approval = pending', before.state == 'authorization_pending', before.state)
check('calibre approve', approve(ps.user_code) == 200)
for _ in range(5):
    time.sleep(ps.interval)
    pr = client.pair_poll(ps.device_code)
    if pr.state != 'slow_down':
        break
check('calibre poll -> approved', pr.token, pr.state)
client.token = pr.token
devs = client.list_devices()
check('list_devices sees the kindle', 'e2e kindle' in json.dumps(devs, default=str), devs)

# 3. A ~40 MB EPUB (5 pieces of 8 MiB).
book = os.path.join(work, 'big.epub')
with zipfile.ZipFile(book, 'w') as z:
    z.writestr(zipfile.ZipInfo('mimetype'), 'application/epub+zip')
    z.writestr('META-INF/container.xml',
               '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
               '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    z.writestr('OEBPS/content.opf', '<package/>')
    z.writestr('OEBPS/filler.bin', os.urandom(40 * 1024 * 1024), compress_type=zipfile.ZIP_STORED)
size = os.path.getsize(book)
sha = M.sha256_file(book)
meta = M.encode_meta(M.build_meta('Big Test Book', ['Tester'], 'epub', calibre_uuid='e2e-uuid-1', calibre_book_id=7))
headers = M.build_session_headers(size, sha, meta)

# 4. Start, stop after the first piece (like the user pressing Stop).
abort = threading.Event()
seen = []
sessions = []


def prog(done, status=None):
    if done is not None:
        seen.append(done)
        if done >= 8 * 1024 * 1024:
            abort.set()


try:
    upload_book(client, book, size, headers, progress=prog, abort=abort, on_session=sessions.append)
    check('stop mid-upload raises Aborted', False)
except Aborted:
    check('stop mid-upload raises Aborted', True, 'at %d of %d bytes' % (seen[-1], size))
check('got a session id', sessions, sessions)
hs, _, hh = http('HEAD', '/v1/uploads/' + sessions[0], headers={'Authorization': 'Bearer ' + pr.token})
srv_off = int(hh.get('Upload-Offset', -1))
check('server kept the session (HEAD 204)', hs == 204, 'offset %s' % srv_off)

# 5. Resume: must not start from zero.
seen2 = []
t = time.time()
res = upload_book(client, book, size, headers, progress=lambda d_, s_=None: d_ is not None and seen2.append(d_),
                  resumed=True)
check('resume continued from the saved offset', seen2 and min(seen2) >= srv_off > 0, 'first %s' % (seen2[:1],))
check('upload finished with an item', res.item_id and not res.duplicate, res.to_dict())
print('     resumed part took %.1f s' % (time.time() - t))

# 6. KOReader side: list, download, check hash, ack.
s, raw, _ = http('GET', '/v1/inbox', headers=DEV)
items = json.loads(raw)['items']
check('kindle sees the book', s == 200 and items and items[0]['id'] == res.item_id, [i['title'] for i in items])
s, body, _ = http('GET', '/v1/inbox/%s/file' % res.item_id, headers=DEV)
check('download sha256 matches', hashlib.sha256(body).hexdigest() == sha)
s, _, _ = http('POST', '/v1/inbox/%s/ack' % res.item_id, headers=DEV)
check('ack', s == 200)

# 7. Same book again: "already downloaded"; then "Send again anyway".
res2 = upload_book(client, book, size, headers)
check('resend = duplicate, delivered', res2.duplicate and res2.state == 'delivered', res2.to_dict())
res3 = upload_book(client, book, size, M.build_session_headers(size, sha, meta, force_resend=True))
check('Send again anyway = new item', res3.item_id and not res3.duplicate and res3.item_id != res.item_id, res3.to_dict())
s, raw, _ = http('GET', '/v1/inbox', headers=DEV)
check('kindle sees the resend', s == 200 and json.loads(raw)['items'][0]['id'] == res3.item_id)

# 8. Calibre disconnects: its token stops working.
client.revoke_token()
try:
    client.list_devices()
    check('revoked token refused', False)
except ApiError as e:
    check('revoked token refused', e.status == 401 and e.code == 'token_revoked', (e.status, e.code))

print('ALL PASS' if ok else 'SOME FAILED')
os.remove(book)
