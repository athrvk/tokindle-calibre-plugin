# toKindle (Send to KOReader) (Calibre plugin)

Send books from your Calibre library to your e-reader over the internet, with no cable and no shared Wi-Fi. Two ways:

- **To KOReader** (on a Kindle, Kobo, PocketBook or Android): the book goes to the **toKindle Inbox** in KOReader and waits on toKindle until the e-reader is awake and online. Product page: https://tokindle.in/koreader
- **To a Kindle by email**, no KOReader needed: toKindle emails the book to your Kindle's `@kindle.com` address, and Amazon delivers it. See "Send to Kindle email" below. Product page: https://tokindle.in/kindle

Not affiliated with Amazon or the KOReader project.

Source: https://github.com/athrvk/tokindle-calibre-plugin. Licence: GPL-3.0-or-later (full text in `LICENSE`, copyright notice in `NOTICE`).

## What you need

- **A free toKindle account** at https://tokindle.in.
- Calibre 6 or newer.
- **For KOReader:** the toKindle Inbox plugin for KOReader,
  [tokindle.koplugin](https://github.com/athrvk/tokindle.koplugin), installed in
  KOReader on your e-reader and paired with the same account.
- **For a Kindle by email:** your Kindle's `@kindle.com` address, and toKindle added to your Approved Senders on Amazon (see "Send to Kindle email").

Install this plugin and connect it to your account (below).

## Install

1. Download `tokindle-calibre-<version>.zip` (or build it, below).
2. In Calibre: **Preferences > Plugins > Load plugin from file**, pick the zip, accept the warning.
3. Calibre may ask where to show the plugin. Either answer is fine: on its first start, toKindle adds itself to the main toolbar (right after **View**) and to the right-click menu of the book list (next to **Send to device**) by itself. It does this only once. If you remove it from either place later (**Preferences > Toolbars & menus**), it stays removed.
4. Restart Calibre.

## Connect

1. Click the arrow next to the **toKindle** toolbar button, then **Connect to toKindle...** (or open the plugin's settings and click **Connect...**).
2. Your browser opens tokindle.in. Sign in if asked, check that the page shows the same 6-digit code as Calibre, and click **Approve**.
3. Calibre picks up the connection by itself. If the browser does not open, go to https://tokindle.in/connect and type the code. The code is valid for 10 minutes.

The connection is a revocable token (a secret key) stored in Calibre's settings folder (`plugins/tokindle.json`). It replaces itself about once a month, see "Privacy and security". **Disconnect** forgets it on this computer and asks toKindle to revoke it. If this computer was offline at the time, remove it at https://tokindle.in/app/devices.

## Send

- Select books, then click the button: they go to your default device.
- Or use the arrow menu: **Send to > KOReader: <device>**. The device list comes from your account and is refreshed now and then (or with **Refresh device list**).
- Or **Send to > Kindle (email)**: toKindle emails the book to your @kindle.com address. No mail setup on your computer, and no KOReader device needed. See "Send to Kindle email" below.

Sending is safe to leave alone:

- Every book you send goes into the **toKindle outbox**, saved in Calibre's settings folder (`plugins/tokindle-outbox/outbox.json`). It survives closing Calibre, sleep and going offline, and continues by itself: on Calibre start, every few seconds while something waits, and when the network comes back.
- Books go one at a time, in 8 MiB pieces. A broken connection or a restart continues from where it stopped; nothing is sent twice.
- While a book uploads, Calibre's **Jobs** panel shows its progress, for example `Sending 'Dune' to KOReader: Kobo: 42% (40 of 95 MB), 1.8 MB/s, 30 s left`. Its **Stop** button cancels that book.
- Short waits (a busy server, a dropped connection) are retried inside the job. If it takes longer, the job ends with "waiting ... will continue automatically" and the book stays in the outbox.
- Problems that another try cannot fix (daily limit reached, too large, unsupported, removed device, disconnected, a certificate error from a wrong date and time) fail the book with a clear message. If the server does not offer KOReader delivery yet (HTTP 404), you get one message, and the books wait and are tried again every hour. When all books of one click are done, you get one message.
- **Outbox...** in the toolbar menu lists waiting, sending, sent and failed books, with **Retry**, **Send again anyway**, **Cancel sending** and **Clear finished** (sent, failed and cancelled books; waiting ones stay).
- A book that is still waiting on the e-reader, or that the e-reader already downloaded in the last 24 hours, is not sent twice; the message says which. For a downloaded one you can choose **Send again anyway** (in the message at the end of the send, or in the outbox). That counts as a new send.
- If the server refuses a book only at the very end (daily limit, full inbox, paused device), it keeps the uploaded bytes for a day: **Retry** then finishes it without uploading it again.
- The outbox keeps a temporary copy of a book until it is sent (at most about 1 GB in all) and removes it afterwards. The copies are in Calibre's cache folder (`tokindle-outbox`; on Windows under Local AppData, so they are not synced with your roaming profile). A copy that goes missing is exported again.
- A book that is not sent after 7 days of trying stops trying; **Retry** starts it again. Only time while Calibre is open and connected counts, so books wait safely while Calibre is closed.

Which file is sent:

- the best format the book already has: EPUB, then AZW3, MOBI, FB2;
- PDF, DjVu, CBZ and CBR are sent as they are and never converted;
- anything else (DOCX, RTF, TXT, HTML, ...) is converted to EPUB first. Like Calibre's own "Send to device", **the converted EPUB is added to your library**;
- the setting **Always convert to EPUB** converts AZW3, MOBI and FB2 too.

Before sending, the plugin writes the book's Calibre metadata (title, authors, cover, Calibre UUID) into a temporary copy of the file, the same way Calibre does when it sends to a device. Your library file is not changed. The UUID lets Calibre show the book as "on device" when the e-reader connects.

## Send to Kindle email

- The first time, the plugin takes the Kindle email saved on your toKindle account. If there is none, it asks for it ("Your Kindle email"). You can change it in the plugin's settings (**Kindle email**). Only `@kindle.com` addresses work. Find yours on Amazon: Manage Your Content and Devices > Preferences > Personal Document Settings.
- Add `toKindle@icloud.com` to your Approved Senders on Amazon, or your Kindle won't get books.
- EPUB and PDF are sent as they are; anything else is converted to EPUB first (and, as above, the EPUB is added to your library). DjVu and comics cannot be emailed.
- Free: EPUB or PDF up to 3 MB, inside the 2 sends a day shared with every other send. Premium: up to 10 MB, no daily limit. The size is checked before anything is uploaded.
- "Emailed" means toKindle accepted the book and queued the mail. Amazon then delivers it, usually within a few minutes; if Amazon refuses it, toKindle never hears about it.
- It goes through the same outbox as e-reader sends: it waits while offline, survives a restart, and a retry never mails the same book twice.
- **Kindle (email)** can be the default destination (settings, **Default device**); the button then reads "Send to Kindle (email)".

Limits for KOReader delivery are set by your toKindle plan (free: 2 sends a day, 20 MB per file; premium: 95 MB per file). DRM-protected books are refused; toKindle never removes DRM.

## Settings

- **Default device**: where the button sends. "Account default" uses the default set on tokindle.in. **Kindle (email)** sends by email, whatever the account's default e-reader is.
- **Kindle email**: your @kindle.com address for Send to Kindle email. Kept on this computer.
- **Always convert to EPUB**.
- **Tell me when a newer version of this plugin is available** (advanced, on). The plugin asks GitHub once a day and shows one message for each new version. It never installs anything by itself.
- **Server address** (advanced): locked. Leave it as it is unless toKindle support asks you to change it. **Change...** shows a warning first, saving another address asks again, and **Use default** puts it back. It must start with `https://`. Changing it disconnects this computer.

## Privacy and security

- All traffic is HTTPS with certificate checks on. The plugin never falls back to an unchecked connection.
- Calibre's proxy settings are used.
- The daily look for a newer version goes to GitHub (`api.github.com`). It sends the plugin's and Calibre's version, and nothing about your account, your computer's name or your books. You can turn it off in the settings.
- The token is never written to logs. Neither is your Kindle email address; it is kept in the plugin's settings file and sent only to toKindle, with the book.
- The token replaces itself about once a month while you use the plugin, when the toKindle server asks for it. You notice nothing. The old token stops working a day after the new one is first used, so an old copy of your settings file is of little use to anyone. The new token is used only after the plugin has checked that it was saved, so a lost connection or a full disk does not disconnect you.
- If an old token is used again later, toKindle cannot tell you from a thief. It stops the connection and tells you by email. This can also happen when you restore an old backup of Calibre's settings, or use the same settings on a second computer. In that case click **Connect again...** in the plugin's settings. Connect each computer by itself instead of copying the settings.
- A connection that is not used for a year ends, and you need to connect again.

## The toKindle and Last sent columns

Your book list gets two columns: **toKindle** shows where you sent each book with this plugin (`Kindle, Kobo`), and **Last sent** shows when. Click a header to sort by it.

- They are added once to each library, the first time you open it while connected, and show up within a few seconds (Calibre reopens the library for it once). If you delete a column, it stays deleted.
- They mean the book left Calibre, not that it is on the device. Books sent from other computers or apps are not shown. Books you sent in the last 30 days are filled in at the start, unless you cleared them from the outbox.
- E-readers appear under the name they have on tokindle.in. Kindle email is always "Kindle".
- For a book sent to several places, Last sent is the latest date.
- To find books, search for `#tokindle:false` (not sent yet), `#tokindle:kobo` or `#tokindle_sent:thismonth`.
- Sending a book to the same place again asks first, and for several books you can send only the new ones. Turn the question off in the settings.
- The record stays in your Calibre library. It is not written into the copy that is sent.

## Development

Pure-Python logic (no Calibre imports) lives in `tokindle/`: `formats.py`, `filename.py`, `meta.py`, `client.py`, `upload.py` (upload sessions), `kindlemail.py` (Send to Kindle email), `retry.py` (what to retry), `rotation.py` (the token replacing itself), `update.py` (is there a newer version), `outbox.py` (the persistent queue), `sender.py` (one outbox item), `pairing.py`, `messages.py`, `devices.py`, `sentlog.py` (what was sent where). Calibre glue: `__init__.py`, `action.py`, `config.py`, `outbox_window.py`, `sentcolumn.py` (the columns).

```sh
python -m unittest discover -s tests     # unit tests, plain Python 3.8+
python -m py_compile tokindle/*.py build.py tests/*.py
python build.py                          # writes dist/tokindle-calibre-<version>.zip
```

`tests/data/filename_cases.json` holds the "Author - Title.ext" cases shared with the toKindle server and the KOReader plugin.

Manual checks before a release: `TESTING.md`.

## What's new

- **0.3.1:** a new Last sent column, so you can sort by date or by device, and the columns show up without an extra restart of Calibre.
- **0.3.0:** a toKindle column shows which books you sent, where and when, and sending a book to the same place again asks first.
- **0.2.0:** send to your Kindle by email, no KOReader needed (see "Send to Kindle email").
- **0.1.7:** new toKindle icon.
- **0.1.6:** the outbox can be cleared of failed books too.
- **0.1.5:** no more desktop notifications; messages stay in Calibre.
- **0.1.4:** the button follows the default e-reader set on tokindle.in, and the plugin says when a newer version is available.
- **0.1.3:** the connection's token replaces itself about once a month.
- **0.1.2:** the plugin can be listed in Calibre's plugin index (no change in behaviour).
- **0.1.1:** the toolbar button goes right after View.
- **0.1.0:** first release.

