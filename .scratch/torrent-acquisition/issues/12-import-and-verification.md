# 12 — Import, extraction and verification pipeline

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/15
Type: task
Blocked by: 01, 10

## Why

A finished torrent is not a library file. It may be a directory of 14 FLACs, a
multi-disc set, a `.rar` archive, a scene folder with `.nfo`/`.sfv`/covers, or a
mislabeled 24/96 release when the user asked for CD. The importer is the only
place allowed to turn untrusted torrent contents into a named, tagged,
validated local track.

## Scope

- Create `torrent/_import.py`:
  - `Importer` protocol and `LibraryImporter`.
  - Inputs: completed content path, torrent file list, wanted occurrences,
    quality ceiling and options.
  - Discover audio: `.flac`, `.mp3`; ignore `.cue`, `.log`, `.nfo`, `.sfv`,
    images, playlists, text.
  - Archives: `.zip` via stdlib; `.rar` via `rarfile` with `unrar`/`7z`/`bsdtar`
    fallback; optional `.7z` via `py7zr` when installed.
    - Reject absolute paths, `..`, symlinks, device entries, and members that
      escape the extraction root.
    - Cap total extracted size and compression ratio; no recursion beyond a
      bounded depth.
    - A missing extraction tool is `unsupported archive`, not a crash.
  - Map files to wanted tracks:
    - prefer embedded tags (title, artist, album artist, track/disc number);
    - fall back to filename parsing (`01 - Title.flac`, `Artist - Album - 01 -
      Title.flac`, `1-01 Title.flac`, `CD1/01 ...`);
    - use duration from mutagen as a tie-breaker;
    - accept a mapping only above a threshold; ambiguous files are reported.
  - Quality verification:
    - read FLAC bit depth/sample rate, MP3 bitrate with mutagen;
    - classify with the same ladder as ticket 08;
    - reject actual quality above the ceiling unless `--allow-better`;
    - reject truncated/corrupt files (`MutagenError`, impossible streaminfo).
    - A title claiming FLAC but actually MP3 is classified by the bytes.
  - Write the final file:
    - reuse `Naming` and `engine/_tags` behaviour (tags, cover, lyrics);
    - extend `Naming` with `{disc}` and `{year}` placeholders;
    - avoid filename collisions on multi-disc releases (e.g. include the disc
      number in the default file template when a release has more than one
      disc);
    - write through a `.part` file and atomically replace;
    - skip an identical existing file, never overwrite a different completed
      one silently.
  - Select only wanted tracks; an album pack may contain extra tracks that are
    left untouched.
  - Return per-track results: imported path, actual quality, fell-back flag,
    missing/corrupt reason.
  - Idempotency: re-running after a partial import imports only the missing
    tracks and leaves completed files alone.
  - Cleanup is decided by the caller; the importer only reports which source
    files it used.
- Tests with generated FLAC/MP3 bytes, archive fixtures, path-traversal
  attempts, mislabeled quality, multi-disc folders, VA tags, missing tracks and
  a re-run.

## Acceptance criteria

- [ ] A single-file track torrent imports, tags, names and writes lyrics via
      the existing pipeline.
- [ ] A 14-track album pack imports the wanted subset and ignores extra tracks,
      logs, covers and `.nfo`.
- [ ] A multi-disc album produces distinct paths (no overwrite) and correct
      disc/track tags.
- [ ] A `.zip` and a `.rar` release extract safely; traversal/symlink members
      are rejected with a clear reason.
- [ ] A missing `unrar`/`7z` yields `unsupported archive`, not a partial import.
- [ ] A release whose actual quality exceeds the ceiling is rejected unless
      `--allow-better`; a lower quality is marked as a fallback.
- [ ] A corrupt/truncated FLAC is rejected; no `.part` file remains.
- [ ] Re-running an interrupted import does not duplicate or overwrite a
      completed track.
- [ ] No untrusted path is ever executed or written outside the download/library
      roots.
- [ ] Unit tests cover mapping, archives, quality mismatch and idempotency
      offline.

## Notes

- Splitting a single-image FLAC + `.cue` into tracks is out of scope; report
  `unsupported cue` and try another release.
- Do not transcode. A quality mismatch is a rejection, not a conversion.
- Keep extraction inside a temporary directory owned by the run and clean it up.
