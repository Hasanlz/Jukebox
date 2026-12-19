import httpx
import pytest

from jukebox.qobuz._metadata import QobuzMetadata, QobuzMetadataError


def test_http_message_extracts_pretty_printed_json_message():
    message = QobuzMetadata._http_message(
        "album/get",
        403,
        '{\n  "message": "Your IP address is not allowed"\n}',
    )

    assert "Qobuz metadata unavailable (HTTP 403)" in message
    assert "album/get" in message
    assert "Your IP address is not allowed" in message
    assert not message.endswith(": {")


def test_http_message_extracts_nested_error_description_and_collapses_text():
    nested = QobuzMetadata._http_message(
        "track/get",
        400,
        '{\n  "error": {"description": "Invalid track id"}\n}',
    )
    assert "Invalid track id" in nested

    plain = QobuzMetadata._http_message(
        "album/get",
        502,
        "first line\nsecond line\nthird line",
    )
    assert "first line second line third line" in plain
    assert "\n" not in plain.split(": ", 1)[1]


def test_adapter_403_pretty_json_surfaces_message():
    def handler(request):
        return httpx.Response(
            403,
            text='{\n  "message": "Your IP address is not allowed"\n}',
        )

    qobuz = QobuzMetadata(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        app_id="712109809",
        sleep=lambda _: None,
    )

    with pytest.raises(QobuzMetadataError) as error:
        qobuz.album("0060254746222")

    assert "Your IP address is not allowed" in str(error.value)
