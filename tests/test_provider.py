"""Tests of the provider, loaded by a real server, and of its parsers."""

from music_assistant_models.enums import ProviderTier

from music_assistant.mass import MusicAssistant
from radiko import (
    _parse_auth_key,
    _parse_now_programs,
    _parse_playlist_create_url,
    _parse_station_list,
)
from tests import DOMAIN

STATION_LIST = """<?xml version="1.0" encoding="UTF-8" ?>
<stations area_id="JP13" area_name="TOKYO JAPAN">
  <station><id>FMJ</id>
  <name>J-WAVE</name>
  <ascii_name>J-WAVE</ascii_name>
  <logo width="224" height="100">https://example.com/small.png</logo>
  <logo width="448" height="200">https://example.com/large.png</logo>
  </station>
</stations>
"""

NOW_PROGRAMS = """<?xml version="1.0" encoding="UTF-8"?>
<radiko><stations>
  <station id="FMJ"><name>J-WAVE</name><progs><date>20261229</date>
    <prog ft="20261229133000" to="20261229163000">
      <title>MIDDAY LOUNGE</title>
      <desc>Some &lt;br /&gt; description</desc>
      <pfm>市川紗椰</pfm>
      <img>https://example.com/program.jpg</img>
    </prog>
    <prog ft="20261229163000" to="20261229190000">
      <title>NEXT SHOW</title>
    </prog>
  </progs></station>
</stations></radiko>
"""


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


def test_parse_auth_key() -> None:
    """The authorization key is read from the web player script."""
    script = "player = new RadikoJSPlayer($audio[0], 'pc_html5', '0123456789abcdef0123456789abcdef01234567', {});"
    assert _parse_auth_key(script) == b"0123456789abcdef0123456789abcdef01234567"


def test_parse_station_list() -> None:
    """The station list parser keeps id, name and the large logo."""
    stations = _parse_station_list(STATION_LIST)
    assert stations["FMJ"]["name"] == "J-WAVE"
    assert stations["FMJ"]["logo"] == "https://example.com/large.png"


def test_parse_now_programs() -> None:
    """The now-program parser returns the program on air, not the next one."""
    programs = _parse_now_programs(NOW_PROGRAMS)
    assert programs["FMJ"]["station"] == "J-WAVE"
    assert programs["FMJ"]["title"] == "MIDDAY LOUNGE"
    assert programs["FMJ"]["pfm"] == "市川紗椰"
    assert "<br" not in programs["FMJ"]["desc"]


STREAM_URLS = """<?xml version="1.0" encoding="UTF-8" ?>
<urls>
  <url areafree="1" timefree="0">
    <playlist_create_url>https://si-c.example/so/playlist.m3u8</playlist_create_url>
  </url>
  <url areafree="0" timefree="0">
    <playlist_create_url>https://si-f.example/so/playlist.m3u8</playlist_create_url>
  </url>
</urls>
"""


def test_parse_playlist_create_url() -> None:
    """The in-area live playlist address is picked, not the area-free one."""
    assert _parse_playlist_create_url(STREAM_URLS) == "https://si-f.example/so/playlist.m3u8"
