# Contributing to My Photo Diary

Thank you for taking the time. MPD is maintained by one person, so a clear
report helps more than a long one.

## Reporting a bug

Open an issue with:

- what you did, what you expected, what happened instead
- the version (bottom of every page, or `GET /api/version`)
- how MPD runs (Docker Compose, Synology package, NAS model)
- the relevant lines from the log (`docker compose logs mpd`), **with names,
  addresses and paths removed**

Please never attach photos, `users.json`, `mpd.env` or `mpd-settings.json` —
they contain private data and credentials.

## Security issues

Do not open a public issue. Write to thomas@bgg-mail.de instead; you will get an
answer.

## Code contributions

The whole project is AGPL-3.0; contributions are accepted under the same
license, no separate agreement needed. MPD is maintained by one person in
spare time, so small, well-described changes get merged, large surprises do
not.

1. Open an issue first for anything larger than a small fix, so we can agree on
   the direction before you invest time.
2. Keep one change per pull request, with tests where it makes sense.
3. Run before pushing:

   ```bash
   ruff check --select F,E9 backend/
   pytest -q
   ```

   Optional, once: `git config core.hooksPath tools/git-hooks`. The shipped
   hooks refuse commits that carry private addresses or keys and keep
   `backend/version.txt` current.

4. Follow the style of the surrounding code: plain HTML/CSS/JS without a build
   step in the frontend; business logic in `backend/core/`, HTTP in
   `backend/routers/`. `ARCHITEKTUR.md` explains where things live.
5. Never use native `alert()`, `confirm()` or `prompt()` in the frontend — use
   `window.mpdConfirm()` from `js/mpd-dialog.js`.
6. When you change a JS or CSS file, raise its `?v=N` number in the HTML that
   loads it.

## Languages

Issues and pull requests in English or German are both fine. User-facing text in
the app must exist in both languages (`frontend/js/i18n.js`,
`backend/core/i18n.py`).
