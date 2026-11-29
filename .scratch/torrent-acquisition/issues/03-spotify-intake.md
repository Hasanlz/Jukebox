# 03 — Spotify intake: track, album, artist, playlist

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/6
Type: task
Blocked by: 02

## Why

Spotify is the most common way users share music, but today it is only a
metadata input to the Qobuz matcher. The embed adapter returns no album for a
track or playlist entry, has no artist discography, and the matcher layer will
be removed. Spotify must become a first-class **metadata platform**: track,
album, artist and playlist URLs, with no Spotify user login and no audio
download.

## Scope

- Extract Spotify metadata from `match/` into a new `spotify/` package:
  - `EmbedSpotify`: public `open.spotify.com/embed/...` pages for track, album,
    playlist.
  - `SpotifyWeb`: the existing client-credentials client, extended with
    `artist`, `artist_albums`, `album_tracks`, full `track` objects.
  - A factory: use `SpotifyWeb` when `SPOTIFY_CLIENT_ID` and
    `SPOTIFY_CLIENT_SECRET` are set; otherwise use `EmbedSpotify` and whatever
    public partner endpoint can supply the missing data.
- Track URLs: title, artists, album, album artist, year, disc number, track
  number, track total, duration, ISRC, cover.
- Album URLs: album fields plus every track; disc numbers for multi-disc
  releases; `track_total`.
- Playlist URLs:
  - ordered entries, duplicates preserved;
  - playlist name and track count;
  - album enrichment per entry (Web API when credentials exist; a bounded,
    cached public fallback otherwise);
  - the existing >100-track path is preserved.
- Artist URLs:
  - artist name/id;
  - album list (albums, singles, EPs, compilations) in release order;
  - each album resolved to tracks.
- Respect rate limits: cache per-id lookups within a run, bounded concurrency,
  retry 429/5xx with backoff.
- Never require a Spotify user login, cookie, or premium account.
- Tests over captured embed JSON and captured Web API JSON; no live requests.

## Acceptance criteria

- [ ] `spotify:track`, `album`, `artist`, `playlist` URLs all resolve through
      the intake router.
- [ ] A playlist of 1000+ tracks returns every entry in order, including a
      repeated track twice.
- [ ] Album name and album artist are populated for playlist entries when the
      configured adapter can provide them; when they cannot, they are `None`
      and the planner still works at track level.
- [ ] An artist URL returns every album the adapter advertises, and each
      album's tracks carry disc/track numbers.
- [ ] No Spotify login or user OAuth flow exists in the code path.
- [ ] Missing/expired client credentials fall back to the public path rather
      than failing the whole run.
- [ ] A 429 response is retried with backoff and does not drop a track.
- [ ] Fixture tests run offline and cover multi-disc albums, locale URLs,
      playlists with unavailable tracks, and non-Latin titles.

## Notes

- If the public embed path cannot provide artist discographies, the documented
  fallback is optional `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET`; the CLI
  error must name them. Do not scrape a logged-in page.
- Spotify serves no downloadable audio. There must be no `stream` or `qualities`
  method in this package.
- `spotapi`/`redis`/`pymongo` are optional today; do not make them mandatory
  just for artist metadata.
