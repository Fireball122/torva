# API reference

Everything the display and the apps use is open to you too. Routes are defined in `server/main.py` and
`server/dev_console.py`, access rules in `server/auth.py` and `server/web_guard.py`.

## Access levels

| Level | Meaning |
| --- | --- |
| Open | Reachable by any peer, no token (`_OPEN_FOR_STRANGERS`: `GET /health` and `POST /api/devices/redeem`). |
| LAN or token | Default for every other route. Loopback, RFC1918 and link-local peers need nothing; any other peer (the Tailscale range 100.64.0.0/10 included) needs a device token, else HTTP 401 `{"detail": "token required"}`. |
| LAN only | Handler calls `_require_trusted`: non-trusted peers get HTTP 403 even with a token. |

Token forms: `Authorization: Bearer <token>` header, `torva_token` cookie, or `?token=<token>` (which sets the cookie). Tokens are issued by pairing (`POST /api/devices/redeem`) or set statically with env `TORVA_API_TOKENS="name:token,..."`.

Do not put a loopback reverse proxy in front of the server: its requests would arrive from loopback and be trusted.

### Browser guards and the admin PIN

- Host check: the `Host` header must be an IP address, `localhost`, a name without dots, a name ending in `.local`, `.lan`,
  `.home.arpa`, `.ts.net`, `.internal`, `.localdomain` or `.localhost`, or be listed in `TORVA_ALLOWED_HOSTS`. Otherwise HTTP 403
  `unrecognised host name`. `TORVA_HOST_CHECK=0` turns it off.
- Origin check: a POST, PUT, DELETE or WebSocket that carries an `Origin` header must come from this server's own pages or from
  `TORVA_ALLOWED_ORIGINS`. Otherwise HTTP 403 `cross-site request refused` (WebSockets close with 1008). Requests without
  the header, such as the Android apps and curl, pass.
- Admin PIN: with `TORVA_ADMIN_PIN` set, routes marked "admin" need the header `X-Torva-Pin`. Five wrong ones in a minute
  answer HTTP 429. Routes marked "admin, required" refuse until a PIN is set.

## WebSockets

All three close with code 1008 when the peer is not trusted and has no valid token (`_ws_allowed`).

| Path | Access | Purpose |
| --- | --- | --- |
| `/ws` | LAN or token | UI and text channel. Query `device_id` (or `room`) tags the display. First frame from the server is `init` (includes `ui_hash`). |
| `/ws/device` | LAN or token | Device audio channel. Query `device_id`, default `echo-show-5`; phones use `phone-<name>`. Binary PCM16 16 kHz up. |
| `/ws/enrollment` | LAN or token | Wake-word enrollment stream. |

## Pages and static

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/` | LAN or token | UI `index.html`. |
| GET | `/static/...` | LAN or token | Built UI assets, mounted from `server/static` when present. `/` and `/static` are sent with `Cache-Control: no-cache`. |
| GET | `/log` | LAN or token | Activity log page. |
| GET | `/report` | LAN or token | What went wrong lately, and why. |
| GET | `/wakelab` | LAN or token | Train and test the wake word. |
| GET | `/app` | LAN or token | Downloads the display app (redirects to `/api/device/app/torva.apk`). |
| GET | `/personas` | LAN or token | Persona editor page. |
| GET | `/pair` | LAN only | Page showing a fresh six-digit pairing code (generates a code on each request). |

## Status and state

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/health` | Open | Status JSON, see [operations](operations.md). |
| GET | `/api/state` | LAN or token | Legacy state snapshot including weather. |
| GET | `/api/link?device_id=` | LAN or token | The last 24 hours of a display's connection: drops, stalls, restarts, both ends. `recorded` is false for a display whose app keeps no record. |
| GET | `/api/config/effective` | LAN only | Running settings and config with secrets masked, plus detected config problems. |

## Timers

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/timers` | LAN or token | Active timers. |
| POST | `/api/timers` | LAN or token | Create a timer. |
| DELETE | `/api/timers/{timer_id}` | LAN or token | Cancel a timer. |

## Tools and queries

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/tools` | LAN or token | Tool names and descriptions. |
| POST | `/api/tools/{tool_name}` | LAN or token; admin, required for `self_improve` and `desktop_pc` | Run a tool with a JSON body of arguments; a returned card is broadcast to every `ui` socket, the Echo included. Do not call this for audible tools on the Echo without the owner asking. |
| GET | `/api/toolcatalog` | LAN or token | Tools with argument names and call or failure counts. |
| GET | `/api/cards/{card_type}` | LAN or token | Card for a known type (404 for unknown); optional query `destination`, `query`, `action`, `command`, `item`, `title`. |
| POST | `/api/query` | LAN or token | Body `{"text": ..., "history": [...]}` runs a text query through the orchestrator; 422 if `text` is empty. |
| GET | `/api/agent/jobs` | LAN or token | Active agent jobs. |
| GET | `/api/agent/jobs/{job_id}` | LAN or token | One job; 404 if unknown. |

## Activity log

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/interactions` | LAN or token | Query `limit` (1 to 1000), `filter`, `q`, `hours`. Turns, summary, recent wake events. |
| GET | `/api/report` | LAN or token | The data behind `/report`. |
| GET | `/api/report/turns` | LAN or token | Single requests for the report. |
| GET | `/api/utterance/{name}` | LAN or token | A kept recording; only with `logging.keep_audio`. |
| GET | `/api/interactions/export` | LAN or token | Download `torva-interactions.jsonl`; 404 if none recorded. |

## Music and media

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/sounds/{name}` | LAN or token | Built-in sounds, such as rain. |
| GET | `/api/alarms/mix/{item_id}` | LAN or token | Music for an alarm, prepared for playing without a network. |
| GET | `/api/jf/{path}` | LAN or token | Proxy to Jellyfin so the display never sees the API key. |
| GET | `/api/music/cache/{item_id}` | LAN or token | Normalised MP3 of a Jellyfin item for alarm caching; id must match `[A-Za-z0-9_-]{1,64}`. |
| GET | `/api/music/art/{item_id}` | LAN or token | Cover art with fallback track, album, parent, then 204. |
| GET | `/api/music/lyrics` | LAN or token | Query `title`, `artist`, `album`, `duration`, `item_id`; synced or plain lyrics. |

## Wallpapers

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/slideshow/images` | LAN or token | Slideshow payload; optional query `source`. |
| GET | `/wallpapers/nature/{filename}` | LAN or token | Image from the nature folder (jpg, jpeg, png, webp only). |
| GET | `/api/wallpapers` | LAN or token | Immich favourites plus local wallpapers. |
| GET | `/api/immich/asset/{asset_id}` | LAN or token | Immich asset passthrough. |

## Personas and voices

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/persona` | LAN or token | Current persona. |
| POST | `/api/persona` | LAN or token | Switch persona. |
| GET | `/api/personas` | LAN or token | All personas. |
| PUT | `/api/personas/{persona_id}` | LAN or token | Save persona overrides. |
| POST | `/api/personas/{persona_id}/reset` | LAN or token | Drop overrides. |
| GET | `/api/tts/voices` | LAN or token | Available Kokoro voices. |
| POST | `/api/tts/preview` | LAN or token | Returns WAV bytes only, never plays anywhere. Text up to 300 characters, speed 0.7 to 1.3, voice name or blend `a:0.6+b:0.4`. |

## Wake word and enrollment

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/wakeword/status` | LAN or token | Wake status. |
| POST | `/api/wakeword/feedback` | LAN or token | Body `kind` and `audio_b64` (or `pcm_b64`); saves a clip for retraining; 422 without audio. |
| POST | `/api/wakeword/retrain` | LAN or token | Starts a retrain; returns `started` and status. |
| GET | `/api/wakeword/manifest` | LAN or token | Wake model manifest for phones. |
| GET | `/api/wakeword/file/{name}` | LAN or token | One of three fixed model files for phones. |
| GET | `/api/wakelab` | LAN or token | State of the wake lab. |
| POST | `/api/wakelab/start`, `/stop`, `/clear`, `/train` | LAN or token | Record, stop, throw away, train. |
| GET, DELETE | `/api/wakelab/clip/{mode}/{name}` | LAN or token | Play or drop one recording. |
| GET | `/api/enrollment/status` | LAN or token | Optional `session_id`. |
| POST | `/api/enrollment/start` | LAN or token | Start enrollment, optional `phrase`. |
| POST | `/api/enrollment/samples` | LAN or token | Submit a sample. |
| POST | `/api/enrollment/skip_noise` | LAN or token | Skip the room-tone step. |
| POST | `/api/enrollment/finish` | LAN or token | Finish and train; 404 if no active session. |

## Devices, pairing and backup

| Method | Path | Access | Notes |
| --- | --- | --- | --- |
| GET | `/api/device/app` | LAN or token | Version and checksum of the display app on offer. |
| GET | `/api/device/app/torva.apk` | LAN or token | The app itself. |
| POST | `/api/devices/pair-code` | LAN only | New six-digit code, valid 300 seconds. |
| POST | `/api/devices/redeem` | Open | Body `name` (3 to 32 of a-z, 0-9, `-`) and `code`; returns `token` and `device_id` (`phone-<name>`). 422 bad name, 403 wrong or expired code, 429 after five wrong tries a minute from one address. |
| GET | `/api/devices` | LAN only | Names of paired devices. |
| DELETE | `/api/devices/{name}` | LAN only; admin | Revoke a device; 404 if unknown. |
| POST | `/api/backup/run` | LAN only; admin | Run a backup now; 409 with a reason when refused (for example no key). |

## Dev console routes

Registered only when env `TORVA_DEV=1` (`server/dev_console.py`); the production server does not mount them. Same access rules as above.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/dev` | Console page. |
| GET | `/api/dev/ui_version` | Current UI hash. |
| GET | `/api/dev/info` | Host, version, UI hash, build time, AI switch. |
| POST | `/api/dev/ai` | Turn AI on or off for the dev instance. |
| POST | `/api/dev/push` | Inject a frame. |
| POST | `/api/dev/tool` | Run a tool. |
| GET | `/api/dev/frames` | Recorded frames. |
| POST | `/api/dev/frames/clear` | Clear recorded frames. |
| GET | `/api/dev/voice/voices` | Voice list. |
| POST | `/api/dev/voice/preview` | Voice preview. |
| GET | `/api/dev/voice/picks` | Saved voice picks. |
| POST | `/api/dev/voice/picks` | Save voice picks. |
| GET | `/api/dev/config` | Dev config view. |
