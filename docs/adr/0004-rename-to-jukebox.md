# 4. Rename the project to jukebox

Date: 2026-12-02

## Status

Accepted. Supersedes the naming decision in
[ADR 0003](0003-torrent-acquisition-backend.md).

## Context

The tool stopped being a Qobuz downloader in ADR 0003: it now reads metadata
from Spotify, Qobuz, Deezer or Tidal, finds a torrent on an indexer, and
imports the audio into a local library. ADR 0003 renamed the console command
to `music-downloader` but deliberately kept the Python package and repository
slug `qobuz-downloader`, on the grounds that a package rename was breaking
with no user benefit.

That compromise aged badly. The package still claims to be a Qobuz downloader
in every traceback, log name and import; `music-downloader` never became the
name people used; and shipping two console commands for one tool was pure
surface area. The remaining cost of a rename is one breaking release, and the
project is still pre-1.0, so this is the cheapest it will ever be.

## Decision

Rename the project to **jukebox**, naming what the tool actually is: a machine
that takes a request and returns a record from the collection.

This is a clean break, not another alias layer:

- The Python package is `src/jukebox` and all imports are `from jukebox...`.
- The console command is `jukebox`; `qobuz-downloader` and
  `music-downloader` are removed.
- The distribution name is `jukebox`, version `0.3.0` (breaking rename).
- The GitHub repository is renamed to `Hasanlz/Jukebox`; GitHub redirects the
  old URLs, and clone/bootstrap links use the new slug.
- Temp downloads live in `$TMPDIR/jukebox`, and HTTP User-Agent strings
  identify as `jukebox/0.3`.
- The Qobuz *metadata platform* keeps its name: `src/jukebox/qobuz/`,
  `platform="qobuz"` and `QobuzMetadata` describe the catalog, not the tool.
- The TUI keeps its own name, `quaver`, and its `~/.config/quaver` settings.

## Consequences

- Existing edits to `from qobuz_downloader import ...` break. There is no
  compatibility package; users reinstall with `pip install -e .`.
- Existing scripts that call `qobuz-downloader` or `music-downloader` must be
  updated to `jukebox`. The failure is immediate and obvious.
- The queue database is still `<dir>/.queue.sqlite3`, so existing queues
  resume unchanged.
- A partial download left in the old `$TMPDIR/qobuz-downloader` is orphaned;
  it is re-fetched on the next run.
- The GitHub repository moved from `Hasanlz/qobuz-downloader` to
  `Hasanlz/Jukebox`. GitHub redirects the old clone, bootstrap and issue
  URLs, so existing checkouts keep pulling until they update the remote.
- A future watcher outside this repository (for example a browser front end)
  should adopt `jukebox` as the product name.
