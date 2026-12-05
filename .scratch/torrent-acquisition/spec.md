# Torrent acquisition backend — four metadata platforms, one download path

Status: ready-for-agent
Date: 2026-11-29

## Problem

The downloader is built around paid streaming platforms. It needs Qobuz
credentials to do anything, can only download what those catalogs stream, and
every new catalog is another streaming integration. The user wants the
opposite shape:

> Paste a music URL from Spotify, Qobuz, Deezer, or Tidal — a track, album,
> artist, or playlist — scrape its metadata, find a matching release on
> torrent indexers, download it with qBittorrent, and import it into the local
> library using the quality logic I chose.

The four platforms become **metadata sources only**. They are not download
sources, no music subscription is required, and the existing Qobuz/Tidal/Deezer
streaming engine is retired.

## Locked decisions

| Decision | Choice |
|---|---|
| Download backend | Torrents only — streaming downloads removed |
| Torrent client | External qBittorrent Web API (v2) |
| Indexer access | One Torznab endpoint served by Prowlarr or Jackett |
| Metadata platforms | Spotify, Qobuz, Deezer, Tidal — public metadata, no subscription |
| Item kinds | Track, album, artist, playlist, from any of the four platforms |
| Issue tracking | Local `.scratch/torrent-acquisition/` plus mirrored GitHub issues |

## User-facing contract

### Inputs

URLs from all four platforms can be mixed in one command. Each platform must
accept track, album, artist, and playlist URLs, including share/short links and
locale-prefixed paths.

| Input | Behaviour |
|---|---|
| track URL | one wanted track; prefer a single-track torrent, else the album pack |
| album URL | every track on the album, satisfied by one album release |
| artist URL | every album by the artist, each album treated as its own acquisition |
| playlist URL | every track in playlist order, grouped by album where the platform exposes it |
| no URL | resume the persisted queue |

### Requirements

- A reachable qBittorrent Web UI (`QBITTORRENT_URL`) with credentials.
- One or more Torznab endpoints (`TORRENT_INDEXER_URL`, newline- or
  semicolon-separated) and an API key. Prowlarr's per-indexer Torznab URLs and
  Jackett's all-indexers Torznab URL both work.
- No Qobuz, Tidal, or Deezer subscription, login, token, or ARL.
- Optional Spotify client credentials may enrich metadata (full track objects
  and artist discographies); the public embed path must still work without them.

### Quality logic

`--quality` remains a **ceiling**, with the existing ladder:

```
LOSSY < CD < HIRES_96 < HIRES_192
```

Release classification (from the torrent name before download, confirmed from
the audio after download):

| Audio | Tier |
|---|---|
| MP3 320 (or lower MP3) | `LOSSY` |
| FLAC 16-bit, sample rate ≤ 48 kHz | `CD` |
| FLAC >16-bit, sample rate ≤ 96 kHz | `HIRES_96` |
| FLAC >16-bit, sample rate > 96 kHz | `HIRES_192` |
| unknown / mislabeled | probed after download; actual tier wins |

Rules:

1. Lossless is the default. `LOSSY` releases are considered only with
   `--allow-lossy`.
2. Never choose a tier above `--quality`. If only higher-quality releases
   exist, report `only above quality ceiling` and suggest `--allow-better`.
3. `--allow-better` permits exceeding the ceiling, and the completion line says
   so.
4. Within the ceiling, prefer the highest tier, then the best match, then the
   healthiest torrent, then the smaller payload, then a stable hash
   tie-break.
5. A download whose **actual** bit depth/sample rate differs from its parsed
   title is classified by the actual audio. A release that violates the
   ceiling after download is rejected and the next candidate is tried.
6. No transcoding. We never turn Hi-Res into CD to satisfy a cap.

### Reporting

Each wanted item ends in exactly one visible state:

- `queued` — metadata resolved, waiting for a release
- `downloading` / `importing` — with torrent progress
- `done` — imported path, actual quality, and `from <indexer>`
- `skipped` — already complete in the queue
- `unmatched` — with a specific reason (see error taxonomy)

A fallback is always stated: lower quality than requested, a different release
than the first choice, or an album pack used for a single track.

### Resume and retries

- Re-running the same URL skips completed acquisitions and resumes inspecting
  the still-active torrent by its hash; it does not re-add it.
- Running with no URLs drains pending/failed acquisitions from the queue.
- A failed torrent does not fail the acquisition while another candidate
  remains.
- Five consecutive hard failures stop the run (existing circuit-breaker
  behaviour), leaving the queue intact.

### Non-goals

- Streaming, stream-ripping, DRM removal, or any platform audio download.
- Transcoding, downsampling, or re-encoding.
- A built-in BitTorrent client or DHT crawler.
- Direct scraping of individual torrent sites; the Torznab aggregator owns
  indexer-specific authentication and markup.
- Private-tracker ratio automation beyond what qBittorrent already does.
- Subtitle/lyrics acquisition changes; lyrics keep working from LRCLIB/NetEase.
- Automatic library organisation outside the existing naming templates.

## Architecture

```
URL ──▶ intake ──▶ wanted occurrences ──▶ planner ──▶ Torznab search
         │                                      │              │
   platform adapter                     group by album   release parser
         │                                      │              │
   metadata model ────────────────────────▶ selection ◀────────┘
                                                 │
                                          qBittorrent
                                                 │
                                         import + verify
                                                 │
                                        naming/tags/lyrics
```

### Intake

A `MetadataPlatform` protocol exposes:

- `parse(url) -> (kind, native_id)` for track/album/artist/playlist
- `track(native_id)`, `album(native_id)`, `artist(native_id)`,
  `playlist(native_id)`
- `artist_albums(native_id)` and `artist_tracks(native_id)` for expansion
- `playlist_tracks(native_id)` with positions

Adapters live under a new `intake/` package, one per platform. They return
normalized `Track`/`Album`/`Artist`/`Playlist` objects carrying **provenance**
(`platform`, native id, URL) and the fields torrent matching needs:
`title`, `artist`, `album_artist`, `album`, `year`, `disc_number`,
`track_number`, `track_total`, `duration_seconds`, `isrc`, `cover_url`.

No cross-platform matcher. The URL's platform *is* the metadata source. The
existing `match/` package is dissolved; only its text-normalisation and
similarity helpers survive (moved to a shared module used by torrent matching).

### Wanted occurrence identity

A queue row is a **wanted occurrence**, not a platform track id. Its identity
is stable across playlist reorders:

- direct track: `(track, platform, native track id)`
- album track: `(album, platform, native album id, disc, track number)`
- playlist entry: `(playlist, platform, native playlist id, native track id,
  occurrence ordinal)`

The same track appearing twice in a playlist is two occurrences, both retained
(the open `queue-reconciliation` concern). One imported file may satisfy several
occurrences only when they point at the same album/disc/track; the queue records
which occurrence produced the file.

### Queue v2

The SQLite queue grows into an acquisition store. Conceptually:

- `acquisitions` — one row per album/track group: title, artist, year,
  platform provenance, state, selected release, attempts.
- `wanted` — one row per wanted occurrence: provenance identity, album
  grouping key, state, imported path, failure reason.
- `candidates` — releases seen for an acquisition, with parsed quality/score,
  selected/rejected flag and reason.
- `torrents` — active and historical qBittorrent hashes, save path, state.

Statuses: `pending`, `searching`, `downloading`, `importing`, `complete`,
`failed`, `unmatched`. The public `Queue` API is extended with acquisition and
torrent operations; `InMemoryQueue` and `SqliteQueue` keep behavioural parity.

Migration: open existing `.queue.sqlite3`, add tables/columns, preserve
`COMPLETE` rows, convert old pending/failed rows into track-level
acquisitions. Bare ids are Qobuz ids; `tidal:`/`deezer:` prefixes retain their
platform. Old rows may need a metadata refresh on first retry; they are never
deleted.

### Acquisition planning

- Group wanted tracks by `(normalised album_artist, normalised album, year?)`
  when the platform exposes album data. Two or more tracks from one album, or
  an album URL, prefer an album pack.
- A single track may still use an album pack when no track torrent exists; the
  importer extracts only the wanted file(s).
- A pack downloaded once satisfies every wanted track from that album, including
  tracks requested by a later playlist.
- Album packs that are missing tracks satisfy what they contain; the rest stay
  pending and another candidate is tried.
- Artist URLs expand to albums in platform order; `--limit` caps tracks
  downloaded this run but does not silently discard albums from the queue.
- Playlists preserve order for naming and numbering.

### Release parsing and matching

The parser extracts from a release title (and Torznab attributes when present):
artist, album/title, year, edition, media (CD/WEB/Vinyl), format
(FLAC/MP3), bit depth, sample rate, bitrate, disc count, track count.

The matcher scores a release against an acquisition:

- normalised album/title similarity
- normalised artist/album-artist similarity
- year agreement (±1)
- track-count agreement when known
- duration agreement for single-track releases
- penalties for live/karaoke/cover/tribute/instrumental/incomplete releases
- a compilation/Various Artists allowance, using album name and year rather
  than a performer credit

Thresholds and rejection reasons are explicit and testable. Matching uses the
same Unicode-aware normalisation as the current matcher.

### Torrent client and import

- Torznab results are converted to a canonical `Release` (magnet or `.torrent`
  download URL, info hash, size, seeders, indexer, categories).
- qBittorrent receives magnet links directly; when only an authenticated
  `.torrent` URL exists, the tool downloads the `.torrent` bytes and adds them.
- Each download gets its own save path (category or `<save>/<infohash>`) so
  concurrent releases cannot collide.
- The importer waits for completion, enumerates files, safely extracts
  `.zip`/`.rar` archives when present, maps files to wanted tracks using tags,
  filenames, disc/track numbers and durations, verifies FLAC/MP3 with mutagen,
  then writes the final file through the existing `Naming`, tags and lyrics
  pipeline.
- Archive extraction is path-traversal-safe and size-capped; no file is
  executed. Symlinks are refused.
- After import, torrents are removed with their data by default; `--keep-torrents`
  leaves them seeding. Both choices are explicit in output.
- Import is idempotent: a crash mid-import can be re-run without duplicating
  files or losing a completed one.

### Error taxonomy

Every unmatched/failed occurrence reports one of:

- `indexer error` — retryable transport/API failure
- `no release found` — search returned nothing above threshold
- `below match threshold` — candidates existed but none confident enough
- `only lossy (needs --allow-lossy)`
- `only above quality ceiling (needs --allow-better)`
- `no seeders` — all candidates unhealthy
- `download failed` — qBittorrent error/stall/timeout
- `import failed` — archive, mapping, corruption, or quality mismatch
- `unsupported archive` — extraction tooling unavailable
- `metadata error` — URL resolved but platform metadata could not be read

### Security

- Treat every torrent filename and archive member as untrusted input.
- Reject absolute paths, `..` segments, symlinks, device files and archive
  bombs while extracting.
- Never execute files from a torrent; never shell out with unquoted names.
- Never log indexer keys, qBittorrent passwords, cookies, or tracker passkeys.
- Download URLs from a private indexer may embed credentials; redact query
  strings in verbose logs.

### Package layout (target)

```
src/qobuz_downloader/
  domain.py              # Track/Album/Artist/Playlist + Release + Quality
  intake/                # URL routing + four metadata adapters
  torrent/
    _indexer.py          # Torznab client
    _release.py          # release-name parser + quality classifier
    _match.py            # release scoring/selection
    _qbittorrent.py      # Web API client (TorrentClient protocol)
    _planner.py          # album grouping, candidate order, reuse
    _acquire.py          # orchestration + resume
    _import.py           # extraction, mapping, verification, library write
  queue/                 # acquisition store v2
  naming/                # existing, extended with {disc}/{year}
  lyrics/                # unchanged
  qobuz/ tidal/ deezer/  # metadata-only clients
  spotify/               # extracted from match/ and extended with artist
```

Removed at the end: `engine/`, `source/`, `collect.py`, `match/_catalog.py`,
streaming methods, device logins, Deezer decryption, and their dependencies.

## Testing

- Unit tests for every adapter with captured JSON fixtures; no network.
- Table-driven parser tests using real-world release names (scene, WEB, CD,
  Vinyl, VA, multi-disc, non-Latin, deluxe/remaster, MP3 320, 24/96, unknown).
- Matcher/selection tests for ceiling enforcement, lossy opt-in, seeders,
  deterministic tie-breaks and each rejection reason.
- Torznab and qBittorrent clients tested against a local fake HTTP server;
  never a real instance.
- Importer tests with generated FLAC/MP3 bytes, archives, path-traversal
  attempts, mislabeled quality, missing tracks and partial imports.
- Queue tests for migration, occurrence identity, playlist duplicates and
  resume; parity between in-memory and SQLite.
- An end-to-end harness (ticket 16) drives the whole flow with fake indexer,
  fake qBittorrent and a fixture URL, deterministically and offline.

## Tickets

| # | Ticket | Blocked by |
|---|---|---|
| 01 | Torrent-native domain model and queue v2 | — |
| 02 | URL intake router and metadata contract | 01 |
| 03 | Spotify intake: track, album, artist, playlist | 02 |
| 04 | Qobuz intake without a subscription | 02 |
| 05 | Deezer intake from public metadata | 02 |
| 06 | Tidal intake from public metadata | 02 |
| 07 | Torznab indexer client (Prowlarr/Jackett) | 01 |
| 08 | Release-name parser and quality classifier | 01 |
| 09 | Release matcher and selection policy | 07, 08 |
| 10 | qBittorrent Web API client | 01 |
| 11 | Acquisition planner and orchestrator | 02, 09, 10 |
| 12 | Import, extraction and verification pipeline | 01, 10 |
| 13 | CLI overhaul and configuration | 03–12 |
| 14 | TUI adaptation and local playback | 13 |
| 15 | Docs, ADR, and streaming decommission | 13, 14 |
| 16 | Offline end-to-end harness | 07, 10, 13 |

## Assumptions and open questions

- Prowlarr's Torznab endpoint is the supported path; its aggregate JSON search
  API is not required. Jackett's all-indexers Torznab endpoint is equivalent.
- qBittorrent 4.6+ Web API v2 is the baseline. The client is written behind a
  protocol so Transmission can be added later.
- Spotify's public embed pages do not expose an artist discography. Ticket 03
  must either use optional client credentials or a rate-limited page scrape;
  no Spotify user login is ever required.
- Many music releases are archived (`.rar`/`.zip`). Import support is in scope;
  if `unrar`/`7z` is unavailable, the result is `unsupported archive`, not a
  silent skip.
- The project name `qobuz-downloader` is now inaccurate. Renaming the Python
  package is out of scope for this effort; a console alias and README framing
  are decided in ticket 15.

## Glossary additions

- **Metadata platform**: Spotify, Qobuz, Deezer, or Tidal — scraped for item
  metadata, never for audio.
- **Wanted occurrence**: one requested position in an album, playlist, artist
  expansion, or direct track.
- **Acquisition**: the unit searched and downloaded as a whole, usually an
  album or a single track.
- **Release**: a torrent candidate with a parsed format/quality and health.
- **Indexer**: a Torznab source behind Prowlarr or Jackett.
- **Import**: copying verified audio out of a completed torrent into the local
  library with naming, tags, and lyrics.
- **Seed**: leaving a completed torrent in qBittorrent after import.

## GitHub mirror

The spec and every ticket are mirrored as GitHub issues:

- Spec issue: https://github.com/Hasanlz/qobuz-downloader/issues/3
- 01: https://github.com/Hasanlz/qobuz-downloader/issues/4
- 02: https://github.com/Hasanlz/qobuz-downloader/issues/5
- 03: https://github.com/Hasanlz/qobuz-downloader/issues/6
- 04: https://github.com/Hasanlz/qobuz-downloader/issues/7
- 05: https://github.com/Hasanlz/qobuz-downloader/issues/8
- 06: https://github.com/Hasanlz/qobuz-downloader/issues/9
- 07: https://github.com/Hasanlz/qobuz-downloader/issues/10
- 08: https://github.com/Hasanlz/qobuz-downloader/issues/11
- 09: https://github.com/Hasanlz/qobuz-downloader/issues/12
- 10: https://github.com/Hasanlz/qobuz-downloader/issues/13
- 11: https://github.com/Hasanlz/qobuz-downloader/issues/14
- 12: https://github.com/Hasanlz/qobuz-downloader/issues/15
- 13: https://github.com/Hasanlz/qobuz-downloader/issues/16
- 14: https://github.com/Hasanlz/qobuz-downloader/issues/17
- 15: https://github.com/Hasanlz/qobuz-downloader/issues/18
- 16: https://github.com/Hasanlz/qobuz-downloader/issues/19
