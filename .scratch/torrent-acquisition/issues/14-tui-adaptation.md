# 14 — TUI adaptation and local playback

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/17
Type: task
Blocked by: 13

## Why

Quaver is built around a Qobuz login and a streamed player: the login screen,
token settings, `LiveQobuz.stream`, and the player's "stream without
downloading" path all disappear with the torrent backend. The TUI must become a
torrent front end: configure services, preview releases, watch acquisitions,
and play only files that exist on disk.

## Scope

- Remove the login screen and all Qobuz credential fields (`email`, `password`,
  `token`, `app_id`, `app_secret`) from `settings.py` and `login.py`; delete or
  repurpose `login.py` as a service-settings screen.
- Settings:
  - Torznab URL / API key / categories;
  - qBittorrent URL / username / password / API key / category / save path;
  - download dir, quality ceiling, templates, lyrics, min seeders,
    keep-torrents;
  - "Test indexer" and "Test qBittorrent" actions with clear pass/fail.
- Search tab:
  - search a metadata platform (default Deezer, selectable Qobuz/Tidal when
    their public search is available);
  - track/album results show metadata and can be queued;
  - URL preview uses a dry-run plan: the parsed item, acquisition grouping and
    the selected release (or rejection reason) before anything is added.
- Queue tab:
  - one row per wanted occurrence grouped under its acquisition;
  - states from the queue v2 (`pending`, `searching`, `downloading`,
    `importing`, `complete`, `unmatched`, `failed`);
  - torrent progress, speed, seeders, selected release/indexer;
  - hold/resume a track (pause/resume its torrent; cancel an in-flight import
    between files);
  - retry failed/unmatched rows; global pause.
- Worker:
  - replace `Engine`/`LiveQobuz` with the `AcquisitionRunner` and its progress
    callback;
  - no Qobuz login or `stream()` calls;
  - safe cancellation that leaves the queue and import idempotent.
- Player:
  - play only imported local files (or existing files in the library);
  - keep the ffplay/mpv backend, seek bar and spectrum;
  - remove the "stream on Enter" behaviour.
- Tests: settings migration from old Qobuz fields, dry-run preview, queue state
  rendering, hold/pause, local-only player path.

## Acceptance criteria

- [ ] The app starts with no Qobuz credentials and no login screen.
- [ ] Settings persist indexer/qBittorrent values and test both connections.
- [ ] Pasting any supported URL shows the parsed item and the planned release
      before queueing.
- [ ] A queued album shows one acquisition with N occurrences, not N unrelated
      rows.
- [ ] Progress updates during download, import and completion.
- [ ] Hold pauses the torrent; resume continues it; an in-flight import stops
      safely between files.
- [ ] Playback works for imported files and refuses a non-existent/streaming
      URL.
- [ ] Old settings files load without crashing; unknown old credential fields
      are ignored.
- [ ] TUI tests run offline with fake runner/indexer/client.

## Notes

- Keep the TUI a composition layer; do not duplicate torrent logic in widgets.
- The search tab does not need to search torrent indexers directly; it searches
  metadata catalogs and then uses the same planner as the CLI.
