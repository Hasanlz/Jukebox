"""Regression test for issue #78: TUI defaults match the CLI/wizard."""

from __future__ import annotations

from pathlib import Path

from quaver.settings import Settings


def test_default_library_and_naming_templates_are_aligned_with_cli():
    settings = Settings()

    assert settings.download_dir == str(Path.home() / "Music")
    assert "Qobuz" not in settings.download_dir
    assert settings.dir_template == ""
    assert settings.file_template == "{tracknumber}. {title} - {artist}"
