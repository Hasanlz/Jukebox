# 08 — Release-name parser and quality classifier

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/11
Type: task
Blocked by: 01

## Why

Torrent titles are the only reliable pre-download description of what a release
contains: `Artist - Album (2019) [FLAC 24-96]`, `Artist-Album-2019-WEB-FLAC`,
`VA - Compilation (2005) [MP3 320]`. Quality selection, album matching and
track mapping all depend on extracting format, bit depth, sample rate, year,
edition, media and disc/track counts from that string without trusting a
tracker's inconsistent category.

## Scope

- Create `torrent/_release.py`:
  - `parse_release(title, release)` → `ParsedRelease` with artist, album/title,
    year, edition tags, media, format, bitrate, bit depth, sample rate, disc
    count, track count, quality, confidence, warnings.
  - `classify_quality(parsed) -> Quality | None`.
- Recognise, at minimum:
  - formats/codecs: `FLAC`, `MP3`, `ALAC`/`M4A` (classified unsupported),
    `WAV`, `APE`, `OGG`, `AAC`, `OPUS`;
  - bit depth/sample rate: `16/44.1`, `16-44`, `24/96`, `24-96`,
    `24bit-192kHz`, `[24/44]`, `96kHz`, `44.1kHz`, `192`;
  - bitrate: `320`, `320kbps`, `V0`, `V2`, `192`, `128`;
  - media: `WEB`, `WEB-DL`, `CD`, `CDR`, `Vinyl`, `DVD`, `SACD`, `Blu-ray`,
    `Digital`;
  - editions: `Deluxe`, `Expanded`, `Remastered`, `Anniversary`, `Mono`,
    `Stereo`, `Live`, `Bootleg`, `Demo`, `Instrumental`, `Karaoke`,
    `Soundtrack`/`OST`, `Score`;
  - year `1900–2099` in parentheses/brackets, and scene-style
    `Artist-Album-2019-GROUP`;
  - `VA`/`Various Artists` and multi-disc markers (`CD1`, `Disc 2`, `1-01`).
- Quality mapping (matches the spec):
  - `MP3` (any bitrate) → `LOSSY`;
  - `FLAC` 16-bit, sample rate ≤ 48 kHz → `CD`;
  - `FLAC` >16-bit, sample rate ≤ 96 kHz → `HIRES_96`;
  - `FLAC` >16-bit, sample rate > 96 kHz → `HIRES_192`;
  - `FLAC` with unknown depth/rate → `None` (probe after download);
  - anything else → `None` + `unsupported_format` warning.
- Parsing must be conservative: return lower confidence instead of inventing a
  field. A missing year or edition is normal.
- Handle scene separators (`-`, `.`, `_`), bracketed groups, multiple spaces,
  and non-Latin text without destroying it.
- Table-driven tests with at least 60 real-world-style names covering every row
  above, plus negative cases (video releases, games, `MP3 128`, `FLAC 24/192`
  vs a `CD` FLAC, `24bit` without a sample rate, `Deluxe Edition`).

## Acceptance criteria

- [ ] A title's format/depth/rate yields the expected `Quality` or `None`.
- [ ] `MP3 320` is `LOSSY`; `MP3 128` is also `LOSSY` but marked lower bitrate.
- [ ] `FLAC 16/44.1` is `CD`; `FLAC 24/44.1` and `FLAC 24/96` are `HIRES_96`;
      `FLAC 24/192` is `HIRES_192`.
- [ ] Unknown FLAC specs produce `None`, never a guessed tier.
- [ ] Year, edition, media, artist and album are extracted where present, with
      confidence and warnings.
- [ ] `VA`/multi-disc/`CD1` titles parse without treating `CD1` as `CD`.
- [ ] Non-audio titles (movie, game, software) are flagged `not_music`.
- [ ] The parser never raises on arbitrary text; it returns a low-confidence
      result.
- [ ] Tests are pure functions over strings; no HTTP or files.

## Notes

- Do not couple the parser to one tracker's naming scheme. Torznab categories
  are a hint, not truth; a title that says `FLAC` wins over a `MP3` category.
- Post-download verification (ticket 12) is authoritative; this parser only
  ranks candidates.
