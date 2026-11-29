"""Write tags and embedded cover art into imported audio files.

This is the library-writing half of the importer: given a verified FLAC or
MP3 file and the track metadata, overwrite its tags idempotently and embed
the front cover when one can be fetched.  It has no platform or streaming
knowledge.
"""

import logging
from pathlib import Path

from mutagen.flac import FLAC, Picture

from qobuz_downloader.bytesource import ByteSource
from qobuz_downloader.domain import Track

log = logging.getLogger(__name__)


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
    audio["title"] = track.title
    audio["artist"] = track.artist
    audio["album"] = track.album or ""
    audio["albumartist"] = track.album_artist or track.artist
    if track.track_number is not None:
        audio["tracknumber"] = str(track.track_number)
    if track.track_total is not None:
        audio["tracktotal"] = str(track.track_total)
    if track.disc_number is not None:
        audio["discnumber"] = str(track.disc_number)
    if track.year is not None:
        audio["date"] = str(track.year)
    audio.clear_pictures()
    if cover_url:
        try:
            audio.add_picture(_cover(cover_url, source))
        except Exception as error:
            log.warning("cover art skipped: %s", error)
    audio.save()


def _apply_mp3(path, track, cover_url, source) -> None:
    from mutagen.id3 import (
        APIC,
        ID3,
        ID3NoHeaderError,
        TALB,
        TDRC,
        TIT2,
        TPE1,
        TPE2,
        TPOS,
        TRCK,
    )

    try:
        audio = ID3(str(path))
    except ID3NoHeaderError:
        # A raw MPEG stream (or a mislabeled file) has no ID3 header yet;
        # saving a new ID3 block prepends one without touching the audio.
        audio = ID3()
    audio.setall("TIT2", [TIT2(text=track.title)])
    audio.setall("TPE1", [TPE1(text=track.artist)])
    audio.setall("TALB", [TALB(text=track.album or "")])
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
    audio.save(str(path))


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
    return b"".join(response.chunks)


def _mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    return None
