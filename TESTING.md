# Manual checks before a release

The unit tests (see "Development" in `README.md`) cover the logic. These checks need a real Calibre and a real toKindle account.

## Sending

- Connect through the browser.
- Send EPUB, PDF, AZW3, CBZ and DOCX (converted) books.
- Send a book with a Russian title.
- Send a DRM sample: it must be refused.
- Send an oversize file: it must be refused.
- Send a book whose conversion fails.
- Check the book shows "on device" in Calibre's wireless device view.

## Outbox

- Press **Stop** in the Jobs panel during an upload, during a "retrying in 20 s" wait, and during the export of a large book. Each time, the book must show as cancelled in the outbox and the next book must start.
- Close Calibre during an upload and reopen it: the upload continues.
- Pull the network cable during an upload: it waits, then continues.
- Use a server with KOReader delivery off: one message, and the books wait.

## The toKindle column

- Open a library while connected: within a few seconds the column shows right after Authors, without a restart, and lists the books already sent. During a send or a search it waits until that is over.
- Send a book: the column fills in without a restart.
- Send the same book to the same place: it asks first. With a new book selected too, "Send only the new ones" sends just that one.
- Delete the column and restart: it stays deleted, and sending still works.
