# Release format hints and scene-title parsing

## Problem

Two lossless releases were rejected before quality was considered:

- `Kanye West - 2008 - 808s & Heartbreak-PatruDoi` (TPB, FLAC CD) — the name
  carries no `FLAC` token, so the parser classified the format as unknown and
  the matcher rejected it as `unsupported format`. The Torznab category
  (`3040`, Audio/Lossless) was ignored.
- `2003 Linkin Park Meteora [German Vinyl 24 192 FLAC][marmalin]` (1 seeder,
  24/192) — the leading year prevented an artist/album split, and the
  `[German Vinyl 24 192 FLAC]` / `[marmalin]` brackets stayed in the album
  name, so the album gate scored it 0.0 (`below match threshold`).

Additionally, a `24 192` depth/rate pair without `bit`/`kHz` was not read as a
Hi-Res spec.

## Behaviour

1. When a title names no codec, a lossless Torznab category (`3040`, or a
   category name containing `lossless`/`flac`) implies FLAC. A title that
   names MP3 wins over the category, and a simultaneous MP3 category cancels
   the hint. The parsed result carries `format_from_category` and
   `unknown_flac_spec`; the importer still probes the bytes and rejects a
   non-FLAC payload before import.
2. A year delimited as its own hyphen field (`Artist - 2019 - Album`) is
   release metadata even when the name has no codec token.
3. A bracket that contains a codec/spec/media token is release metadata even
   with unmodelled words (`[German Vinyl 24 192 FLAC]`).
4. A single-word bracket directly after another bracket (`[marmalin]`) is an
   uploader tag.
5. A mixed-case hyphenated tail after a multi-word album
   (`808s & Heartbreak-PatruDoi`) is an uploader tag.
6. `24 192` / `24 96` in a FLAC title is a depth/rate pair.

## Non-goals

- Guessing a codec for a title with no category hint and no codec token.
- Relaxing the album-title gate; the parser removes metadata instead.
