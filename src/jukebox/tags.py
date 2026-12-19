"""Write tags and embedded cover art into imported audio files.

This is the library-writing half of the importer: given a verified FLAC or
MP3 file and the track metadata, overwrite its tags idempotently and embed
the front cover when one can be fetched.  It has no platform or streaming
knowledge.
"""

import logging
from pathlib import Path

from mutagen.flac import FLAC, Picture

from jukebox.bytesource import ByteSource
from jukebox.domain import Track
from jukebox.text import clean_album_tag

log = logging.getLogger(__name__)

#: Cover art is a small sidecar image; refuse anything that could exhaust
#: memory before the magic-byte check can reject it.
MAX_COVER_BYTES = 5 * 1024 * 1024
_MAX_COVER_BYTES = MAX_COVER_BYTES


def apply(
    path: Path,
    track: Track,
    cover_url: str | None,
    source: ByteSource,
    *,
    audio_format: str | None = None,
) -> None:
    """Write tags and the embedded front cover into a FLAC or MP3 file.

    Idempotent: tags are overwritten and stale pictures are cleared first, so
    retagging an already-tagged file never duplicates cover art.

    ``audio_format`` lets the importer tag a ``.part`` file (whose suffix is
    not ``.flac``/``.mp3``) before it is atomically renamed into place.
    """
    suffix = (audio_format or path.suffix).lower()
    if suffix in (".flac", "flac"):
        _apply_flac(path, track, cover_url, source)
    elif suffix in (".mp3", "mp3"):
        _apply_mp3(path, track, cover_url, source)


def _apply_flac(path, track, cover_url, source) -> None:
    audio = FLAC(str(path))
    # A torrent file carries the uploader's tags (comments, encoder tools,
    # replaygain, UUID keys, stale totals/date, ...).  Clear every inherited
    # comment and picture first so only the canonical metadata below remains
    # and absent fields are not left behind from the source release.
    if audio.tags is not None:
        audio.tags.clear()
    audio.clear_pictures()
    audio["title"] = track.title
    audio["artist"] = track.artist
    audio["album"] = clean_album_tag(track.album)
    audio["albumartist"] = track.album_artist or track.artist
    if track.track_number is not None:
        audio["tracknumber"] = str(track.track_number)
    if track.track_total is not None:
        audio["tracktotal"] = str(track.track_total)
    if track.disc_number is not None:
        audio["discnumber"] = str(track.disc_number)
    if track.year is not None:
        audio["date"] = str(track.year)
    if cover_url:
        try:
            audio.add_picture(_cover(cover_url, source))
        except Exception as error:
            log.warning("cover art skipped: %s", error)
    audio.save(deleteid3=True)


def _apply_mp3(path, track, cover_url, source) -> None:
    from mutagen.id3 import (
        APIC,
        ID3,
        TALB,
        TDRC,
        TIT2,
        TPE1,
        TPE2,
        TPOS,
        TRCK,
    )

    # Start from a fresh tag instead of loading the source's ID3 block: the
    # importer must not preserve unknown frames (TXXX UUIDs, COMM uploader
    # notes, encoder settings, stale TRCK/TPOS/TDRC) or old cover art.
    audio = ID3()
    audio.setall("TIT2", [TIT2(text=track.title)])
    audio.setall("TPE1", [TPE1(text=track.artist)])
    audio.setall("TALB", [TALB(text=clean_album_tag(track.album))])
    audio.setall("TPE2", [TPE2(text=track.album_artist or track.artist)])
    if track.track_number is not None:
        total = (
            f"{track.track_number}/{track.track_total}"
            if track.track_total is not None
            else str(track.track_number)
        )
        audio.setall("TRCK", [TRCK(text=total)])
    if track.disc_number is not None:
        audio.setall("TPOS", [TPOS(text=str(track.disc_number))])
    if track.year is not None:
        audio.setall("TDRC", [TDRC(text=str(track.year))])
    if cover_url:
        try:
            data = _cover_bytes(cover_url, source)
            mime = _mime(data)
            if mime is None:
                raise ValueError("cover is not a jpeg or png")
            audio.setall("APIC", [APIC(mime=mime, type=3, data=data)])
        except Exception as error:
            log.warning("cover art skipped: %s", error)
    audio.save(str(path), v1=0)


def _cover(url: str, source: ByteSource) -> Picture:
    data = _cover_bytes(url, source)
    picture = Picture()
    picture.type = 3
    picture.mime = _mime(data)
    if picture.mime is None:
        raise ValueError("cover is not a jpeg or png")
    picture.data = data
    return picture


def _cover_bytes(url: str, source: ByteSource) -> bytes:
    response = source.stream(url, 0)
    try:
        if not 200 <= response.status < 300:
            raise ValueError(f"cover download failed with HTTP {response.status}")
        if response.length is not None and response.length > _MAX_COVER_BYTES:
            raise ValueError("cover image is too large")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.chunks:
            size += len(chunk)
            if size > _MAX_COVER_BYTES:
                raise ValueError("cover image is too large")
            chunks.append(chunk)
        data = b"".join(chunks)
        if _mime(data) is None:
            raise ValueError("cover is not a jpeg or png")
        return data
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            close()


def _mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    return None
