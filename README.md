# Pawread

**Turn a book list into a full set of chapter-by-chapter reading notes.**

Paste a list of titles. Pawread finds each book online, downloads it, verifies
the file is actually the book you asked for, splits it into chapters, and has
an LLM read every chapter and write detailed notes. One Markdown file per
book, with a table of contents and the original quotations kept verbatim.

<!-- Screenshots go in docs/images/. Drop them in and reference them here:

![The web UI](docs/images/ui-library.png)
![A generated note](docs/images/note-sample.png)

-->

## Quick start

```bash
git clone https://github.com/Topaz1618/Pawread.git
cd Pawread
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

brew install poppler tesseract        # text extraction + OCR

cp config/env.example config/env.local   # add your keys
```

Fill in `DASHSCOPE_API_KEY` for the model and `SMARTPROXY_ACCOUNT` /
`SMARTPROXY_PASSWORD` for the proxy. Set `PAWREAD_HOST` and `PAWREAD_PORT`
for the web server.

Then:

```bash
python3 -m pawread.cli --list-file books.txt    # full pipeline
python3 server.py                               # web UI
```

Notes land in `notes/<Title>.md`.

---

## Sign-in

The web UI supports Google sign-in. The header shows a **Login** button when
signed out and the account menu when signed in.

Set these in `config/env.local` (or `config/env.prod`):

| Variable | Meaning |
|---|---|
| `PAWREAD_GOOGLE_CLIENT_ID` | Google OAuth client id. Falls back to `GOOGLE_CLIENT_ID`. |
| `PAWREAD_GOOGLE_CLIENT_SECRET` | Google OAuth client secret. Falls back to `GOOGLE_SECRET`. |
| `PAWREAD_GOOGLE_REDIRECT_URI` | Must match the callback registered in Google Cloud Console. Falls back to `PAWREAD_REDIRECT_URI`. |
| `PAWREAD_COOKIE_SECRET` | Signs the session cookie. **Set a fixed value** — otherwise a restart invalidates every session. |
| `PAWREAD_DATABASE_URL` | MySQL connection URL. Falls back to the `DATABASE_*` variables. |

Local development points at `http://127.0.0.1:8026/user/callback`; production
uses `https://book.codepaw.cloud/user/callback`.

User records live in the `user` table of the `pawread` database — the same
table shape the other codepaw services use. Create it with:

```bash
mysql -h 127.0.0.1 -u root pawread < data/schema.sql
```

The session cookie holds only the user id; the name and avatar are read from
the database on every request.

---

## Usage

```bash
python3 -m pawread.cli --help
```

| Flag | Meaning |
|---|---|
| `--list-file PATH` | Read titles from a file, one per line |
| `--builtin-list` | Use the built-in list in `data/booklist.json` |
| `--only N [N ...]` | Process only these entries |
| `--no-discover` | Skip downloading; read what's already on disk |
| `--no-read` | Stop after download and verification |
| `--max-chapters N` | Read at most N chapters per book |
| `--tier NAME` | `test` / `standard` / `quality` / `max` |

```bash
python3 -m pawread.cli --builtin-list --only 6 --only 12
python3 tools/demo_read.py --book "Thinking in Systems" --chapters 3
```

---

## Sources

| Source | Compliance | Notes |
|---|---|---|
| `archive.org` | open lending | The primary source. Lending-restricted items can't be downloaded. |
| `openlibrary.org` | open lending | Points at Internet Archive scans. |
| `gutenberg.org` | public domain | Public-domain books. |
| `donellameadows.org` | publisher | The author's own scan of *The Limits to Growth*. |
| `scottberkun.com` | publisher | The author's own *Making Things Happen*. |
| `pacounderhill.com` | publisher | The publisher's catalogue. |
| `otexts.com` | publisher | The official *Forecasting: Principles and Practice*. |
| `order.poorcharliesalmanack.com` | publisher | The official order page — not a free download. |
| `books.google.com` | reference | Metadata only, rate-limited. Off by default. |

---

## Requirements

Python 3.9+, `requests`, `tornado` (web UI only), `SQLAlchemy` + `PyMySQL`
(sign-in only), and the poppler tools `pdftotext` / `pdfinfo` / `pdftoppm`
plus `tesseract` for image-scanned PDFs.

---

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The sign-in tests stub Google and the database, so they never touch the real
`pawread` database. The database tests run against a temporary `pawread_test`
database and drop it afterwards; they skip if MySQL is unreachable.

Database tests hard-check the connection target before any setup: only
`pawread_test` on `127.0.0.1` / `localhost` is allowed. A target of `pawread`,
a remote host, or an unknown database fails immediately before any table is
cleared. To specify the test database explicitly:

```bash
PAWREAD_DATABASE_URL='mysql+asyncmy://root:12345678@127.0.0.1/pawread_test?charset=utf8mb4' \
python3 -m pytest tests/test_db.py -v
```

---

## License

MIT — see [`LICENSE`](LICENSE).
