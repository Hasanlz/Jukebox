# 07 — Torznab indexer client (Prowlarr / Jackett)

Status: ready-for-agent
GitHub: https://github.com/Hasanlz/qobuz-downloader/issues/10
Type: task
Blocked by: 01

## Why

The tool needs release candidates without owning a scraper per tracker. Prowlarr
and Jackett both expose Torznab, which is one stable XML contract over many
public and private indexers. One Torznab client gives us indexer authentication,
categories, health attributes and download links without bespoke site parsers.

## Scope

- Create `torrent/_indexer.py`:
  - `TorznabIndexer` protocol + `LiveTorznab` client using `httpx`.
  - Config: base Torznab URL, API key, music categories, result limit, timeout,
    retries.
  - Search method: `search(query, categories=None, limit=None) -> list[Release]`.
- Support both documented endpoint shapes:
  - Prowlarr per-indexer Torznab:
    `http://prowlarr:9696/<indexer-id>/api?apikey=…&t=search`
  - Jackett all-indexers Torznab:
    `http://jackett:9117/api/v2.0/indexers/all/results/torznab/api?apikey=…&t=search`
- Request parameters: `t=search`, `q`, `cat` (default
  `3000,3010,3040`), `extended=1`, `limit`.
- Parse both `newznab:` and `torznab:` namespaces:
  - `title`, `guid`, `link`, `size`, `pubDate`, `category`;
  - `enclosure` (`.torrent` URL);
  - attrs `size`, `seeders`, `peers`/`leechers`, `magneturl`, `infohash`,
    `category`.
- Canonical `Release`:
  - title, indexer name, guid, info hash, magnet URL, torrent download URL,
    size bytes, seeders, peers, categories, publish date, raw payload.
- Deduplicate identical info hashes returned by several indexers; prefer an
  entry with a magnet, then the healthiest entry.
- Prefer magnet when available; otherwise keep the `.torrent` URL.
- Error taxonomy:
  - transport/5xx/429 → retryable `indexer error` (bounded backoff);
  - 401/403 → `indexer error: check TORRENT_INDEXER_API_KEY`;
  - malformed XML → `indexer error` with a short body excerpt;
  - empty result → `[]`, not an error.
- Never log the API key or full query URLs; redact `apikey`, `passkey`, `pk`.
- Tests against a local fixture server serving captured Prowlarr and Jackett
  Torznab XML, including missing `seeders`, magnet-only results, duplicate
  hashes, 429 then success, and malformed XML.

## Acceptance criteria

- [ ] A Prowlarr per-indexer URL and a Jackett all-indexers URL both return
      canonical releases through the same client.
- [ ] A search sends `t=search`, the query, the configured categories,
      `extended=1`, and the limit.
- [ ] `seeders`, `size`, `info_hash`, `magnet`, and `torrent_url` are populated
      or `None` according to the XML, never guessed.
- [ ] Duplicate info hashes collapse to one release, preferring magnet and
      higher seeders.
- [ ] 429/5xx are retried a bounded number of times; 401/403 stops immediately
      with a key-check message.
- [ ] The API key never appears in logs, exceptions, or the queue.
- [ ] Category filtering excludes non-music results even when a tracker ignores
      `cat`.
- [ ] Offline tests exercise both XML dialects and the error paths.

## Notes

- Do not add a Prowlarr-specific JSON dependency; Torznab is the contract.
- Torznab seeders are sometimes absent. Leave them `None` and let selection
  treat unknown health as neutral, never as zero.
- A private tracker's download URL may embed a passkey. It is persisted only
  where qBittorrent needs it and is redacted from output.
