# Running it

Run these in the folder with `docker-compose.yml`.

| To | Run |
| --- | --- |
| Start | `docker compose up -d` |
| Stop | `docker compose down` |
| Apply changes in `.env` | `docker compose up -d --force-recreate` |
| Check `.env` | `docker compose run --rm torva python -m server.config_check` |
| See what it is doing | `docker compose logs -f torva` |
| Update | `git pull`, then `docker compose up -d --build` |

It starts with the computer as long as Docker does. Screens notice an update and reload by themselves; the app on a
kiosk display updates itself at night, or at once when you say "update the app".

`docker compose down` keeps everything. Never add `-v`: that deletes the downloaded language model.

## What is where

| Path | Content |
| --- | --- |
| `.env` | Your settings and keys |
| `data/` | Everything Torva remembers: timers, lists, memory, logs, the wake word, the speech models |
| Docker volume `torva_ollama` | The bundled language model |

To move Torva to another computer, stop it, copy the whole folder, and run `./setup.sh --yes` there.

## Is it well

- `http://<your server>:8765/health` lists the model, the services, the displays and the microphones. `status: ok` only
  means that the server runs; look at `dependencies` and `llm` for the rest.
- `http://<your server>:8765/log` shows every request with what was heard, what was done and how long each step took.
- `http://<your server>:8765/report` collects what went wrong and the likely reason.

Logs stay on your server. No recordings are kept unless you set `keep_audio: true` under `logging:` in
`server/config.yaml`; then the report can play back what was said, for 14 days.

## Backups

The simple way: stop Torva and copy `.env` and `data/`.

The nightly way writes an encrypted archive with databases, settings, the wake word and `.env`:

1. Set `TORVA_BACKUP_KEY` in `.env` to a long passphrase, and keep a copy in your password manager. Without it a backup
   is worthless.
2. Set `enabled: true` under `backup:` in `server/config.yaml`. Apply it with
   `docker compose up -d --force-recreate`.

Archives land in `data/backups/`; the last 14 are kept. `upload_command` in the same place can copy each one to another machine.

```
docker compose run --rm torva python -m server.backup run
docker compose run --rm torva python -m server.backup restore data/backups/<file>.enc data/restored
```

Restoring unpacks into the folder you name and never touches live data. Copy back what you need while Torva is stopped.

## If it is slow

On a processor, the first answer after a start takes up to a minute: the model reads its instructions into memory. Later
answers take about 10 to 20 seconds on an older processor and a few seconds on a recent one. If they stay slow, choose
a smaller `LLM_MODEL`, or use an NVIDIA card ([Settings](configuration.md#language-model)). The bundled small model is
basic on purpose: it covers simple questions and commands set up in Torva; a larger model understands more.

## The wake word

"Torva" is recognized by a small model trained on synthetic voices, and Whisper then confirms the name. Both run on
your server; the display only sends sound while it is waiting for the name and while you speak.

- **It does not hear you well.** Menu, Voice, "Teach it my voice". A few minutes of saying the name makes a clear difference.
- **It wakes up by itself.** Say "I wasn't talking to you", or tap "That last wake was a mistake" in the menu. These clips
  are used at the next training.
- **Another name.** Menu, Voice, "Change its name".

A newly trained model replaces the old one only when it is no worse on recordings it has not seen.
