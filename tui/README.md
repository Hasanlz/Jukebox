# Quaver

**Quaver** — a terminal UI for the torrent acquisition backend of
[qobuz-downloader](https://github.com/Hasanlz/qobuz-downloader).

Paste a Spotify, Qobuz, Deezer or Tidal track/album/artist/playlist URL, preview
the release a Torznab indexer would pick, queue it, and watch qBittorrent
download and the importer write verified files into your library.  Metadata
platforms supply catalog data only: there is no Qobuz login, no subscription
and no streaming.

## Features

- **Service settings** — Torznab URL/API key/categories and qBittorrent
  URL/username/password/API key/category/save path, plus library directory,
  quality ceiling, templates, lyrics, minimum seeders and keep-torrents.
  "Test indexer" and "Test qBittorrent" report PASS/FAIL without blocking the
  UI.  No Qobuz credentials and no login screen.
- **URL preview** — Find resolves the URL through the same intake router as the
  CLI, groups wanted tracks into acquisitions, searches the indexer, and shows
  the parsed item, the grouping and the selected release (or every rejection
  reason) before anything is queued.
- **Search tab** — searches Deezer by default; Qobuz and Tidal are selectable
  when their public search is available.  Track and album results can be
  queued.
- **Queue tab** — one acquisition row with one child row per wanted
  occurrence.  Rows show queue-v2 states, torrent progress, speed, seeders and
  the selected release/indexer.  `h` holds a row (pausing its torrent and
  stopping an in-flight import between files), `r` retries failed/unmatched
  rows, and `s` pauses the whole queue.
- **Player bar** — plays imported local files only.  `.flac`/`.mp3` files are
  opened with `mpv` when installed, otherwise `ffplay`.  Seek bar and live
  spectrum are retained.  There is no "stream on Enter".

## Manual setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .
pip install -e tui
quaver
```

Configure the services from **Settings** (`,`).  The values persist in
`~/.config/quaver/settings.json` (mode `0600` because it stores an indexer key
and a qBittorrent password).  The screen ends with **Test indexer** and
**Test qBittorrent** probes; there is no music-platform sign-in.

The CLI is installed as both `music-downloader` and the compatible
`qobuz-downloader` command.  `.rar`/`.7z` releases additionally need the
`archives` extra and a system extractor (see the main README).

## Requirements

Python 3.12+, a reachable qBittorrent Web UI (4.6+), and a Torznab endpoint
from Prowlarr or Jackett.  A metadata platform needs no account.

For playback install `mpv` (preferred) or `ffmpeg`/`ffplay`:

| Platform | Command |
| --- | --- |
| Windows | `winget install Gyan.FFmpeg` or `winget install mpv` |
| macOS | `brew install ffmpeg` or `brew install mpv` |
| Debian/Ubuntu | `sudo apt install ffmpeg` or `sudo apt install mpv` |

## Keys

| Key | Action |
| --- | --- |
| `s` | Pause / resume the whole queue |
| `r` | Retry failed and unmatched rows |
| `/` | Jump to the Search tab |
| `,` | Service settings |
| `enter` | Queue the highlighted search/preview row; on a queue row play (complete) or hold/resume |
| `h` | Hold / release the highlighted queue row |
| `d` | Queue the highlighted search or preview row |
| `space` | Play/pause the local file; plays the highlighted completed row when idle |
| `Ctrl+C` / `Ctrl+Q` | Quit |

## Layout

- `src/quaver/app.py` — Textual app, main screen (queue/search/log tabs),
  preview, player bar and settings hand-off.
- `src/quaver/login.py` — the service-settings modal (filename kept for
  compatibility with the old login screen) and the two connection probes.
- `src/quaver/worker.py` — `AcquisitionWorker`: drains queue v2 through
  `AcquisitionRunner`, forwards `ProgressEvent`s, and owns the pause/hold/stop
  control seam.
- `src/quaver/indexer.py` — attaches the release parser's quality/fields to
  Torznab results.
- `src/quaver/player.py` — `mpv` (JSON IPC) with an `ffplay` fallback.
- `src/quaver/spectrum.py` — loudness bars read from the played file.
- `src/quaver/holds.py` — persistent per-occurrence hold store.
- `src/quaver/settings.py` — service/library settings with old-file migration.

Tests: `pytest tui/tests` runs the TUI offline with fake platforms, indexer,
torrent client and importer.
