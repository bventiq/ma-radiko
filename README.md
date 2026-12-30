# radiko for Music Assistant

A community music provider that adds [radiko](https://radiko.jp/) live radio
to [Music Assistant](https://www.music-assistant.io/).

It offers the stations radiko makes available in the area where your Music
Assistant server is located (for example J-WAVE, TOKYO FM and TBS Radio in
Tokyo), as determined by radiko itself during authorization. No radiko
account is needed.

- Browse and search the stations of your area, with station logos.
- Playback shows the current program name, personality and program image,
  updated every minute.
- The authorization key is fetched from radiko's web player at runtime; it is
  not bundled with this provider.
- Area-free (エリアフリー) and time-free (タイムフリー) playback are not
  included; this is live, in-area listening only, like the free radiko web
  player.
- Audio is fetched inside the server and streamed to your players; nothing
  is downloaded or recorded.

## Installation

Requires Music Assistant 2.11 or newer.

Until this provider is listed in the community catalog, install it with the
[MA Provider Sync](https://github.com/meiser79/ma-custom-providers) Home
Assistant app: put the `radiko` folder of this repository in a folder under
`/share` (for example `/share/music_assistant/providers/radiko`), set the
app's `local_folder` option to that folder, turn off its protection mode and
start it. Then add the **radiko** provider in Music Assistant under
Settings → Providers.

## Development

Based on the
[community provider template](https://github.com/music-assistant/community-provider-template).
`uv run pytest`, `uv run ruff check .`, `uv run ruff format .` and
`uv run mypy` should pass.

## Disclaimer

This is an unofficial provider, not affiliated with radiko Co., Ltd. It uses
the same endpoints as radiko's web player for personal, in-area live
listening.
