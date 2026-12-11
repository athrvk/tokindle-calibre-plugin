"""Pair Calibre (plugin code) and send three books for the emulator pull test.
LOCAL ONLY. Usage: python -I calibre_send3.py <plugin repo> <work dir> <metamorphosis.epub>
<work dir> must hold session.txt; sent_shas.json is written there.
Env: E2E_BASE (default http://127.0.0.1:3000), E2E_ORIGIN (default http://localhost:3001)."""
import json, os, sys, time, zipfile, urllib.request

sys.stdout.reconfigure(encoding="utf-8")
repo, work, kafka = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, repo)
from tokindle.client import ApiClient
from tokindle.upload import upload_book
from tokindle import meta as M

BASE = os.environ.get('E2E_BASE', 'http://127.0.0.1:3000')
COOKIE = 'tk_session=' + open(os.path.join(work, 'session.txt')).read().strip()

client = ApiClient(BASE, allow_loopback_http=True)
ps = client.pair_start('e2e laptop', 'calibre 8')
req = urllib.request.Request(BASE + '/v1/pair/approve', method='POST',
                             data=json.dumps({'user_code': ps.user_code, 'decision': 'approve'}).encode(),
                             headers={'Cookie': COOKIE, 'Origin': os.environ.get('E2E_ORIGIN', 'http://localhost:3001'),
                                      'Content-Type': 'application/json'})
urllib.request.urlopen(req).read()
for _ in range(5):
    time.sleep(ps.interval)
    pr = client.pair_poll(ps.device_code)
    if pr.token:
        break
client.token = pr.token
print('calibre paired; devices:', client.list_devices())


def epub(path, filler_mb, title):
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr(zipfile.ZipInfo('mimetype'), 'application/epub+zip')
        z.writestr('META-INF/container.xml',
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr('OEBPS/content.opf', '<package><metadata><title>%s</title></metadata></package>' % title)
        z.writestr('OEBPS/filler.bin', os.urandom(int(filler_mb * 1024 * 1024)), compress_type=zipfile.ZIP_STORED)


ru = os.path.join(work, 'ru.epub')
big = os.path.join(work, 'big.epub')
epub(ru, 0.1, 'Война и мир')
epub(big, 40, 'Big Test Book')
books = [
    (kafka, 'Metamorphosis', ['Franz Kafka'], 'uuid-kafka', 1),
    (ru, 'Война и мир', ['Лев Толстой'], 'uuid-ru', 2),
    (big, 'Big Test Book', ['Tester'], 'uuid-big', 3),
]
shas = {}
for path, title, authors, uuid, bid in books:
    size = os.path.getsize(path)
    sha = M.sha256_file(path)
    shas[title] = sha
    h = M.build_session_headers(size, sha, M.encode_meta(M.build_meta(title, authors, 'epub', uuid, bid)))
    r = upload_book(client, path, size, h)
    print('sent %-14s %9d bytes -> item %s dup=%s' % (title, size, r.item_id, r.duplicate))
json.dump(shas, open(os.path.join(work, 'sent_shas.json'), 'w', encoding='utf-8'), ensure_ascii=False)
os.remove(ru)
os.remove(big)
