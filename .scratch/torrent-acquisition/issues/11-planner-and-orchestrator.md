# 11 — Acquisition planner and orchestrator

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/14
Type: task
Blocked by: 02, 09, 10

## Why

Every piece alone is insufficient: a 1000-track playlist must not download the
same album 12 times, a single track may need an album pack, a failed release
must fall through to the next candidate, and an interrupted run must reattach to
the torrent it already added. This ticket owns the loop that turns wanted
occurrences into imported files and the plan that minimises duplicate
downloads.

## Scope

- Create `torrent/_planner.py`:
  - `plan(occurrences) -> list[AcquisitionPlan]`.
  - Group by normalized `(album_artist, album, year?)` when an album is known.
  - An album URL / two-or-more tracks from one album → album acquisition.
  - A direct track with no album information → track acquisition.
  - A single track with album information may still use an album pack.
  - Deduplicate identical albums across playlists/artists.
  - Preserve playlist order and playlist position for naming.
  - Mark occurrences already complete as satisfied and skip them.
  - Apply `--limit` to downloads, not to metadata collection; the rest stays
    pending for the next run.
- Create `torrent/_acquire.py`:
  - `AcquisitionRunner` taking an indexer, selector, torrent client,
    importer, queue and progress callback.
  - Per acquisition:
    1. load or create the acquisition row;
    2. generate queries (ticket 09) and search the indexer, caching per query;
    3. select a release; record every rejection with its reason;
    4. preflight free disk space against release size (warn/fail with a clear
       reason);
    5. add to qBittorrent with a per-hash save path;
    6. persist hash/state before waiting;
    7. wait for completion, import wanted files, mark satisfied occurrences
       complete;
    8. leave unmatched occurrences pending if the pack was partial, and try the
       next candidate;
    9. delete the torrent/data or keep it seeding per configuration.
  - One active torrent by default; expose `max_parallel` but default to 1.
  - Retry a failed release at most once, then move on; persist rejected
    candidates so a re-run does not retry the same dead torrent immediately.
  - Reattach to an active torrent by hash after a restart; do not re-add.
  - Circuit breaker: five consecutive hard failures stop the run with the queue
    intact.
  - A single album/artist failure never aborts the remaining plans.
  - Progress events: `searching`, `selected`, `downloading` (percent/speed),
    `importing`, `done`, `unmatched` (reason), `failed`.
- Extend `Naming` usage only through the importer; the orchestrator decides
  *what* to import, not filenames.
- Disk space helper and a preflight that compares release size with free bytes
  on the qBittorrent save path (when reachable) or the local import path.
- Tests with fake indexer/selector/client/importer and an in-memory queue:
  - one album pack satisfies 10 tracks;
  - two playlists share an album and download it once;
  - partial pack retries the next candidate for missing tracks;
  - lossy-only and above-ceiling reasons surface;
  - resume reattaches instead of re-adding;
  - `--limit` leaves the remainder pending;
  - circuit breaker.

## Acceptance criteria

- [ ] A playlist with 10 tracks from one album downloads exactly one album
      pack, not 10 torrents.
- [ ] The same album requested by two different playlists is acquired once.
- [ ] A single-track acquisition falls back to an album pack when no
      single-track release matches.
- [ ] Missing tracks from a partial pack remain pending and are retried against
      the next candidate.
- [ ] Every occurrence ends in `complete`, `unmatched` or `failed` with a
      reason; none is silently dropped.
- [ ] Re-running after a crash finds the persisted hash, reattaches, and never
      adds a duplicate torrent.
- [ ] `--limit` downloads at most N tracks and leaves the rest pending.
- [ ] Five consecutive hard failures stop the run without corrupting the queue.
- [ ] Progress callbacks are sufficient for the CLI and TUI (percent, speed,
      state, current release).
- [ ] Free-space preflight rejects an oversized release with a clear reason.

## Notes

- The importer is ticket 12; code against an `Importer` protocol and test with
  a fake. Do not duplicate import logic here.
- Keep network effects in the indexer/client/importer; the planner is pure and
  testable without I/O.
- Do not parallelise downloads by default. Album packs are large and qBittorrent
  already manages swarm connections.
