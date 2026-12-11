# Local end-to-end scripts (preserved from the 2026-12-11 test session)

Local only. These drive the plugin's real Python code (`tokindle.client`, `tokindle.upload`, `tokindle.meta`) against a **local test server**. They are not part of the plugin zip and are not run by the unit tests. Never point them at a real account or the real server.

They need the local harness from the toKindle monorepo (in-memory Mongo plus the real server on 127.0.0.1:3000, and a seeded web session). The plan was to keep it at `backend/scripts/e2e/harness.mjs` in the monorepo worktree (unverified: check that it is there, and read it for how to start it).

Both scripts expect a work folder that holds `session.txt`: the value of the harness's `tk_session` cookie. That file is a login secret. Keep it out of git and never copy it into this repo.

## Scripts

- `calibre_drive.py <plugin repo> <work dir>`
  - Run with `python -I`. Prints PASS or FAIL per check and ends with ALL PASS or SOME FAILED.
  - Checks: pair a fake KOReader device; pair Calibre through the plugin's own client (pending, slow_down, approved); list devices; upload a 40 MB EPUB in 8 MiB pieces; Stop after piece 1 (the server keeps the session); resume from the saved offset; the device lists, downloads (sha256 matches) and acks the book; resend gives "duplicate, delivered"; "Send again anyway" (`X-Force-Resend`) makes a new item; Disconnect revokes the token (then 401 `token_revoked`).
  - Writes `big.epub` (40 MB) into the work dir and deletes it at the end.
- `calibre_send3.py <plugin repo> <work dir> <metamorphosis.epub>`
  - Run with `python -I`. Pairs Calibre and sends three books: the given EPUB, a Russian-titled book and a 40 MB book. It is the setup for the KOReader emulator pull test.
  - Writes `sent_shas.json` (book titles and sha256) into the work dir, and deletes its two temporary EPUBs.

## Settings

- `E2E_BASE`: server address. Default `http://127.0.0.1:3000`. Plain http works only because the scripts opt in to loopback http.
- `E2E_ORIGIN`: the web Origin header for the approve call. Default `http://localhost:3001` (the website dev server that proxies /v1).

## Cleaned before saving

The originals had no secrets in them. Only the two addresses above were made settable, and the usage lines were extended. Real keys, logs, session values and mail files from the session were not copied.
