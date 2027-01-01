# Changing the code

## Set up

Python 3.11 or newer, and Node for one check:

```
python3 -m venv .venv
.venv/bin/pip install -r server/requirements.txt ruff
bash scripts/install_hooks.sh      # refuses commits with keys or addresses of a real home
```

## Check your change

```
PYTHON=.venv/bin/python bash scripts/check.sh            # lint, eye motion, secrets, all tests
PYTHON=.venv/bin/python bash scripts/check.sh --lint     # without the tests
```

The tests need no models, no network and no services.

## The interface

Edit `ui-src/`, never `server/static/`. Then:

```
bash scripts/build_ui_legacy.sh
```

It must run on Chrome 74, the WebView of an Echo Show 5, and on its weak graphics chip: animate only `transform` and
`opacity`. Colours and sizes come from the variables in the style sheets.

`http://<your server>:8765/?demo=1` shows every card with invented data. With `TORVA_DEV=1` in `.env` there is also a
console at `/dev` that shows a display next to controls for every card and tool.

## A new tool

One file in `server/tools/` with a `TOOL_SPEC` and an `async def run(args, settings)`. It is found by itself. Return
`{"summary": "what to say", "card": {...}}`. Copy a small one such as `chance.py`. If it needs an address or a key:

1. Add the variable to `.env.example` with one line that explains it.
2. Map it in `ENV_OVERRIDES` in `server/config.py`, or add a field to `Settings`.
3. Reply with `not_set_up(...)` when it is blank.

A test compares `.env.example` with the code, so a forgotten variable fails.

## Android apps

Needs the Android SDK (platform 34), Java 17 or newer and Gradle 8.10.2.

```
bash scripts/build_apk.sh               # tests, then dist/torva.apk and dist/torva-phone.apk
bash scripts/build_apk.sh --publish     # also puts the display app in apps/, from where displays update themselves
```

Raise `versionCode` in `android-launcher/app/build.gradle.kts` before publishing: displays ignore anything that is not
newer. Android only accepts an update signed with the same key. The apps in this repository are signed with the key of
its maintainer, so with your own build remove the installed app once. To sign with your own key, set `TORVA_KEYSTORE` and
`TORVA_KEYSTORE_PASSWORD`; the key's alias must be `torva`.

## The bundled wake word

`server/assets/wakeword/torva.onnx` is trained by `scripts/train_default_wakeword.py` on Kokoro voices only. No recording
of a person is in it. `scripts/gen_wake_golden.py` then renews the fixtures of the phone app's test.

## House rules

- No emojis, anywhere. A test enforces it.
- Nothing about a real home in the repository: no addresses, names, keys or recordings. Examples use `192.168.50.x`.
- A failure says what is wrong and what to do about it. It is never swallowed.
