# When something is wrong

Start with these two. They name the problem in most cases:

```
docker compose run --rm torva python -m server.config_check
docker compose logs --tail 50 torva
```

## Setup and start

| What you see | Do this |
| --- | --- |
| "Docker does not answer" | Start Docker Desktop. On Linux: `sudo usermod -aG docker $USER`, then log out and in |
| "port is already allocated" | Something else uses 8765. Set another `SERVER_PORT` in `.env`; displays then ask for the address once |
| `bind source path does not exist: .env` | Run `./setup.sh`, or copy `.env.example` to `.env` |
| "Permission denied" for files in `data` | `sudo chown -R $(id -u):$(id -g) data`, then `./setup.sh --yes` |
| A model download fails or its checksum is wrong | Run setup again. Finished files are kept, broken ones are fetched again |
| Setup waits a long time at step 4 | The language model is being downloaded: `docker compose logs -f ollama` |

## Talking to it

| What you see | Do this |
| --- | --- |
| It answers time and weather but nothing else | The language model is not reachable. Look at `llm` on `/health`, and check `LLM_BASE_URL`. In Docker, `localhost` means the container: use `host.docker.internal` |
| Answers take many seconds | The model runs on the processor. Use an [NVIDIA card](configuration.md#language-model), a smaller `LLM_MODEL`, or a model server on a stronger computer |
| "... isn't set up yet" | That feature has no address or key in `.env`. The reply names the variable |
| It does not react to its name | Menu, Voice, "Teach it my voice". Check that the microphone is not muted, and `microphone_levels` on `/health`: 0 means that no sound arrives |
| It reacts to the TV | Say "I wasn't talking to you" each time, then teach it your voice |
| It wakes up and then says nothing | It was not sure that it was meant. `/log`, tab "Wake checks", shows why |
| "Can't hear you" on the display | No sound arrives. Torva reopens the microphone by itself every few minutes; if it stays, restart the display |
| A song, movie or photo is missing | Look for the service under `dependencies` on `/health`. Keys expire when you change a password |
| A light is not found | Torva uses the names in Home Assistant. Give the device a clear name and put it in an area |

## Displays and phones

| What you see | Do this |
| --- | --- |
| The app does not find Torva | Open `http://<your server>:8765/health` in the browser of the display. No answer: a firewall, a guest network or "client isolation" on the router blocks it. On Windows, allow the port as setup printed at the end |
| "reconnecting" stays on the screen | Tap it and type the address, like `192.168.1.20` |
| The old look after an update | Wait 15 seconds; displays reload by themselves. In a browser, reload the page |
| The app cannot be installed over an older one | It was signed with another key. Remove the old app first |
| 401 "token required" | The device is not on your home network. Add its VPN address to `TORVA_TRUSTED_PEERS` |
| 403 "unrecognised host name" | You use a name Torva does not know. Add it to `TORVA_ALLOWED_HOSTS`, or use the IP address |
| `scripts/display.sh` says "unauthorized" | Look at the display and allow debugging |
| "remove the accounts first" | Android refuses `--kiosk` while the device has an account: Settings, Accounts |

Still stuck? Open an issue with the output of the two commands at the top. Neither prints keys, but read it before you post it.
