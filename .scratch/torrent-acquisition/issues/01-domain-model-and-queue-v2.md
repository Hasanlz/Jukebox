# 01 — Torrent-native domain model and queue v2

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/4
Type: task
Blocked by: none

## Why

Today a queue row *is* a streaming track: its primary key is a source-qualified
track id (`tidal:123`, bare Qobuz), the schema has no notion of an album release
or a torrent, and `Queue.add` silently collapses a track that appears twice in a
playlist. A torrent backend needs the opposite: one row per **wanted occurrence**,
grouped into an **acquisition** (album or single track), with release, torrent
and import state persisted so a run can resume.

This ticket also settles the open `queue-reconciliation` concern rather than
building a second identity model on top of it.

## Scope

- Extend `domain.py`:
  - `Track`: add `platform`, `native_id`, `year`, `disc_number`, `isrc`,
    `cover_url`, and preserve `album_artist`/`collection`/`track_total`.
  - `Album`: add `year`, `album_artist`, `release_type`, `cover_url`,
    `platform`, `native_id`.
  - `Artist`: add `platform`, `native_id`, `url`.
  - `Playlist`: add `platform`, `native_id`, `url`, `track_count`.
  - New `Release` value object: indexer, title, info hash, magnet/download URL,
    size, seeders, peers, categories, publish date, raw title, parsed quality,
    parsed metadata.
- Define the acquisition store contract (in `queue/` or a new `queue/_model.py`):
  - `WantedOccurrence`: stable identity, provenance, album grouping key,
    status, imported path, reason.
  - `Acquisition`: album/track group, state, selected release, attempt count.
  - `Candidate`: release + score + selected/rejected + reason.
  - `TorrentRecord`: hash, save path, state, timestamps.
- Implement schema v2 in `SqliteQueue` (`acquisitions`, `wanted`, `candidates`,
  `torrents`; keep a `schema_version` marker).
- Extend the `Queue` ABC with acquisition/occurrence/candidate/torrent
  operations; implement them in `InMemoryQueue` with identical behaviour.
- Migration from an existing `.queue.sqlite3`:
  - preserve `COMPLETE` rows as complete;
  - convert pending/failed rows to track-level acquisitions, bare ids →
    Qobuz, prefixed ids keep their platform;
  - never delete a row;
  - create a timestamped backup before altering a non-empty database.
- Occurrence identity:
  - direct track: `(track, platform, native id)`
  - album track: `(album, platform, native album id, disc, track number)`
  - playlist entry: `(playlist, platform, native playlist id, native track id,
    ordinal)`
  - duplicate playlist positions are distinct rows.
- One imported file may satisfy multiple occurrences; record the satisfying
  occurrence so `complete()` is not applied twice.

## Acceptance criteria

- [ ] Two occurrences of the same track in one playlist are both stored, both
      reported, and both can end complete.
- [ ] An album occurrence and the same track queued directly are grouped into
      one acquisition when their album/disc/track identity matches.
- [ ] Queue statuses round-trip: `pending → searching → downloading →
      importing → complete`, plus `failed` and `unmatched` with reasons.
- [ ] Reopening the database returns identical occurrences, acquisitions,
      selected release and torrent state.
- [ ] A v1 database with completed, pending and failed rows migrates without
      losing any row; a backup file is written before mutation.
- [ ] `InMemoryQueue` and `SqliteQueue` pass the same behavioural tests for
      occurrence identity, grouping, status transitions and requeue.
- [ ] No network access in any queue or migration test.
- [ ] Queue ordering is explicit (insertion order), not `rowid`-dependent.

## Notes

- The existing `queue-reconciliation` spec's "future occurrence model" is this
  model; do not implement position-only deletion.
- Keep the migration additive and reversible by restoring the backup.
- Do not add torrent/indexer types to the queue that belong to `torrent/`; the
  queue stores serialised release identity, not HTTP clients.
