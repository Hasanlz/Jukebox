# 15 — Docs, ADR, and streaming decommission

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/18
Type: task
Blocked by: 13, 14

## Why

Once the torrent path works, leaving the streaming engine, its credentials, its
dependencies and its documentation in place is worse than deleting it: users
will configure Qobuz accounts that do nothing, and maintainers will keep two
download models. This ticket makes "torrents only" true in code, packaging and
documentation.

## Scope

- Delete the streaming path:
  - `engine/`, `source/`, `collect.py`, `match/_catalog.py`;
  - `Qobuz.stream`/`qualities`/login/device-secret code that intake no longer
    needs;
  - Tidal device login, playback endpoint and token cache;
  - Deezer ARL, gw-light, stream URL and Blowfish decryption.
  - Keep metadata clients and shared text helpers (moved in tickets 02/09).
- Dependencies:
  - remove `pycryptodome` and any package that existed only for streaming;
  - add archive support as an optional extra (`rarfile`, `py7zr`) rather than a
    mandatory native dependency;
  - keep `httpx`, `mutagen`, and the Spotify enrichment path chosen in
    ticket 03;
  - bump the project version.
- Remove dead tests for streaming and replace them with the new suites; the
  full suite must pass without Qobuz/Tidal/Deezer credentials.
- Rewrite `README.md`:
  - requirements: qBittorrent + Torznab (Prowlarr/Jackett); no music
    subscription;
  - URL table: Spotify/Qobuz/Deezer/Tidal × track/album/artist/playlist;
  - quality policy and `--allow-lossy`/`--allow-better`;
  - queue/resume, `--dry-run`, archive caveat;
  - legal disclaimer for torrent use and copyright;
  - migration note for an existing queue database.
- Update `CONTEXT.md`:
  - Metadata platform, Wanted occurrence, Acquisition, Release, Indexer,
    Import, Seed, Torrent client;
  - retire the streaming "Source"/"Fallback"/"Preferred Quality" definitions or
    redefine them for torrents.
- Add `docs/adr/0003-torrent-acquisition-backend.md` recording:
  - torrents only, qBittorrent, Torznab, metadata-only platforms;
  - why no built-in client/scrapers;
  - the naming decision: keep the Python package and repo slug, add a
    `music-downloader` console-script alias and document that
    `qobuz-downloader` remains as a compatibility command.
- Update the terminal UI docs and `bootstrap.sh`/`bootstrap.ps1`/`wizard.py`:
  - stop asking for Qobuz email/password/token;
  - ask for / verify qBittorrent and Torznab settings;
  - finish with a dry-run or connection test instead of a Qobuz sign-in test.
- Update `pyproject.toml` scripts and optional extras; ensure
  `pip install -e .` and `pip install -e ".[dev]"` work.
- No credentials committed; `.env`/`credentials.sh` remain untracked.

## Acceptance criteria

- [ ] No runtime code imports or references Qobuz/Tidal/Deezer streaming,
      ARL, device login, or `pycryptodome`.
- [ ] `python -m pytest tests tui/tests` passes with no music-platform
      credentials set.
- [ ] `README.md` contains no requirement for a Qobuz/Tidal/Deezer
      subscription and documents all 16 URL shapes.
- [ ] `CONTEXT.md` defines the torrent vocabulary and no longer defines a
      streaming Source.
- [ ] `docs/adr/0003-torrent-acquisition-backend.md` records the four locked
      decisions and the naming/alias decision.
- [ ] `pip install -e .` exposes both `qobuz-downloader` and
      `music-downloader` (alias) without breaking imports.
- [ ] The bootstrap/wizard asks for torrent services only and its final check
      does not call Qobuz.
- [ ] The legal disclaimer covers torrent indexers, seeding and copyright.
- [ ] Dead tests/files are removed; no `.pyc`-only module survives in the
      package.
- [ ] `git grep` finds no `QOBUZ_EMAIL`, `QOBUZ_PASSWORD`,
      `QOBUZ_USER_AUTH_TOKEN`, `DEEZER_ARL`, or `--tidal` in runtime or docs
      except the migration/compatibility notes.

## Notes

- Do not rename the Python package in this ticket; the alias plus ADR is the
  reversible step.
- Keep the queue migration from ticket 01 working after the cleanup.
- Update the issue-tracker spec links only if paths changed.
