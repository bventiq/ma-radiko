"""
radiko music provider for Music Assistant.

Offers the live radio stations radiko makes available in the area the server
is located in, as determined by radiko itself during authorization. No
account is needed for the free live streams of the local area; area-free and
time-free playback are not offered.

Playback fetches the HLS segments of a station inside the server and yields
them as a custom stream, so no radiko stream address or token ever leaves
the server. Nothing is written to disk.
"""

from __future__ import annotations

import asyncio
import base64
import html
import re
import secrets
import time
from collections.abc import AsyncGenerator, Sequence
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

import aiohttp
from music_assistant_models.enums import (
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError, ProviderUnavailableError
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemMetadata,
    MediaItemType,
    ProviderMapping,
    Radio,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
}

# radiko's web player script; the authorization key is read from it at
# runtime instead of being shipped with this provider
PLAYER_JS_URL = "https://radiko.jp/apps/js/playerCommon.js"
AUTH1_URL = "https://radiko.jp/v2/api/auth1"
AUTH2_URL = "https://radiko.jp/v2/api/auth2"
STATION_LIST_URL = "https://radiko.jp/v3/station/list/{area}.xml"
PROGRAM_NOW_URL = "https://radiko.jp/v3/program/now/{area}.xml"
STREAM_URL = "https://radiko.jp/v3/station/stream/pc_html5/{station}.xml"
BASE_HEADERS = {
    "X-Radiko-App": "pc_html5",
    "X-Radiko-App-Version": "0.0.1",
    "X-Radiko-User": "dummy_user",
    "X-Radiko-Device": "pc",
}
TOKEN_TTL = 3600
SEGMENT_POLL_INTERVAL = 2.0


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider for one settings entry."""
    return RadikoProvider(mass, manifest, config, SUPPORTED_FEATURES)


class RadikoProvider(MusicProvider):
    """Live radio stations of the local radiko area."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Initialize the provider state."""
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._throttler = Throttler(rate_limit=1, period=2)
        self._stream_throttler = Throttler(rate_limit=10, period=2)
        self._auth_lock = asyncio.Lock()
        self._token: str | None = None
        self._area: str | None = None
        self._token_time = 0.0

    @property
    def is_streaming_provider(self) -> bool:
        """Return True: the stations are a streaming catalogue, not a library."""
        return True

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Return the stations available in the local area.

        :param path: The browse path; this provider has a single level.
        """
        stations = await self._get_stations()
        return [self._parse_station(info) for info in stations.values()]

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Return the stations whose name or id contains the search query.

        :param search_query: The text to search for.
        :param media_types: The media types to include.
        :param limit: The maximum number of items per media type.
        """
        result = SearchResults()
        if MediaType.RADIO not in media_types:
            return result
        query = search_query.lower().strip()
        if not query:
            return result
        stations = await self._get_stations()
        result.radio = [
            self._parse_station(info)
            for station_id, info in stations.items()
            if query in info["name"].lower() or query in station_id.lower()
        ][:limit]
        return result

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """
        Return the station with the given id.

        :param prov_radio_id: The radiko station id, such as ``FMJ``.
        """
        stations = await self._get_stations()
        if info := stations.get(prov_radio_id):
            return self._parse_station(info)
        raise MediaNotFoundError(f"Station {prov_radio_id} not found in this area")

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return how the server gets the audio of a station.

        :param item_id: The radiko station id.
        :param media_type: The media type of the item.
        """
        stations = await self._get_stations()
        if item_id not in stations:
            raise MediaNotFoundError(f"Station {item_id} not found in this area")
        details = StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.AAC,
                sample_rate=48000,
                channels=2,
            ),
            media_type=MediaType.RADIO,
            stream_type=StreamType.CUSTOM,
            allow_seek=False,
            can_seek=False,
            is_realtime=True,
            stream_metadata_update_callback=self._update_stream_metadata,
            stream_metadata_update_interval=60,
        )
        await self._update_stream_metadata(details, 0)
        return details

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Yield the live AAC segments of a station as they arrive.

        :param streamdetails: What get_stream_details returned for the station.
        :param seek_position: Unused; live radio cannot seek.
        """
        station = streamdetails.item_id
        token, area = await self._authorize()
        playlist_url = await self._media_playlist_url(station, token, area)
        seen: list[str] = []
        while True:
            try:
                segment_urls = await self._segment_urls(playlist_url, token)
            except ProviderUnavailableError:
                # the token may have expired; authorize once more and retry
                token, area = await self._authorize(force=True)
                playlist_url = await self._media_playlist_url(station, token, area)
                segment_urls = await self._segment_urls(playlist_url, token)
            fresh = [url for url in segment_urls if url not in seen]
            if not seen and len(fresh) > 2:
                # start near the live edge instead of replaying the whole window
                seen.extend(fresh[:-2])
                fresh = fresh[-2:]
            for url in fresh:
                seen.append(url)
                try:
                    yield await self._fetch(url, token)
                except ProviderUnavailableError:
                    self.logger.debug("Skipping a segment that failed to load")
            seen = seen[-50:]
            await asyncio.sleep(SEGMENT_POLL_INTERVAL)

    async def _update_stream_metadata(
        self, streamdetails: StreamDetails, elapsed_time: int
    ) -> None:
        """
        Set the current program as the stream metadata.

        :param streamdetails: The stream details to update.
        :param elapsed_time: Elapsed playback time in seconds; unused.
        """
        try:
            _, area = await self._authorize()
            programs = await self._get_now_programs(area)
        except ProviderUnavailableError:
            return
        if program := programs.get(streamdetails.item_id):
            station = program.get("station") or ""
            streamdetails.stream_metadata = StreamMetadata(
                title=f"{station} | {program['title']}" if station else program["title"],
                artist=program.get("pfm") or None,
                album=station or None,
                image_url=program.get("img") or None,
                description=program.get("desc") or None,
            )
            streamdetails.stream_metadata_last_updated = time.time()

    @use_cache(60)
    async def _get_now_programs(self, area: str) -> dict[str, dict[str, str]]:
        """Return the program on air now for each station of an area."""
        body = await self._fetch_text(PROGRAM_NOW_URL.format(area=area))
        return _parse_now_programs(body)

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def _get_stations(self) -> dict[str, dict[str, str]]:
        """Return the stations of the local area, keyed by station id."""
        _, area = await self._authorize()
        if area == "OUT":
            raise ProviderUnavailableError("radiko does not offer live stations for this location")
        body = await self._fetch_text(STATION_LIST_URL.format(area=area))
        return _parse_station_list(body)

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def _auth_key(self) -> bytes:
        """Return the authorization key from radiko's web player script."""
        body = await self._fetch_text(PLAYER_JS_URL)
        return _parse_auth_key(body)

    async def _authorize(self, *, force: bool = False) -> tuple[str, str]:
        """Return a radiko auth token and the area radiko assigns to this server."""
        async with self._auth_lock:
            if (
                self._token
                and self._area
                and not force
                and time.monotonic() - self._token_time < TOKEN_TTL
            ):
                return self._token, self._area
            auth_key = await self._auth_key()
            try:
                async with self._throttler:
                    async with self.mass.http_session.get(
                        AUTH1_URL, headers=BASE_HEADERS, timeout=aiohttp.ClientTimeout(total=15)
                    ) as response:
                        if response.status != 200:
                            raise ProviderUnavailableError(
                                f"radiko authorization failed ({response.status})"
                            )
                        token = response.headers.get("x-radiko-authtoken", "")
                        offset = int(response.headers.get("x-radiko-keyoffset", "0"))
                        length = int(response.headers.get("x-radiko-keylength", "0"))
                    partial_key = base64.b64encode(auth_key[offset : offset + length]).decode()
                    headers = {
                        **BASE_HEADERS,
                        "X-Radiko-AuthToken": token,
                        "X-Radiko-PartialKey": partial_key,
                    }
                    async with self.mass.http_session.get(
                        AUTH2_URL, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
                    ) as response:
                        if response.status != 200:
                            raise ProviderUnavailableError(
                                f"radiko authorization failed ({response.status})"
                            )
                        area = (await response.text()).split(",")[0].strip()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise ProviderUnavailableError(f"radiko authorization failed: {err}") from err
            self._token, self._area = token, area
            self._token_time = time.monotonic()
            self.logger.debug("Authorized with radiko for area %s", area)
            return token, area

    async def _media_playlist_url(self, station: str, token: str, area: str) -> str:
        """Return the media playlist address of a station's live stream."""
        create_url = await self._playlist_create_url(station)
        master_url = f"{create_url}?station_id={station}&l=15&lsid={secrets.token_hex(16)}&type=b"
        body = await self._fetch_text(
            master_url,
            {"X-Radiko-AuthToken": token, "X-Radiko-AreaId": area},
            stream=True,
        )
        for raw_line in body.splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#"):
                return line
        raise ProviderUnavailableError(f"No live stream for station {station}")

    @use_cache(3600 * 24, allow_expired_cache=True)
    async def _playlist_create_url(self, station: str) -> str:
        """Return the in-area live playlist address radiko lists for a station."""
        body = await self._fetch_text(STREAM_URL.format(station=station))
        return _parse_playlist_create_url(body)

    async def _segment_urls(self, playlist_url: str, token: str) -> list[str]:
        """Return the segment addresses currently in a media playlist."""
        body = await self._fetch_text(playlist_url, {"X-Radiko-AuthToken": token}, stream=True)
        return [
            line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#")
        ]

    async def _fetch_text(
        self, url: str, headers: dict[str, str] | None = None, *, stream: bool = False
    ) -> str:
        """Fetch a text document from radiko."""
        async with self._stream_throttler if stream else self._throttler:
            try:
                async with self.mass.http_session.get(
                    url,
                    headers={**BASE_HEADERS, **(headers or {})},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status != 200:
                        raise ProviderUnavailableError(f"radiko request failed ({response.status})")
                    return await response.text()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise ProviderUnavailableError(f"radiko request failed: {err}") from err

    async def _fetch(self, url: str, token: str) -> bytes:
        """Fetch one audio segment from radiko."""
        async with self._stream_throttler:
            try:
                async with self.mass.http_session.get(
                    url,
                    headers={**BASE_HEADERS, "X-Radiko-AuthToken": token},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status != 200:
                        raise ProviderUnavailableError(
                            f"radiko segment request failed ({response.status})"
                        )
                    return await response.read()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise ProviderUnavailableError(f"radiko segment request failed: {err}") from err

    def _parse_station(self, info: dict[str, str]) -> Radio:
        """Convert station info into a Radio object."""
        station_id = info["id"]
        radio = Radio(
            provider=self.instance_id,
            item_id=station_id,
            name=info["name"],
            metadata=MediaItemMetadata(description=info.get("ascii_name") or None),
            provider_mappings={
                ProviderMapping(
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    item_id=station_id,
                    available=True,
                )
            },
        )
        if logo := info.get("logo"):
            radio.metadata.add_image(
                MediaItemImage(
                    provider=self.instance_id,
                    type=ImageType.THUMB,
                    path=logo,
                    remotely_accessible=True,
                )
            )
        return radio


def _parse_auth_key(body: str) -> bytes:
    """
    Extract the authorization key from radiko's web player script.

    :param body: The playerCommon.js document.
    """
    match = re.search(r"RadikoJSPlayer\([^)]*'pc_html5',\s*'([0-9a-f]{40})'", body)
    if not match:
        raise ProviderUnavailableError("Could not find radiko authorization key")
    return match.group(1).encode()


def _parse_station_list(body: str) -> dict[str, dict[str, str]]:
    """
    Parse radiko's station list XML into station info keyed by station id.

    :param body: The station list document for one area.
    """
    stations: dict[str, dict[str, str]] = {}
    try:
        root = ET.fromstring(body)  # noqa: S314 - radiko's own station list
    except ET.ParseError as err:
        raise ProviderUnavailableError("Could not parse radiko station list") from err
    for station in root.iter("station"):
        station_id = station.findtext("id")
        name = station.findtext("name")
        if not station_id or not name:
            continue
        logo = ""
        for logo_element in station.iter("logo"):
            if logo_element.get("width") == "448" and logo_element.text:
                logo = logo_element.text.strip()
                break
        stations[station_id] = {
            "id": station_id,
            "name": name,
            "ascii_name": station.findtext("ascii_name") or "",
            "logo": logo,
        }
    return stations


def _parse_now_programs(body: str) -> dict[str, dict[str, str]]:
    """
    Parse radiko's now-program XML into the current program per station.

    :param body: The now-program document for one area.
    """
    programs: dict[str, dict[str, str]] = {}
    try:
        root = ET.fromstring(body)  # noqa: S314 - radiko's own program list
    except ET.ParseError as err:
        raise ProviderUnavailableError("Could not parse radiko program list") from err
    for station in root.iter("station"):
        station_id = station.get("id")
        if not station_id:
            continue
        # the first program of a station is the one on air now
        program = station.find(".//prog")
        if program is None:
            continue
        title = program.findtext("title")
        if not title:
            continue
        programs[station_id] = {
            "station": station.findtext("name") or "",
            "title": title,
            "pfm": program.findtext("pfm") or "",
            "img": program.findtext("img") or "",
            "desc": _strip_html(program.findtext("desc") or program.findtext("info") or ""),
        }
    return programs


def _strip_html(text: str) -> str:
    """Return text with HTML tags removed."""
    return html.unescape(re.sub(r"<[^>]+>", " ", text)).strip()


def _parse_playlist_create_url(body: str) -> str:
    """
    Return the in-area, live playlist address from a station stream document.

    :param body: The station stream XML document.
    """
    try:
        root = ET.fromstring(body)  # noqa: S314 - radiko's own stream list
    except ET.ParseError as err:
        raise ProviderUnavailableError("Could not parse radiko stream list") from err
    for url in root.iter("url"):
        if (
            url.get("areafree") == "0"
            and url.get("timefree") == "0"
            and (create_url := url.findtext("playlist_create_url"))
        ):
            return create_url.strip()
    raise ProviderUnavailableError("No in-area live stream listed for this station")
