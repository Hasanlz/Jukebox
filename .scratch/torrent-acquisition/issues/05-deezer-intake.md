# 05 — Deezer intake from public metadata

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/8
Type: task
Blocked by: 02

## Why

Deezer already has useful public metadata (`api.deezer.com`) and a
track/album/playlist collector, but intake is gated on `DEEZER_ARL` because the
same client also streams. Torrents remove that need: Deezer must resolve all
four item kinds with no ARL, no login and no subscription.

## Scope

- Add a metadata-only Deezer path that uses `https://api.deezer.com` only.
- Cover:
  - track: title, artist, album, duration, ISRC, track/disc position;
  - album: all tracks, disc numbers, release date/year, cover, track total;
  - playlist: all entries, order, duplicates, playlist name;
  - artist: `artist/{id}/albums` (albums, singles, EPs, compilations) expanded
    to tracks.
- Reuse the existing pagination helper for edges capped at 25 items, and page
  artist albums.
- Populate the torrent-matching fields: year from `release_date`, album artist,
  disc number, track total, cover (`cover_xl`), duration.
- Decouple intake from `has_login()`/`ensure_login()`/`DEEZER_ARL`; the ARL and
  encryption code stay untouched until ticket 15.
- Handle Deezer's mixed payloads (albums with `tracks.data`, playlists with
  `tracks.data`, artist album lists with `data`).
- Tests with captured public-API JSON; no ARL, no network.

## Acceptance criteria

- [ ] Deezer track/album/artist/playlist URLs resolve with no `DEEZER_ARL`.
- [ ] An album with more than 25 tracks is fully collected.
- [ ] An artist returns all albums across pages, and each album's tracks.
- [ ] Playlist order and duplicate entries are preserved.
- [ ] `year`, `disc_number`, `track_total`, `isrc`, and cover are populated
      where the API provides them.
- [ ] A 404/private playlist becomes a `metadata error` with the Deezer id.
- [ ] Intake imports no decryption or streaming code.
- [ ] Offline tests cover pagination and the four item kinds.

## Notes

- `_song_data`/gw-light is streaming-only and must not be called by intake.
- Public track objects sometimes nest a partial album; do not issue an album
  request per track for a playlist unless the planner needs album grouping.
  Carry the nested album title and fill the rest lazily.
