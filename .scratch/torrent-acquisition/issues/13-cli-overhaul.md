# 13 — CLI overhaul and configuration

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/16
Type: task
Blocked by: 03, 04, 05, 06, 07, 08, 09, 10, 11, 12

## Why

The current CLI is a streaming client: it requires Qobuz credentials before it
will parse a URL, exposes `--source` and `--tidal`, and prints streaming
fallbacks. The torrent tool needs a different configuration surface (indexer,
qBittorrent, quality policy), a dry-run for inspecting release choices, and
reporting that names the indexer and the actual imported quality.

## Scope

- Rewrite `cli.main` around `intake.collect` + `torrent` orchestration.
- Remove:
  - `--source {best,qobuz,tidal,deezer}`;
  - `--tidal`;
  - Qobuz token/email/password startup and login prompts;
  - the "platform lacks credentials" note.
- Keep:
  - `--dir`, `--db`, `--dir-template`, `--file-template`;
  - `--quality {cd,hires96,hires}` (default `hires`);
  - `--allow-lossy`, `--limit`, `--no-lyrics`, `--verbose`;
  - no-URL resume.
- Add:
  - `--allow-better` — permit a release above the quality ceiling and say so;
  - `--min-seeders` (default 1);
  - `--keep-torrents` — leave torrents seeding after import (default: remove
    torrent + data);
  - `--dry-run` — resolve URLs, search, select and print the chosen release /
    rejection reasons per acquisition; add nothing to qBittorrent and write no
    media;
  - `--max-parallel` (default 1).
- Environment configuration:
  - `TORRENT_INDEXER_URL`, `TORRENT_INDEXER_API_KEY`,
    `TORRENT_INDEXER_CATEGORIES`, `TORRENT_INDEXER_TIMEOUT`;
  - `QBITTORRENT_URL`, `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD`,
    `QBITTORRENT_API_KEY`, `QBITTORRENT_CATEGORY`, `QBITTORRENT_SAVE_PATH`;
  - `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` (optional).
  - Flags may override environment values for the two services.
- Startup validation:
  - missing indexer URL/key → exit 2 with the exact variable/flag names;
  - missing qBittorrent config → exit 2, except `--dry-run`;
  - credentials are tested once (indexer capabilities / qBittorrent login) and
    a clear error is printed.
- Progress output:
  - `queued N track(s) from <platform> <kind>`;
  - per acquisition: `searching: Artist - Album`;
  - `selected: <release title> (FLAC 24/96, 42 seeders, from <indexer>)`;
  - `downloading: 42% (1.2 MB/s)`;
  - `done: Artist - Title (24/96, from <indexer>)` and fallback notes;
  - `unmatched: Artist - Title (<taxonomy reason>)`;
  - `skipped: ...` for already-complete rows;
  - a final summary with counts.
- `--verbose` adds each rejected candidate and its reason; secrets redacted.
- Exit codes: 0 all requested work complete; 1 any failed/unmatched; 2 config
  or argument error.
- Update help text and parser description (no "Qobuz subscription").
- Tests:
  - argument parsing and env precedence;
  - missing config exits 2;
  - `--dry-run` adds no torrent and writes no files;
  - reported reasons/taxonomy;
  - no Qobuz environment variable is read;
  - existing non-torrent tests replaced/updated.

## Acceptance criteria

- [ ] `qobuz-downloader <URL>` works with only indexer + qBittorrent config.
- [ ] No Qobuz/Tidal/Deezer credential variable is required or read.
- [ ] `--dry-run` prints the selected release and every rejection reason
      without touching qBittorrent.
- [ ] `--quality cd` never downloads 24/96 unless `--allow-better` is passed,
      and the output says which happened.
- [ ] `--allow-lossy` is the only way an MP3 is selected.
- [ ] `--limit` leaves the remaining tracks pending for a re-run.
- [ ] Missing config fails before any URL is fetched and names the variable.
- [ ] `--keep-torrents` leaves the torrent in qBittorrent; the default removes
      it and its data after import.
- [ ] Secrets never appear in stdout/stderr, including `--verbose`.
- [ ] `--help` describes torrents, not subscriptions.

## Notes

- The package/command name stays `qobuz-downloader` for this effort; the alias
  and naming decision are ticket 15.
- Keep the existing stdout/stderr split: summaries on stdout, progress and
  warnings on stderr.
- Do not build a config file in this ticket; environment + flags mirror the
  existing style and the TUI owns persisted settings.
