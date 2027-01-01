# Architecture

How Torva works inside. To change it, see [Changing the code](development.md).

## Components

- Server: one FastAPI process, `server/main.py` (`server.main:app`; `server/app.py` re-exports it for older commands). Default port 8765.
- Display: a WebView in the Echo kiosk app (`android-launcher/app`) or any browser, loading the UI from the server.
- Phone: `android-launcher/phone` connects to the same server over `/ws/device`.
- External services the tools use: an OpenAI-compatible LLM endpoint, Jellyfin, Home Assistant, Immich, optionally Spotify, Wyoming-Piper, Tavily. Addresses and keys are in `.env`.

## Turn flow

```
wake -> capture -> STT -> router -> (LLM tool loop -> tools) -> TTS -> UI frames
```

1. Wake: an openWakeWord model scores the mic stream: your own from `data/wakeword/active.json`, or the one that ships in `server/assets/wakeword/`. A second stage in `server/wake_verify.py` asks Whisper whether the flagged clip contains the phrase. When Whisper did not hear the name but the score is high, the wake is only tentative: Torva listens for five seconds with no chime, light or ducking, and answers only if `server/addressed.py` (word rules, then the language model for open questions) says the words were a request. Scores at or above `wakeword.verify.skip_above` skip the check (`0` in `server/config.yaml` means always verify). The phone can wake locally (`wake_local` message) and skip both.
2. Capture: `server/audio_pipeline.py` and `server/endpointing.py` collect speech until silence (`audio.silence_ms`, extended by adaptive endpointing when the transcript ends on a word like "and"). `webrtcvad` starts a clip; once Silero VAD clearly hears the voice, it decides when that voice has gone, so a noisy room no longer keeps the microphone open. Smart Turn listens to each pause and buys more time when a sentence sounds unfinished. These small models (`server/speech_models.py`, CPU only) are downloaded to `data/models/speech` on the first start and checked by SHA-256; without them the old behaviour applies. Ahead of the wake word, VAD and Whisper, `server/aec.py` subtracts what the Echo's own speaker is playing from the mic stream (`audio.aec`, off with env `TORVA_AEC_ENABLED=0`). The display reports when each reply clip starts and ends (`playback_start`, `playback_done`), which keeps that subtraction in step and tells the follow-up microphone when to open. `server/audio_dsp.py` normalises the quiet mic. While Torva talks or an alarm rings, "stop" works without the wake word (`_hear_bare_command` in `server/main.py`, `server/barge_in.py`).
3. STT: `server/stt.py`, faster-whisper (`audio.stt` in config; GPU with CPU fallback). `server/vocab.py` supplies a glossary prompt and corrects names. `server/phrases.py` repairs known requests that came out one slip away ("Pawz the music") and singers next to a song the library has. `server/speakers.py` recognizes household members who asked for it ("remember my voice, I'm Sam"; prints in `data/speakers.json`); it tells the language model who is probably talking and never grants permissions.
4. Router: `server/router.py` handles deterministic intents (clock, date, camera, directions, simple media and timers) without the LLM. User routines (`server/routines.py`) are checked before the router.
5. LLM tool loop: `server/llm.py` sends the conversation and the tool schemas to the highest-priority reachable endpoint in `llm.endpoints`. Tool calls run through the registry in `server/tool_loader.py`. If the first answer gives up or a tool fails, one low-thinking planner retry runs; `server/action_safety.py` guards risky actions during that replan.
6. Tools: modules in `server/tools/` (see the list below). Tools return a summary for the model and optionally a card for the UI.
7. TTS: `server/tts.py` streams phrase by phrase; order of backends from setting `tts_backend_order` (default `kokoro-onnx,kokoro,piper,wyoming-piper`), with a disk cache in `data/tts_cache`. Persona sets voice and speed. A filler line is spoken if no sentence is ready after `FILLER_AFTER_S` (constant in `server/main.py`).
8. UI frames: JSON messages on the `ui` and `device` sockets (`state`, `tts_chunk`, `card`, `player`, theme and others) drive the eyes, cards and audio playback. `server/ui_bus.py` keeps frames following the originating device (`CURRENT_DEVICE`).

Every turn is recorded by `server/interaction_log.py` into `data/interactions.jsonl` and shown at `/log`.

## Tools

One module per tool in `server/tools/`, found by `server/tool_loader.py`. The running list is at `GET /api/tools`.

## Settings

`server/config.py` reads `.env` and lays it over `server/config.yaml` (`ENV_OVERRIDES` maps each variable to its place).
`server/config_check.py` explains what is missing or wrong, and `not_set_up()` is the reply of a tool without its address
or key. `server/fetch_models.py` downloads the speech models and checks them against pinned checksums.

## The three WebSockets

| Path | Client | Purpose |
| --- | --- | --- |
| `/ws` | Display UI, browser tabs, text clients | UI frames and user events. `?device_id=` (or `?room=`) tags the display; the Echo WebView tags itself `echo-show-5`. Untagged tabs get global frames only. |
| `/ws/device` | Echo app and phone app | Binary PCM16 16 kHz mic audio up, TTS audio and `device_action` down. `?device_id=` defaults to `echo-show-5`; phones use `phone-<name>`. Handled by `DeviceSession`. |
| `/ws/enrollment` | Enrollment UI | Walk-around wake-word enrollment. |

All three close with code 1008 for non-LAN peers without a device token. See [api.md](api.md).

Phone messages on `/ws/device`: `hello` (adds `mode` and `caps`), `location`, `wake_local`. The server sends `device_action` only to the asking device, and `restart_mic` to a device whose microphone has gone silent.

## Data directory

`data/` is configured by `data.data_dir` in `server/config.yaml` and overridable with `TORVA_DATA_DIR`. Git ignores it.

| Path | Content |
| --- | --- |
| `data/timers.db`, `data/lists.db`, `data/memory.db`, `data/routines.db` | SQLite databases (timers and alarms, lists, household memory, routines). |
| `data/interactions.jsonl` | Interaction log (rotates to `interactions.1.jsonl`). |
| `data/failures.jsonl` | Self-improvement failure log. |
| `data/persona.json`, `data/personas/<id>.yaml` | Chosen persona and per-persona overrides. |
| `data/ui_theme.json` | Persisted theme. |
| `data/device_tokens.json` | SHA-256 of issued device tokens. |
| `data/spotify.json` | Spotify refresh token. |
| `data/vocab_jellyfin.json` | Cached Jellyfin vocabulary. |
| `data/tts_cache/` | Synthesized phrases. |
| `data/lyrics/`, `data/recipe_cache/` | Lyrics and recipe caches. |
| `data/wakeword/` | `active.json`, `models/torva.onnx`, `models/backups/`, `models/candidates/`, `feedback/`. |
| `data/models/` | Speech models. |
| `data/backups/` | Encrypted nightly archives. |
| `data/capabilities/` | Web apps you had Torva add. |

The backup excludes `data/tts_cache`, `data/models` and `data/wakeword/feedback` (`server/tests/test_backup.py`).

## UI build pipeline and the ui_hash caveat

- Source is `ui-src/`. `scripts/build_ui_legacy.sh` copies the JS files to `server/static` (or transpiles to Chrome 74 with esbuild when `TORVA_UI_LEGACY=1`), then runs `scripts/build_ui_legacy.py`, which expands the CSS, rewrites `index.html` and copies `compat.js` and the demo page into `server/static`. The script finds its project root from its own location or `TORVA_PROJECT_DIR`.
- `server/static` is generated output; treat `ui-src/` as the edit source.
- `compute_ui_hash()` in `server/main.py` hashes the files named in `UI_HASH_FILES` (`index.html`, `styles.css`, `views.css`, `compat.js`, `theme.js`, `eyes.js`, `cards.js`, `player.js`, `app.js`). `server/tests/test_ui_hash_and_art.py` checks that every asset in `index.html` is in that list.
- `ServerRuntime.ui_hash` follows the files on disk (`UiHashCache` stats the files and re-hashes only when one changed) and is sent in the `init` frame. The Echo reloads when the `init` hash differs from the one it already has. A background poll (`ui_watch_step`, every 5 s) pushes `{"type": "ui_hash", "ui_hash": ...}` to connected displays once a changed hash has held for two polls, so a deploy reaches an open display without a server restart. A display on a UI older than that message only reloads at its next reconnect. The dev console (`TORVA_DEV=1`) re-hashes on every connection.

## Auth model

Loopback, RFC1918 and link-local peers are trusted. Anything else, including the Tailscale range, needs a device token. Details and per-route requirements are in [api.md](api.md).

## Other subsystems

- Personas: `server/personas.py` and `server/personas/{straight,relaxed,wild}.yaml`.
- Music: `server/local_player.py`, `server/jellyfin_media.py`, `server/spotify.py`, `server/spotify_music.py`, `server/lyrics.py`, tool `server/tools/music.py`.
- Self-improvement: `server/self_improve.py` can write a new tool into a staging folder, check it and promote it. It executes generated code inside the server process.
- Backups: `server/backup.py`.
- Dev console: `server/dev_console.py`, page `server/devtools/dev.html`.
