"""Tests of the live stream and the authorization against a fake radiko."""

import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self, cast
from unittest.mock import MagicMock

import aiohttp
import pytest
from music_assistant_models.errors import ProviderUnavailableError

import radiko
from music_assistant.models.music_provider import MusicProvider
from radiko import RadikoProvider

if TYPE_CHECKING:
    from music_assistant_models.streamdetails import StreamDetails

AUTH_HEADERS = {
    "x-radiko-authtoken": "token",
    "x-radiko-keyoffset": "0",
    "x-radiko-keylength": "16",
}
NETWORK_ERRORS = [aiohttp.ClientConnectionError("reset"), TimeoutError()]


class FakeResponse:
    """A response of the fake radiko, or the error a request to it ends with."""

    def __init__(self, body: str = "", error: Exception | None = None) -> None:
        """Initialize the response."""
        self.status = 200
        self.headers = AUTH_HEADERS
        self._body = body
        self._error = error

    async def __aenter__(self) -> Self:
        """Return the response or fail like a broken connection."""
        if self._error:
            raise self._error
        return self

    async def __aexit__(self, *args: object) -> None:
        """Close the response."""

    async def text(self) -> str:
        """Return the body as text."""
        return self._body

    async def read(self) -> bytes:
        """Return the body as bytes."""
        return self._body.encode()


class FakeRadiko:
    """Serve a live window of three segments that moves on after its second request."""

    def __init__(self, failing: str = "", error: Exception | None = None) -> None:
        """Initialize the service; requests to an address ending in failing raise error."""
        self._failing = failing
        self._error = error
        self._polls = 0
        self.player_requests = 0

    def get(self, url: str, **_: object) -> FakeResponse:
        """Answer a request."""
        if self._failing and url.endswith(self._failing):
            return FakeResponse(error=self._error)
        if url == radiko.PLAYER_JS_URL:
            self.player_requests += 1
            return FakeResponse(
                "new RadikoJSPlayer(a, 'pc_html5', "
                "'0123456789abcdef0123456789abcdef01234567', {})"
            )
        if url == radiko.AUTH2_URL:
            return FakeResponse("JP13,TOKYO,TOKYO JAPAN")
        if "/create?" in url:
            return FakeResponse("#EXTM3U\nhttps://example.com/media\n")
        if url.endswith("/media"):
            self._polls += 1
            first = max(1, self._polls - 1)
            urls = [f"https://example.com/s{number}" for number in range(first, first + 3)]
            return FakeResponse("\n".join(["#EXTM3U", *urls]))
        return FakeResponse(url.rsplit("/", 1)[-1])


@pytest.fixture
def make_provider(monkeypatch: pytest.MonkeyPatch) -> Callable[[FakeRadiko], RadikoProvider]:
    """Return a function that creates a provider which talks to a fake radiko."""

    async def _create_url(_self: RadikoProvider, _station: str) -> str:
        return "https://example.com/create"

    def _init(provider: MusicProvider, mass: Any) -> None:
        provider.mass = mass
        provider.logger = logging.getLogger("test.radiko")

    monkeypatch.setattr(MusicProvider, "__init__", _init)
    monkeypatch.setattr(RadikoProvider, "_playlist_create_url", _create_url)
    monkeypatch.setattr(radiko, "SEGMENT_POLL_INTERVAL", 0)
    return lambda service: RadikoProvider(SimpleNamespace(http_session=service))


async def _play(provider: RadikoProvider, count: int) -> list[str]:
    """Return the names of the first segments the provider plays."""
    played: list[str] = []
    details = cast("StreamDetails", SimpleNamespace(item_id="FMJ"))
    stream = provider.get_audio_stream(details)
    async for segment in stream:
        played.append(segment.decode())
        if len(played) == count:
            break
    await stream.aclose()
    return played


async def test_segments_play_in_order(
    make_provider: Callable[[FakeRadiko], RadikoProvider],
) -> None:
    """The segments skipped at the start are not played later."""
    played = await _play(make_provider(FakeRadiko()), 4)
    assert played == ["s2", "s3", "s4", "s5"]


async def test_authorization_key_is_refetched(
    make_provider: Callable[[FakeRadiko], RadikoProvider],
) -> None:
    """Each fresh authorization reads the current web player key."""
    service = FakeRadiko()
    provider = make_provider(service)

    await provider._authorize()  # noqa: SLF001
    await provider._authorize(force=True)  # noqa: SLF001

    assert service.player_requests == 2


@pytest.mark.parametrize("error", NETWORK_ERRORS)
async def test_failed_segment_is_skipped(
    make_provider: Callable[[FakeRadiko], RadikoProvider], error: Exception
) -> None:
    """A segment that fails to load does not end the stream."""
    played = await _play(make_provider(FakeRadiko("/s4", error)), 4)
    assert played == ["s2", "s3", "s5", "s6"]


@pytest.mark.parametrize("error", NETWORK_ERRORS)
@pytest.mark.parametrize("url", [radiko.AUTH1_URL, radiko.AUTH2_URL])
async def test_authorization_network_error(
    make_provider: Callable[[FakeRadiko], RadikoProvider], url: str, error: Exception
) -> None:
    """A network error during authorization is reported and does not break the metadata."""
    provider = make_provider(FakeRadiko(url, error))
    with pytest.raises(ProviderUnavailableError):
        await provider._authorize()  # noqa: SLF001 - the error type is what callers rely on
    # one request in two seconds is allowed; do not wait for the next
    provider._throttler = MagicMock()  # noqa: SLF001
    await provider._update_stream_metadata(  # noqa: SLF001
        cast("StreamDetails", SimpleNamespace(item_id="FMJ")), 0
    )
