# 10 — qBittorrent Web API client

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/13
Type: task
Blocked by: 01

## Why

The tool delegates BitTorrent to qBittorrent, but needs a reliable, testable
client: authenticate, add a magnet or `.torrent`, isolate each download in its
own path/category, follow progress, list completed files, and clean up. The
client must resume an existing torrent by hash after a crash instead of adding a
duplicate.

## Scope

- Create `torrent/_qbittorrent.py`:
  - `TorrentClient` protocol: `add`, `status`, `files`, `remove`,
    `pause`, `resume`, `wait`.
  - `QBittorrentClient` implementing qBittorrent Web API v2 over `httpx`.
- Configuration:
  - `QBITTORRENT_URL`
  - `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD`
  - optional `QBITTORRENT_API_KEY` (bearer token) for setups that prefer it
  - optional `QBITTORRENT_CATEGORY`, `QBITTORRENT_SAVE_PATH`
  - request timeout, poll interval, completion timeout.
- Authentication:
  - `POST /api/v2/auth/login` with form credentials, keep the `SID` cookie;
  - send `Referer`/`Origin` where the version requires it;
  - a 403 "banned" or invalid login produces a clear credential error;
  - never log the password or cookie.
- Add a torrent:
  - magnet: `POST /api/v2/torrents/add` with `urls`;
  - `.torrent` URL: hand the URL to qBittorrent when it is self-contained;
  - authenticated/private URL: download the `.torrent` bytes with `httpx`, then
    add as multipart `torrents`;
  - options: `savepath`, `category`, `paused=false`,
    `sequentialDownload=false`, `firstLastPiecePrio=false`;
  - create the category if missing (`torrents/createCategory`).
  - derive the info hash for magnets from `xt=urn:btih:…` and for `.torrent`
    bytes from a minimal bencode info-dictionary SHA-1; if it cannot be
    derived, resolve the new torrent by `added_on` + name and record it.
- Status:
  - `GET /api/v2/torrents/info?hashes=<hash>`;
  - map qBittorrent states into `queued`, `checking`, `downloading`,
    `stalled`, `seeding`, `complete`, `error`, `missing_files`;
  - expose progress, bytes done/total, download speed, ETA, peers, save path,
    content path, error string.
- Files:
  - `GET /api/v2/torrents/files?hash=<hash>`; return relative names, sizes,
    progress.
- Wait helper:
  - poll until progress is 1.0 and state is complete/seeding;
  - fail on `error`/`missingFiles`;
  - fail on completion timeout;
  - optionally fail on "no progress for N seconds" (stalled) — leave the
    decision to the orchestrator but expose the data.
- Cleanup:
  - `remove(hash, delete_files: bool)`;
  - `--keep-torrents` maps to `delete_files=False` and leaves seeding;
  - default maps to deleting the torrent and its data after a successful
    import.
- Pause/resume for the TUI and hold feature.
- Tests against a local fake HTTP server covering login, cookie reuse, magnet
  add, `.torrent` upload, hashes, progress→complete, error states, delete,
  expired session re-login.

## Acceptance criteria

- [ ] Login works with username/password and re-authenticates on an expired
      session.
- [ ] A magnet and a `.torrent` payload are both added with the configured
      save path/category.
- [ ] The info hash is returned for both forms and is stable across
      reconnects.
- [ ] `status` maps every documented qBittorrent state to the internal state,
      including `error` and `missingFiles`.
- [ ] `wait` returns a completed result with content path, or a typed failure
      with the qBittorrent error string.
- [ ] `files` returns relative names suitable for safe path joins (no absolute
      paths).
- [ ] Removing with `delete_files=False` keeps seeding; with `True` removes the
      data.
- [ ] Credentials, cookies and passkeys never appear in logs or exceptions.
- [ ] All tests run against a fake server; no real qBittorrent is required.

## Notes

- Use a protocol, not qBittorrent types, everywhere outside this module.
- The client is not responsible for deciding which release to add or which
  file to import.
- Do not add `libtorrent` as a dependency.
