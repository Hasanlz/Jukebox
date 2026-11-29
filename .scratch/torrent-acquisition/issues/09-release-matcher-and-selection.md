# 09 — Release matcher and selection policy

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/12
Type: task
Blocked by: 07, 08

## Why

Search results are noisy: the same album appears as a scene FLAC, a 128 kbps
MP3, a live bootleg, a karaoke version, a deluxe reissue and an unrelated album
with a similar name. The tool needs an explicit, testable policy that answers
"which release do I download for this acquisition, and if none, exactly why?"
The current matcher only knows how to match a track to a streaming catalog, not
an album release to an album request.

## Scope

- Create `torrent/_match.py`:
  - Move/keep Unicode-aware normalization, title cleaning, similarity and
    duration scoring in a shared text module (from `match/live.py`).
  - `score_album(release, acquisition) -> float` with components:
    album title similarity, album-artist similarity, year (±1), track-count
    agreement, edition/media agreement.
  - `score_track(release, wanted_track) -> float` for single-track releases:
    title, artist, duration.
  - Penalties for `live`, `bootleg`, `karaoke`, `instrumental`, `tribute`,
    `cover`, `demo`, `incomplete`, `sample`, `interview`.
  - Compilation handling: a Various Artists release can match when the album
    title/year agree, with a lower artist component, mirroring the existing
    compilation-cut logic.
  - `choose(candidates, acquisition, quality, *, allow_lossy, allow_better,
    min_seeders) -> Selection`.
- Selection order:
  1. reject non-music / unsupported format;
  2. reject lossy unless `allow_lossy`;
  3. reject above the quality ceiling unless `allow_better`;
  4. reject below the match threshold;
  5. reject seeders below `min_seeders` (unknown health is neutral);
  6. prefer album pack for an album acquisition, track release for a single
     track when an equally good album pack is absent;
  7. prefer the highest quality tier ≤ ceiling;
  8. prefer the highest match score;
  9. prefer more seeders;
  10. prefer the smaller payload;
  11. deterministic tie-break by info hash/title.
- Rejection reasons must use the spec taxonomy:
  `only lossy (needs --allow-lossy)`,
  `only above quality ceiling (needs --allow-better)`,
  `below match threshold`, `no seeders`, `unsupported format`,
  `not music`.
- `search_queries(acquisition)`:
  - `artist album` and cleaned variants;
  - `artist album year`;
  - for a track acquisition: `artist title`, cleaned title, `artist album`
    (to find a pack) when album metadata exists;
  - deduplicate queries.
- Cache candidate lists per normalized query within a run.
- Tests with synthetic releases covering every rule, ties, unknown seeders,
  VA compilations, multi-disc counts, and non-Latin names.

## Acceptance criteria

- [ ] A `CD`-capped request never selects 24/96 unless `allow_better` is set.
- [ ] Without `--allow-lossy`, an MP3-only candidate is rejected with the
      exact reason; with it, MP3 320 outranks MP3 128 at equal match score.
- [ ] A live/karaoke/tribute release loses to a studio release of equal title
      similarity.
- [ ] A wrong album by the same artist does not pass the album threshold.
- [ ] An album pack with the correct track count outranks a single with the
      same title when the acquisition is an album.
- [ ] A track acquisition with no track torrent can select an album pack.
- [ ] Selection is deterministic for identical candidate sets.
- [ ] Results are partitioned into `selected` and `rejected`, each rejection
      carrying one taxonomy reason; no candidate silently disappears.
- [ ] Unknown seeders are neutral, not fatal.
- [ ] Pure-function tests, no HTTP.

## Notes

- Do not add a machine-learning matcher. The policy must be explainable in the
  CLI with a `--verbose` line per rejected candidate.
- The parser (ticket 08) has already attached quality; do not re-parse titles
  here.
