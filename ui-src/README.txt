TORVA UI — standalone visual preview
====================================

1. Unzip this folder.
2. Open the demo in Chrome, Edge, Firefox, or Safari by:
   - double-clicking demo.html (redirects to index.html?demo=1), or
   - opening index.html?demo=1 in the browser.
   No server, install, or internet connection is required.
   (Opening plain index.html without ?demo=1 runs the live client, not the mock demo.)
3. Click SHOWCASE at the top center (or press T) to open the demo controls.

WHAT TO TRY
-----------
- Idle home screen: pure black, clock/date top-left, menu top-right, centered eyes
  on the right and the dock along the bottom.
- Menu: swipe down on the home screen. There is no dock.
  Every card is interactive with offline sample data:
    * Weather: no-scroll top split + 6-column hourly strip with active Now card.
    * Timers: hero circular progress ring, +1 min / Pause-or-Resume / Cancel pills,
      quick-start chips, live countdowns.
    * Recipes: 38/62 ingredient + step split, bold quantities, inline timer button,
      pinned < Back / Next > controls.
    * Music: search, play, pause, next/prev/stop; progress bar ticks.
    * Lists: 2-column grocery grid so 8+ items fit without scrolling; reminder tabs.
    * Home: toggle smart-home device chips and watch the light count update.
    * Sports (Showcase panel): team badges + big scores, green drive bar that flips
      to a crimson TOUCHDOWN banner on scoring plays, and Q1–Q4 win-probability SVG.
- Mic button (bottom right) or Space: plays a full simulated voice turn
  (listening glow + streaming transcript -> thinking squash/peach shimmer -> split
  card with conversation header -> speaking -> happy).

- Timer alert (Showcase panel or B): fires the timer banner, chime, and alert emote.

- Auto tour (Showcase panel or A): cycles eye states, emotes, and cards automatically.
  Click Stop Tour on the top-center pill (or interact with the page) to end it.

- Wake-word enrollment: Menu (top right) -> Set up wake word, or
  Showcase -> Wake-word enrollment. Runs the complete simulated walk-around flow:
  room-tone countdown, 30-sample collection ring, Whisper "heard" transcript,
  Piper/openWakeWord training steps, and hot-swap result.

- Showcase -> Sports / Daily briefing / Web search: extra dynamic cards.

KEYBOARD SHORTCUTS
------------------
1..6        Eye states: Idle, Listening, Thinking, Speaking, Sleeping, Happy
Q W E R F   Emotes: Wink, Curious, Love, Confused, Alert
V           Voice turn
B           Timer alert
A           Auto tour start / stop
T           Toggle Showcase panel
Space       Voice turn (when not typing)
Esc         Close panel / modal / card

DEV STATE PREVIEW (?_state=)
----------------------------
index.html?_state=loading|empty|error|overflow|offline[&card=<type>] forces a card state so the
state matrix can be checked without a server. card defaults to weather; types: weather, timer,
directions (add &device_id=phone-dev), recipe, music, lists, home, devices, energy, camera,
sports, briefing, search, calendar. "offline" forces the offline banner (add &card= to also show the
offline card). The override exists only on localhost / 127.0.0.1, a file:// preview, or a page
that sets window.__TORVA_DEV__ = true before app.js loads; on the Echo's real address it is
ignored. Mic mute: tap Mic on, top right; it persists and sends {type:"mute", value:bool}.

EYE RIG NOTES
-------------
- Canvas is locked to dpr = 1 at 960x480; transparent fill over a #000000 stage.
- Idle and speaking show spring-driven upper eyelids (32% top cut; 78x114 px eyes,
  26 px radius, 44 px gap). Listening and alert snap the eyelid to 0 (wide and tall).
- Thinking removes the old orbit dots and uses out-of-phase vertical squash/stretch
  (0.80 <-> 1.14) with a cyan #7CC4FA to peach #F7B28B vertical gradient shimmer.
- Sleeping is two dark-slate 52x6 bars (#3A4250) with floating Z z glyphs.
- Happy keeps inverted-U arches plus rising hearts; curious/confused use asymmetric
  brow/eye height and confused floats a ?; wink is retained.

NOTES
-----
- This is the real Torva UI source (eyes.js, cards.js, app.js, styles.css) packaged
  with a demo bridge (demo.js) that loads ONLY when the URL has ?demo=1.
- All data is local mock/sample content. No network calls are made in demo mode.
- A running Torva serves the same UI at http://<server>:8765 without
  loading demo.css, demo-data.js, or demo.js.
