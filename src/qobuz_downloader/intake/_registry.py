"""The platform registry used by :func:`collect`.

The router knows how to parse every platform URL on its own, but it can only
read metadata through an adapter.  Adapters register here (one per platform)
so the CLI can build the four it needs and the offline harness can swap in
fakes without touching the router.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

from qobuz_downloader.intake._protocol import MetadataPlatform


class PlatformRegistry:
    """A small, ordered platform-name to adapter mapping."""

    def __init__(
        self, platforms: Mapping[str, MetadataPlatform] | None = None
    ) -> None:
        self._platforms: dict[str, MetadataPlatform] = dict(platforms or {})

    def register(self, platform: MetadataPlatform) -> MetadataPlatform:
        self._platforms[platform.name] = platform
        return platform

    def unregister(self, name: str) -> None:
        self._platforms.pop(name, None)

    def get(self, name: str) -> MetadataPlatform | None:
        return self._platforms.get(name)

    def snapshot(self) -> dict[str, MetadataPlatform]:
        return dict(self._platforms)

    def clear(self) -> None:
        self._platforms.clear()

    def __contains__(self, name: object) -> bool:
        return name in self._platforms

    def __iter__(self) -> Iterator[str]:
        return iter(self._platforms)

    def __len__(self) -> int:
        return len(self._platforms)


REGISTRY = PlatformRegistry()


def register(platform: MetadataPlatform) -> MetadataPlatform:
    """Register an adapter for :func:`collect`."""
    return REGISTRY.register(platform)


def unregister(name: str) -> None:
    """Remove an adapter by platform name."""
    REGISTRY.unregister(name)


def registered() -> dict[str, MetadataPlatform]:
    """A snapshot of the adapters currently available to :func:`collect`."""
    return REGISTRY.snapshot()
