# 06 — Tidal intake from public metadata

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/9
Type: task
Blocked by: 02

## Why

Tidal's client already has a public partner token that reads track/album/playlist
metadata without a login, but the collector still treats "no cached login" as
"refuse the URL". Torrents need Tidal only as a metadata source, so every URL
kind must work anonymously, including artist discographies.

## Scope

- Add a metadata-only Tidal path using the public partner token:
  - track: `tracks/{id}`;
  - album: `albums/{id}` + `albums/{id}/tracks`, disc numbers, year;
  - playlist: `playlists/{id}` + paged tracks, order, duplicates;
  - artist: `artists/{id}` + `artists/{id}/albums`, then each album's tracks.
- Populate torrent-matching fields: `year` (`releaseDate`), album artist,
  `disc_number` (`volumeNumber`), `track_total`, ISRC, duration, cover.
- Page artist album and playlist resources with the existing `_get_items`.
- Remove the login gate from intake; keep `ensure_login`/stream for ticket 15
  only.
- Handle Tidal response shapes where album tracks carry `album` vs
  `albumTitle`, and playlist items are wrapped.
- Tests with captured partner-API JSON; no login, no network.

## Acceptance criteria

- [ ] Tidal track/album/artist/playlist URLs resolve with no cached login.
- [ ] An artist URL returns all albums across pages, and each album's tracks.
- [ ] Multi-disc albums carry the volume/disc number.
- [ ] Playlist order and duplicates are preserved.
- [ ] Year, ISRC, cover and track total are populated where present.
- [ ] No call to `ensure_login`, `has_login`, or the playback endpoint occurs
      during intake.
- [ ] A 404 maps to `metadata error` with the Tidal id.
- [ ] Offline tests cover the four item kinds and pagination.

## Notes

- The partner token is public and already in `tidal/live.py`; do not move it to
  configuration.
- Tidal's search is no longer needed for cross-platform matching. Do not build
  an artist page scraper if the public API already returns albums.
