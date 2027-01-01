# Privacy and security

## What leaves your home

Listening, understanding, answering and speaking all happen on your server. These things ask the internet, and only
when they are used:

| You ask for | It contacts | It sends |
| --- | --- | --- |
| Photos on the idle screen | Unsplash, unless you use Immich | Nothing about you |
| Weather | Open-Meteo | The coordinates from `.env` |
| Directions, places | OpenStreetMap: Nominatim and the public OSRM server | The two places |
| News, sports, lyrics, cover art, recipes | NPR, BBC, ESPN, LRCLIB, iTunes, recipe sites | The search |
| Web search | Wikipedia, DuckDuckGo, or Tavily if you set a key | The search |
| "Download this song" | YouTube | The song |
| Nothing (first start) | Hugging Face, GitHub, Ollama | Downloads of the models |

Cloud language models exist as a last resort and are off (`CLOUD_FALLBACK_ENABLED`). If you point `LLM_BASE_URL` at a
company's server, what you say goes there.

## What is kept, and where

Only in `data/` on your server: a log of requests and replies, timers, lists, and what you asked it to remember.
Recordings are not kept unless you turn that on. While you teach the wake word, those clips are kept to train with.

"Forget everything" clears the memory. To erase all of it, stop Torva and delete `data/`.

## Who can use it

- **Everyone on your home network, without a password.** That is what makes a new display work by itself. Guests belong on
  a guest network.
- **Everything else needs a token or a listed address.** VPN devices go in `TORVA_TRUSTED_PEERS`.
- **Never forward the port on your router**, and do not put a public web address in front of it.
- Docker Desktop (Windows, macOS) hides who is calling, so there VPN devices count as home devices too.

`TORVA_ADMIN_PIN` guards the sensitive routes for browsers, and `PROTECTED_ENTITIES` keeps chosen devices from being switched on a
guess. Locks and alarm panels always need a clear request.

Torva can write a small new tool for itself when you ask for something it cannot do. That needs a git checkout with
write access, so it is off in the Docker install.

## Keys

They belong in `.env`, which git ignores and `setup.sh` makes readable for you only. If one ever leaks, make a new one
in the service, put it in `.env`, apply, and delete the old one.

`scripts/scan_secrets.py` searches the repository for keys, tokens, private addresses and hardware addresses, and
`--history` searches old commits. As a commit hook (`bash scripts/install_hooks.sh`) it stops them before they get in. It
prints where, never what. A reviewed false alarm goes in `.secretsignore` as `path:rule`.
