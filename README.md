# jukebox

Paste a music URL from **Spotify, Qobuz, Deezer or Tidal** — a track, album,
artist or playlist — and this tool reads its **metadata only**, finds a
matching release on a torrent indexer, downloads it with qBittorrent, and
imports verified audio into your local library with your naming, tags and
lyrics.

- **No music subscription, login, token or ARL is required.** The four
  platforms are metadata sources, never download sources.
- **Torrents only.** Streaming, stream-ripping and DRM removal are gone.
- The command and Python package are `jukebox`, and the repository is
  [`Hasanlz/Jukebox`](https://github.com/Hasanlz/Jukebox). The tool was
  previously called `qobuz-downloader` and then `music-downloader`; both old
  commands are gone.

## Requirements

- Python 3.12+
- A reachable **qBittorrent 4.6+ Web UI** with credentials (or an API key)
- A **Torznab endpoint** from **Prowlarr** or **Jackett**, with its API key
- Optional: Spotify client credentials (`SPOTIFY_CLIENT_ID` /
  `SPOTIFY_CLIENT_SECRET`) for full track objects and artist discographies;
  the public embed path works without them.  The embed page stops at the first
  100 playlist entries; install the `big-playlists` extra (`spotapi`, still no
  credentials) to page through a longer playlist in full.  Playlist entries
  that arrive without an album are filled from Deezer's public search so album
  packs stay pickable; pass `--no-enrich` to keep the raw metadata
- Optional, for `.rar`/`.7z` releases: the `archives` extra and a system
  extraction tool (see [Archives](#archives))

There is **no Qobuz, Tidal or Deezer subscription requirement**.

## Install

```bash
git clone https://github.com/Hasanlz/Jukebox.git
cd Jukebox
pip install -e .
```

With archive support:

```bash
pip install -e ".[archives]"
```

With full-playlist support (public playlists longer than 100 tracks, no
credentials needed):

```bash
pip install -e ".[big-playlists]"
```

For development and the test suite:

```bash
pip install -e ".[dev]"
python -m pytest tests tui/tests
```

## Configure

Set the services as environment variables (flags can override them):

| Variable | Meaning |
|---|---|
| `TORRENT_INDEXER_URL` | Torznab endpoint(s), e.g. `http://prowlarr:9696/1/api`; separate several with newlines or semicolons |
| `TORRENT_INDEXER_API_KEY` | Torznab API key |
| `TORRENT_INDEXER_CATEGORIES` | Comma-separated categories (default `3000,3010,3040`); use the union when endpoints differ |
| `TORRENT_INDEXER_TIMEOUT` | Request timeout in seconds (default `30`) |
| `QBITTORRENT_URL` | qBittorrent Web UI URL, e.g. `http://qbit:8080` |
| `QBITTORRENT_USERNAME` | qBittorrent username |
| `QBITTORRENT_PASSWORD` | qBittorrent password |
| `QBITTORRENT_API_KEY` | Alternative to username/password |
| `QBITTORRENT_CATEGORY` | Optional qBittorrent category |
| `QBITTORRENT_SAVE_PATH` | Optional torrent download root |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | Optional Spotify metadata enrichment |

Prowlarr's per-indexer Torznab URL and Jackett's all-indexers Torznab URL both
work. Prowlarr has no all-indexers feed, so `TORRENT_INDEXER_URL` also accepts
several endpoints separated by newlines or semicolons; jukebox searches all of
them in one run and deduplicates by info hash. When the endpoints use different
category codes (TorrentsCSV uses `8000` while the others use `3000,3010,3040`),
set `TORRENT_INDEXER_CATEGORIES` to the union.

Nothing reads `QOBUZ_EMAIL`, `QOBUZ_PASSWORD`,
`QOBUZ_USER_AUTH_TOKEN`, `DEEZER_ARL` or any other music-platform credential.

## Usage

```bash
jukebox URL [URL ...] [options]
```

URLs from all four platforms can be mixed in one command. Omit all URLs to
resume the persisted queue.

### All 16 URL shapes

Track, album, artist and playlist URLs are accepted for every platform.
Share/short links and locale-prefixed paths are resolved first.

| Platform | Track | Album | Artist | Playlist |
|---|---|---|---|---|
| Spotify | `https://open.spotify.com/track/<id>` | `https://open.spotify.com/album/<id>` | `https://open.spotify.com/artist/<id>` | `https://open.spotify.com/playlist/<id>` |
| Qobuz | `https://open.qobuz.com/track/<id>` | `https://play.qobuz.com/album/<id>` | `https://www.qobuz.com/us-en/interpreter/<slug>/<id>` | `https://play.qobuz.com/playlist/<id>` |
| Deezer | `https://www.deezer.com/track/<id>` | `https://www.deezer.com/album/<id>` | `https://www.deezer.com/artist/<id>` | `https://www.deezer.com/playlist/<id>` |
| Tidal | `https://tidal.com/track/<id>` | `https://tidal.com/album/<id>` | `https://tidal.com/artist/<id>` | `https://tidal.com/playlist/<id>` |

### Examples

```bash
# An album
jukebox https://play.qobuz.com/album/0060254746222 --dir ~/Music

# A playlist, in playlist order
jukebox https://open.spotify.com/playlist/6Nq4BLzd6vTMIye1kkUhBN --dir ~/Music

# A single track
jukebox https://open.qobuz.com/track/25273041 --dir ~/Music

# Preview what would be selected; no torrent is added and no file is written.
# Tidal album ids change over time; replace <current-album-id> with one from Tidal.
jukebox "https://tidal.com/album/<current-album-id>" --dry-run

# Diagnose the qBittorrent settings that cap download speed
jukebox --doctor

# Resume the queue without re-reading any URLs
jukebox --dir ~/Music
```

### Options

| Flag | Default | Description |
|---|---|---|
| `--dir` | `.` | Library directory; the queue database lives here too |
| `--db` | `<dir>/.queue.sqlite3` | Queue database path |
| `--dir-template` | *dynamic* | Directory layout: `{artist}`, `{album}`, `{collection}`, `{title}`, `{tracknumber}`, `{disc}`, `{year}`. Empty means album/playlist name, and a single track goes straight into `--dir`; relative only (no absolute paths or `..` components) |
| `--file-template` | `{tracknumber}. {title} - {artist}` | Filename pattern; must not contain path separators |
| `--quality` | `hires` | Quality **ceiling**: `cd`, `hires96` or `hires` |
| `--allow-lossy` | off | Permit an MP3 release when no lossless release exists |
| `--allow-better` | off | Permit a release above the ceiling; the completion line says so |
| `--min-seeders` | `1` | Reject releases with fewer seeders |
| `--limit` | none | Download at most this many tracks this run; the rest stay queued |
| `--max-parallel` | `3` | Acquisitions to download at once (1–16) |
| `--keep-torrents` | off | Leave completed torrents seeding after import; default removes them with their data |
| `--doctor` | off | Check the qBittorrent settings that limit download speed and exit; needs no indexer |
| `--dry-run` | off | Resolve metadata, search, and print the selected release and every rejection reason. Adds no torrent, writes no file, needs no qBittorrent |
| `--no-lyrics` | off | Do not save `.lrc` lyric files |
| `--no-enrich` | off | Do not fill album metadata missing from a playlist with Deezer's public search |
| `--retry-failed` / `--reset-attempts` | off | Re-queue failed/unmatched rows and clear exhausted candidate attempts before planning |
| `--verbose` | off | Print rejected candidates and debug logging to stderr |
| `--version` | — | Print the installed jukebox version and exit |

`--max-parallel` controls how many acquisitions are in flight together. Each
one searches, adds its own torrent, waits for completion and imports
independently, so a stalled swarm no longer holds up the rest of the queue and
the next download starts while the previous release is being tagged. The
default of 3 fits inside qBittorrent's default active-download limit; raising
it above that only queues more torrents inside qBittorrent. Free disk
space is budgeted per in-flight release, so parallel downloads cannot both
claim the same bytes. The TUI intentionally stays at one active acquisition
until its single-torrent controls grow a multi-active view.

Service overrides: `--indexer-url`, `--indexer-api-key`,
`--indexer-categories`, `--indexer-timeout`, `--qbittorrent-url`,
`--qbittorrent-username`, `--qbittorrent-password`,
`--qbittorrent-api-key`, `--qbittorrent-category`,
`--qbittorrent-save-path`, `--qbittorrent-stall-timeout`,
`--qbittorrent-completion-timeout`.

### Download speed

A single torrent's speed is qBittorrent's and the swarm's; Jukebox does not
throttle it. Throughput across a queue improves in three ways:

- `--max-parallel N` (default 3, maximum 16) downloads N releases at once.
  qBittorrent's **Maximum active downloads** must be at least N, or the extra
  torrents only queue inside qBittorrent.
- `--qbittorrent-stall-timeout` (default 300 s) moves to the next candidate
  when a torrent completes no new pieces for that long. Pass `0` to wait
  forever. `QBITTORRENT_STALL_TIMEOUT` sets the same value.
- `--qbittorrent-completion-timeout` (default 3600 s) is the hard limit for
  one torrent; raise it for large Hi-Res packs. The `QBITTORRENT_COMPLETION_TIMEOUT`
  environment variable sets the same value.

`jukebox --doctor` reads qBittorrent's preferences and reports the usual
silent caps: a global download limit, alternative (turtle) speed limits,
`max_active_downloads` below `--max-parallel`, disabled DHT/PeX/LSD, and a
firewalled listen port. It exits nonzero when it finds something to fix.

In qBittorrent itself, also check the listening port (UPnP or a forwarded
port behind a VPN) and disabled DHT/PeX/LSD; an unreachable port or missing
peer discovery is the most common cause of a slow swarm.

## Quality policy

`--quality` is a **ceiling** on this ladder:

```
LOSSY < CD < HIRES_96 < HIRES_192
```

A release is classified from its torrent name before download, then from the
actual audio after download:

| Audio | Tier |
|---|---|
| MP3 320 (or lower MP3) | `LOSSY` |
| FLAC 16-bit, sample rate ≤ 48 kHz | `CD` |
| FLAC >16-bit, sample rate ≤ 96 kHz | `HIRES_96` |
| FLAC >16-bit, sample rate > 96 kHz | `HIRES_192` |
| unknown / mislabeled | probed after download; the actual tier wins |

1. Lossless is the default. `LOSSY` releases are considered only with
   `--allow-lossy`.
2. A release above the ceiling is never chosen by default. If only
   higher-quality releases exist, the item is reported as
   `only above quality ceiling (needs --allow-better)`.
3. `--allow-better` permits exceeding the ceiling, and the completion line
   states it.
4. Within the ceiling, the selection prefers the highest tier, then the best
   match, then the healthiest torrent, then the smaller payload, then a stable
   hash tie-break.
5. A download whose **actual** bit depth/sample rate differs from its parsed
   title is classified by the actual audio. A release that violates the
   ceiling after download is rejected and the next candidate is tried.
6. There is **no transcoding**: Hi-Res is never turned into CD to satisfy a
   cap.

## Queue, resume and retries

State lives in `.queue.sqlite3` inside `--dir`:

- Re-running the same URL **skips completed acquisitions** and resumes an
  active torrent by its info hash; it does not re-add it.
- Running with **no URLs** drains pending/failed acquisitions from the queue.
- A failed torrent does not fail the acquisition while another candidate
  remains. Releases that used up their candidate attempts stay exhausted on a
  plain resume, so a transient stall is not retried forever.
- Re-submitting a URL or passing `--retry-failed` (alias
  `--reset-attempts`) clears the acquisition's exhausted candidates and moves
  failed/unmatched rows back to pending so those releases are tried again.
- Five consecutive hard failures stop the run (circuit breaker) and leave the
  queue intact.
- `--limit` defers the remaining tracks; a later run continues with them.

### Migrating an existing queue database

An existing `.queue.sqlite3` is upgraded in place on first use:

- The old database is first copied to a timestamped `.bak` file.
- `COMPLETE` rows are preserved.
- Old pending/failed rows become track-level acquisitions. Bare ids are
  Qobuz ids; `tidal:`/`deezer:` prefixes keep their platform.
- Old rows may need one metadata refresh on first retry. They are never
  deleted.

## Dry run

`--dry-run` performs intake, grouping, Torznab search and selection, then
prints `selected:` or `unmatched:` with the reason for each wanted track. It
does not contact qBittorrent, add a torrent, or write library files. It is the
quickest way to check a new indexer or a difficult URL.

## Archives

- `.zip` is handled by the standard library.
- `.rar` and `.7z` need the optional extra:
  `pip install -e ".[archives]"`. If the Python package cannot decode the
  archive, a system `unrar`, `7z`/`7za`/`7zz` or `bsdtar` is used.
- If no extractor is available the item is reported as
  `unsupported archive`; it is never silently skipped.
- Extraction is path-traversal-safe and size-capped. Absolute paths, `..`
  segments, symlinks and device files are refused, and archive bombs are
  rejected.

## Single-image FLAC

Some live packs ship one large FLAC plus a `.cue` instead of track files. The
importer splits that image into its cue tracks with the system **`ffmpeg`**
binary and maps the wanted track normally. `ffmpeg` must be on `PATH`; without
it the item is reported as `unsupported cue` and no file is written. The split
happens in a private temporary directory; the torrent image itself is left
untouched.

## Lyrics

Unless `--no-lyrics` is passed, each imported track gets a synced `.lrc`
sidecar sourced from [LRCLIB](https://lrclib.net), with NetEase Cloud Music as
a fallback. A lyrics failure never blocks an import.

## Terminal UI

A Textual front end lives in [`tui/`](tui/README.md). It edits the Torznab and
qBittorrent settings, previews the release a search would pick, and shows live
download/import progress. It never asks for a music-platform login.

```bash
python wizard.py          # Windows
python3 wizard.py         # macOS / Linux
```

or run the bootstrap from a clean machine:

```bash
curl -fsSL https://raw.githubusercontent.com/Hasanlz/Jukebox/main/bootstrap.sh | bash
```

```powershell
powershell -c "irm https://raw.githubusercontent.com/Hasanlz/Jukebox/main/bootstrap.ps1 | iex"
```

## License

MIT — see [`LICENSE`](LICENSE).

## Design docs

- [`CONTEXT.md`](CONTEXT.md) — domain glossary
- [`docs/adr/`](docs/adr/) — architecture decisions, including
  [ADR 0003](docs/adr/0003-torrent-acquisition-backend.md) and the
  [rename to jukebox](docs/adr/0004-rename-to-jukebox.md)

## Disclaimer

This tool finds and downloads **torrents**. You are responsible for the
indexers, trackers and torrents you use, for respecting their rules, and for
seeding ratios. Downloading or sharing copyrighted material without
permission may be illegal in your jurisdiction; use this software only for
content you have the right to download. The project does not host torrents,
operate indexers, bypass DRM, or condone stream-ripping. It is not affiliated
with Spotify, Qobuz, Deezer, Tidal, Prowlarr, Jackett or qBittorrent.
