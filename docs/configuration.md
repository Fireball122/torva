# Settings

- **`.env`** holds everything about your home: place, addresses, keys. It is the only file you edit. Git ignores it.
- **`server/config.yaml`** holds tuning, such as how long Torva waits for you to finish a sentence. Most people never open it.

A blank value switches a feature off. Torva then says so when you ask for it, instead of failing.

```
docker compose run --rm torva python -m server.config_check     # check
docker compose up -d --force-recreate                           # apply
```

`config_check` prints `PROBLEM` for things that stop something you asked for, and `off` for things you left out.

## Home

| Variable | Meaning |
| --- | --- |
| `TORVA_LOCATION` | Name of your town, as Torva should say it |
| `TORVA_LATITUDE`, `TORVA_LONGITUDE` | Weather, sunset, distances, "near me" |
| `TORVA_TIMEZONE` | Clock and alarms, like `Europe/Berlin` |
| `TORVA_COUNTRY` | Two letters. Place names are searched there only |

Temperatures are spoken in Fahrenheit and distances in miles.

## Language model

Simple requests (time, timers, weather, music, lights) never need the model. It answers everything else.

| Variable | Meaning |
| --- | --- |
| `COMPOSE_PROFILES` | `llm` starts the bundled Ollama. Blank if you run your own |
| `LLM_BASE_URL` | Any OpenAI-compatible address. Bundled: `http://ollama:11434/v1` |
| `LLM_MODEL` | The model name on that server |
| `LLM_API_KEY` | Only if your server wants one |
| `LLM_COMPACT` | `1` for a small model (about 7B or less) or a computer without a graphics card: a short prompt and only the tools that fit. The bundled setup sets it |

Your own server on the same computer is `http://host.docker.internal:<port>/v1`, not `localhost`: inside Docker,
`localhost` is the container. The model must support tool calling, and needs a context of at least 8192 tokens.

The bundled model is `granite4:3b`. It answers in about 10 to 20 seconds on an older processor, a few seconds on a
recent one; the first question after a start can take a minute while it reads its instructions. It is a small model
and sometimes gets details wrong; a larger model on a graphics card understands more, so put its name in `LLM_MODEL`
and clear `LLM_COMPACT`.

**NVIDIA card for the bundled model.** Install the
[NVIDIA Container Toolkit](https://docs.docker.com/compose/how-tos/gpu-support/) (Docker Desktop on Windows has it), then
add to `.env`:

```
COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml
```

On Windows use a semicolon between the two names. With a card you can choose a larger model in `LLM_MODEL`, which
gives noticeably better answers.

## Your services

| Service | Variables | Where the key comes from |
| --- | --- | --- |
| Home Assistant | `HA_URL`, `HA_TOKEN` | Your profile, Security, Long-lived access tokens |
| Jellyfin | `JELLYFIN_URL`, `JELLYFIN_API_KEY` | Dashboard, API Keys |
| Immich | `IMMICH_URL`, `IMMICH_API_KEY`, `IMMICH_ALBUM`, `SLIDESHOW_SOURCE=immich` | Account Settings, API Keys |
| Calendars | `TORVA_CALENDAR_ICS` | A private link from Google, iCloud or Nextcloud, see [Calendar](calendar.md) |
| Local news | `NEWS_LOCAL_FEED` | `Name=https://example.com/rss` |
| Better web search | `TAVILY_API_KEY` | A free key from [tavily.com](https://tavily.com) |

All Home Assistant devices are available at once; there is no list to keep. To hide some, see `expose` under
`home_assistant:` in `server/config.yaml`.

### Spotify

Optional, and needs Premium. Torva acts as a remote control for a Spotify app that is already open somewhere.

1. Create an app at [developer.spotify.com](https://developer.spotify.com/dashboard) with the redirect address
   `http://127.0.0.1:8888/callback`.
2. Put its client ID in `.env` as `SPOTIFY_CLIENT_ID`, and `MUSIC_PROVIDER=spotify` if "play ..." should use Spotify.
3. Run `docker compose run --rm torva python -m server.spotify auth` and follow the prompts.

## Safety

| Variable | Meaning |
| --- | --- |
| `PROTECTED_ENTITIES` | Home Assistant devices that are never switched on a guess. Torva asks first |
| `TORVA_ADMIN_PIN` | Asked for before sensitive actions from a browser |
| `TORVA_TRUSTED_PEERS` | VPN addresses of your own devices |
| `TORVA_BACKUP_KEY` | Passphrase of the nightly backup, see [Running it](operations.md#backups) |

## Homelab extras

| Variable | Gives you |
| --- | --- |
| `HOMELAB_NODES` | "Is the NAS up": `nas=192.168.1.20:22,media=192.168.1.21:8096/22` |
| `HOMELAB_SENSORS` | UPS, internet and cluster values from Home Assistant on the server card |
| `DESKTOP_PC_IP`, `DESKTOP_PC_MAC` | "Is my PC on", "wake my PC" |
| `SERVER_SSH_TARGET` | "How full is the server" |
| `MUSIC_DOWNLOAD_DIR` | "Download this song" into a folder Jellyfin watches |

**Waking a PC from Docker.** The wake-up packet is a broadcast, and Docker's own network does not pass broadcasts on.
On Linux, give Torva the network of the computer. Create `docker-compose.override.yml`:

```yaml
services:
  torva:
    network_mode: host
    ports: !reset []
```

The bundled model is then at `http://127.0.0.1:11434/v1`, which also needs this in the same file:

```yaml
  ollama:
    ports: ["127.0.0.1:11434:11434"]
```

**Ssh from Docker.** Torva's home folder is `data/home`. Put a key and `known_hosts` in `data/home/.ssh`.

**Downloads from Docker.** `MUSIC_DOWNLOAD_DIR` is a path inside the container. Mount your folder in
`docker-compose.override.yml`:

```yaml
services:
  torva:
    volumes: ["/path/to/your/music:/music"]
```

and set `MUSIC_DOWNLOAD_DIR=/music`.

## Voice and hearing

The rarely changed part at the end of `.env.example` lists them all. The useful ones:

| Variable | Meaning |
| --- | --- |
| `KOKORO_VOICE` | One of the [Kokoro voices](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md), or a blend like `af_heart:0.6+bf_emma:0.4` |
| `KOKORO_SPEED` | 1.0 is normal |
| `WHISPER_MODEL` | `distil-small.en` is quick; `distil-large-v3` hears better and wants a graphics card |
| `WHISPER_DEVICE`, `WHISPER_COMPUTE_TYPE` | `cpu` and `int8`. The image has no CUDA libraries; `cuda` works in an install [without Docker](setup.md#without-docker) |

After changing `WHISPER_MODEL`, the new one is downloaded at the next start.

**Another wake word.** "Torva" works out of the box. To train your own word on your own voice, open the menu on the
display, "Set up wake word", and walk around while it asks you to say it.
