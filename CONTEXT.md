# Qobuz Downloader / Music Downloader

Finds music releases on torrent indexers and imports them into a local
library. Spotify, Qobuz, Deezer and Tidal URLs supply metadata only; audio
comes from torrents through qBittorrent.

The Python package and console command are `jukebox`, and the repository is
`Hasanlz/Jukebox` on GitHub.

## Language

### Metadata

**Metadata platform**:
Spotify, Qobuz, Deezer or Tidal — scraped for item metadata, never for
audio. A platform needs no account, login, token, ARL or subscription.
_Avoid_: source, provider, streaming service

**Item**:
Anything addressable by a platform URL: a Track, Album, Artist or Playlist.

**Track**:
A single piece of music named by a metadata platform. It is not itself a
download; it becomes a Wanted occurrence.
_Avoid_: song

**Album**:
A release containing Tracks, with its own artist and year.

**Artist**:
A person or group. An Artist URL expands to that artist's Albums.

**Playlist**:
An ordered list of Tracks. Order and repeated entries are preserved.

**Metadata error**:
A URL resolved, but the platform's metadata could not be read. Never a
request for credentials.

### Acquisition

**Wanted occurrence**:
One requested position in an album, playlist, artist expansion or direct
track. Its identity is stable across playlist reorders:
`(track, platform, native track id)` for a direct track,
`(album, platform, native album id, disc, track number)` for an album track,
and `(playlist, platform, native playlist id, native track id, ordinal)` for a
playlist entry. Two entries of the same track in one playlist are two
occurrences.

**Acquisition**:
The unit searched and downloaded as a whole — usually an album pack, or a
single track when no pack fits. One album pack can satisfy several Wanted
occurrences.
_Avoid_: job, download

**Release**:
A torrent candidate returned by an Indexer, carrying a parsed
format/quality, health (seeders/peers), size and a magnet or `.torrent` URL.

**Indexer**:
A Torznab source behind Prowlarr or Jackett. The tool talks to one or more
Torznab endpoints; a pool searches every configured Prowlarr per-indexer URL
in one run. The aggregator owns per-site authentication and markup.
_Avoid_: tracker, scraper

**Selection**:
Choosing one Release for an Acquisition under the quality ceiling, match
confidence, health and deterministic tie-breaks.

**Fallback**:
Using something other than the first choice — a lower Quality than the
ceiling, a different Release than the first candidate, or an album pack for a
single track. The user is always told when a fallback happened.

**Unmatched**:
A Wanted occurrence with no acceptable Release. It is reported with a
specific reason and stays in the Queue — never silently skipped.

### Audio

**Quality**:
A ladder from lowest to highest: Lossy, CD, Hi-Res 96, Hi-Res 192.

**Lossless**:
FLAC audio. Both CD quality and Hi-Res are Lossless.
_Avoid_: hi-fi, hifi (ambiguous)

**CD quality**:
16-bit FLAC at a sample rate of 48 kHz or less.

**Hi-Res**:
FLAC above CD quality. Hi-Res 96 is at most 96 kHz; Hi-Res 192 is above it.
_Avoid_: hi-fi, hifi

**Lossy**:
MP3, including MP3 320.

**Quality ceiling**:
The highest Quality a Selection may choose, set by `--quality`. It replaces
the old "Preferred Quality" idea: it caps the choice instead of requesting a
particular stream.
_Avoid_: preferred quality, target quality

### Downloading

**Torrent client**:
The external qBittorrent Web API (v2) that downloads a selected Release. The
tool does not embed a BitTorrent client or DHT crawler.

**Import**:
Copying verified audio out of a completed torrent into the local library
with naming, tags and lyrics. Import is idempotent and never overwrites a
different file silently.

**Seed**:
Leaving a completed torrent in qBittorrent after Import. By default the
torrent and its data are removed after Import; `--keep-torrents` leaves it
seeding.

**Partial download**:
A local file or torrent that is not a complete, verified Import. Treated as a
failure and retried or rejected.

**Queue**:
The persistent acquisition store (SQLite or in-memory) holding
acquisitions, wanted occurrences, candidates and torrent hashes across runs.
_Avoid_: playlist, track list

**Resume**:
Running the tool without URLs, or re-running the same URL: completed
Acquisitions are skipped, active torrents are reattached by info hash, and
pending/failed rows are retried without re-reading the source playlists.

**Parallel acquisition**:
Running several Acquisitions at once, up to `--max-parallel`. Each one owns its
torrent, import and space reservation; the Queue guarantees thread-safe access
and reports still list plans in their original order. Downloading, importing
and waiting therefore overlap without changing the identity rules.
_Avoid_: concurrent downloads (ambiguous with peers inside one torrent)

**Naming template**:
A user-defined pattern, with placeholders such as artist, album, title, disc
and year, that determines the names of imported files and directories.
_Avoid_: format string, naming scheme

**Lyrics file**:
A sidecar `.lrc` file, timestamped line by line, saved next to an imported
track when lyrics are found for it.
