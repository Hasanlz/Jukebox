"""Offline tests for the torrent importer.

Every audio file is a generated minimal FLAC/MP3 stream; archives are built
with the standard library.  Nothing here reaches the network or a real
extractor backend.
"""

from __future__ import annotations

import stat
import struct
import sys
from dataclasses import replace
import shutil
import subprocess
import types
import zipfile
from pathlib import Path

import pytest
from mutagen.flac import FLAC, Picture
from mutagen.mp3 import MP3

import jukebox.torrent._import as importer_module
from jukebox.domain import Quality, Track
from jukebox import tags
from jukebox.bytesource import ByteResponse, ByteSource
from jukebox.lyrics import LyricsSource
from jukebox.naming import Naming
from jukebox.queue._model import WantedOccurrence
from jukebox.torrent._import import (
    ImportCancelled,
    ImportOptions,
    ImportStatus,
    LibraryImporter,
    classify_flac,
    classify_mp3,
    pack_files_for_tracks,
)


# ---------------------------------------------------------------------------
# Generated audio fixtures
# ---------------------------------------------------------------------------


def flac_bytes(
    *, size: int = 4096, sample_rate: int = 44_100, bit_depth: int = 16
) -> bytes:
    header = b"fLaC" + bytes([0x80, 0x00, 0x00, 0x22])
    streaminfo = struct.pack(">HH", 4096, 4096) + b"\x00" * 6
    packed = (
        (sample_rate << 44)
        | (1 << 41)
        | ((bit_depth - 1) << 36)
        | sample_rate
    )
    data = header + streaminfo + packed.to_bytes(8, "big") + b"\x00" * 16
    return data + b"\x00" * max(0, size - len(data))


def mp3_bytes(*, frames: int = 200) -> bytes:
    # MPEG-1 Layer III, 128 kbps, 44.1 kHz; one frame is 417 bytes.
    frame = bytes([0xFF, 0xFB, 0x90, 0x64]) + b"\x00" * 413
    return frame * frames


class NullSource(ByteSource):
    def stream(self, url: str, start: int) -> ByteResponse:
        return ByteResponse(status=200, length=0, chunks=iter(()))


class ImageSource(ByteSource):
    def __init__(self, payload: bytes = b"\xff\xd8\xff\xe0cover") -> None:
        self.payload = payload
        self.urls: list[str] = []

    def stream(self, url: str, start: int) -> ByteResponse:
        self.urls.append(url)
        return ByteResponse(
            status=200,
            length=len(self.payload),
            chunks=iter((self.payload,)),
        )


class FakeLyrics(LyricsSource):
    def __init__(self, text: str | None) -> None:
        self.text = text
        self.asked: list[str] = []

    def lrc(self, track: Track) -> str | None:
        self.asked.append(track.id)
        return self.text


def write_flac(path: Path, track: Track | None = None, **kwargs) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(flac_bytes(**kwargs))
    if track is not None:
        tags.apply(path, track, None, NullSource(), audio_format=".flac")
    return path


def write_mp3(path: Path, track: Track | None = None, **kwargs) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(mp3_bytes(**kwargs))
    if track is not None:
        tags.apply(path, track, None, NullSource(), audio_format=".mp3")
    return path


def make_track(number: int = 1, **overrides) -> Track:
    defaults = {
        "id": f"t{number}",
        "title": f"Track {number:02d}",
        "artist": "Artist",
        "album": "Album",
        "track_number": number,
        "track_total": 14,
    }
    return Track(**{**defaults, **overrides})


def wanted(*tracks: Track) -> list[WantedOccurrence]:
    return [WantedOccurrence.direct(track) for track in tracks]


def make_importer(tmp_path: Path, lyrics=None, **options) -> LibraryImporter:
    naming = Naming(
        "{artist}/{album}",
        "{tracknumber} - {title}",
        root=tmp_path / "library",
    )
    return LibraryImporter(
        naming,
        lyrics=lyrics,
        source=NullSource(),
        options=ImportOptions(**options) if options else None,
    )


# ---------------------------------------------------------------------------
# Quality ladder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bit_depth", "sample_rate", "expected"),
    [
        (16, 44_100, Quality.CD),
        (16, 48_000, Quality.CD),
        (16, 96_000, Quality.HIRES_96),
        (16, 192_000, Quality.HIRES_192),
        (24, 44_100, Quality.HIRES_96),
        (24, 48_000, Quality.HIRES_96),
        (24, 96_000, Quality.HIRES_96),
        (24, 192_000, Quality.HIRES_192),
        (None, 44_100, None),
        (24, 0, None),
    ],
)
def test_flac_quality_ladder(bit_depth, sample_rate, expected):
    assert classify_flac(bit_depth, sample_rate) is expected


@pytest.mark.parametrize(
    ("sample_rate", "expected"),
    [(96_000, Quality.HIRES_96), (192_000, Quality.HIRES_192)],
)
def test_probe_does_not_classify_16_bit_high_sample_rate_as_cd(
    tmp_path, sample_rate, expected
):
    path = write_flac(
        tmp_path / "high.flac", sample_rate=sample_rate, bit_depth=16
    )

    info = importer_module._probe(path)

    assert info.bits_per_sample == 16
    assert info.sample_rate == sample_rate
    assert info.quality is expected


def test_mp3_is_always_lossy():
    assert classify_mp3(320_000) is Quality.LOSSY
    assert classify_mp3(128_000) is Quality.LOSSY


# ---------------------------------------------------------------------------
# Single track, tags and lyrics
# ---------------------------------------------------------------------------


def test_single_track_imports_tags_names_and_lyrics(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song", duration_seconds=180)
    write_flac(source / "01 - Song.flac", track)
    lyrics = FakeLyrics("[00:01.00] hello")
    importer = make_importer(tmp_path, lyrics=lyrics)

    report = importer.import_completed(source, occurrences=wanted(track))

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path == tmp_path / "library/Artist/Album/01 - Song.flac"
    assert item.quality is Quality.CD
    assert item.fell_back is False
    assert item.reason is None
    assert not item.path.with_name(item.path.name + ".part").exists()
    assert lyrics.asked == ["t1"]

    audio = FLAC(str(item.path))
    assert audio["title"] == ["Song"]
    assert audio["artist"] == ["Artist"]
    assert audio["album"] == ["Album"]
    assert audio["tracknumber"] == ["1"]
    assert audio["albumartist"] == ["Artist"]
    sidecar = item.path.with_suffix(".lrc")
    assert sidecar.read_text(encoding="utf-8") == "[00:01.00] hello"

    assert source / "01 - Song.flac" in report.used_files
    assert report.ok


def _dirty_flac(path: Path, track: Track) -> None:
    write_flac(path, track)
    audio = FLAC(str(path))
    audio["COMMENT"] = "https://thepiratebay.org/search.php?q=user:V3nom"
    audio["ENCODER"] = "Lavf61.1.100"
    audio["Ripping Tool"] = "Exact Audio Copy (Secure Mode)"
    audio["GENRE"] = "Metal"
    audio["COMPOSER"] = "None"
    audio["REPLAYGAIN_TRACK_GAIN"] = "-5.54 dB"
    audio["07f42305-3c75-529c-ba48-09435e88980d"] = "10006001"
    audio["album dynamic range"] = "5"
    audio["TRACKTOTAL"] = "20"
    audio["TOTALTRACKS"] = "20"
    audio["DISCTOTAL"] = "1"
    audio["ALBUM ARTIST"] = "Old Album Artist"
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = b"\xff\xd8\xff\xe0old-cover"
    audio.add_picture(picture)
    audio.save()


def test_flac_tag_writer_replaces_dirty_tags_with_clean_canonical_metadata(tmp_path):
    path = write_flac(tmp_path / "song.flac")
    _dirty_flac(path, make_track(7, title="Old Title", artist="Old Artist"))
    source = ImageSource()
    track = make_track(
        1,
        title="Platform Title",
        artist="Platform Artist",
        album="Album [24Bit/192kHz]",
        album_artist="Album Artist",
        track_total=12,
        disc_number=1,
        year=2020,
        cover_url="https://cover.example/front.jpg",
    )

    tags.apply(path, track, track.cover_url, source, audio_format=".flac")

    audio = FLAC(str(path))
    assert sorted(key.lower() for key in audio.keys()) == [
        "album",
        "albumartist",
        "artist",
        "date",
        "discnumber",
        "title",
        "tracknumber",
        "tracktotal",
    ]
    assert audio["title"] == ["Platform Title"]
    assert audio["artist"] == ["Platform Artist"]
    assert audio["album"] == ["Album"]
    assert audio["albumartist"] == ["Album Artist"]
    assert audio["tracknumber"] == ["1"]
    assert audio["tracktotal"] == ["12"]
    assert audio["discnumber"] == ["1"]
    assert audio["date"] == ["2020"]
    assert [picture.data for picture in audio.pictures] == [source.payload]
    assert audio.pictures[0].type == 3
    assert source.urls == ["https://cover.example/front.jpg"]


def test_flac_tag_writer_clears_stale_source_fields_and_art(tmp_path):
    path = tmp_path / "song.flac"
    old_track = make_track(
        5,
        title="Old",
        artist="Old",
        album="Album",
        track_total=10,
        disc_number=2,
        year=1999,
    )
    write_flac(path, old_track)
    audio = FLAC(str(path))
    audio["COMMENT"] = "uploader"
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = b"\xff\xd8\xff\xe0old"
    audio.add_picture(picture)
    audio.save()
    track = Track(
        id="t1",
        title="Song",
        artist="Artist",
        album="Album",
    )

    tags.apply(path, track, None, NullSource(), audio_format=".flac")

    audio = FLAC(str(path))
    assert sorted(key.lower() for key in audio.keys()) == [
        "album",
        "albumartist",
        "artist",
        "title",
    ]
    assert audio["albumartist"] == ["Artist"]
    assert audio.pictures == []


def test_mp3_tag_writer_replaces_dirty_tags_with_clean_canonical_metadata(tmp_path):
    from mutagen.id3 import APIC, COMM, ID3, TCON, TCOM, TDRC, TIT2, TALB, TPOS, TRCK, TXXX

    path = tmp_path / "song.mp3"
    path.write_bytes(mp3_bytes())
    dirty = ID3()
    dirty.add(TIT2(text="Old Title"))
    dirty.add(TALB(text="Old Album"))
    dirty.add(TRCK(text="5/10"))
    dirty.add(TPOS(text="2/3"))
    dirty.add(TDRC(text="1999"))
    dirty.add(TCON(text="Metal"))
    dirty.add(TCOM(text="None"))
    dirty.add(TXXX(encoding=3, desc="uuid", text=["10006001"]))
    dirty.add(COMM(encoding=3, lang="eng", desc="", text=["uploader"]))
    dirty.add(APIC(mime="image/jpeg", type=3, data=b"\xff\xd8\xff\xe0old"))
    dirty.save(str(path))

    source = ImageSource()
    track = make_track(
        1,
        title="Platform Title",
        artist="Platform Artist",
        album="Album (FLAC)",
        album_artist="Album Artist",
        track_total=12,
        disc_number=1,
        year=2020,
        cover_url="https://cover.example/front.jpg",
    )
    tags.apply(path, track, track.cover_url, source, audio_format=".mp3")

    audio = MP3(str(path)).tags
    assert sorted(audio.keys()) == ["APIC:", "TALB", "TDRC", "TIT2", "TPE1", "TPE2", "TPOS", "TRCK"]
    assert audio["TIT2"].text == ["Platform Title"]
    assert audio["TPE1"].text == ["Platform Artist"]
    assert audio["TALB"].text == ["Album"]
    assert audio["TPE2"].text == ["Album Artist"]
    assert audio["TRCK"].text == ["1/12"]
    assert audio["TPOS"].text == ["1"]
    assert str(audio["TDRC"].text[0]) == "2020"
    assert audio["APIC:"].data == source.payload

    # Retagging with absent optional fields removes the stale frames and
    # old cover instead of leaving the source values behind.
    minimal = Track(
        id="t1",
        title="Song",
        artist="Artist",
        album="Album",
    )
    tags.apply(path, minimal, None, NullSource(), audio_format=".mp3")
    audio = MP3(str(path)).tags
    assert sorted(audio.keys()) == ["TALB", "TIT2", "TPE1", "TPE2"]


def test_import_drops_inherited_torrent_tags(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(
        1,
        title="Song",
        artist="Artist",
        album="Album",
        track_total=12,
        disc_number=1,
        year=2020,
    )
    _dirty_flac(source / "01 - Song.flac", track)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    audio = FLAC(str(item.path))
    assert sorted(key.lower() for key in audio.keys()) == [
        "album",
        "albumartist",
        "artist",
        "date",
        "discnumber",
        "title",
        "tracknumber",
        "tracktotal",
    ]
    assert audio["album"] == ["Album"]
    assert audio["date"] == ["2020"]
    assert audio["discnumber"] == ["1"]
    assert audio.pictures == []


def test_tagging_failure_fails_the_import_instead_of_leaving_dirty_tags(
    tmp_path, monkeypatch
):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song")
    _dirty_flac(source / "01 - Song.flac", track)
    importer = make_importer(tmp_path)

    def fail(*args, **kwargs):
        raise RuntimeError("cannot write tags")

    monkeypatch.setattr(tags, "apply", fail)
    report = importer.import_completed(source, occurrences=wanted(track))

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "cannot write tags" in (item.reason or "")
    assert not list((tmp_path / "library").rglob("*.flac"))
    assert not list((tmp_path / "library").rglob("*.part"))


def test_import_clears_source_disc_and_date_when_platform_lacks_them(tmp_path):
    source = tmp_path / "torrent"
    source_track = make_track(
        1,
        title="Song",
        artist="Artist",
        album="Album",
        track_total=10,
        disc_number=2,
        year=1999,
    )
    _dirty_flac(source / "01 - Song.flac", source_track)
    wanted_track = make_track(
        1,
        title="Song",
        artist="Artist",
        album="Album",
        track_total=14,
        disc_number=None,
        year=None,
    )

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(wanted_track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    audio = FLAC(str(item.path))
    assert audio.get("discnumber") is None
    assert audio.get("date") is None
    assert audio.get("tracknumber") == ["1"]
    assert audio.get("tracktotal") == ["14"]


def test_import_keeps_source_release_album_without_format_suffix(tmp_path):
    source = tmp_path / "torrent"
    source_track = make_track(
        16,
        title="Song",
        artist="Artist",
        album="Papercuts [24Bit/192kHz]",
        album_artist="Artist",
        track_total=20,
        disc_number=1,
        year=2024,
    )
    write_flac(source / "16 - Song.flac", source_track)
    wanted_track = make_track(
        1,
        title="Song",
        artist="Artist",
        album="Wanted Album",
        track_number=None,
        track_total=14,
        year=None,
        disc_number=None,
    )
    occurrence = WantedOccurrence.playlist_entry(
        wanted_track,
        playlist_native_id="p1",
        ordinal=1,
        playlist_title="List",
    )

    report = make_importer(tmp_path).import_completed(
        source, occurrences=[occurrence]
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    audio = FLAC(str(item.path))
    assert audio["title"] == ["Song"]
    assert audio["artist"] == ["Artist"]
    assert audio["album"] == ["Papercuts"]
    assert audio["tracknumber"] == ["16"]
    assert audio["discnumber"] == ["1"]
    assert audio["date"] == ["2024"]
    assert audio.get("tracktotal") is None


def test_format_suffix_in_source_album_does_not_override_platform_metadata(tmp_path):
    source = tmp_path / "torrent"
    source_track = make_track(
        1,
        title="Song",
        artist="Artist",
        album="Album [24Bit/192kHz]",
        track_total=10,
        disc_number=1,
        year=1999,
    )
    write_flac(source / "01 - Song.flac", source_track)
    wanted_track = make_track(
        1,
        title="Song",
        artist="Artist",
        album="Album",
        track_total=12,
        disc_number=1,
        year=2020,
    )

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(wanted_track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    audio = FLAC(str(item.path))
    assert audio["album"] == ["Album"]
    assert audio["tracknumber"] == ["1"]
    assert audio["tracktotal"] == ["12"]
    assert audio["discnumber"] == ["1"]
    assert audio["date"] == ["2020"]


def test_audio_from_an_alternate_album_keeps_the_source_album_tags(tmp_path):
    # The platform names the Transformers soundtrack, but the only copy came
    # from the Papercuts compilation.  The file must not claim to be from a
    # release that was never downloaded.
    wanted_track = replace(
        make_track(1, title="New Divide", album="Transformers"),
        track_number=None,
    )
    source_track = make_track(16, title="New Divide", album="Papercuts")
    write_flac(tmp_path / "pack" / "16 - New Divide.flac", source_track)
    occurrence = WantedOccurrence.playlist_entry(
        wanted_track,
        playlist_native_id="p1",
        ordinal=1,
        playlist_title="List",
    )

    report = make_importer(tmp_path).import_completed(
        tmp_path / "pack", occurrences=[occurrence]
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path.name == "01 - New Divide.flac"
    audio = FLAC(str(item.path))
    assert audio["album"] == ["Papercuts"]
    assert audio["tracknumber"] == ["16"]


def test_a_hires_file_replaces_a_cd_file_at_the_same_path(tmp_path):
    track = make_track(1, title="Song", duration_seconds=180)
    write_flac(tmp_path / "cd" / "01 - Song.flac", track, bit_depth=16)
    first = make_importer(tmp_path).import_completed(
        tmp_path / "cd", occurrences=wanted(track)
    )
    assert first.tracks[0].status is ImportStatus.IMPORTED
    path = first.tracks[0].path

    write_flac(
        tmp_path / "hires" / "01 - Song.flac",
        track,
        sample_rate=96_000,
        bit_depth=24,
    )
    second = make_importer(tmp_path).import_completed(
        tmp_path / "hires", occurrences=wanted(track), quality=Quality.HIRES_192
    )

    item = second.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path == path
    probed = importer_module._probe(path)
    assert probed.sample_rate == 96_000
    assert probed.bits_per_sample == 24


def test_a_worse_file_never_replaces_a_better_one(tmp_path):
    track = make_track(1, title="Song", duration_seconds=180)
    write_flac(
        tmp_path / "hires" / "01 - Song.flac",
        track,
        sample_rate=96_000,
        bit_depth=24,
    )
    first = make_importer(tmp_path).import_completed(
        tmp_path / "hires", occurrences=wanted(track), quality=Quality.HIRES_192
    )
    assert first.tracks[0].status is ImportStatus.IMPORTED

    write_flac(tmp_path / "cd" / "01 - Song.flac", track, bit_depth=16)
    second = make_importer(tmp_path).import_completed(
        tmp_path / "cd", occurrences=wanted(track), quality=Quality.HIRES_192
    )

    item = second.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "refusing to overwrite" in (item.reason or "")
    probed = importer_module._probe(first.tracks[0].path)
    assert probed.bits_per_sample == 24


def test_playlist_entry_is_named_by_its_playlist_position(tmp_path):
    # The same recording lives on many albums; in a playlist folder the file
    # is numbered by its playlist position, while the tags still describe the
    # album the audio came from.
    source = tmp_path / "torrent"
    track = make_track(16, title="New Divide", album="Papercuts")
    write_flac(source / "16 - New Divide.flac", track)
    occurrence = WantedOccurrence.playlist_entry(
        track,
        playlist_native_id="p1",
        ordinal=1,
        playlist_title="List",
    )
    importer = make_importer(tmp_path)

    report = importer.import_completed(source, occurrences=[occurrence])

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path.name == "01 - New Divide.flac"
    audio = FLAC(str(item.path))
    assert audio["tracknumber"] == ["16"]
    assert audio["album"] == ["Papercuts"]


def test_long_playlist_pads_the_position_to_four_digits(tmp_path):
    # A 1122-entry playlist must number its files 0001..1122, not 01..1122.
    # The playlist length rides on track_total for naming only; the imported
    # tags must keep the source album's identity (no album tracktotal).
    source = tmp_path / "torrent"
    track = make_track(16, title="New Divide", album="Papercuts")
    write_flac(source / "16 - New Divide.flac", track)
    occurrence = WantedOccurrence.playlist_entry(
        replace(track, track_total=1122),
        playlist_native_id="p1",
        ordinal=42,
        playlist_title="List",
    )
    importer = make_importer(tmp_path)

    report = importer.import_completed(source, occurrences=[occurrence])

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path.name == "0042 - New Divide.flac"
    audio = FLAC(str(item.path))
    assert audio["tracknumber"] == ["16"]
    # The source album's own tracktotal may survive, but the playlist length
    # must never be written into the tags.
    assert audio.get("tracktotal") != ["1122"]


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is needed to split a cue image"
)
def test_single_image_flac_with_a_cue_is_split_and_mapped(tmp_path):
    # Some live packs are one FLAC image plus a .cue.  The importer used to
    # reject the whole release; it must now split the cue tracks and import
    # the wanted one.
    source = tmp_path / "release"
    source.mkdir()
    image = source / "Album.flac"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-c:a", "flac", "-ar", "44100", str(image),
        ],
        check=True,
    )
    (source / "Album.cue").write_text(
        'PERFORMER "Artist"\n'
        'TITLE "Album"\n'
        'FILE "Album.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Song One"\n'
        '    PERFORMER "Artist"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "Song Two"\n'
        '    PERFORMER "Artist"\n'
        '    INDEX 01 00:02:00\n'
        '  TRACK 03 AUDIO\n'
        '    TITLE "Song Three"\n'
        '    PERFORMER "Artist"\n'
        '    INDEX 01 00:04:00\n',
        encoding="utf-8",
    )
    track = make_track(2, title="Song Two", album="Album", track_total=3)
    importer = make_importer(tmp_path)

    report = importer.import_completed(
        source, occurrences=wanted(track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path.name == "02 - Song Two.flac"
    assert item.quality is Quality.CD
    audio = FLAC(str(item.path))
    assert audio["title"] == ["Song Two"]


def _write_sine_flac(path: Path, *, duration: int = 6) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:a", "flac", "-ar", "44100", str(path),
        ],
        check=True,
    )
    return path


_CUE_BODY = (
    'PERFORMER "Artist"\n'
    'TITLE "Album"\n'
    "{file_line}"
    '  TRACK 01 AUDIO\n'
    '    TITLE "Song One"\n'
    '    PERFORMER "Artist"\n'
    '    INDEX 01 00:00:00\n'
    '  TRACK 02 AUDIO\n'
    '    TITLE "Song Two"\n'
    '    PERFORMER "Artist"\n'
    '    INDEX 01 00:02:00\n'
)


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is needed to split a cue image"
)
def test_cue_file_path_outside_the_torrent_is_rejected(tmp_path):
    source = tmp_path / "release"
    source.mkdir()
    secret = _write_sine_flac(tmp_path / "secret.flac")
    (source / "Album.cue").write_text(
        _CUE_BODY.format(file_line='FILE "../secret.flac" WAVE\n'),
        encoding="utf-8",
    )
    wanted_track = make_track(1, title="Song One", album="Album", track_total=2)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(wanted_track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "escapes" in (item.reason or "")
    assert not list((tmp_path / "library").rglob("*.flac"))


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is needed to split a cue image"
)
def test_cue_file_absolute_path_is_rejected(tmp_path):
    source = tmp_path / "release"
    source.mkdir()
    secret = _write_sine_flac(tmp_path / "secret.flac")
    (source / "Album.cue").write_text(
        _CUE_BODY.format(file_line=f'FILE "{secret}" WAVE\n'),
        encoding="utf-8",
    )
    wanted_track = make_track(1, title="Song One", album="Album", track_total=2)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(wanted_track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "absolute" in (item.reason or "")
    assert not list((tmp_path / "library").rglob("*.flac"))


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is needed to split a cue image"
)
def test_cue_fallback_symlink_image_is_rejected(tmp_path):
    source = tmp_path / "release"
    source.mkdir()
    secret = _write_sine_flac(tmp_path / "secret.flac")
    (source / "Album.flac").symlink_to(secret)
    (source / "Album.cue").write_text(
        _CUE_BODY.format(file_line='FILE "missing.flac" WAVE\n'),
        encoding="utf-8",
    )
    wanted_track = make_track(1, title="Song One", album="Album", track_total=2)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(wanted_track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "symlink" in (item.reason or "")
    assert not list((tmp_path / "library").rglob("*.flac"))


# ---------------------------------------------------------------------------
# Album packs, extras and scene junk
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is needed to split a cue image"
)
def test_zipped_single_image_flac_with_a_cue_is_split_and_mapped(tmp_path):
    # The same album.flac + album.cue layout works as a directory; a zip
    # release must also split the image after extraction instead of failing
    # with "unsupported cue".
    staging = tmp_path / "staging"
    image = _write_sine_flac(staging / "Album.flac")
    cue = staging / "Album.cue"
    cue.write_text(
        _CUE_BODY.format(file_line='FILE "Album.flac" WAVE\n'),
        encoding="utf-8",
    )
    archive = _write_zip(
        tmp_path / "release.zip",
        {
            "Album.flac": image.read_bytes(),
            "Album.cue": cue.read_bytes(),
        },
    )
    wanted_track = make_track(2, title="Song Two", album="Album", track_total=2)
    importer = make_importer(tmp_path)

    report = importer.import_completed(
        archive, occurrences=wanted(wanted_track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path.name == "02 - Song Two.flac"
    assert item.quality is Quality.CD
    assert archive in report.used_files
    assert FLAC(str(item.path))["title"] == ["Song Two"]


def test_pack_files_for_tracks_selects_only_the_wanted_audio():
    files = ["01 - One.flac", "02 - Two.flac", "cover.jpg", "release.nfo"]

    selected = pack_files_for_tracks(files, [make_track(2, title="Two")])

    assert selected == [1]


def test_an_unmatched_track_downloads_the_whole_pack():
    # No tag can be read before download; if the names do not identify the
    # track, skipping files would lose it.
    files = ["01 - One.flac", "02 - Two.flac"]
    stranger = Track(id="z", title="Completely Different", artist="Nobody")

    assert pack_files_for_tracks(files, [stranger]) is None


def test_ambiguous_filenames_download_the_whole_pack():
    # The same track number and title on two discs: without tags there is no
    # way to tell which file is the wanted recording.
    files = ["CD1/02 - Two.flac", "CD2/02 - Two.flac"]

    assert pack_files_for_tracks(files, [make_track(2, title="Two")]) is None


def test_album_pack_imports_wanted_subset_and_ignores_junk(tmp_path):
    source = tmp_path / "torrent"
    tracks = [make_track(number) for number in range(1, 15)]
    for track in tracks:
        write_flac(source / f"{track.track_number:02d} - {track.title}.flac", track)
    for name in ("release.nfo", "release.log", "release.sfv", "playlist.m3u"):
        (source / name).write_text("ignore me", encoding="utf-8")
    (source / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0not really")
    (source / "album.cue").write_text("FILE image.flac WAVE", encoding="utf-8")

    importer = make_importer(tmp_path)
    report = importer.import_completed(source, occurrences=wanted(*tracks[:5]))

    assert len(report.imported) == 5
    assert report.ok
    imported = {item.path.name for item in report.imported}
    assert imported == {
        f"{track.track_number:02d} - {track.title}.flac" for track in tracks[:5]
    }
    # Extra tracks are left untouched and no junk leaks into the library.
    assert not list((tmp_path / "library").rglob("*Track 06*"))
    assert not list((tmp_path / "library").rglob("*.nfo"))
    assert not list((tmp_path / "library").rglob("*.jpg"))
    assert not list((tmp_path / "library").rglob("*.cue"))


# ---------------------------------------------------------------------------
# Mapping: tags first, filename fallback, multi-disc, VA, ambiguity
# ---------------------------------------------------------------------------


def test_tags_win_over_misleading_filename(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(3, title="Real Title")
    write_flac(source / "mystery.flac", track)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[0].path.name.endswith("03 - Real Title.flac")


@pytest.mark.parametrize(
    ("name", "disc"),
    [
        ("Artist - Album - 02 - Second.flac", None),
        ("2-02 Second.flac", 2),
        ("CD2/02 Second.flac", 2),
    ],
)
def test_filename_fallback_patterns(tmp_path, name, disc):
    source = tmp_path / "torrent"
    write_flac(source / name)
    track = make_track(2, title="Second", disc_number=disc)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[0].path.name.endswith("02 - Second.flac")


def test_multidisc_same_titles_get_distinct_paths_and_tags(tmp_path):
    source = tmp_path / "torrent"
    first = make_track(1, title="Theme", disc_number=1)
    second = make_track(1, id="t2", title="Theme", disc_number=2)
    write_flac(source / "CD1" / "01 - Theme.flac", first)
    write_flac(source / "CD2" / "01 - Theme.flac", second)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(first, second)
    )

    paths = [item.path for item in report.tracks]
    assert all(item.status is ImportStatus.IMPORTED for item in report.tracks)
    assert len(set(paths)) == 2
    assert paths[0].name.startswith("1-01")
    assert paths[1].name.startswith("2-01")
    assert FLAC(str(paths[0]))["discnumber"] == ["1"]
    assert FLAC(str(paths[1]))["discnumber"] == ["2"]


def test_various_artists_tags_map_by_album_artist(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(
        4,
        title="Compilation Song",
        artist="Alice",
        album="Compilation",
        album_artist="Various Artists",
    )
    write_flac(source / "04 - Compilation Song.flac", track)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert FLAC(str(item.path))["albumartist"] == ["Various Artists"]
    assert FLAC(str(item.path))["artist"] == ["Alice"]


def test_ambiguous_files_are_reported_not_imported(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Same")
    # Both files claim the same track; neither can be chosen confidently.
    write_flac(source / "one.flac", track)
    write_flac(source / "two.flac", track)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "ambiguous" in item.reason
    assert not list((tmp_path / "library").rglob("*.flac"))


def test_duration_breaks_a_near_tie(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Same", duration_seconds=5)
    # Same tags, different lengths: the longer file matches the wanted 5s.
    write_mp3(source / "short.mp3", track, frames=80)
    write_mp3(source / "long.mp3", track, frames=200)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.source == source / "long.mp3"


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------


def _write_zip(path: Path, entries: dict[str, bytes], **kwargs) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return path


def test_zip_release_extracts_and_imports(tmp_path):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "release.zip", {"01 - Song.flac": flac_bytes()}
    )

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.path == tmp_path / "library/Artist/Album/01 - Song.flac"
    assert archive in report.used_files


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("../evil.flac", "escapes"),
        ("/tmp/evil.flac", "absolute"),
        ("C:/evil.flac", "absolute"),
    ],
)
def test_zip_path_traversal_is_rejected(tmp_path, name, message):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "release.zip",
        {name: flac_bytes(), "01 - Song.flac": flac_bytes()},
    )

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert message in report.tracks[0].reason
    assert not (tmp_path / "evil.flac").exists()
    assert not list((tmp_path / "library").rglob("*.flac"))


def test_zip_symlink_member_is_rejected(tmp_path):
    track = make_track(1, title="Song")
    archive = tmp_path / "release.zip"
    info = zipfile.ZipInfo("01 - Song.flac")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(info, "/etc/passwd")

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "symlink" in report.tracks[0].reason
    assert not list((tmp_path / "library").rglob("*.flac"))


def test_zip_device_member_is_rejected(tmp_path):
    track = make_track(1, title="Song")
    archive = tmp_path / "release.zip"
    info = zipfile.ZipInfo("01 - Song.flac")
    info.create_system = 3
    info.external_attr = (stat.S_IFCHR | 0o666) << 16
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(info, flac_bytes())

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "device" in report.tracks[0].reason


def test_zip_bomb_ratio_is_rejected(tmp_path):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "bomb.zip", {"01 - Song.flac": b"\x00" * (1024 * 1024)}
    )

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "compression-ratio" in report.tracks[0].reason


def test_zip_size_cap_is_rejected(tmp_path):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "release.zip", {"01 - Song.flac": flac_bytes(size=4096)}
    )
    importer = make_importer(tmp_path, max_extracted_bytes=100)

    report = importer.import_completed(archive, occurrences=wanted(track))

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "size cap" in report.tracks[0].reason


def test_missing_rar_tool_is_unsupported_archive(tmp_path, monkeypatch):
    track = make_track(1, title="Song")
    archive = tmp_path / "release.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x00fake")
    monkeypatch.setattr(importer_module, "_optional_module", lambda name: None)
    monkeypatch.setattr(importer_module, "_which", lambda name: None)

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "unsupported archive" in item.reason
    assert not list((tmp_path / "library").rglob("*.flac"))


class _FakeRarInfo:
    def __init__(self, info: zipfile.ZipInfo) -> None:
        self._info = info
        self.filename = info.filename
        self.file_size = info.file_size
        self.compress_size = info.compress_size
        mode = (info.external_attr >> 16) if info.external_attr else 0
        self.mode = mode or None

    def is_dir(self) -> bool:
        return self._info.is_dir()


class _FakeRarFile:
    """A minimal rarfile.RarFile stand-in backed by a zip file for tests."""

    def __init__(self, name: str) -> None:
        self._zip = zipfile.ZipFile(name)
        self._infos = [_FakeRarInfo(info) for info in self._zip.infolist()]

    def infolist(self) -> list[_FakeRarInfo]:
        return self._infos

    def open(self, info: _FakeRarInfo):
        return self._zip.open(info._info)

    def close(self) -> None:
        self._zip.close()


def test_rar_extracts_through_rarfile(tmp_path, monkeypatch):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "release.rar", {"01 - Song.flac": flac_bytes()}
    )
    fake_rarfile = types.SimpleNamespace(RarFile=_FakeRarFile)
    monkeypatch.setattr(
        importer_module,
        "_optional_module",
        lambda name: fake_rarfile if name == "rarfile" else None,
    )

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[0].path.name.endswith("01 - Song.flac")


def test_rar_traversal_is_rejected_even_through_rarfile(tmp_path, monkeypatch):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "release.rar",
        {"../evil.flac": flac_bytes(), "01 - Song.flac": flac_bytes()},
    )
    fake_rarfile = types.SimpleNamespace(RarFile=_FakeRarFile)
    monkeypatch.setattr(
        importer_module,
        "_optional_module",
        lambda name: fake_rarfile if name == "rarfile" else None,
    )

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "escapes" in report.tracks[0].reason
    assert not (tmp_path / "evil.flac").exists()


class _FakeSevenZipFile:
    """A py7zr.SevenZipFile stand-in backed by a zip file for tests."""

    def __init__(self, name: str, mode: str = "r") -> None:
        self._zip = zipfile.ZipFile(name)

    def __enter__(self) -> "_FakeSevenZipFile":
        return self

    def __exit__(self, *exc_info) -> None:
        self._zip.close()

    def list(self):
        return [
            types.SimpleNamespace(
                filename=info.filename,
                is_directory=info.is_dir(),
                is_symlink=False,
                uncompressed=info.file_size,
                compressed=info.compress_size,
            )
            for info in self._zip.infolist()
        ]

    def extract(self, path: str) -> None:
        self._zip.extractall(path)


def test_7z_extracts_through_py7zr(tmp_path, monkeypatch):
    track = make_track(1, title="Song")
    archive = _write_zip(
        tmp_path / "release.7z", {"01 - Song.flac": flac_bytes()}
    )
    fake_py7zr = types.SimpleNamespace(SevenZipFile=_FakeSevenZipFile)
    monkeypatch.setattr(
        importer_module,
        "_optional_module",
        lambda name: fake_py7zr if name == "py7zr" else None,
    )

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[0].path.name.endswith("01 - Song.flac")


def _write_fake_extractor(
    directory: Path,
    name: str,
    list_flag: str,
    listing: str,
    extraction: str = "",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    body = "\n".join(
        "    " + line for line in extraction.strip().splitlines()
    )
    tool.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "args = sys.argv[1:]\n"
        f"if args and args[0] == {list_flag!r}:\n"
        f"    sys.stdout.write({listing!r})\n"
        "    raise SystemExit(0)\n"
        "if args and args[0] in ('-xf', 'x'):\n"
        "    dest = (\n"
        "        args[-1] if args[0] == 'x' else args[args.index('-C') + 1]\n"
        "    )\n"
        "    os.makedirs(dest, exist_ok=True)\n"
        f"{body}\n"
        "    raise SystemExit(0)\n"
        "sys.stderr.write(f'unexpected args: {args!r}\\n')\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    return tool


def _use_fake_extractor(monkeypatch, tool: Path, name: str) -> None:
    monkeypatch.setattr(importer_module, "_optional_module", lambda module: None)
    monkeypatch.setattr(
        importer_module,
        "_which",
        lambda candidate: str(tool) if candidate == name else None,
    )


def test_external_bsdtar_size_cap_is_checked_before_extraction(
    tmp_path, monkeypatch
):
    track = make_track(1, title="Song")
    archive = tmp_path / "pack.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x00fake")
    marker = tmp_path / "extracted.marker"
    tool = _write_fake_extractor(
        tmp_path / "bin",
        "bsdtar",
        "-tvf",
        "-rw-r--r--  0 0 0 5242880 Jan  1  2020 big.flac\n",
        f"open({str(marker)!r}, 'w').write('ran')\n"
        "open(os.path.join(dest, 'big.flac'), 'wb').write(b'x' * (5 * 1024 * 1024))",
    )
    _use_fake_extractor(monkeypatch, tool, "bsdtar")
    importer = make_importer(tmp_path, max_extracted_bytes=1024)

    report = importer.import_completed(archive, occurrences=wanted(track))

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "size cap" in (item.reason or "")
    assert not marker.exists()


def test_external_bsdtar_symlink_member_is_rejected_before_extraction(
    tmp_path, monkeypatch
):
    track = make_track(1, title="Song")
    archive = tmp_path / "pack.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x00fake")
    marker = tmp_path / "extracted.marker"
    tool = _write_fake_extractor(
        tmp_path / "bin",
        "bsdtar",
        "-tvf",
        "lrwxrwxrwx  0 0 0 10 Jan  1  2020 link.flac -> /etc/passwd\n",
        f"open({str(marker)!r}, 'w').write('ran')",
    )
    _use_fake_extractor(monkeypatch, tool, "bsdtar")
    importer = make_importer(tmp_path)

    report = importer.import_completed(archive, occurrences=wanted(track))

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "symlink" in (item.reason or "")
    assert not marker.exists()


def test_external_extraction_is_killed_when_destination_exceeds_budget(
    tmp_path, monkeypatch
):
    track = make_track(1, title="Song")
    archive = tmp_path / "pack.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x00fake")
    done = tmp_path / "done.marker"
    tool = _write_fake_extractor(
        tmp_path / "bin",
        "bsdtar",
        "-tvf",
        "-rw-r--r--  0 0 0 1 Jan  1  2020 big.flac\n",
        "path = os.path.join(dest, 'big.flac')\n"
        "with open(path, 'wb') as handle:\n"
        "    for _ in range(50):\n"
        "        handle.write(b'x' * 1024)\n"
        "        handle.flush()\n"
        "        time.sleep(0.02)\n"
        f"open({str(done)!r}, 'w').write('done')",
    )
    _use_fake_extractor(monkeypatch, tool, "bsdtar")
    importer = make_importer(tmp_path, max_extracted_bytes=1024)

    report = importer.import_completed(archive, occurrences=wanted(track))

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "size cap" in (item.reason or "")
    assert not done.exists()


def test_external_unrar_listing_checks_size_cap_before_extraction(
    tmp_path, monkeypatch
):
    track = make_track(1, title="Song")
    archive = tmp_path / "pack.rar"
    archive.write_bytes(b"Rar!\x1a\x07\x00fake")
    marker = tmp_path / "extracted.marker"
    listing = (
        " Attributes      Size     Date    Time   Name\n"
        "----------- ---------  ---------- -----  ----\n"
        " -rw-r--r--     5242880  2020-01-01 12:00  big.flac\n"
    )
    tool = _write_fake_extractor(
        tmp_path / "bin",
        "unrar",
        "lt",
        listing,
        f"open({str(marker)!r}, 'w').write('ran')",
    )
    _use_fake_extractor(monkeypatch, tool, "unrar")
    importer = make_importer(tmp_path, max_extracted_bytes=1024)

    report = importer.import_completed(archive, occurrences=wanted(track))

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "size cap" in (item.reason or "")
    assert not marker.exists()


def test_missing_7z_tool_is_unsupported_archive(tmp_path, monkeypatch):
    track = make_track(1, title="Song")
    archive = tmp_path / "release.7z"
    archive.write_bytes(b"7z\xbc\xaf\x27\x1cfake")
    monkeypatch.setattr(importer_module, "_optional_module", lambda name: None)
    monkeypatch.setattr(importer_module, "_which", lambda name: None)

    report = make_importer(tmp_path).import_completed(
        archive, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "unsupported archive" in report.tracks[0].reason


# ---------------------------------------------------------------------------
# Quality verification
# ---------------------------------------------------------------------------


def test_mislabeled_flac_is_classified_by_actual_bytes(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song")
    (source / "01 - Song.flac").parent.mkdir(parents=True)
    (source / "01 - Song.flac").write_bytes(mp3_bytes())

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track), ceiling=Quality.CD
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.IMPORTED
    assert item.quality is Quality.LOSSY
    assert item.fell_back is True
    assert item.path.suffix == ".mp3"
    assert MP3(str(item.path)).tags.get("TIT2").text == ["Song"]


def test_actual_quality_above_ceiling_is_rejected_unless_allowed(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="High")
    write_flac(source / "01 - High.flac", sample_rate=96_000, bit_depth=24)
    importer = make_importer(tmp_path)

    rejected = importer.import_completed(
        source, occurrences=wanted(track), ceiling=Quality.CD
    )
    assert rejected.tracks[0].status is ImportStatus.FAILED
    assert "above quality ceiling" in rejected.tracks[0].reason
    assert rejected.tracks[0].quality is Quality.HIRES_96
    assert not list((tmp_path / "library").rglob("*.flac"))

    allowed = importer.import_completed(
        source,
        occurrences=wanted(track),
        ceiling=Quality.CD,
        allow_better=True,
    )
    assert allowed.tracks[0].status is ImportStatus.IMPORTED
    assert allowed.tracks[0].quality is Quality.HIRES_96
    assert allowed.tracks[0].fell_back is False


@pytest.mark.parametrize(
    ("sample_rate", "expected"),
    [(96_000, Quality.HIRES_96), (192_000, Quality.HIRES_192)],
)
def test_16_bit_high_sample_rate_flac_cannot_bypass_cd_ceiling(
    tmp_path, sample_rate, expected
):
    source = tmp_path / "torrent"
    track = make_track(1, title="High")
    write_flac(source / "01 - High.flac", sample_rate=sample_rate, bit_depth=16)
    importer = make_importer(tmp_path)

    rejected = importer.import_completed(
        source, occurrences=wanted(track), ceiling=Quality.CD
    )
    assert rejected.tracks[0].status is ImportStatus.FAILED
    assert "above quality ceiling" in rejected.tracks[0].reason
    assert rejected.tracks[0].quality is expected
    assert not list((tmp_path / "library").rglob("*.flac"))

    allowed = importer.import_completed(
        source,
        occurrences=wanted(track),
        ceiling=Quality.CD,
        allow_better=True,
    )
    assert allowed.tracks[0].status is ImportStatus.IMPORTED
    assert allowed.tracks[0].quality is expected
    assert allowed.tracks[0].fell_back is False


def test_lower_quality_is_marked_as_fallback(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song")
    write_flac(source / "01 - Song.flac")
    importer = make_importer(tmp_path)

    report = importer.import_completed(
        source, occurrences=wanted(track), ceiling=Quality.HIRES_192
    )

    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[0].quality is Quality.CD
    assert report.tracks[0].fell_back is True


def test_corrupt_file_fails_without_leaving_part(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song")
    (source / "01 - Song.flac").parent.mkdir(parents=True)
    (source / "01 - Song.flac").write_bytes(b"garbage" * 100)

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    item = report.tracks[0]
    assert item.status is ImportStatus.FAILED
    assert "corrupt" in item.reason
    assert not list((tmp_path / "library").rglob("*.part"))
    assert not list((tmp_path / "library").rglob("*.flac"))


# ---------------------------------------------------------------------------
# Missing tracks and idempotency
# ---------------------------------------------------------------------------


def test_missing_tracks_are_reported(tmp_path):
    source = tmp_path / "torrent"
    first = make_track(1, title="First")
    second = make_track(2, title="Second")
    write_flac(source / "01 - First.flac")

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(first, second)
    )

    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[1].status is ImportStatus.MISSING
    assert "missing" in report.tracks[1].reason
    assert report.missing == (report.tracks[1],)


def test_rerun_skips_identical_file_and_keeps_it_untouched(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song")
    write_flac(source / "01 - Song.flac", track)
    importer = make_importer(tmp_path)

    first = importer.import_completed(source, occurrences=wanted(track))
    path = first.tracks[0].path
    before = path.read_bytes()

    second = importer.import_completed(source, occurrences=wanted(track))

    assert first.tracks[0].status is ImportStatus.IMPORTED
    assert second.tracks[0].status is ImportStatus.SKIPPED
    assert second.tracks[0].path == path
    assert path.read_bytes() == before
    assert len(list((tmp_path / "library").rglob("*.flac"))) == 1


def test_rerun_never_overwrites_a_different_file(tmp_path):
    source = tmp_path / "torrent"
    track = make_track(1, title="Song")
    write_flac(source / "01 - Song.flac")
    importer = make_importer(tmp_path)

    first = importer.import_completed(source, occurrences=wanted(track))
    path = first.tracks[0].path
    replacement = flac_bytes(sample_rate=96_000, bit_depth=24)
    path.write_bytes(replacement)

    second = importer.import_completed(source, occurrences=wanted(track))

    assert second.tracks[0].status is ImportStatus.FAILED
    assert "refusing to overwrite" in second.tracks[0].reason
    assert path.read_bytes() == replacement


def test_rerun_upgrades_24_48_to_24_96_within_the_same_tier(tmp_path):
    # Both files classify as HIRES_96, so comparing only the Quality enum
    # treated the 24/96 master as "not strictly better" and refused to replace
    # a 24/48 copy.
    track = make_track(1, title="Song")
    old = tmp_path / "old"
    new = tmp_path / "new"
    write_flac(old / "01 - Song.flac", track, sample_rate=48_000, bit_depth=24)
    write_flac(new / "01 - Song.flac", track, sample_rate=96_000, bit_depth=24)
    importer = make_importer(tmp_path, ceiling=Quality.HIRES_192)

    first = importer.import_completed(old, occurrences=wanted(track))
    path = first.tracks[0].path
    assert FLAC(str(path)).info.sample_rate == 48_000

    second = importer.import_completed(new, occurrences=wanted(track))

    assert second.tracks[0].status is ImportStatus.IMPORTED
    assert FLAC(str(path)).info.sample_rate == 96_000


def test_rerun_does_not_downgrade_24_96_to_24_48(tmp_path):
    track = make_track(1, title="Song")
    old = tmp_path / "old"
    new = tmp_path / "new"
    write_flac(old / "01 - Song.flac", track, sample_rate=96_000, bit_depth=24)
    write_flac(new / "01 - Song.flac", track, sample_rate=48_000, bit_depth=24)
    importer = make_importer(tmp_path, ceiling=Quality.HIRES_192)

    first = importer.import_completed(old, occurrences=wanted(track))
    path = first.tracks[0].path

    second = importer.import_completed(new, occurrences=wanted(track))

    assert second.tracks[0].status is ImportStatus.FAILED
    assert "refusing to overwrite" in second.tracks[0].reason
    assert FLAC(str(path)).info.sample_rate == 96_000


def test_partial_import_rerun_only_fills_the_missing_track(tmp_path):
    source = tmp_path / "torrent"
    first = make_track(1, title="First")
    second = make_track(2, title="Second")
    write_flac(source / "01 - First.flac")
    importer = make_importer(tmp_path)

    initial = importer.import_completed(source, occurrences=wanted(first, second))
    assert initial.tracks[0].status is ImportStatus.IMPORTED
    assert initial.tracks[1].status is ImportStatus.MISSING

    write_flac(source / "02 - Second.flac")
    resumed = importer.import_completed(source, occurrences=wanted(first, second))

    assert resumed.tracks[0].status is ImportStatus.SKIPPED
    assert resumed.tracks[1].status is ImportStatus.IMPORTED
    assert len(list((tmp_path / "library").rglob("*.flac"))) == 2


# ---------------------------------------------------------------------------
# Discovery safety
# ---------------------------------------------------------------------------


def test_filesystem_symlink_is_not_followed(tmp_path):
    source = tmp_path / "torrent"
    source.mkdir()
    outside = tmp_path / "outside.flac"
    write_flac(outside)
    (source / "01 - Song.flac").symlink_to(outside)
    track = make_track(1, title="Song")

    report = make_importer(tmp_path).import_completed(
        source, occurrences=wanted(track)
    )

    assert report.tracks[0].status is ImportStatus.FAILED
    assert "symlink" in report.tracks[0].reason
    assert not list((tmp_path / "library").rglob("*.flac"))


def test_unsafe_torrent_file_list_entry_is_rejected(tmp_path):
    source = tmp_path / "torrent"
    write_flac(source / "01 - Song.flac")
    track = make_track(1, title="Song")

    report = make_importer(tmp_path).import_completed(
        source,
        files=["../outside.flac", "01 - Song.flac"],
        occurrences=wanted(track),
    )

    assert any("unsafe torrent file" in error for error in report.errors)
    assert report.tracks[0].status is ImportStatus.IMPORTED
    assert report.tracks[0].path.name.endswith("01 - Song.flac")


# ---------------------------------------------------------------------------
# User-requested cancellation between files
# ---------------------------------------------------------------------------


def test_cancel_between_files_keeps_already_imported_files(tmp_path):
    source = tmp_path / "torrent"
    first = make_track(1, title="First")
    second = make_track(2, title="Second")
    write_flac(source / "01 - First.flac", first)
    write_flac(source / "02 - Second.flac", second)

    calls = {"n": 0}

    def cancel() -> bool:
        calls["n"] += 1
        # False for the first file's check, True before the second file.
        return calls["n"] > 1

    importer = make_importer(tmp_path, cancel=cancel)
    with pytest.raises(ImportCancelled):
        importer.import_completed(source, occurrences=wanted(first, second))

    library = tmp_path / "library"
    files = list(library.rglob("*.flac"))
    assert len(files) == 1
    assert files[0].name.endswith("01 - First.flac")
    assert calls["n"] >= 2
