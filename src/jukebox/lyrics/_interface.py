from abc import ABC, abstractmethod

from jukebox.domain import Track


class LyricsSource(ABC):
    @abstractmethod
    def lrc(self, track: Track) -> str | None: ...
