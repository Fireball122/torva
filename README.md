# Torva

**A voice assistant for your home that runs on your own computer.** It has a face, it answers in a natural voice, and
nothing you say goes to Amazon, Google or anyone else. Put it on an old Android tablet, or on an Echo Show 5 that you
free from Alexa.

![The home screen: clock, weather and two eyes that follow the conversation](docs/images/home.png)

|  |  |
| --- | --- |
| ![Weather for the day](docs/images/weather.png) | ![Two timers running](docs/images/timers.png) |
| ![Music with cover art](docs/images/music.png) | ![Lights and switches](docs/images/lights.png) |

## Set it up

You need a computer that stays on, and [Docker](https://docs.docker.com/get-docker/).

**1. Get the files.**

```
git clone https://github.com/Fireball122/torva.git torva
cd torva
```

**2. Run setup.** It asks for your city and which services you have, downloads the speech models and starts Torva.
Enter skips any question.

```
./setup.sh
```

On Windows: `powershell -ExecutionPolicy Bypass -File setup.ps1`

**3. Put it on a screen.** On an Android 8 or newer tablet or phone, open the address setup printed with `/app` at the
end and install the app. It finds your server by itself. Then say **"Torva, what time is it?"**

More detail: [Set up Torva](docs/setup.md). For an Echo: [Put Torva on a screen](docs/display.md).

## Will it run on my Alexa?

| Device | |
| --- | --- |
| Android tablet or phone, Android 8 or newer | Yes, in ten minutes |
| Echo Show 5, first generation (2019) | Yes, after [replacing its software](docs/display.md#echo-show-5-first-generation) |
| Other Echo devices | No. Amazon locks them, and an Alexa skill cannot do this |

## What it does

- **Without any account:** timers, alarms, reminders, lists, weather, directions, news, sports, recipes, units,
  calculations, memory, routines, web search, and open questions through a language model on your computer.
- **With your own services:** lights and switches from Home Assistant, music and movies from Jellyfin or Spotify, photos
  from Immich, calendars from Google, iCloud or Nextcloud.

[What you can say](docs/using.md) has examples for all of it.

## How it works

```mermaid
flowchart LR
  A[Display or phone] -- your voice --> B[Wake word and Faster-Whisper]
  B -- text --> C{Simple request?}
  C -- yes --> D[Tools: timers, music, lights]
  C -- no --> E[Language model]
  E --> D
  D --> F[Kokoro voice]
  E --> F
  F -- answer and card --> A
```

Everything except the display runs on your computer. [Privacy and security](docs/privacy.md) lists the few things that
ask the internet, such as the weather.

**Never open its port on your router.** Everyone on your home network can use Torva without a password.

## Guides

| For | Read |
| --- | --- |
| Getting started | [Set up Torva](docs/setup.md), [Put Torva on a screen](docs/display.md), [What you can say](docs/using.md) |
| Living with it | [Settings](docs/configuration.md), [Running it](docs/operations.md), [Calendar](docs/calendar.md), [Memory](docs/memory.md) |
| Problems | [When something is wrong](docs/troubleshooting.md) |
| Safety | [Privacy and security](docs/privacy.md) |
| Developers | [Changing the code](docs/development.md), [Architecture](docs/architecture.md), [HTTP and WebSocket API](docs/api.md) |

## What is in here

| Folder | Content |
| --- | --- |
| `server/` | The assistant: hearing, language model, tools, voice |
| `ui-src/` | The face and the cards |
| `android-launcher/` | The apps for displays and phones |
| `apps/` | The display app, ready to install |
| `scripts/` | Helpers for displays, builds and checks |
| `docs/` | The guides |

English only. Temperatures are spoken in Fahrenheit and distances in miles.
