# Ticket 17: Parallel acquisitions

Status: ready-for-human
Blocked by: 11, 13

## Goal

Make `--max-parallel` real. `AcquisitionRunner` currently validates and stores
the value but always runs plans serially. See
[ADR 0005](../../docs/adr/0005-parallel-acquisitions.md) for the design.

## Acceptance criteria

- [x] `AcquisitionRunner.run()` runs up to `max_parallel` acquisitions at once.
- [x] `max_parallel <= 1` keeps the existing serial behaviour.
- [x] At most `max_parallel` acquisitions are in flight; new work is submitted
      only when a worker finishes.
- [x] The runner default stays `1`; the CLI default is `3`.
- [x] `--max-parallel` rejects values below `1` and above `MAX_PARALLEL` (16).
- [x] The TUI explicitly runs one acquisition at a time.
- [x] `SqliteQueue` and `InMemoryQueue` public methods are thread-safe.
- [x] Parallel preflight reserves release sizes so two plans cannot both claim
      the same free bytes.
- [x] `RunReport` lists completed/unmatched/failed keys in plan order regardless
      of completion order.
- [x] The circuit breaker stops new submissions after five consecutive hard
      failures (completion order); in-flight plans finish.
- [x] Progress callbacks and CLI reporter output are serialized.
- [x] Tests cover concurrency, ordering, the breaker, reservations and a
      threaded `SqliteQueue`.
- [x] README and `CONTEXT.md` describe the real behaviour.

## Notes

- Do not change qBittorrent's preferences or global connection limits.
- A shared multi-hash status poller is out of scope.


## Comments

Implemented. `run()` now keeps the serial path for `max_parallel <= 1` and
otherwise submits at most `max_parallel` plans to a `ThreadPoolExecutor`,
refilling a slot when a worker finishes. Outcomes are stored by plan index and
flattened in plan order, so reports stay deterministic.

The queue owns its locking (`RLock` around every public method,
`check_same_thread=False` for SQLite); parallel preflights reserve release
sizes; imports are serialized because the importer writes through a fixed
`.part` path; a per-release lock stops two plans from deleting/importing the
same torrent concurrently. The CLI now defaults to 3 and rejects values above
16; the TUI explicitly passes 1.
