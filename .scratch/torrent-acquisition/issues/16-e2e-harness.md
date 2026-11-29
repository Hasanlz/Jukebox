# 16 — Offline end-to-end harness

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/19
Type: task
Blocked by: 07, 10, 13

## Why

Unit tests prove the parts; this project's failure modes live in the seams
(metadata → plan → search → torrent → import → tags). A deterministic offline
harness that drives the real code against a fake Torznab endpoint and a fake
qBittorrent server catches wiring bugs before a user points the tool at real
services.

## Scope

- Add `tests/e2e/` with:
  - a fake Torznab HTTP server serving captured XML selected by query;
  - a fake qBittorrent Web API server implementing login, add, info, files,
    delete, and "downloading" by materialising fixture files into the save
    path;
  - fixture metadata for a Spotify playlist, a Qobuz album, a Deezer artist and
    a Tidal track;
  - generated FLAC bytes (existing test helper) and one MP3 fixture;
  - an archive fixture (`.zip`; `.rar` only when the tool is present).
- Drive the CLI `main([...])` in a temporary directory with environment
  configuration, not a real network.
- Scenarios:
  1. a single track URL → track torrent → imported file with tags/lyrics;
  2. an album URL → one album pack → all tracks imported;
  3. a playlist with repeated tracks from one album → one download, both
     occurrences complete;
  4. an artist URL → multiple albums, each acquired once;
  5. quality fallback: CD request selects a 16/44.1 release over 24/96;
  6. `--allow-better` accepts 24/96 when only that exists;
  7. lossy-only: unmatched without `--allow-lossy`, imported with it;
  8. no seeders / no release / indexer error → exact taxonomy reasons;
  9. resume: kill after add, re-run reattaches and imports without a second
     add;
  10. a partial album pack → missing track retried on a second release.
- Assertions:
  - final files, names, tags, lyrics;
  - queue states and occurrence counts;
  - qBittorrent add/delete calls (no duplicates);
  - stdout/stderr report lines and exit code;
  - no network call escapes the fake servers (assert hosts).
- Keep runtime under a few seconds; no sleeps beyond a configurable poll
  interval stub; no real torrents, no DHT, no external binaries except an
  optional archive tool test.

## Acceptance criteria

- [ ] `pytest tests/e2e` passes offline and deterministically.
- [ ] The harness asserts no external network access.
- [ ] All ten scenarios above pass.
- [ ] A resume scenario proves the torrent is reattached, not re-added.
- [ ] The queue ends with the expected complete/unmatched/failed counts.
- [ ] The report contains indexer names, actual quality and fallback notes.
- [ ] The harness can be run in CI with no credentials, no qBittorrent and no
      Prowlarr/Jackett.

## Notes

- Prefer `http.server`/`httpx.MockTransport` over adding a test framework.
- The fake qBittorrent should expose the same endpoint shapes as ticket 10 so
  the client is exercised, not bypassed.
- Reuse existing `_flac_bytes`-style helpers; do not commit binary media.
