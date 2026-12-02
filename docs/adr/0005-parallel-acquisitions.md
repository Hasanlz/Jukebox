# 5. Parallel acquisitions

Date: 2026-12-03

## Status

Accepted.

## Context

`AcquisitionRunner` processed plans one at a time. The CLI advertised
`--max-parallel`, validated it and stored it on the runner, but `run()` never
read it: the loop at `torrent/_acquire.py` stayed strictly serial. The README
therefore promised "Acquisitions to run at once" while every run used one.

Serial acquisition is deliberately safe — a single album pack already gives
qBittorrent a whole swarm to talk to — but it leaves throughput on the table:

- when one torrent stalls, the whole queue stalls behind it;
- imports (copy, tags, lyrics, archive extraction) block the next download;
- the preflight check only sees the disk before one release at a time.

The requested behaviour is the advertised one: run several acquisitions at
once, with a bounded, predictable amount of concurrency.

## Decision

### Bounded worker pool

`AcquisitionRunner.run()` keeps the serial path when `max_parallel <= 1` and
otherwise uses a `ThreadPoolExecutor` with
`min(max_parallel, len(plans))` workers. Submission is bounded: at most one
plan per worker is in flight, and a new plan is submitted only when a worker
finishes. This keeps memory and thread count proportional to the configured
parallelism, not to the queue length.

The runner default stays `1`; the CLI default becomes `3`. qBittorrent's own
"maximum active downloads" setting remains the hard ceiling: extra torrents
the client queues are harmless, they simply wait for a slot. The TUI passes
`1` explicitly because its controls (pause/resume, "the active torrent") are
written for one active acquisition; multi-active UI work is out of scope.

`max_parallel` is capped at `MAX_PARALLEL` (16); above that the extra threads
only contend for the same swarm and disk.

### Thread-safe queue

`SqliteQueue` opened a single `sqlite3` connection with the default
`check_same_thread=True`, so a worker thread touching it would raise
`ProgrammingError` even with an external lock. Both queue implementations now
serialize every public method behind an `RLock`, and the SQLite connection is
opened with `check_same_thread=False`. Thread-safety is a property of the
queue module, not something each caller has to remember.

The lock is intentionally coarse. Queue calls are microseconds against
network and disk waits; a finer-grained scheme would add seams without moving
the bottleneck.

### Space budget, not just free space

Two parallel preflights that both see 100 GB free can both accept a 60 GB
release. The runner now keeps a reservation counter: a preflight subtracts
in-flight reservations from free bytes, then adds the selected release's size.
The reservation is released in a `finally` after import and cleanup. A release
whose size is unknown is still checked against current free space but reserves
nothing.

### Deterministic output and circuit breaker

Each worker returns its `_PlanOutcome` by plan index; the scheduler flattens
outcomes in the original plan order, so reports and CLI progress do not become
nondeterministic just because downloads finished out of order.

The "five consecutive hard failures" breaker is evaluated in completion order
on the scheduler thread. Reaching the threshold stops new submissions; plans
already in flight are allowed to finish. That is the only definition of
"consecutive" that makes sense once several plans run at once.

### Thread-safe side effects

- The optional progress callback is invoked under a lock, so one event is
  delivered at a time.
- `QBittorrentClient` serializes login with a lock. `httpx.Client` itself is
  thread-safe, and a duplicate login only wastes a request.
- Candidate caching is guarded because parallel acquisitions share the
  run-local cache.
- The CLI reporter serializes its prints so concurrent lifecycle lines do not
  interleave mid-line.
- Imports are serialized by a run-wide lock. The importer writes each target
  through a fixed `<name>.part` file and then atomically replaces it; two
  imports of the same track would race on that path. Downloads still overlap,
  and a finished torrent waits only for the brief import window.
- A lock per release identity serializes two acquisitions that resolve to the
  same torrent, so one cannot delete the payload while the other is importing
  it.

## Consequences

- `--max-parallel` now does what the README says. Three acquisitions by
  default is a meaningful speed-up for mixed queues without changing
  qBittorrent's configuration.
- The runner's default remains conservative for programmatic callers and the
  TUI; only the CLI opts into parallelism.
- Parallel downloads use more disk at once. The reservation makes that
  visible and prevents overcommitting the filesystem, but the operator still
  needs enough headroom for the in-flight releases.
- One report/event ordering is stable, but wall-clock ordering of progress
  lines is naturally interleaved between acquisitions.
- A shared multi-hash poller (one qBittorrent request for all active hashes)
  is deliberately not part of this change. With single-digit parallelism the
  per-worker poll every two seconds is negligible; it becomes worth doing only
  if `max_parallel` grows much larger.
