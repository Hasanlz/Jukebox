# 04 — Qobuz intake without a subscription

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/7
Type: task
Blocked by: 02

## Why

The tool currently refuses to start without `QOBUZ_USER_AUTH_TOKEN` or
email/password, and `LiveQobuz.login` rejects free accounts
(`"free accounts cannot download tracks"`). With torrents as the download path,
Qobuz is only a metadata source: a Qobuz URL must resolve without any account,
subscription, or token from the user.

## Scope

- Add a metadata-only `QobuzMetadata` path (inside `qobuz/` for now):
  - discover the current app id via the existing `_secrets` bundle scraping;
  - obtain whatever anonymous/public token the web player uses, cache it for
    the process, and refresh it when a request returns 401;
  - fall back to app-id-only requests if Qobuz serves metadata that way.
- Cover all four item kinds through the existing parsers:
  - track (`track/get`)
  - album (`album/get`, all tracks, disc numbers)
  - playlist (`playlist/get`, paged)
  - artist (`artist/get` + `artist/getAlbums` or the existing
    `_artist_albums`) expanded to albums and tracks.
- Populate torrent-matching metadata: year, album artist, disc number, track
  total, ISRC, cover URL, duration.
- Remove every subscription/credential check from the intake path; keep the
  streaming methods for ticket 15 only, behind code that intake never imports.
- Do not prompt for email/password, do not read `QOBUZ_EMAIL`,
  `QOBUZ_PASSWORD`, `QOBUZ_USER_AUTH_TOKEN`, `QOBUZ_APP_ID` or
  `QOBUZ_APP_SECRET` in the metadata path.
- Cache artist album pages within a run; retry the existing retryable statuses.
- Tests with mocked HTTP: bundle page, token discovery, each item kind, a 401
  refresh, and an artist with several albums.

## Acceptance criteria

- [ ] A Qobuz track/album/artist/playlist URL resolves with no `QOBUZ_*`
      environment variables and no account.
- [ ] A free Qobuz account is irrelevant: no code path inspects
      `credential.parameters`.
- [ ] Artist URLs expand to every album returned by the platform, with each
      album's tracks.
- [ ] Album tracks carry disc numbers and track totals.
- [ ] An expired anonymous token triggers one refresh and the request succeeds.
- [ ] A definitive 404 maps to a `metadata error`, not a credential error.
- [ ] Intake never imports `qobuz.live`'s streaming methods.
- [ ] Offline tests cover the four item kinds and the token refresh.

## Notes

- Qobuz may rate-limit anonymous metadata; keep the existing backoff and add a
  small request budget. Do not hammer the API while enriching a 1000-track
  playlist.
- If an anonymous token cannot be obtained in some region, the error must say
  "Qobuz metadata unavailable" and include the HTTP status, not ask for a
  login.
