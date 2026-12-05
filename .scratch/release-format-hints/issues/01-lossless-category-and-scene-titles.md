# 01 — Lossless category hints and scene-title metadata

Status: ready-for-agent

## Acceptance

- [x] `Kanye West - 2008 - 808s & Heartbreak-PatruDoi` with category `3040`
      parses as artist `Kanye West`, album `808s & Heartbreak`, year 2008,
      format `FLAC`, and is selectable under a Hi-Res ceiling.
- [x] An MP3 title with the same (lossless) category stays MP3.
- [x] A feed that lists both `3010` and `3040` does not turn a codec-less
      title into FLAC.
- [x] `2003 Linkin Park Meteora [German Vinyl 24 192 FLAC][marmalin]` parses
      as 24/192, and the album gate no longer fails on the brackets.
- [x] `Linkin Park - Meteora [HDTracks 24-48 FLAC][2003]` parses to album
      `Meteora`.
- [x] The matcher ranks the 24/192 vinyl above the 24/48 WEB FLAC.
- [x] Full test suite green.

## Comments

Fixed in `_release.py` (`_category_lossless_hint`, spaced-year extraction,
tech-bracket and uploader-bracket handling, scene-tail tags, spaced depth/rate
pair) with parser and matcher tests. Verified against the live Torznab feeds:
Heartless selects the PatruDoi CD FLAC; Numb selects the 24/192 German vinyl.
