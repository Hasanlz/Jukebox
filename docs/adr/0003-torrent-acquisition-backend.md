# 3. Torrent acquisition backend

Date: 2026-11-29

## Status

Accepted, except for the naming decision, which
[ADR 0004](0004-rename-to-jukebox.md) supersedes.

## Context

The downloader was built around paid streaming platforms: it required Qobuz
credentials to do anything, could only download what those catalogs streamed,
and every new catalog was another streaming integration. The requested shape
is the opposite: paste a Spotify, Qobuz, Deezer or Tidal URL — a track, album,
artist or playlist — read its metadata, find a matching release on a torrent
indexer, download it with qBittorrent, and import the audio into the local
library under a user-chosen quality policy.

Keeping both models would leave users configuring Qobuz accounts that do
nothing and maintainers supporting two download paths. This ADR records the
four locked decisions that replaced the streaming engine, and the naming
decision that keeps the change reversible.

## Decision

### 1. Torrents only

Streaming downloads, stream-ripping, DRM removal and platform audio downloads
are removed. `engine/`, `source/`, `collect.py`, `match/`, the Qobuz/Tidal/
Deezer streaming clients, device logins, ARL handling and Blowfish decryption
are deleted. The shared text helpers survive in `text.py`; the importer's tag
writer and byte-source abstraction move to `tags.py` and `bytesource.py`.

The four platforms become **metadata sources only**: public catalog data, no
subscription, login, token or ARL. Spotify's optional client credentials only
enrich metadata.

### 2. External qBittorrent Web API

Downloads are handed to an external qBittorrent 4.6+ Web UI through its v2
API. The client is written behind a `TorrentClient` protocol so another
client can be added later, but no BitTorrent client or DHT crawler is built
in.

### 3. One or more Torznab endpoints

Indexer access goes through Torznab endpoints served by Prowlarr or Jackett.
Both Prowlarr's per-indexer URL and Jackett's all-indexers URL work. Because
Prowlarr has no all-indexers Torznab feed, the configuration may list several
per-indexer URLs (newline- or semicolon-separated); a pool searches all of
them and merges the results by info hash. The tool does not scrape individual
torrent sites: the aggregator owns per-site authentication and markup, and its
API key is the only indexer secret we handle.

### 4. Metadata-only platforms

Spotify, Qobuz, Deezer and Tidal adapters live under `intake/` and implement
one `MetadataPlatform` protocol. They return normalized `Track`/`Album`/
`Artist`/`Playlist` objects with provenance and the fields release matching
needs. A URL's platform is its metadata source; there is no cross-platform
matcher.

### Naming

The project name `qobuz-downloader` is now inaccurate, but renaming the Python
package and repository is a large, breaking change with no user benefit. Keep
both, add a `music-downloader` console-script alias, and document
`qobuz-downloader` as the compatible command. The alias is the reversible
step; a package rename can happen later if it ever earns its cost.

## Why not a built-in client or site scrapers

- A correct BitTorrent client (DHT, peer wire protocol, piece verification,
  ratio rules) is a project of its own. qBittorrent already does it well and
  users already run it.
- Scraping each torrent site means maintaining markup, cookies, Cloudflare
  bypasses and per-site auth forever. Torznab centralizes that in Prowlarr or
  Jackett, which users already operate.
- Keeping the tool at the metadata/search/import boundary makes it testable
  offline with fake indexers and fake torrent clients.

## Consequences

- Users need qBittorrent and a Torznab endpoint, and no music subscription.
- Quality is decided from the release name before download and from the
  actual audio after download; mislabeled releases are reclassified.
- Archive handling is optional (`rarfile`, `py7zr`, or a system extractor)
  and an unavailable extractor is an explicit `unsupported archive` result.
- The queue schema migrates to an acquisition store; old rows are preserved
  and converted, never deleted.
- The console command is available as both `music-downloader` and
  `qobuz-downloader`.
