# Put Torva on a screen

Torva's server does the thinking. A screen shows the face, listens and speaks. Any browser shows the face and
takes typed requests; for the microphone, alarms and "always on" you want the display app.

| Screen | What to do |
| --- | --- |
| Android tablet or old phone, Android 8 or newer | [Install the app](#install-the-app) |
| Echo Show 5, first generation (2019) | [Replace its software first](#echo-show-5-first-generation), then install the app |
| Any other Echo or Echo Show | Not supported. See [the honest part](#the-honest-part-about-alexa-devices) |
| Computer, TV or any browser | Open `http://<your server>:8765`. Typing works; the microphone does not, because browsers only allow it on https pages |

## Install the app

**From the screen itself.** Open `http://<your server>:8765/app` in its browser. Android downloads the app and asks
whether this source may install apps: allow it once.

**From your computer, without touching the screen.** On the screen, turn on Developer options (Settings, About, tap
the build number seven times), then "USB debugging" and "ADB over network". On the server:

```
docker compose run --rm torva scripts/display.sh 192.168.1.20 --install
```

Use the address of your screen. It asks once to allow debugging; tick "Always allow".

**First start.** The app asks for the microphone and then looks for Torva on your network by itself. If it does not
find it within a few seconds (a different port, a guest network), it asks for the address.

Say "Torva, what time is it?".

### Make it a real appliance

```
docker compose run --rm torva scripts/display.sh 192.168.1.20 --kiosk
```

This makes Torva the owner of the device: nobody can swipe out of it, there is no lock screen, updates install by
themselves at night, and "restart the display" works. Android refuses this while the device has any account, so
remove those first. Undo it with `--release`.

The way out of the app is to hold both volume buttons for three seconds (Echo Show 5: hold Volume Down and press Mute).

Turn off "USB debugging" again when you are finished with setup.

### More than one screen

Install the app on each. Timers, lists and settings are shared; answers appear on the screen you spoke to. Give a
screen a name with:

```
adb shell am start -n com.torva.checkers/.MainActivity --es device_id kitchen
```

## The honest part about Alexa devices

Amazon locks Echo devices to its own software, and Torva cannot run as an Alexa skill: a skill only hears what Amazon
passes on, from Amazon's cloud. So Torva needs a device whose software can be replaced. Today that means the **first
generation Echo Show 5 from 2019**, code name `checkers`. Other models may get there one day; check XDA for yours.

An old Android tablet gives you the same Torva in ten minutes and without any risk.

## Echo Show 5, first generation

Read this first:

- It erases the device, ends Alexa on it, and can brick it. It is at your own risk.
- It only works for the 2019 model. The second generation looks almost the same. The model number is on the bottom.
- **Do not let it update.** Fire OS 6.5.7.5.1 (NS65751/8848) closed the hole the unlock uses. Keep it off Wi-Fi until
  it is unlocked.
- The guides below are by other people and get updated; follow them, not a copy.

1. **Unlock it.** [Unlock, root, TWRP, unbrick for the Echo Show 5 (2019)](https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-show-5-1st-gen-2019-checkers.4762900/)
   on XDA. You need a computer and a micro USB cable.
2. **Install LineageOS 18.1.** [LineageOS 18.1 for the Echo Show 5 (2019)](https://xdaforums.com/t/rom-unofficial-11-checkers-lineageos-18-1-for-the-amazon-echo-show-5-2019.4763475/)
   on XDA. Google apps are not needed.
3. **Connect it to Wi-Fi.** Do not add an account.
4. **Install Torva** as [described above](#install-the-app), with `--kiosk`.

Known quirks of that device:

- It is janky for a few minutes after an app is installed. That passes.
- With several Wi-Fi access points under one name it can drop for five seconds whenever it changes between them.
  `scripts/display_wifi.sh <address>` shows whether yours does, `--apply` stops it, `--undo` reverts. It needs "Rooted
  debugging" in the Developer options.
- The mute button and the camera cover work, and Torva shows them.

## The phone app

`torva-phone.apk` is a separate download on the Releases page of this repository. It needs Android 10 or newer and
listens for "Torva" on the phone itself. It also has an Android Auto screen; Android Auto shows apps that do not come
from the Play Store only after you allow "Unknown sources" in its developer settings.

Away from home it needs a VPN such as [Tailscale](https://tailscale.com) on the phone and the server:

1. Put the server's Tailscale address in the app, in the field "Away".
2. Put the phone's Tailscale address in `.env`: `TORVA_TRUSTED_PEERS=100.64.0.7`, then `docker compose up -d --force-recreate`.

Never open Torva's port on your router. Everything on your home network may talk to it without a password.
