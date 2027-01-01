/* Torva UI — standalone visual demo.
 *
 * This file is ONLY part of the offline preview zip. It intercepts WebSocket and
 * fetch so the real Torva UI (eyes.js, cards.js, app.js) runs without a server
 * and with rich sample cards, simulated voice turns, timer alerts, and a
 * walk-around wake-word enrollment animation.
 */
(() => {
  "use strict";

  const DATA = window.TORVA_DEMO_DATA || {};
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const clone = (obj) => JSON.parse(JSON.stringify(obj));
  const nowSec = () => Date.now() / 1000;
  const pad2 = (n) => String(n).padStart(2, "0");

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Local clock formatter (epoch seconds -> "7:05 AM")
  function fmtClockSec(sec) {
    const d = new Date(sec * 1000);
    let h = d.getHours();
    const ap = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    return `${h}:${pad2(d.getMinutes())} ${ap}`;
  }

  function nextLocalSec(hour, minute) {
    const d = new Date();
    d.setHours(hour, minute, 0, 0);
    if (d.getTime() <= Date.now()) d.setDate(d.getDate() + 1);
    return d.getTime() / 1000;
  }

  function titleCaseCity(value) {
    return String(value || "")
      .trim()
      .split(/\s+/)
      .map((word) => {
        if (!word) return word;
        if (word.length <= 2 && word === word.toUpperCase()) return word;
        return word.charAt(0).toUpperCase() + word.slice(1).toLowerCase();
      })
      .join(" ");
  }

  function makeAlbumArt(hueA, hueB, glyph) {
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 240">
      <defs>
        <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stop-color="hsl(${hueA} 72% 56%)"/>
          <stop offset="1" stop-color="hsl(${hueB} 66% 24%)"/>
        </linearGradient>
        <radialGradient id="r" cx="0.25" cy="0.2" r="0.9">
          <stop offset="0" stop-color="#fff" stop-opacity="0.48"/>
          <stop offset="1" stop-color="#fff" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <rect width="240" height="240" fill="url(#g)"/>
      <rect width="240" height="240" fill="url(#r)"/>
      <circle cx="184" cy="60" r="86" fill="none" stroke="rgba(255,255,255,0.16)" stroke-width="18"/>
      <circle cx="184" cy="60" r="46" fill="none" stroke="rgba(255,255,255,0.20)" stroke-width="10"/>
      <path d="M98 148V78l64-12v70" fill="none" stroke="rgba(255,255,255,0.92)" stroke-width="9" stroke-linecap="round" stroke-linejoin="round"/>
      <ellipse cx="82" cy="153" rx="19" ry="14" fill="rgba(255,255,255,0.94)"/>
      <ellipse cx="146" cy="141" rx="19" ry="14" fill="rgba(255,255,255,0.94)"/>
      <text x="18" y="224" font-family="Inter,Segoe UI,sans-serif" font-size="12" font-weight="800" letter-spacing="2.5" fill="rgba(255,255,255,0.7)">${glyph || "TORVA MUSIC"}</text>
    </svg>`;
    return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
  }

  // ---------------------------------------------------------------- demo data
  const TRACKS = [
    {
      id: "demo-track-1",
      title: "All The Right Moves",
      artist: "OneRepublic",
      album: "Waking Up",
      duration: 265.830,
      art: makeAlbumArt(205, 250, "WAKING UP"),
    },
    {
      id: "demo-track-2",
      title: "Lover Girl",
      artist: "Laufey",
      album: "Bewitched",
      duration: 214.0,
      art: makeAlbumArt(318, 264, "BEWITCHED"),
    },
    {
      id: "demo-track-3",
      title: "You Can't Hurry Love",
      artist: "Phil Collins",
      album: "Hello, I Must Be Going!",
      duration: 207.0,
      art: makeAlbumArt(28, 348, "HELLO"),
    },
    {
      id: "demo-track-4",
      title: "Come and Get Your Love",
      artist: "Redbone",
      album: "Wovoka",
      duration: 225.0,
      art: makeAlbumArt(150, 196, "WOVOKA"),
    },
    {
      id: "demo-track-5",
      title: "Someone You Loved",
      artist: "Lewis Capaldi",
      album: "Divinely Uninspired to a Hellish Extent",
      duration: 182.0,
      art: makeAlbumArt(232, 202, "LOVED"),
    },
  ];

  const EXTRA_RECIPES = [
    {
      key: "classic pancakes",
      title: "Classic Pancakes",
      servings: 4,
      ingredients: [
        "1 1/2 cups flour",
        "2 tbsp sugar",
        "2 tsp baking powder",
        "1 1/4 cups milk",
        "1 egg",
        "3 tbsp melted butter",
      ],
      steps: [
        "Whisk the flour, sugar, baking powder, and a pinch of salt in a large bowl.",
        "In another bowl, whisk the milk, egg, and melted butter.",
        "Pour the wet ingredients into the dry and stir gently until just combined. Rest for 2 minutes.",
        "Heat a griddle over medium heat and lightly grease it.",
        "Pour 1/4 cup of batter per pancake and cook for 2 minutes until bubbles form.",
        "Flip and cook for 1 minute until golden. Serve warm with syrup.",
      ],
    },
    {
      key: "chicken stir fry",
      title: "Chicken Stir Fry",
      servings: 4,
      ingredients: [
        "1 lb chicken breast, sliced",
        "2 cups mixed vegetables",
        "3 tbsp soy sauce",
        "1 tbsp sesame oil",
        "2 garlic cloves, minced",
        "1 tbsp cornstarch",
      ],
      steps: [
        "Whisk soy sauce, sesame oil, cornstarch, and 1/4 cup water into a sauce.",
        "Heat a wok over high heat and add oil.",
        "Cook the sliced chicken for 5 minutes until golden.",
        "Add the vegetables and garlic and stir fry for 4 minutes.",
        "Pour in the sauce and simmer for 2 minutes until glossy. Serve over rice.",
      ],
    },
  ];

  const demoState = {
    ws: null,
    phrase: "hey nova",
    wakeword: {
      phrase: "hey nova",
      enabled: true,
      loaded: true,
      threshold: 0.5,
      model_path: "models/hey_nova.onnx",
      runners: { devices: { android: "Kitchen display" } },
    },
    tools:
      Array.isArray(DATA.tools) && DATA.tools.length
        ? DATA.tools.slice()
        : [
            "briefing",
            "calendar",
            "desktop_pc",
            "directions",
            "server_disk",
            "home",
            "home_assistant",
            "lists",
            "media_jellyfin",
            "music",
            "recipes",
            "search",
            "timers",
            "gpu_status",
            "weather",
          ],
    tracks: TRACKS,
    musicIndex: 0,
    music: {
      playing: true,
      paused: false,
      position: 42.0,
      updated: nowSec() - 2,
      searchQuery: "",
      searchResults: null,
    },
    timers: [],
    lists: {
      groceries: [
        { id: "g-milk", name: "Milk", qty: "1 gal", done: false },
        { id: "g-eggs", name: "Eggs", qty: "dozen", done: false },
        { id: "g-coffee", name: "Coffee beans", qty: "12 oz", done: true },
        { id: "g-bread", name: "Sourdough bread", qty: "1 loaf", done: false },
        { id: "g-apples", name: "Apples", qty: "3", done: false },
        { id: "g-pasta", name: "Spaghetti", qty: "2 boxes", done: false },
        { id: "g-oil", name: "Olive oil", qty: "1 bottle", done: false },
        { id: "g-tomatoes", name: "Tomatoes", qty: "4", done: false },
        { id: "g-garlic", name: "Garlic", qty: "1 head", done: false },
      ],
      reminders: {
        today: [
          { id: "r-trash", title: "Take out the trash", due: "6:00 PM", completed: false },
          { id: "r-dentist", title: "Call the dentist", due: "4:30 PM", completed: false },
          { id: "r-plants", title: "Water the plants", due: "8:00 PM", completed: false },
        ],
        upcoming: [
          { id: "r-car", title: "Renew car registration", due: "Tomorrow", completed: false },
          { id: "r-appt", title: "Dentist appointment", due: "Fri · 9:00 AM", completed: false },
        ],
        completed: [{ id: "r-bill", title: "Pay electric bill", due: "Done", completed: true }],
      },
      named: [
        {
          name: "packing",
          items: ["Swimsuits", "Phone chargers", "Sunscreen", "Kids' jackets", "Toothbrushes"].map((name, i) => ({ id: `p-${i}`, name, qty: "", done: i > 3 })),
        },
        { name: "hardware store", items: ["AA batteries", "Picture hooks"].map((name, i) => ({ id: `h-${i}`, name, qty: "", done: false })) },
      ],
    },
    sound: { current: "", stops_at: null },
    watch: { since: null, banked: 0, laps: [] },
    later: [{ id: "later-lights", label: "turn off the living room lights", fire_at: nowSec() + 5400 }],
    routines: [
      { id: "r1", name: "weekday mornings", when: "every weekday at 6:45 AM", enabled: true },
      { id: "r2", name: "movie time", when: 'when you say "movie time"', enabled: true },
      { id: "r3", name: "turn off the porch light", when: "every day at 11:00 PM", enabled: false },
    ],
    recipe: null,
    lastRecipeTitle: "",
    directions: null,
    home: clone(DATA.homeBase || { type: "home", nodes: [], devices: [], ha: { configured: false } }),
    turnRunning: false,
    turnId: 0,
    turnIndex: 0,
  };

  // Initial timers / alarms / reminders.
  (() => {
    const now = nowSec();
    demoState.timers = [
      {
        id: "demo-timer-pasta",
        kind: "timer",
        label: "Garlic Butter Pasta step 2",
        total_seconds: 540,
        fire_at: now + 392,
        created_at: now,
        repeat_daily: false,
      },
      {
        id: "demo-timer-tea",
        kind: "timer",
        label: "Tea",
        total_seconds: 180,
        fire_at: now + 96,
        created_at: now,
        repeat_daily: false,
      },
      {
        id: "demo-timer-veg",
        kind: "timer",
        label: "Roast vegetables",
        total_seconds: 1500,
        fire_at: now + 1265,
        created_at: now,
        repeat_daily: false,
      },
      {
        id: "demo-alarm-wake",
        kind: "alarm",
        label: "Wake up",
        total_seconds: 86400,
        fire_at: nextLocalSec(7, 0),
        created_at: now,
        repeat_daily: true,
      },
      {
        id: "demo-reminder-trash",
        kind: "reminder",
        label: "Take out the trash",
        total_seconds: 10800,
        fire_at: now + 7200,
        created_at: now,
        repeat_daily: false,
      },
    ];
  })();

  // Initial route + recipe session.
  demoState.directions = (() => {
    const base = clone(DATA.directions || { type: "directions" });
    base.eta = fmtClockSec(nowSec() + (Number(base.duration_minutes) || 22) * 60);
    base.updated = nowSec();
    return base;
  })();

  (() => {
    const base = DATA.recipeBase || {};
    demoState.recipe = {
      key: "garlic butter pasta",
      title: base.title || "Garlic Butter Pasta",
      servings: base.servings || 4,
      ingredients: clone(base.ingredients || []),
      steps: clone(base.steps || []),
      index: (base.steps && base.steps.length > 1 ? 1 : 0),
      complete: false,
    };
    demoState.lastRecipeTitle = demoState.recipe.title;
  })();

  // ----------------------------------------------------------- card builders
  function timerCard() {
    const now = nowSec();
    const all = demoState.timers.map((t) => {
      const copy = clone(t);
      if (copy.paused) {
        copy.paused = true;
        copy.paused_remaining = Math.max(
          0,
          Math.round(Number(copy.paused_remaining != null ? copy.paused_remaining : copy.remaining_seconds) || 0)
        );
        copy.remaining_seconds = copy.paused_remaining;
        copy.fire_at = null;
      } else {
        copy.remaining_seconds = Math.max(0, Math.round(Number(copy.fire_at || now) - now));
      }
      return copy;
    });
    return {
      type: "timer",
      timers: all.filter((t) => t.kind === "timer"),
      alarms: all.filter((t) => t.kind === "alarm"),
      reminders: all.filter((t) => t.kind === "reminder"),
      later: clone(demoState.later),
      count: all.length,
      updated: now,
    };
  }

  function listsCard(focus) {
    const l = demoState.lists;
    const rem = l.reminders;
    return {
      type: "lists",
      groceries: clone(l.groceries),
      named: clone(l.named),
      focus: focus == null ? null : focus,
      reminders: clone(rem),
      counts: {
        groceries: l.groceries.length,
        groceries_open: l.groceries.filter((g) => !g.done).length,
        today: rem.today.length,
        upcoming: rem.upcoming.length,
        completed: rem.completed.length,
      },
      updated: nowSec(),
    };
  }

  function parseDurations(text) {
    const words = {
      a: 1,
      an: 1,
      one: 1,
      two: 2,
      three: 3,
      four: 4,
      five: 5,
      six: 6,
      seven: 7,
      eight: 8,
      nine: 9,
      ten: 10,
      twelve: 12,
      fifteen: 15,
      twenty: 20,
      thirty: 30,
      forty: 40,
      "forty-five": 45,
      sixty: 60,
    };
    const pattern =
      /\b(\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty|forty-five|forty|sixty)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b/gi;
    const out = [];
    let match;
    while ((match = pattern.exec(String(text || ""))) !== null) {
      const raw = match[1].toLowerCase();
      const unit = match[2].toLowerCase();
      const num = words[raw] != null ? words[raw] : parseFloat(raw);
      const mult = /^sec/.test(unit) ? 1 : /^min/.test(unit) ? 60 : 3600;
      out.push({ seconds: Math.round(num * mult), label: match[0].trim() });
    }
    return out;
  }

  function stepInlineTimers(session, idx, text) {
    const durs = parseDurations(text).slice(0, 1);
    if (!durs.length) return [];
    const prefix = session.title.length < 22 ? session.title : session.title.slice(0, 20);
    return durs.map((d) => {
      const label = `${prefix} step ${idx + 1}`;
      const existing = demoState.timers.find((t) => t.kind === "timer" && t.label === label);
      if (existing) {
        return { id: existing.id, label, seconds: d.seconds, text: d.label, started: true };
      }
      return { id: null, label, seconds: d.seconds, text: d.label, started: false };
    });
  }

  function recipeCard() {
    const s = demoState.recipe;
    if (!s || !s.steps || !s.steps.length) {
      return {
        type: "recipe",
        title: demoState.lastRecipeTitle || "",
        steps: [],
        step_index: 0,
        step_count: 0,
        step_text: "",
        inline_timers: [],
        ingredients: [],
      };
    }
    const idx = clamp(s.index || 0, 0, s.steps.length - 1);
    const text = s.steps[idx];
    const complete = !!s.complete;
    const next = !complete && idx + 1 < s.steps.length ? s.steps[idx + 1] : null;
    return {
      type: "recipe",
      title: s.title,
      servings: s.servings || 4,
      ingredients: clone(s.ingredients || []),
      steps: clone(s.steps),
      step_index: idx,
      step_count: s.steps.length,
      step_number: idx + 1,
      step_text: text,
      next_step: next,
      progress: complete ? 1.0 : Math.round(((idx + 1) / s.steps.length) * 1000) / 1000,
      inline_timers: complete ? [] : stepInlineTimers(s, idx, text),
      complete,
      updated: nowSec(),
    };
  }

  function findRecipe(query) {
    const q = String(query || "").trim().toLowerCase();
    if (!q) return null;
    const base = DATA.recipeBase || {};
    const all = [
      {
        key: "garlic butter pasta",
        title: base.title || "Garlic Butter Pasta",
        servings: base.servings || 4,
        ingredients: base.ingredients || [],
        steps: base.steps || [],
      },
      ...EXTRA_RECIPES,
    ];
    return (
      all.find(
        (r) =>
          r.key.includes(q) ||
          q.includes(r.key) ||
          r.key.split(" ").some((word) => word.length > 3 && q.includes(word))
      ) || null
    );
  }

  function musicCard() {
    const m = demoState.music;
    const t = demoState.tracks[demoState.musicIndex] || demoState.tracks[0];
    const card = {
      type: "music",
      source: "Mediaserver",
      online: true,
      playing: !!m.playing,
      paused: !!m.paused,
      title: t.title,
      artist: t.artist,
      album: t.album,
      item_id: t.id,
      session_id: "demo-session",
      device: "Echo Show 5",
      progress: t.duration ? clamp(m.position / t.duration, 0, 1) : 0,
      position_seconds: Math.round(m.position * 10) / 10,
      duration_seconds: t.duration,
      volume: 42,
      art_url: t.art,
      queue: demoState.tracks.slice(0, 4).map((x) => ({ id: x.id, title: x.title, artist: x.artist })),
      sessions: 2,
      updated: m.updated,
    };
    if (m.searchQuery) {
      card.search_query = m.searchQuery;
      card.search_results = clone(m.searchResults || []);
    }
    return card;
  }

  function routeCard() {
    return clone(demoState.directions || { type: "directions" });
  }

  function makeRoute(destination) {
    const requested = String(destination || "").trim() || "Golden";
    const base = clone(DATA.directions || { type: "directions" });
    const lowered = requested.toLowerCase();
    if (lowered === "golden" || lowered === "golden, co" || lowered === String(base.destination || "").toLowerCase()) {
      base.destination = base.destination || "Golden, CO";
      base.eta = fmtClockSec(nowSec() + (Number(base.duration_minutes) || 22) * 60);
      base.updated = nowSec();
      return base;
    }
    let hash = 0;
    for (const ch of lowered) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
    const minutes = 12 + (hash % 27);
    const miles = Math.round((4 + (hash % 260) / 10) * 10) / 10;
    base.destination = titleCaseCity(requested);
    base.duration_minutes = minutes;
    base.duration = `${minutes} min`;
    base.distance_miles = miles;
    base.distance = `${miles} mi`;
    base.eta = fmtClockSec(nowSec() + minutes * 60);
    base.updated = nowSec();
    return base;
  }

  function homeCard() {
    const card = clone(demoState.home || { type: "home" });
    card.ha = card.ha || {};
    card.ha.configured = true;
    card.ha.online = true;
    card.ha.lights_on = (card.devices || []).filter((d) => d.domain === "light" && d.state === "on").length;
    return card;
  }

  function briefingCard() {
    const base = clone(DATA.briefing || { type: "briefing" });
    const now = new Date();
    const hour = now.getHours();
    const dateText = now.toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric" });
    const w = clone(DATA.weather || base.weather || {});
    const lists = listsCard();
    const timers = timerCard();
    const today = lists.reminders.today.length;
    const fixedGreeting = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
    base.type = "briefing";
    base.greeting = fixedGreeting;
    base.date = dateText;
    base.weather = w;
    base.lists = lists;
    base.timers = timers;
    base.summary = `${fixedGreeting}. It's ${w.temperature} degrees and ${String(w.condition || "").toLowerCase()} in ${w.location || "Denver, CO"}, with a high of ${w.high} and a low of ${w.low}. You have ${today} reminder${today === 1 ? "" : "s"} today and ${timers.count} active timers.`;
    base.updated = nowSec();
    return base;
  }

  function searchCard() {
    return {
      type: "search",
      query: "What is the tallest mountain in Colorado?",
      title: "Mount Elbert",
      answer:
        "Mount Elbert is the highest mountain in Colorado and in the whole Rocky Mountains, rising to 14,440 feet in the Sawatch Range near Leadville. The standard trail is about ten miles round trip.",
      bullets: [
        "Highest peak in the Rocky Mountains at 14,440 ft (4,401 m).",
        "Part of the Sawatch Range, about 12 miles southwest of Leadville.",
        "The summit trails need no climbing gear in summer.",
      ],
      sources: [{ name: "Wikipedia", url: "https://en.wikipedia.org/wiki/Mount_Elbert" }],
      updated: nowSec(),
    };
  }

  function getCard(type) {
    const t = String(type || "").toLowerCase();
    if (t === "weather") return clone(DATA.weather || { type: "weather" });
    if (t === "timer" || t === "timers") return timerCard();
    if (t === "directions") return routeCard();
    if (t === "recipe" || t === "recipes") return recipeCard();
    if (t === "music") return musicCard();
    if (t === "lists") return listsCard();
    if (t === "home" || t === "homelab") return homeCard();
    if (t === "energy") {
      const c = homeCard();
      c.type = "energy";
      return c;
    }
    if (t === "sounds") return soundsCard();
    if (t === "news") return newsCard({});
    if (t === "stopwatch") return stopwatchCard();
    if (t === "chance") return chanceCard({});
    if (t === "camera") return { type: "camera", capturing: false, shutter_closed: false };
    if (t === "briefing") return briefingCard();
    if (t === "search") return searchCard();
    if (t === "calendar") return clone(DATA.calendar || { type: "calendar", days: [] });
    if (t === "sports" || t === "sport") return clone(DATA.sports || { type: "sports" });
    return clone(DATA.weather || { type: "weather" });
  }

  // ------------------------------------------------------------- tool actions
  function addTimer(seconds, label, kind) {
    const now = nowSec();
    const entry = {
      id: `demo-${kind || "timer"}-${Date.now()}-${Math.floor(Math.random() * 999)}`,
      kind: kind || "timer",
      label: label || "Timer",
      total_seconds: Math.max(1, Math.round(seconds)),
      fire_at: now + Math.max(1, Math.round(seconds)),
      created_at: now,
      repeat_daily: false,
    };
    demoState.timers.push(entry);
    return entry;
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}:${pad2(m)}:${pad2(r)}`;
    return `${pad2(m)}:${pad2(r)}`;
  }

  function runTimersAction(args) {
    const action = String((args && args.action) || "list");
    if (action === "set_timer") {
      const dur = Number(args.duration_seconds || args.seconds || 0);
      if (!(dur > 0)) return { summary: "How long should the timer be for?", card: timerCard() };
      const label = String(args.label || "Timer").trim() || "Timer";
      addTimer(dur, label, "timer");
      return {
        summary: `${label} timer set for ${formatDuration(dur)}.`,
        card: timerCard(),
      };
    }
    if (action === "set_alarm") {
      const hour = Number(args.hour);
      const minute = Number(args.minute || 0);
      if (!(hour >= 0 && hour <= 23 && minute >= 0 && minute <= 59)) {
        return { summary: "What time should I set the alarm for?", card: timerCard() };
      }
      const fireAt = nextLocalSec(hour, minute);
      const now = nowSec();
      const label = String(args.label || "Alarm").trim() || "Alarm";
      demoState.timers.push({
        id: `demo-alarm-${Date.now()}`,
        kind: "alarm",
        label,
        total_seconds: 86400,
        fire_at: fireAt,
        created_at: now,
        repeat_daily: !!args.repeat_daily,
      });
      return {
        summary: `Alarm set for ${fmtClockSec(fireAt)}.`,
        card: timerCard(),
      };
    }
    if (action === "pause" || action === "resume" || action === "extend") {
      const cancelId = String(args.cancel_id || "");
      const entry = demoState.timers.find((t) => t.id === cancelId);
      if (!entry) return { summary: "I could not find that timer.", card: timerCard() };
      const now = nowSec();
      if (action === "pause") {
        if (!entry.paused) {
          entry.paused = true;
          entry.paused_remaining = Math.max(0, Math.round(Number(entry.fire_at || now) - now));
        }
        return { summary: `Paused your ${entry.label} timer.`, card: timerCard() };
      }
      if (action === "resume") {
        if (entry.paused) {
          const rem = Math.max(1, Math.round(Number(entry.paused_remaining || 1)));
          entry.fire_at = now + rem;
          entry.paused = false;
          delete entry.paused_remaining;
        }
        return { summary: `Resumed your ${entry.label} timer.`, card: timerCard() };
      }
      const extra = Math.max(1, Math.round(Number(args.seconds || 60) || 60));
      if (entry.paused) {
        entry.paused_remaining = Math.max(0, Math.round(Number(entry.paused_remaining || 0) + extra));
      } else {
        entry.fire_at = Number(entry.fire_at || now) + extra;
      }
      entry.total_seconds = Math.max(1, Math.round(Number(entry.total_seconds || 0) + extra));
      return { summary: `Added ${extra} seconds to your ${entry.label} timer.`, card: timerCard() };
    }
    if (action === "cancel") {
      const cancelId = String(args.cancel_id || "");
      const labelQuery = String(args.label || "").trim().toLowerCase();
      let idx = cancelId ? demoState.timers.findIndex((t) => t.id === cancelId) : -1;
      if (idx < 0 && labelQuery) {
        idx = demoState.timers.findIndex((t) => t.label.toLowerCase().includes(labelQuery));
      }
      if (idx >= 0) {
        const removed = demoState.timers.splice(idx, 1)[0];
        return { summary: `Cancelled your ${removed.label} ${removed.kind}.`, card: timerCard() };
      }
      return { summary: "I could not find that timer.", card: timerCard() };
    }
    if (action === "cancel_alarm") {
      const before = demoState.timers.length;
      demoState.timers = demoState.timers.filter((t) => t.kind !== "alarm");
      const count = before - demoState.timers.length;
      return {
        summary: count ? `Cancelled ${count} alarm${count === 1 ? "" : "s"}.` : "You have no alarms set.",
        card: timerCard(),
      };
    }
    if (action === "snooze") {
      const seconds = Number(args.seconds || 300);
      const cancelId = String(args.cancel_id || "");
      if (cancelId) {
        const idx = demoState.timers.findIndex((t) => t.id === cancelId);
        if (idx >= 0) demoState.timers.splice(idx, 1);
      }
      addTimer(seconds, "Snooze", "timer");
      return { summary: `Snoozed for ${formatDuration(seconds)}.`, card: timerCard() };
    }
    if (action === "dismiss") {
      const cancelId = String(args.cancel_id || "");
      const idx = cancelId ? demoState.timers.findIndex((t) => t.id === cancelId) : -1;
      if (idx >= 0) demoState.timers.splice(idx, 1);
      return { summary: "Dismissed.", card: timerCard() };
    }
    const card = timerCard();
    return {
      summary: card.count ? `You have ${card.count} active timer${card.count === 1 ? "" : "s"} or alarms.` : "You have no active timers or alarms.",
      card,
    };
  }

  function runListsAction(args) {
    const action = String((args && args.action) || "list");
    const l = demoState.lists;
    const rem = l.reminders;
    if (action === "add_grocery") {
      const item = String(args.item || "").trim();
      if (item) l.groceries.push({ id: `g-${Date.now()}`, name: item, qty: "", done: false });
      return { summary: item ? `Added ${item} to the grocery list.` : "Added to groceries.", card: listsCard() };
    }
    if (action === "check_grocery" || action === "uncheck_grocery") {
      const list = l.named.find((n) => n.items.some((g) => g.id === args.item_id));
      const item = (list ? list.items : l.groceries).find((g) => g.id === args.item_id);
      if (item) item.done = action === "check_grocery";
      return { summary: item && item.done ? `Checked off ${item.name}.` : "Updated groceries.", card: listsCard(list ? list.name : "") };
    }
    if (action === "clear_completed_groceries") {
      const list = l.named.find((n) => n.name === args.list);
      if (list) list.items = list.items.filter((g) => !g.done);
      else l.groceries = l.groceries.filter((g) => !g.done);
      return { summary: "Cleared.", card: listsCard(args.list || "") };
    }
    if (action === "delete_list") {
      l.named = l.named.filter((n) => n.name !== args.list);
      return { summary: "Deleted.", card: listsCard() };
    }
    if (action === "remove_grocery") {
      l.groceries = l.groceries.filter((g) => g.id !== args.item_id);
      return { summary: "Removed grocery item.", card: listsCard() };
    }
    if (action === "add_reminder") {
      const title = String(args.title || "").trim();
      if (title) {
        const due = String(args.due || "today").trim();
        const target = /tomorrow|upcoming|later|next|fri|sat|sun|mon|tue|wed|thu/i.test(due) ? rem.upcoming : rem.today;
        target.push({
          id: `r-${Date.now()}`,
          title,
          due: /^today$/i.test(due) ? "Today" : titleCaseCity(due),
          completed: false,
        });
      }
      return { summary: title ? `Reminder added: ${title}.` : "Reminder added.", card: listsCard() };
    }
    if (action === "complete_reminder" || action === "uncomplete_reminder") {
      const wantDone = action === "complete_reminder";
      let found = null;
      ["today", "upcoming", "completed"].forEach((key) => {
        const idx = rem[key].findIndex((r) => r.id === args.item_id);
        if (idx >= 0) {
          found = rem[key].splice(idx, 1)[0];
        }
      });
      if (found) {
        found.completed = wantDone;
        if (wantDone) {
          found.due = "Done";
          rem.completed.unshift(found);
        } else {
          found.due = "Today";
          rem.today.unshift(found);
        }
      }
      return { summary: found ? `${wantDone ? "Completed" : "Reopened"} ${found.title}.` : "Updated reminder.", card: listsCard() };
    }
    if (action === "delete_reminder") {
      ["today", "upcoming", "completed"].forEach((key) => {
        rem[key] = rem[key].filter((r) => r.id !== args.item_id);
      });
      return { summary: "Deleted reminder.", card: listsCard() };
    }
    return { summary: "Lists updated.", card: listsCard() };
  }

  function runMusicAction(args) {
    const action = String((args && args.action) || "status");
    const m = demoState.music;
    if (action === "search") {
      const query = String(args.query || "").trim();
      const q = query.toLowerCase();
      const results = demoState.tracks
        .filter(
          (t) =>
            !q ||
            t.title.toLowerCase().includes(q) ||
            t.artist.toLowerCase().includes(q) ||
            t.album.toLowerCase().includes(q)
        )
        .map((t) => ({ id: t.id, title: t.title, type: "Audio", artist: t.artist, album: t.album }));
      m.searchQuery = query || "all tracks";
      m.searchResults = results;
      return {
        summary: results.length ? `Found ${results.length} tracks for "${query}".` : `No tracks matched "${query}".`,
        card: musicCard(),
      };
    }
    if (action === "play") {
      const q = String(args.query || "").trim().toLowerCase();
      let idx = demoState.tracks.findIndex((t) =>
        `${t.title} ${t.artist}`.toLowerCase().includes(q) || q.includes(t.title.toLowerCase())
      );
      if (idx < 0) {
        const tokens = q.split(/\s+/).filter((tok) => tok.length > 2);
        idx = demoState.tracks.findIndex((t) =>
          tokens.some((tok) => `${t.title} ${t.artist}`.toLowerCase().includes(tok))
        );
      }
      if (idx >= 0) {
        demoState.musicIndex = idx;
        const track = demoState.tracks[idx];
        m.playing = true;
        m.paused = false;
        m.position = 0;
        m.updated = nowSec();
        m.searchQuery = "";
        m.searchResults = null;
        return { summary: `Playing ${track.title} by ${track.artist}.`, card: musicCard() };
      }
      return { summary: "I couldn't find that track.", card: musicCard() };
    }
    if (action === "pause") {
      m.paused = true;
      m.updated = nowSec();
      return { summary: "Paused.", card: musicCard() };
    }
    if (action === "unpause" || action === "resume") {
      m.playing = true;
      m.paused = false;
      m.updated = nowSec();
      return { summary: "Resumed.", card: musicCard() };
    }
    if (action === "next" || action === "previous") {
      const delta = action === "next" ? 1 : -1;
      const len = demoState.tracks.length;
      demoState.musicIndex = (demoState.musicIndex + delta + len) % len;
      const track = demoState.tracks[demoState.musicIndex];
      m.playing = true;
      m.paused = false;
      m.position = 0;
      m.updated = nowSec();
      return { summary: `Playing ${track.title} by ${track.artist}.`, card: musicCard() };
    }
    if (action === "stop") {
      m.playing = false;
      m.paused = false;
      m.position = 0;
      m.updated = nowSec();
      return { summary: "Stopped playback.", card: musicCard() };
    }
    return { summary: "", card: musicCard() };
  }

  function runRecipeAction(args) {
    const action = String((args && args.action) || "current");
    const s = demoState.recipe;
    if (action === "start") {
      const query = String(args.query || "").trim();
      if (!query) {
        return { summary: "Tell me which recipe to start.", card: recipeCard() };
      }
      const found = findRecipe(query);
      if (!found) {
        return {
          summary: `I don't have ${query} saved.`,
          card: {
            type: "recipe",
            title: query,
            steps: [],
            step_index: 0,
            step_count: 0,
            step_text: "",
            inline_timers: [],
            ingredients: [],
            not_found: true,
          },
        };
      }
      demoState.recipe = {
        key: found.key,
        title: found.title,
        servings: found.servings || 4,
        ingredients: clone(found.ingredients || []),
        steps: clone(found.steps || []),
        index: 0,
        complete: false,
      };
      demoState.lastRecipeTitle = found.title;
      return {
        summary: `Starting ${found.title}. ${found.steps[0] || ""}`.trim(),
        card: recipeCard(),
      };
    }
    if (!s) {
      return { summary: "There is no active recipe.", card: recipeCard() };
    }
    if (action === "cancel") {
      const title = s.title;
      demoState.recipe = null;
      demoState.lastRecipeTitle = title;
      return { summary: `Ended ${title}.`, card: recipeCard() };
    }
    if (action === "next") {
      if (s.complete) {
        const title = s.title;
        demoState.recipe = null;
        demoState.lastRecipeTitle = title;
        return { summary: `${title} finished. Enjoy!`, card: recipeCard() };
      }
      if (s.index + 1 < s.steps.length) {
        s.index += 1;
        return {
          summary: `Step ${s.index + 1}: ${s.steps[s.index]}`,
          card: recipeCard(),
        };
      }
      s.complete = true;
      return { summary: `${s.title} is complete.`, card: recipeCard() };
    }
    if (action === "back") {
      if (s.complete) s.complete = false;
      else s.index = Math.max(0, s.index - 1);
      return { summary: `Step ${s.index + 1}: ${s.steps[s.index]}`, card: recipeCard() };
    }
    if (action === "repeat") {
      return { summary: s.steps[s.index] || "", card: recipeCard() };
    }
    return { summary: "", card: recipeCard() };
  }

  function runHomeAction(args) {
    const action = String((args && args.action) || "status");
    if (action === "control") {
      const entityId = String(args.entity_id || "");
      if (!entityId && args.command === "off") {
        demoState.home.devices.forEach((d) => { if (d.domain === "light") d.state = "off"; });
        return { summary: "Turned off the lights.", card: homeCard() };
      }
      const target = (demoState.home.devices || []).find((d) => d.entity_id === entityId);
      if (target && args.command === "set") {
        if (target.domain === "climate") target.temperature = args.value;
        else Object.assign(target, { state: "on", brightness: Math.round(args.value * 2.55) });
        return { summary: "Set.", card: homeCard() };
      }
      const device = (demoState.home.devices || []).find((d) => d.entity_id === entityId);
      if (device) {
        if (device.domain === "climate") {
          device.state = device.state === "heat" ? "off" : "heat";
        } else {
          device.state = device.state === "on" ? "off" : "on";
        }
        const card = homeCard();
        const stateText = device.domain === "climate" ? (device.state === "heat" ? "heating" : "off") : device.state === "on" ? "on" : "off";
        return {
          summary: `${device.name} turned ${stateText}.`,
          card,
        };
      }
      return { summary: "I couldn't find that device.", card: homeCard() };
    }
    return { summary: "", card: homeCard() };
  }

  function handleTool(tool, args) {
    const name = String(tool || "").toLowerCase();
    const a = args && typeof args === "object" ? args : {};
    if (name === "timers") return runTimersAction(a);
    if (name === "lists") return runListsAction(a);
    if (name === "music" || name === "media_jellyfin") return runMusicAction(a);
    if (name === "recipes") return runRecipeAction(a);
    if (name === "directions") {
      const destination = String(a.destination || a.query || "").trim() || "Golden";
      demoState.directions = makeRoute(destination);
      const card = routeCard();
      return {
        summary: `${card.duration_minutes || 0} minutes to ${card.destination} — ${card.distance || `${card.distance_miles} mi`}.`,
        card,
      };
    }
    if (name === "home" || name === "home_assistant" || name === "homelab") return runHomeAction(a);
    if (name === "weather") return { summary: `${DATA.weather?.condition || "Clear"}, ${DATA.weather?.temperature ?? 70}°.`, card: clone(DATA.weather) };
    if (name === "briefing") return { summary: briefingCard().summary, card: briefingCard() };
    if (name === "search") return { summary: searchCard().answer, card: searchCard() };
    if (name === "calendar") return { summary: "You have 3 events today: Standup, Soccer practice and Family dinner.", card: getCard("calendar") };
    if (name === "later") {
      demoState.later = demoState.later.filter((w) => w.id !== a.id);
      return { summary: "Okay, I won't.", card: timerCard() };
    }
    if (name === "sounds") {
      const s = demoState.sound;
      if (a.action === "play") s.current = a.sound;
      if (a.action === "stop") demoState.sound = { current: "", stops_at: null };
      if (a.action === "sleep_timer") s.stops_at = a.minutes ? nowSec() + a.minutes * 60 : null;
    }
    if (name === "stopwatch") {
      const w = demoState.watch;
      const total = w.banked + (w.since ? nowSec() - w.since : 0);
      if (a.action === "start") w.since = nowSec();
      if (a.action === "stop") Object.assign(w, { since: null, banked: total });
      if (a.action === "lap") w.laps.push(total - w.laps.reduce((x, y) => x + y, 0));
      if (a.action === "reset") demoState.watch = { since: null, banked: 0, laps: [] };
    }
    if (name === "news") return { summary: "", card: newsCard(a) };
    if (name === "chance") return { summary: "", card: chanceCard(a) };
    if (name === "routines") {
      const r = demoState.routines.find((x) => x.id === a.name);
      if (r && a.action === "delete") demoState.routines = demoState.routines.filter((x) => x !== r);
      if (r && (a.action === "pause" || a.action === "resume")) r.enabled = a.action === "resume";
      return { summary: r ? `Running ${r.name}.` : "", data: { routines: clone(demoState.routines) } };
    }
    return { summary: "", card: getCard(name) };
  }

  const SOUNDS = { rain: "Rain", storm: "Thunder", ocean: "Ocean", stream: "Stream", wind: "Wind", fire: "Fireplace", fan: "Fan", white: "White noise", pink: "Pink noise", brown: "Brown noise" };

  function soundsCard() {
    const { current, stops_at } = demoState.sound;
    return { type: "sounds", sounds: Object.keys(SOUNDS).map((id) => ({ id, name: SOUNDS[id] })), current, title: SOUNDS[current] || "", playing: !!current, paused: false, stops_at };
  }

  function stopwatchCard() {
    const w = demoState.watch;
    const elapsed = w.banked + (w.since ? nowSec() - w.since : 0);
    return { type: "stopwatch", running: !!w.since, elapsed, since: nowSec() - elapsed, laps: w.laps.slice() };
  }

  function newsCard(args) {
    const titles = [
      "City council approves new bike lanes along the canal after a year of debate",
      "Snowpack climbs above average for the first time in three winters",
      "Library extends weekend hours",
      "Volunteers plant four hundred trees in a single morning",
      "Museum of Natural History unveils a restored mammoth skeleton found by schoolchildren",
      "Farmers market moves indoors until April",
    ];
    return {
      type: "news", source: "Example News", topic: args.topic || "top", topics: ["top", "local", "world", "business", "technology", "ai", "science", "health", "sports"],
      stories: titles.map((title, i) => ({ title, published: nowSec() - 1500 - i * i * 5400, summary: "The plan passed by a wide margin. Work starts in the spring and should be finished before school begins again." })),
      reading: args.action === "read" ? Number(args.number || 1) - 1 : null,
    };
  }

  function chanceCard(args) {
    const roll = (n) => 1 + Math.floor(Math.random() * n);
    if (args.action === "dice") {
      const dice = Array.from({ length: args.count || 2 }, () => roll(6));
      return { type: "chance", kind: "dice", dice, sides: 6, result: String(dice.reduce((x, y) => x + y, 0)), again: { action: "dice", count: dice.length } };
    }
    return { type: "chance", kind: "coin", result: roll(2) === 1 ? "Heads" : "Tails", again: { action: "coin" } };
  }

  // Simulated voice turns (cycle through representative assistant answers).
  const VOICE_TURNS = [
    {
      q: "What's the weather?",
      card: "weather",
      answer: "It's 20 degrees and overcast in Denver. High of 36, low of 19.",
    },
    {
      q: "Good morning",
      card: "briefing",
      answer: "Good morning. It's 20 degrees and overcast. You have three reminders today.",
    },
    {
      q: "Show me my lists",
      card: "lists",
      answer: "You have five grocery items and three reminders for today.",
    },
    {
      q: "Play some music",
      card: "music",
      answer: "Playing All The Right Moves by OneRepublic.",
    },
    {
      q: "Directions to Golden",
      card: "directions",
      answer: "It's 22 minutes and 15 miles to Golden.",
    },
    {
      q: "What's the score?",
      card: "sports",
      answer: "Seattle leads San Francisco 24 to 17 in the fourth quarter.",
    },
  ];

  // ---------------------------------------------------------- mock transport
  function isOpenEnough(ws) {
    return ws && ws.readyState === 1;
  }

  class DemoWebSocket {
    constructor(url) {
      this.url = String(url || "");
      this.readyState = 0;
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
      this.isEnroll = this.url.includes("/ws/enrollment");
      this._started = false;
      setTimeout(() => {
        if (this.readyState === 3) return;
        this.readyState = 1;
        this._started = true;
        if (typeof this.onopen === "function") this.onopen({ type: "open" });
        if (!this.isEnroll) {
          demoState.ws = this;
          setTimeout(() => {
            if (isOpenEnough(this)) this.emitInit();
          }, 50);
        }
      }, 45);
    }

    emit(message) {
      if (!isOpenEnough(this)) return;
      if (typeof this.onmessage === "function") {
        this.onmessage({ data: JSON.stringify(message) });
      }
    }

    emitInit() {
      const combinedTimers = demoState.timers.map((t) => {
        const c = clone(t);
        if (c.paused) {
          c.paused_remaining = Math.max(0, Math.round(Number(c.paused_remaining || c.remaining_seconds) || 0));
          c.remaining_seconds = c.paused_remaining;
          c.fire_at = null;
        } else {
          c.remaining_seconds = Math.max(0, Math.round(Number(c.fire_at || 0) - nowSec()));
        }
        return c;
      });
      this.emit({
        type: "init",
        timers: combinedTimers,
        weather: clone(DATA.weatherCompact || {}),
        wakeword: clone(demoState.wakeword),
        enrollment: { state: "idle" },
        tools: demoState.tools.slice(),
        config: { location: "Denver, CO", demo: true },
      });
    }

    send(data) {
      if (!isOpenEnough(this)) return;
      if (typeof data !== "string") return; // binary enrollment audio is ignored in the demo
      let msg;
      try {
        msg = JSON.parse(data);
      } catch (err) {
        return;
      }
      this.handleClientMessage(msg || {});
    }

    handleClientMessage(msg) {
      if (this.isEnroll) {
        if (msg.type === "cancel") {
          // nothing to do; the visual enrollment is handled in the DOM
        }
        return;
      }
      switch (msg.type) {
        case "ping":
          this.emit({ type: "pong" });
          break;
        case "wakeword_status":
          this.emit({ type: "wakeword_status", ...demoState.wakeword });
          break;
        case "card_request":
          this.emit({ type: "card", card: getCard(msg.card_type) });
          break;
        case "tool_action": {
          const result = handleTool(msg.tool, msg.args || {});
          this.emit({ type: "tool_result", tool: msg.tool, result });
          break;
        }
        case "retrain_wakeword":
          this.emit({ type: "retrain_started", started: true });
          break;
        case "wakeword_feedback":
          this.emit({ type: "feedback_saved", kind: msg.kind || "false_positive" });
          break;
        case "slideshow":
          this.emit({ type: "slideshow", action: msg.action || "start", source: msg.source });
          break;
        case "text_query": {
          const text = String(msg.text || "Hello");
          if (/\b(slideshow|nature\s+(?:photos?|pictures?|wallpapers?))\b/i.test(text)) {
            this.emit({ type: "slideshow", action: "start", source: /immich/i.test(text) ? "immich" : "nature" });
            break;
          }
          this.simulateTurn({ q: text, card: null, answer: "This is a local demo response. Try a voice turn or open a card from the dock." });
          break;
        }
        default:
          break;
      }
    }

    simulateTurn(override) {
      if (demoState.turnRunning) {
        demoState.turnRunning = false;
        this.emit({ type: "cancelled" });
      }
      const id = ++demoState.turnId;
      const turn = override || VOICE_TURNS[demoState.turnIndex++ % VOICE_TURNS.length];
      demoState.turnRunning = true;
      const later = (ms, fn) => {
        setTimeout(() => {
          if (id !== demoState.turnId) return;
          if (!isOpenEnough(this)) return;
          fn();
        }, ms);
      };
      this.emit({ type: "wake" });
      later(520, () => {
        const words = String(turn.q || "").trim().split(/\s+/);
        const partial = words.slice(0, Math.max(1, Math.ceil(words.length / 2))).join(" ");
        this.emit({ type: "interim_transcript", text: partial + "…" });
      });
      later(1100, () => this.emit({ type: "transcript", text: turn.q }));
      later(1900, () => this.emit({ type: "card", card: turn.card ? getCard(turn.card) : null }));
      later(2250, () =>
        this.emit({
          type: "tts_chunk",
          text: turn.answer,
          generation_id: id,
        })
      );
      later(2500, () => {
        this.emit({ type: "tts_done", generation_id: id });
        if (id === demoState.turnId) demoState.turnRunning = false;
      });
    }

    close() {
      this.readyState = 3;
      if (typeof this.onclose === "function") this.onclose({ type: "close" });
    }
  }
  DemoWebSocket.CONNECTING = 0;
  DemoWebSocket.OPEN = 1;
  DemoWebSocket.CLOSING = 2;
  DemoWebSocket.CLOSED = 3;

  function jsonResponse(data, status) {
    const code = status || 200;
    const text = JSON.stringify(data);
    return {
      ok: code >= 200 && code < 300,
      status: code,
      json: async () => JSON.parse(text),
      text: async () => text,
    };
  }

  const originalFetch = window.fetch ? window.fetch.bind(window) : null;
  async function demoFetch(input, init) {
    const url = typeof input === "string" ? input : (input && input.url) || "";
    let pathname = url;
    try {
      pathname = new URL(url, "http://demo.local").pathname;
    } catch (err) {}
    if (!pathname.startsWith("/api/")) {
      if (originalFetch) return originalFetch(input, init);
      return jsonResponse({ error: "offline preview" }, 404);
    }
    let body = {};
    if (init && typeof init.body === "string" && init.body.trim()) {
      try {
        body = JSON.parse(init.body);
      } catch (err) {
        body = {};
      }
    }
    if (pathname === "/api/enrollment/status") {
      return jsonResponse({ state: "idle" });
    }
    if (pathname.startsWith("/api/cards/")) {
      const type = decodeURIComponent(pathname.slice("/api/cards/".length));
      return jsonResponse({ card: getCard(type) });
    }
    if (pathname.startsWith("/api/tools/")) {
      const tool = decodeURIComponent(pathname.slice("/api/tools/".length));
      return jsonResponse(handleTool(tool, body));
    }
    if (pathname === "/api/link") {
      const kind = new URLSearchParams(window.location.search).get("_link");
      if (kind === "loading") return new Promise(() => {});
      if (kind === "error") return jsonResponse({ detail: "offline preview" }, 500);
      if (kind === "none") return jsonResponse({ connected: true, recorded: false });
      return jsonResponse({
        connected: kind !== "offline",
        recorded: true,
        short: kind ? "12 drops, 3 stalls in the last 24 hours, 1 minute 25 seconds offline" : "No drops in the last 24 hours",
      });
    }
    if (pathname === "/api/slideshow/images") {
      const slideshow = DATA.slideshow || { interval_ms: 20000, images: [] };
      return jsonResponse({
        images: clone(slideshow.images || []),
        interval_ms: slideshow.interval_ms || 20000,
        source: "nature",
      });
    }
    if (pathname === "/api/wakeword/retrain") {
      return jsonResponse({ started: true });
    }
    if (pathname === "/api/enrollment/skip_noise") {
      return jsonResponse({ ok: true });
    }
    if (pathname === "/api/enrollment/finish") {
      return jsonResponse({
        state: "done",
        phrase: demoState.phrase,
        training: {
          phrase: demoState.phrase,
          model_file: demoState.wakeword.model_path,
          threshold: 0.5,
          device: "cpu",
          metrics: { accuracy: 0.98, recall: 0.99 },
          positive_examples: 228,
          negative_examples: 1120,
        },
      });
    }
    return jsonResponse({ ok: true });
  }

  window.WebSocket = DemoWebSocket;
  window.fetch = demoFetch;

  // ----------------------------------------------------------- showcase extras
  let demoApp = null;
  let fabEl = null;
  let panelEl = null;
  let statusEl = null;
  let tourBtnEl = null;
  let tourActive = false;
  let tourTimer = 0;
  let audioAnimToken = 0;

  function app() {
    return window.TorvaApp || demoApp;
  }

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text;
  }

  function stopAudioAnim() {
    audioAnimToken += 1;
  }

  function startAudioAnim(mode) {
    const token = ++audioAnimToken;
    const rig = app() && app().rig;
    if (!rig) return;
    const started = performance.now();
    const frame = (t) => {
      if (token !== audioAnimToken) return;
      const e = (t - started) / 1000;
      let level;
      if (mode === "listening") {
        level = 0.58 + 0.16 * Math.sin(e * 6) + 0.08 * Math.sin(e * 13);
      } else {
        level = 0.45 + 0.28 * Math.sin(e * 9) + 0.16 * Math.sin(e * 15 + 1.2);
      }
      rig.setAudioLevel(clamp(level, 0.15, 0.95));
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  }

  function closeCardIfOpen() {
    const cardPanel = $("#card-panel");
    if (!cardPanel || cardPanel.classList.contains("hidden")) return;
    const active = app() && app().state && app().state.activeCard;
    if (active) {
      const closeBtn = $("#card-close");
      if (closeBtn) closeBtn.click();
    } else {
      cardPanel.classList.add("hidden");
    }
  }

  function cancelVoiceTurn() {
    demoState.turnId += 1;
    if (demoState.turnRunning) {
      demoState.turnRunning = false;
      if (demoState.ws && demoState.ws.readyState === 1) {
        demoState.ws.emit({ type: "cancelled" });
      }
    }
  }

  function setShowcaseListening(active) {
    const stage = $("#stage");
    if (!stage) return;
    stage.classList.toggle("listening", !!active);
    if (active) {
      stage.classList.remove("idle-home");
      const text = $("#listening-text");
      if (text) text.textContent = "Listening...";
    } else if (window.TorvaApp && window.TorvaApp.state.phase === "idle" && !window.TorvaApp.state.activeCard) {
      stage.classList.add("idle-home");
    }
  }

  function playShowcaseState(name) {
    const a = app();
    if (!a) return;
    cancelVoiceTurn();
    stopAudioAnim();
    closeCardIfOpen();
    a.rig.setCompact(false);
    a.rig.setAudioLevel(0);
    a.rig.setState(name);
    setShowcaseListening(name === "listening");
    if (name === "listening" || name === "speaking") startAudioAnim(name);
    const labels = {
      idle: "Idle",
      listening: "Listening",
      thinking: "Thinking",
      speaking: "Speaking",
      sleeping: "Sleeping",
      happy: "Happy",
    };
    setStatus(`Eye state · ${labels[name] || name}`);
  }

  function playShowcaseEmote(name) {
    const a = app();
    if (!a) return;
    cancelVoiceTurn();
    stopAudioAnim();
    closeCardIfOpen();
    a.rig.setCompact(false);
    a.rig.setAudioLevel(0);
    a.rig.setState("idle");
    setShowcaseListening(false);
    a.rig.emote(name, 2600);
    const labels = { wink: "Wink", curious: "Curious", love: "Love", confused: "Confused", alert: "Alert", skeptical: "Skeptical" };
    setStatus(`Emote · ${labels[name] || name}`);
  }

  function triggerVoiceTurn() {
    const modal = $("#enrollment-modal");
    if (modal && !modal.classList.contains("hidden")) return;
    stopAutoTour(false);
    stopAudioAnim();
    if (app()) app().rig.setAudioLevel(0);
    if (demoState.ws && demoState.ws.readyState === 1) {
      setStatus("Voice turn · listening → thinking → speaking");
      demoState.ws.simulateTurn();
    }
  }

  function triggerTimerAlert() {
    stopAutoTour(false);
    closePanel();
    setStatus("Timer alert · fired banner + chime + alert emote");
    if (demoState.ws && demoState.ws.readyState === 1) {
      demoState.ws.emit({
        type: "timer_fired",
        timer: { id: "demo-timer-pasta", label: "Pasta", kind: "timer" },
        speech: "Your Pasta timer is done.",
      });
    }
  }

  const TOUR_STEPS = [
    { kind: "eye", state: "idle", label: "Idle" },
    { kind: "eye", state: "listening", label: "Listening" },
    { kind: "eye", state: "thinking", label: "Thinking" },
    { kind: "eye", state: "speaking", label: "Speaking" },
    { kind: "eye", state: "happy", label: "Happy" },
    { kind: "eye", state: "sleeping", label: "Sleeping" },
    { kind: "emote", emote: "wink", label: "Wink" },
    { kind: "emote", emote: "curious", label: "Curious" },
    { kind: "emote", emote: "love", label: "Love" },
    { kind: "emote", emote: "confused", label: "Confused" },
    { kind: "card", card: "weather", label: "Weather" },
    { kind: "card", card: "timer", label: "Timers" },
    { kind: "card", card: "directions", label: "Directions" },
    { kind: "card", card: "recipe", label: "Recipes" },
    { kind: "card", card: "music", label: "Music" },
    { kind: "card", card: "lists", label: "Lists" },
    { kind: "card", card: "home", label: "Home" },
    { kind: "eye", state: "idle", label: "Back to home", close: true },
  ];

  function applyTourStep(step) {
    const a = app();
    if (!a) return;
    if (step.kind === "card") {
      stopAudioAnim();
      a.rig.setAudioLevel(0);
      setStatus(`Card tour · ${step.label}`);
      if (demoState.ws && demoState.ws.readyState === 1) {
        demoState.ws.emit({ type: "card", card: getCard(step.card) });
      } else {
        a.presentCard(getCard(step.card));
      }
      return;
    }
    cancelVoiceTurn();
    stopAudioAnim();
    if (step.close) closeCardIfOpen();
    else if (step.kind === "eye" || step.kind === "emote") {
      // Eye states look best full-size, so close any open card first.
      closeCardIfOpen();
    }
    a.rig.setCompact(false);
    a.rig.setAudioLevel(0);
    if (step.kind === "eye") {
      a.rig.setState(step.state);
      setShowcaseListening(step.state === "listening");
      if (step.state === "listening" || step.state === "speaking") startAudioAnim(step.state);
      setStatus(`Eye state · ${step.label}`);
    } else if (step.kind === "emote") {
      a.rig.setState("idle");
      setShowcaseListening(false);
      a.rig.emote(step.emote, 2600);
      setStatus(`Emote · ${step.label}`);
    }
  }

  function updateFab() {
    if (!fabEl) return;
    fabEl.classList.toggle("touring", tourActive);
    fabEl.innerHTML = tourActive
      ? '<span class="demo-dot"></span>Stop Tour'
      : '<span class="demo-dot"></span>Showcase';
    if (tourBtnEl) tourBtnEl.textContent = tourActive ? "Stop auto tour" : "Auto tour";
  }

  function stopAutoTour(reset) {
    tourActive = false;
    clearTimeout(tourTimer);
    tourTimer = 0;
    updateFab();
    if (reset) {
      cancelVoiceTurn();
      stopAudioAnim();
      closeCardIfOpen();
      if (app()) {
        app().rig.setCompact(false);
        app().rig.setAudioLevel(0);
        app().rig.setState("idle");
      }
      setShowcaseListening(false);
      setStatus("Click a card in the dock, or start an auto tour.");
    }
  }

  function startAutoTour() {
    const a = app();
    if (!a) return;
    cancelVoiceTurn();
    stopAudioAnim();
    closePanel();
    tourActive = true;
    updateFab();
    let index = 0;
    const run = () => {
      if (!tourActive) return;
      const step = TOUR_STEPS[index % TOUR_STEPS.length];
      index += 1;
      applyTourStep(step);
      tourTimer = setTimeout(run, step.kind === "card" ? 3200 : 2500);
    };
    run();
  }

  function toggleAutoTour() {
    if (tourActive) stopAutoTour(true);
    else startAutoTour();
  }

  function openPanel() {
    if (!panelEl) return;
    if ($("#menu-drawer") && !$("#menu-drawer").classList.contains("hidden")) {
      const closeMenu = $("#menu-close");
      if (closeMenu) closeMenu.click();
    }
    closeCardIfOpen();
    if (app()) {
      cancelVoiceTurn();
      stopAudioAnim();
      app().rig.setCompact(false);
      app().rig.setAudioLevel(0);
      app().rig.setState("idle");
      setShowcaseListening(false);
    }
    panelEl.classList.remove("hidden");
    setStatus(tourActive ? "Auto tour running — press Stop Tour to exit." : "Click a card in the dock, or start an auto tour.");
  }

  function closePanel() {
    if (panelEl) panelEl.classList.add("hidden");
  }

  function togglePanel() {
    if (!panelEl) return;
    if (panelEl.classList.contains("hidden")) openPanel();
    else closePanel();
  }

  // ------------------------------------------------------- enrollment visual
  const enrollSim = {
    active: false,
    step: "setup",
    timers: [],
    phrase: "",
    collected: 0,
    target: 30,

    clear() {
      this.timers.forEach((id) => {
        clearTimeout(id);
      });
      this.timers = [];
    },

    show(step) {
      this.step = step;
      ["setup", "noise", "collect", "train", "done", "error"].forEach((name) => {
        const el = $(`#enroll-step-${name}`);
        if (el) el.classList.toggle("hidden", name !== step);
      });
    },

    setTrainStep(st) {
      const order = ["preparing", "synthesizing", "augmenting", "featurizing", "training", "exporting", "activating"];
      const idx = order.indexOf(st);
      $$("#enroll-train-steps span").forEach((el) => {
        const key = el.getAttribute("data-step");
        const i = order.indexOf(key);
        el.classList.toggle("active", key === st);
        el.classList.toggle("done", i < idx);
      });
      const pct = st === "done" ? 100 : Math.min(92, Math.max(6, ((Math.max(0, idx) + 0.5) / order.length) * 100));
      const fill = $("#enroll-train-bar-fill");
      if (fill) fill.style.width = pct + "%";
    },

    updateCollectionUi(sim) {
      const countEl = $("#enroll-count");
      const ring = $("#enroll-ring");
      const last = $("#enroll-last-transcript");
      const status = $("#enroll-status-line");
      const line = $("#enroll-level-fill");
      if (countEl) countEl.textContent = String(this.collected);
      if (ring) ring.style.strokeDashoffset = String(314.16 * (1 - clamp(this.collected / Math.max(1, this.target), 0, 1)));
      if (last) last.textContent = this.collected > 0 ? this.phrase : "—";
      if (line) line.style.width = this.collected > 0 ? `${Math.round(48 + Math.random() * 42)}%` : "0%";
      if (status) {
        if (this.collected <= 0) {
          status.textContent = "Listening for your phrase…";
        } else if (sim >= 0.75) {
          status.textContent = `Good — caught that one (${Math.round(sim * 100)}% match). Keep walking.`;
        } else {
          status.textContent = "Close — say it a little clearer.";
        }
      }
    },

    start() {
      this.clear();
      const input = $("#enroll-phrase");
      const phrase = String((input && input.value) || "").trim();
      const err = $("#enroll-setup-error");
      if (!phrase) {
        if (err) {
          err.textContent = "Type the phrase you want to say first.";
          err.classList.remove("hidden");
        }
        return;
      }
      if (err) err.classList.add("hidden");
      this.active = true;
      this.phrase = phrase;
      this.collected = 0;
      this.target = 30;
      const saying = $("#enroll-saying");
      const last = $("#enroll-last-transcript");
      const countEl = $("#enroll-count");
      const ring = $("#enroll-ring");
      const line = $("#enroll-level-fill");
      const finishBtn = $("#enroll-finish-early");
      if (saying) saying.textContent = phrase;
      if (last) last.textContent = "—";
      if (countEl) countEl.textContent = "0";
      if (ring) ring.style.strokeDashoffset = "314.16";
      if (line) line.style.width = "0%";
      if (finishBtn) finishBtn.disabled = true;

      this.show("noise");
      let remain = 3;
      const count = $("#enroll-noise-count");
      const title = $("#enroll-noise-title");
      const sub = $("#enroll-noise-sub");
      if (count) count.textContent = "3";
      if (title) title.textContent = "Capturing room noise…";
      if (sub) sub.textContent = "Please stay quiet.";

      const tick = () => {
        if (!this.active || this.step !== "noise") return;
        remain -= 1;
        if (remain > 0) {
          if (count) count.textContent = String(remain);
          this.timers.push(setTimeout(tick, 900));
        } else {
          if (count) count.textContent = "OK";
          if (title) title.textContent = "Room tone captured";
          if (sub) sub.textContent = "Get ready to walk around and speak.";
          this.timers.push(
            setTimeout(() => {
              if (this.active && this.step === "noise") this.beginCollect();
            }, 750)
          );
        }
      };
      this.timers.push(setTimeout(tick, 900));
    },

    skipNoise() {
      if (!this.active) return;
      this.clear();
      this.beginCollect();
    },

    beginCollect() {
      this.step = "collect";
      this.show("collect");
      this.collected = 0;
      this.target = 30;
      const finishBtn = $("#enroll-finish-early");
      if (finishBtn) finishBtn.disabled = true;
      this.updateCollectionUi(0);
      this.timers.push(
        setTimeout(() => {
          if (this.active && this.step === "collect") this.collectTick();
        }, 280)
      );
    },

    collectTick() {
      if (!this.active || this.step !== "collect") return;
      this.collected = Math.min(this.target, this.collected + 1);
      const sim = 0.86 + Math.random() * 0.11;
      this.updateCollectionUi(sim);
      const finishBtn = $("#enroll-finish-early");
      if (finishBtn && this.collected >= 5) finishBtn.disabled = false;
      if (this.collected >= this.target) {
        const status = $("#enroll-status-line");
        if (status) status.textContent = "All samples captured. Labeling and training…";
        if (finishBtn) finishBtn.disabled = true;
        this.timers.push(
          setTimeout(() => {
            if (this.active && this.step === "collect") this.beginTraining();
          }, 700)
        );
        return;
      }
      this.timers.push(
        setTimeout(() => {
          if (this.active && this.step === "collect") this.collectTick();
        }, 280)
      );
    },

    finishEarly() {
      if (!this.active || this.step !== "collect") return;
      if (this.collected < 5) return;
      this.clear();
      const status = $("#enroll-status-line");
      if (status) status.textContent = `Finishing early with ${this.collected} samples. Labeling and training…`;
      this.timers.push(
        setTimeout(() => {
          if (this.active && this.step === "collect") this.beginTraining();
        }, 500)
      );
    },

    beginTraining() {
      this.clear();
      this.step = "train";
      this.show("train");
      this.setTrainStep("preparing");
      const steps = [
        {
          key: "preparing",
          state: "Preparing samples…",
          detail: `Normalizing ${this.collected || 30} walk-around clips captured from the Echo Show 5.`,
          ms: 550,
        },
        {
          key: "synthesizing",
          state: "Generating Piper speech…",
          detail: `Synthesizing 160 voice variants of “${this.phrase}” across speakers and speeds.`,
          ms: 700,
        },
        {
          key: "augmenting",
          state: "Augmenting clips…",
          detail: "Adding room reverb, distance, gain, and Echo Show microphone coloration.",
          ms: 700,
        },
        {
          key: "featurizing",
          state: "Extracting openWakeWord features…",
          detail: "Computing mel-spectrogram embeddings for positives and hard negatives.",
          ms: 800,
        },
        {
          key: "training",
          state: "Training on the GPU…",
          detail: "Training the openWakeWord classifier head with balanced positives and negatives.",
          ms: 1100,
        },
        {
          key: "exporting",
          state: "Exporting ONNX…",
          detail: "Verifying scores and exporting a [1, 16, 96] ONNX wake-word model.",
          ms: 650,
        },
        {
          key: "activating",
          state: "Hot-swapping the live model…",
          detail: "Swapping the ONNX model into the audio pipeline without restarting.",
          ms: 650,
        },
      ];
      let i = 0;
      const trainState = $("#enroll-train-state");
      const trainDetail = $("#enroll-train-detail");
      const nextStep = () => {
        if (!this.active || this.step !== "train") return;
        if (i >= steps.length) {
          this.finishTraining();
          return;
        }
        const step = steps[i];
        i += 1;
        if (trainState) trainState.textContent = step.state;
        if (trainDetail) trainDetail.textContent = step.detail;
        this.setTrainStep(step.key);
        this.timers.push(setTimeout(nextStep, step.ms));
      };
      nextStep();
    },

    finishTraining() {
      this.clear();
      this.step = "done";
      this.show("done");
      this.setTrainStep("done");
      const slug =
        String(this.phrase)
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, "_")
          .replace(/^_+|_+$/g, "") || "custom";
      const title = $("#enroll-done-title");
      const lead = $("#enroll-done-lead");
      if (title) title.textContent = `“${this.phrase}” is live`;
      if (lead) {
        lead.textContent =
          "Say it from anywhere in the room. Torva just hot-swapped the new openWakeWord model — no restart needed.";
      }
      const items = [
        ["Phrase", this.phrase],
        ["Model", `models/${slug}.onnx`],
        ["Threshold", "0.50"],
        ["Training compute", "GPU (CUDA)"],
        ["Val accuracy", "98%"],
        ["Val recall", "99%"],
        ["Positives", "228"],
        ["Negatives", "1,120"],
      ];
      const grid = $("#enroll-result-grid");
      if (grid) {
        grid.innerHTML = items
          .map(
            ([k, v]) =>
              `<div class="result-item"><span class="mini-label">${escapeHtml(k)}</span><span class="value">${escapeHtml(typeof v === "number" ? String(v) : v)}</span></div>`
          )
          .join("");
      }
      this.active = false;
      demoState.phrase = this.phrase;
      demoState.wakeword = {
        phrase: this.phrase,
        enabled: true,
        loaded: true,
        threshold: 0.5,
        model_path: `models/${slug}.onnx`,
        runners: { devices: { android: "Kitchen display" } },
      };
      if (demoState.ws && demoState.ws.readyState === 1) {
        demoState.ws.emit({ type: "wakeword_status", ...demoState.wakeword });
      }
    },
  };

  function stopEnrollmentSim() {
    enrollSim.clear();
    enrollSim.active = false;
  }

  function openEnrollmentDemo() {
    stopAutoTour(false);
    closePanel();
    const drawer = $("#menu-drawer");
    if (drawer && drawer.classList.contains("hidden")) {
      const menuBtn = $("#menu-btn");
      if (menuBtn) menuBtn.click();
    }
    setTimeout(() => {
      const openBtn = $("#btn-open-enrollment");
      if (openBtn) openBtn.click();
    }, 90);
  }

  // -------------------------------------------------------------------- setup
  function buildPanel() {
    const stage = $("#stage");
    if (!stage) return;
    fabEl = document.createElement("button");
    fabEl.id = "demo-fab";
    fabEl.className = "demo-fab";
    fabEl.type = "button";
    fabEl.title = "Open visual showcase controls";
    stage.appendChild(fabEl);

    panelEl = document.createElement("section");
    panelEl.id = "demo-panel";
    panelEl.className = "demo-panel hidden";
    panelEl.innerHTML = `
      <div class="demo-panel-head">
        <div>
          <div class="demo-kicker">Standalone UI Preview</div>
          <div class="demo-title">Visual Showcase</div>
        </div>
        <button id="demo-panel-close" class="demo-close" type="button" aria-label="Close showcase">×</button>
      </div>
      <div class="demo-columns">
        <div class="demo-col">
          <div class="demo-section-label">Eye states</div>
          <div class="demo-grid">
            <button class="demo-btn" type="button" data-demo-state="idle">Idle</button>
            <button class="demo-btn" type="button" data-demo-state="listening">Listening</button>
            <button class="demo-btn" type="button" data-demo-state="thinking">Thinking</button>
            <button class="demo-btn" type="button" data-demo-state="speaking">Speaking</button>
            <button class="demo-btn" type="button" data-demo-state="sleeping">Sleeping</button>
            <button class="demo-btn" type="button" data-demo-state="happy">Happy</button>
          </div>
          <div class="demo-section-label">Emotes</div>
          <div class="demo-grid">
            <button class="demo-btn" type="button" data-demo-emote="wink">Wink</button>
            <button class="demo-btn" type="button" data-demo-emote="curious">Curious</button>
            <button class="demo-btn" type="button" data-demo-emote="love">Love</button>
            <button class="demo-btn" type="button" data-demo-emote="confused">Confused</button>
            <button class="demo-btn" type="button" data-demo-emote="alert">Alert</button>
            <button class="demo-btn" type="button" data-demo-emote="skeptical">Skeptical</button>
            <button class="demo-btn" type="button" data-demo-emote="excited">Excited</button>
            <button class="demo-btn" type="button" data-demo-emote="proud">Proud</button>
            <button class="demo-btn" type="button" data-demo-emote="relieved">Relieved</button>
            <button class="demo-btn" type="button" data-demo-emote="daydream">Daydream</button>
            <button class="demo-btn" type="button" data-demo-emote="doubletake">Double take</button>
            <button class="demo-btn" type="button" data-demo-emote="yawn">Yawn</button>
            <button class="demo-btn" type="button" data-demo-emote="smirk">Smirk</button>
            <button class="demo-btn" type="button" data-demo-gesture="nod">Nod</button>
            <button class="demo-btn" type="button" data-demo-gesture="shake">Shake</button>
            <button class="demo-btn" type="button" data-demo-gesture="bow">Bow</button>
          </div>
        </div>
        <div class="demo-col">
          <div class="demo-section-label">Animations</div>
          <div class="demo-grid two">
            <button id="demo-voice" class="demo-btn primary" type="button">▶ Voice turn</button>
            <button id="demo-alert" class="demo-btn" type="button">Timer alert</button>
            <button id="demo-tour" class="demo-btn" type="button">Auto tour</button>
            <button id="demo-enroll" class="demo-btn" type="button">Wake-word enrollment</button>
          </div>
          <div class="demo-section-label">Extra dynamic cards</div>
          <div class="demo-grid">
            <button id="demo-card-sports" class="demo-btn" type="button">Sports</button>
            <button id="demo-touchdown" class="demo-btn" type="button">Touchdown!</button>
            <button id="demo-card-briefing" class="demo-btn" type="button">Briefing</button>
            <button id="demo-card-search" class="demo-btn" type="button">Web search</button>
            <button id="demo-card-energy" class="demo-btn" type="button">Energy</button>
            <button id="demo-card-camera" class="demo-btn" type="button">Room check</button>
          </div>
        </div>
      </div>
      <div class="demo-tour-status" id="demo-tour-status">Click a card in the dock, or start an auto tour.</div>
      <div class="demo-hint">Keys: 1–6 eye states · Q W E R emotes · V voice turn · B alert · A tour · T panel · Space = talk</div>
    `;
    stage.appendChild(panelEl);
    statusEl = $("#demo-tour-status");
    tourBtnEl = $("#demo-tour");

    fabEl.addEventListener("click", () => {
      if (tourActive) {
        stopAutoTour(true);
        return;
      }
      togglePanel();
    });

    panelEl.addEventListener("click", (ev) => {
      const btn = ev.target.closest("button");
      if (!btn) return;
      if (btn.id === "demo-panel-close") {
        closePanel();
        return;
      }
      if (btn.dataset && btn.dataset.demoState) {
        stopAutoTour(false);
        closePanel();
        playShowcaseState(btn.dataset.demoState);
        return;
      }
      if (btn.dataset && btn.dataset.demoEmote) {
        stopAutoTour(false);
        closePanel();
        playShowcaseEmote(btn.dataset.demoEmote);
        return;
      }
      if (btn.dataset && btn.dataset.demoGesture) {
        stopAutoTour(false);
        closePanel();
        const gesture = btn.dataset.demoGesture;
        if (app()) app().rig.gesture(gesture);
        setStatus(`Gesture · ${gesture.charAt(0).toUpperCase()}${gesture.slice(1)}`);
        return;
      }
      switch (btn.id) {
        case "demo-voice":
          stopAutoTour(false);
          closePanel();
          triggerVoiceTurn();
          break;
        case "demo-alert":
          triggerTimerAlert();
          break;
        case "demo-tour":
          toggleAutoTour();
          break;
        case "demo-enroll":
          openEnrollmentDemo();
          break;
        case "demo-card-sports":
          stopAutoTour(false);
          cancelVoiceTurn();
          closePanel();
          if (app()) {
            app().presentCard(getCard("sports"));
            setStatus("Dynamic card · Sports");
          }
          break;
        case "demo-touchdown": {
          stopAutoTour(false);
          cancelVoiceTurn();
          closePanel();
          if (app()) {
            const card = getCard("sports");
            card.scoring_play = true;
            if (card.drive) card.drive.scoring_play = true;
            app().presentCard(card);
            setStatus("Sports · TOUCHDOWN!");
          }
          break;
        }
        case "demo-card-briefing":
          stopAutoTour(false);
          cancelVoiceTurn();
          closePanel();
          if (app()) {
            app().presentCard(briefingCard());
            setStatus("Dynamic card · Daily briefing");
          }
          break;
        case "demo-card-search":
          stopAutoTour(false);
          cancelVoiceTurn();
          closePanel();
          if (app()) {
            app().presentCard(searchCard());
            setStatus("Dynamic card · Web knowledge");
          }
          break;
        case "demo-card-energy":
          stopAutoTour(false);
          cancelVoiceTurn();
          closePanel();
          if (app()) {
            app().presentCard(getCard("energy"));
            setStatus("Dynamic card · System & energy");
          }
          break;
        case "demo-card-camera":
          stopAutoTour(false);
          cancelVoiceTurn();
          closePanel();
          if (app()) {
            app().presentCard(getCard("camera"));
            setStatus("Dynamic card · Room check");
          }
          break;
        default:
          break;
      }
    });

    // Keep the demo panel from being dismissed by the stage pointerdown tour-stop handler.
    panelEl.addEventListener("pointerdown", (ev) => ev.stopPropagation(), true);
    fabEl.addEventListener("pointerdown", (ev) => ev.stopPropagation(), true);
  }

  function wireGlobalDemoEvents() {
    const stage = $("#stage");
    const micBtn = $("#mic-btn");
    const enrollmentModal = $("#enrollment-modal");

    // Stop auto tour when the user starts interacting with the real UI.
    if (stage) {
      stage.addEventListener(
        "pointerdown",
        (ev) => {
          if (!tourActive) return;
          if (ev.target.closest && (ev.target.closest("#demo-fab") || ev.target.closest("#demo-panel"))) return;
          stopAutoTour(false);
        },
        true
      );
    }

    // Demo microphone: a tap/click runs a simulated voice turn instead of getUserMedia.
    if (micBtn) {
      const micStart = (ev) => {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        if (enrollmentModal && !enrollmentModal.classList.contains("hidden")) return;
        triggerVoiceTurn();
      };
      micBtn.addEventListener("pointerdown", micStart, true);
      micBtn.addEventListener("pointerup", (ev) => ev.stopImmediatePropagation(), true);
      micBtn.addEventListener("click", (ev) => ev.preventDefault(), true);
    }

    // Keyboard shortcuts for the showcase.
    window.addEventListener(
      "keydown",
      (ev) => {
        const tag = (ev.target && ev.target.tagName) || "";
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
        if (enrollmentModal && !enrollmentModal.classList.contains("hidden")) return;
        const key = String(ev.key || "").toLowerCase();
        const states = { 1: "idle", 2: "listening", 3: "thinking", 4: "speaking", 5: "sleeping", 6: "happy" };
        if (states[ev.key]) {
          ev.preventDefault();
          stopAutoTour(false);
          closePanel();
          playShowcaseState(states[ev.key]);
          return;
        }
        const emotes = { q: "wink", w: "curious", e: "love", r: "confused", f: "alert" };
        if (emotes[key]) {
          ev.preventDefault();
          stopAutoTour(false);
          closePanel();
          playShowcaseEmote(emotes[key]);
          return;
        }
        if (key === "t") {
          ev.preventDefault();
          togglePanel();
        } else if (key === "v") {
          ev.preventDefault();
          closePanel();
          triggerVoiceTurn();
        } else if (key === "b") {
          ev.preventDefault();
          triggerTimerAlert();
        } else if (key === "a") {
          ev.preventDefault();
          toggleAutoTour();
        }
      },
      false
    );

    // Space = talk (simulated voice turn), or click focused buttons cleanly.
    window.addEventListener(
      "keydown",
      (ev) => {
        if (ev.code !== "Space" || ev.repeat) return;
        const tag = (ev.target && ev.target.tagName) || "";
        if (tag === "INPUT" || tag === "TEXTAREA" || (enrollmentModal && !enrollmentModal.classList.contains("hidden"))) return;
        ev.preventDefault();
        ev.stopImmediatePropagation();
        if (ev.target && ev.target.closest && ev.target.closest("#mic-btn")) {
          triggerVoiceTurn();
          return;
        }
        if (tag === "BUTTON" || tag === "A") {
          if (ev.target.click) ev.target.click();
          return;
        }
        triggerVoiceTurn();
      },
      true
    );
    window.addEventListener(
      "keyup",
      (ev) => {
        if (ev.code === "Space") {
          ev.preventDefault();
          ev.stopImmediatePropagation();
        }
      },
      true
    );

    // Enrollment capture-phase interceptors (avoid real microphone permission).
    document.addEventListener(
      "click",
      (ev) => {
        const t = ev.target;
        if (!t || !t.closest) return;
        const begin = t.closest("#enroll-begin");
        if (begin) {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          enrollSim.start();
          return;
        }
        const skip = t.closest("#enroll-skip-noise");
        if (skip) {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          if (enrollSim.active) enrollSim.skipNoise();
          return;
        }
        const finish = t.closest("#enroll-finish-early");
        if (finish) {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          if (enrollSim.active) enrollSim.finishEarly();
          return;
        }
        const cancelSelectors = [
          "#enroll-cancel",
          "#enroll-cancel-noise",
          "#enroll-cancel-collect",
          "#enroll-close",
          "#enroll-done-close",
          "#enroll-error-close",
        ];
        for (const sel of cancelSelectors) {
          if (t.closest(sel)) {
            stopEnrollmentSim();
            break;
          }
        }
      },
      true
    );

    window.addEventListener(
      "keydown",
      (ev) => {
        if (ev.key === "Escape" && enrollSim.active) stopEnrollmentSim();
      },
      true
    );

    // If the modal is closed by any other path, stop any running timers.
    const modal = $("#enrollment-modal");
    if (modal && window.MutationObserver) {
      const observer = new MutationObserver(() => {
        if (modal.classList.contains("hidden") && enrollSim.active) stopEnrollmentSim();
      });
      observer.observe(modal, { attributes: true, attributeFilter: ["class"] });
    }
  }

  let demoUiReady = false;

  function whenReady(fn) {
    const tries = { n: 0 };
    const poll = () => {
      if (window.TorvaApp && document.querySelector("#stage") && document.querySelector("#eye-canvas")) {
        fn();
        return;
      }
      if (tries.n > 80) return;
      tries.n += 1;
      setTimeout(poll, 30);
    };
    poll();
  }

  function setupDemoUi() {
    if (demoUiReady) return;
    demoApp = window.TorvaApp || null;
    if (!demoApp) return;
    demoUiReady = true;
    buildPanel();
    wireGlobalDemoEvents();
    updateFab();
    setStatus("Click a card in the dock, or start an auto tour.");
  }

  // The demo scripts are loaded dynamically before app.js on ?demo=1, so the
  // window load event may already have fired by the time this file executes.
  whenReady(setupDemoUi);
  if (document.readyState !== "complete") {
    window.addEventListener("load", () => whenReady(setupDemoUi));
  }

  // Expose minimal demo helpers for debugging / automated checks.
  window.TorvaDemo = {
    state: demoState,
    getCard,
    handleTool,
    playState: playShowcaseState,
    playEmote: playShowcaseEmote,
    voiceTurn: triggerVoiceTurn,
    timerAlert: triggerTimerAlert,
    startTour: startAutoTour,
    stopTour: () => stopAutoTour(true),
    openPanel,
    closePanel,
    enrollment: enrollSim,
  };
})();
