import re
import string
from dataclasses import dataclass
from pathlib import Path

from jukebox.domain import Track

_ILLEGAL = re.compile(r'[<>:"|?*\x00-\x1f\\/]')
_PLACEHOLDERS = frozenset(
    {"artist", "album", "collection", "title", "tracknumber", "disc", "year"}
)


def _validate_template(template: str, *, label: str) -> None:
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as error:
        raise ValueError(f"invalid {label} template: {error}") from error
    for _, field_name, _, _ in parsed:
        if field_name is None:
            continue
        if field_name not in _PLACEHOLDERS:
            raise ValueError(
                f"unknown placeholder in {label} template: {{{field_name}}}"
            )


def _clean(value: str) -> str:
    cleaned = _ILLEGAL.sub("_", value)
    return re.sub(r"\s+", " ", cleaned).rstrip(" .")


def _tracknumber(track: Track) -> str:
    if track.track_number is None:
        return ""
    digits = len(str(track.track_total)) if track.track_total else 2
    return f"{track.track_number:0{max(digits, 2)}d}"


def _discnumber(track: Track) -> str:
    return "" if track.disc_number is None else str(track.disc_number)


def _year(track: Track) -> str:
    return "" if track.year is None else str(track.year)


@dataclass(frozen=True, slots=True)
class Naming:
    directory_template: str
    filename_template: str
    root: Path = Path(".")

    def __post_init__(self) -> None:
        _validate_template(self.filename_template, label="filename")
        if "/" in self.filename_template or "\\" in self.filename_template:
            raise ValueError("filename_template must not contain path separators")
        directory = self.directory_template.strip()
        if directory:
            _validate_template(directory, label="directory")
            if directory.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", directory):
                raise ValueError("directory_template must not be an absolute path")
            if any(part == ".." for part in re.split(r"[\\/]", directory)):
                raise ValueError(
                    "directory_template must not contain '..' components"
                )

    def path_for(self, track: Track, extension: str = ".flac") -> Path:
        values = {
            "artist": _clean(track.artist),
            "album": _clean(track.album or ""),
            "collection": _clean(track.collection or ""),
            "title": _clean(track.title),
            "tracknumber": _tracknumber(track),
            "disc": _discnumber(track),
            "year": _year(track),
        }
        template = self.directory_template.strip()
        if template:
            try:
                directory = template.format_map(values)
            except KeyError as error:
                raise ValueError(f"unknown placeholder: {error}") from error
        else:
            # dynamic default: the album or playlist the URL pointed at,
            # nothing at all for single tracks
            directory = values["collection"]
        try:
            filename = self.filename_template.format_map(values)
        except KeyError as error:
            raise ValueError(f"unknown placeholder: {error}") from error
        if "/" in filename or "\\" in filename:
            raise ValueError("filename_template must not contain path separators")
        parts = [part for part in directory.split("/") if part]
        name = re.sub(r"\s+", " ", filename).strip(" -").strip()
        return self.root / Path(*parts) / f"{name}{extension}"
