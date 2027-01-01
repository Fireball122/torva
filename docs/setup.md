# Set up Torva

You need a computer that stays on, and Docker. Ten minutes of your time, plus the downloads.

| | Minimum | Comfortable |
| --- | --- | --- |
| Computer | Any 64-bit PC with 4 cores and 8 GB RAM | An NVIDIA card, or 6 cores and 16 GB RAM |
| Free disk | 20 GB with the bundled language model, 5 GB without | |
| System | Linux, macOS or Windows with [Docker](https://docs.docker.com/get-docker/) | Linux |

## 1. Get the files

```
git clone https://github.com/Fireball122/torva.git torva
cd torva
```

No git? Use the "Download ZIP" button and unpack it.

## 2. Run setup

Linux and macOS:

```
./setup.sh
```

Windows, in PowerShell:

```
powershell -ExecutionPolicy Bypass -File setup.ps1
```

It asks four questions. Enter skips any of them, and nothing is final:

1. **Your city**, for weather, sunset and "near me". It looks up the coordinates and the time zone.
2. **The language model.** Take the bundled one, or give the address of an Ollama, LM Studio or llama.cpp you already run.
3. **Home Assistant**, if you have it: the address and a token, tried on the spot.
4. **Jellyfin**, the same with its key.

Then it downloads the speech models (Faster-Whisper for hearing, Kokoro for the voice, about 700 MB), checks every file
against its checksum, starts Torva and prints its address.

If something is wrong, setup stops and says which line of `.env` to fix. Running it again is always safe.

## 3. Try it

Open the address setup printed, `http://<your server>:8765`, and type "what's the weather".

## 4. Put it on a screen

[Put Torva on a screen](display.md): any Android 8 tablet or phone, or an Echo Show 5 from 2019.

## Changing something later

Everything you may want to change is in one file, `.env`. Edit it, then:

```
docker compose run --rm torva python -m server.config_check     # says in plain words what is missing or wrong
docker compose up -d --force-recreate
```

Every line is explained in [Settings](configuration.md).

## Without Docker

Python 3.11 to 3.13 on Linux, with `openssl` and `adb` if you want backups and display installs:

```
python3 -m venv .venv
.venv/bin/pip install -r server/requirements.txt
.venv/bin/python -m server.setup_wizard
.venv/bin/python -m server.fetch_models
.venv/bin/python -m server
```

To start it with the computer, make it a systemd service that runs the last command in this folder.
