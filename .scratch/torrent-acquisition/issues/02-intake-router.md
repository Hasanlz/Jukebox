# 02 — URL intake router and metadata contract

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/5
Type: task
Blocked by: 01

## Why

`cli._collect` currently special-cases `qobuz.com`, then `collect.is_native`
(Tidal/Deezer track/album/playlist only), then sends everything else to the
Spotify matcher. Artist URLs only work for Qobuz, and every path is entangled
with streaming credentials. The new tool needs one router that accepts
track/album/artist/playlist URLs from all four platforms, resolves metadata with
no subscription, and produces the normalized objects the torrent planner needs.

## Scope

- Create `intake/` with:
  - `MetadataPlatform` protocol: `parse_url`, `track`, `album`, `artist`,
    `artist_albums`, `artist_tracks`, `playlist`, `playlist_tracks`,
    `cover_url`.
  - `route(url) -> (platform, kind, native_id)` with a platform registry.
  - `collect(url) -> IntakeResult` returning normalized tracks plus
    per-item metadata and explicit failures.
  - Shared URL helpers for short/share links and redirect resolution.
- Supported URL shapes (minimum):
  - Spotify: `open.spotify.com/intl-xx/(track|album|artist|playlist)/<id>`,
    `open.spotify.com/...`, `spotify.link/...`, `spoti.fi/...`.
  - Qobuz: `open.qobuz.com/(track|album|artist|playlist|interpreter)/...`,
    `play.qobuz.com/...`, `www.qobuz.com/<locale>/...`,
    `qobuz.com/...` with trailing slugs/query strings.
  - Deezer: `deezer.com/<locale>/(track|album|artist|playlist)/<id>`,
    `link.deezer.com/...`, `deezer.page.link/...`.
  - Tidal: `tidal.com/(browse/)?(track|album|artist|playlist)/<id>`,
    `listen.tidal.com/...`, `tidal.com/...` with locale prefixes.
- Artist expansion:
  - resolve all albums in platform order, then each album's tracks;
  - deduplicate reissues only when the platform does (no guessing);
  - preserve album provenance so each album becomes its own acquisition;
  - tolerate a single album failing without aborting the artist.
- Playlist expansion:
  - preserve order and duplicates;
  - carry playlist name for `collection`;
  - expose per-entry album metadata when the platform provides it.
- Mixed URLs in one invocation; one bad URL does not abort the rest.
- No login, ARL, token, or subscription check anywhere in intake.
- Move `match/live.py`'s `_normalize`, `_clean_title`, `_similarity`,
  `_duration_score` into a neutral shared module (for ticket 09); do not delete
  the old matcher until ticket 15.
- Tests for every URL shape and each expansion kind with fixture payloads; no
  network.

## Acceptance criteria

- [ ] A single `collect()` call accepts a mixed list of Spotify, Qobuz, Deezer
      and Tidal track/album/artist/playlist URLs.
- [ ] All 16 platform × kind combinations route to the right adapter method.
- [ ] Locale-prefixed and short/share URLs resolve to the same item as their
      canonical URL.
- [ ] An artist URL expands to albums, and each track carries its album,
      album artist, disc and track number.
- [ ] A playlist with a repeated track returns both entries in order.
- [ ] A playlist entry whose platform exposes album metadata carries it; a
      missing album is a nullable field, never an empty-string sentinel.
- [ ] A failing URL records a `metadata error` reason and the remaining URLs
      still resolve.
- [ ] No intake code imports or calls `stream`, `qualities`, `has_login`,
      `ensure_login`, `DEEZER_ARL`, or any Qobuz/Tidal credential path.
- [ ] Tests use only captured fixtures; no live requests.

## Notes

- Platform adapters are tickets 03–06. This ticket ships the protocol, router,
  shared URL handling and a fake adapter used by the tests.
- Short-link resolution must follow redirects only for known platform hosts and
  must not follow an arbitrary URL supplied by the page.
- Qobuz and Deezer URLs may carry slugs after the id; parse the numeric id, not
  the last path segment blindly.
