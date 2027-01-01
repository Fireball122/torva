/* Torva cards: one renderer per card type, each returning { title, html }. Styles are in views.css. */
(() => {
  "use strict";

  // Solid weather glyphs: sun and lightning are warm, water is the accent, cloud is cloud.
  const SUN = "#F2B84B";
  const MOON = "#E6DCC4";
  const CLOUD = "#CFCAC1";
  const RAINCLOUD = "#A7A198";
  const cloud = (fill, y) => `<path fill="${fill}" transform="translate(0 ${y})" d="M6.5 18.5h11a3.8 3.8 0 0 0 .4-7.6 5.2 5.2 0 0 0-10-1.3 4.2 4.2 0 0 0-1.4 8.9Z"/>`;
  const drops = (len) => `<path stroke="var(--accent)" stroke-width="1.7" stroke-linecap="round" d="M8.4 17.6l-${len / 3} ${len}M12.4 17.6l-${len / 3} ${len}M16.4 17.6l-${len / 3} ${len}"/>`;
  const GLYPHS = {
    clear: `<circle cx="12" cy="12" r="5" fill="${SUN}"/><path stroke="${SUN}" stroke-width="1.8" stroke-linecap="round" d="M12 2.2v1.9M12 19.9v1.9M2.2 12h1.9M19.9 12h1.9M5.1 5.1l1.3 1.3M17.6 17.6l1.3 1.3M5.1 18.9l1.3-1.3M17.6 6.4l1.3-1.3"/>`,
    "clear-night": `<path fill="${MOON}" d="M19.6 14.3A8 8 0 0 1 9.7 4.4a8.2 8.2 0 1 0 9.9 9.9Z"/>`,
    "partly-cloudy": `<circle cx="9" cy="8.6" r="4.8" fill="${SUN}"/>` + cloud(CLOUD, 1),
    "partly-cloudy-night": `<path fill="${MOON}" d="M13.6 8.7A5.2 5.2 0 0 1 7.2 2.3a5.3 5.3 0 1 0 6.4 6.4Z"/>` + cloud(CLOUD, 1),
    cloudy: cloud(CLOUD, -1.6),
    fog: cloud(RAINCLOUD, -4) + `<path stroke="${CLOUD}" stroke-width="1.7" stroke-linecap="round" d="M5 18.2h14M7.5 21.4h9"/>`,
    drizzle: cloud(RAINCLOUD, -4) + drops(2),
    rain: cloud(RAINCLOUD, -4) + drops(3.6),
    snow: cloud(RAINCLOUD, -4) + `<g fill="${MOON}"><circle cx="8" cy="18.4" r="1.15"/><circle cx="12.2" cy="20.6" r="1.15"/><circle cx="16.4" cy="18.4" r="1.15"/></g>`,
    storm: cloud(RAINCLOUD, -4) + `<path fill="${SUN}" d="M13.4 15.4h-3.2l-1.6 4.4h2.6l-1 3.4 4.8-5.2h-2.8Z"/>`,
  };

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function fmtDuration(sec) {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}:${pad2(m)}:${pad2(r)}`;
    return `${pad2(m)}:${pad2(r)}`;
  }

  function fmtMusicTime(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${pad2(r)}`;
  }

  function fmtClock(ts) {
    if (!ts) return "";
    const d = new Date(ts < 1e12 ? ts * 1000 : ts);
    let h = d.getHours();
    const m = pad2(d.getMinutes());
    const ap = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    return `${h}:${m} ${ap}`;
  }

  function weatherIcon(name, night) {
    const key = night && GLYPHS[`${name}-night`] ? `${name}-night` : name;
    return `<svg class="wx" viewBox="0 0 24 24" aria-hidden="true">${GLYPHS[key] || GLYPHS.cloudy}</svg>`;
  }

  // The shell's line icons, for the few places a card needs one.
  function icon(paths) {
    return `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${paths}</svg>`;
  }

  function decorateMapSvg(svg) {
    let out = String(svg || "");
    if (!out) return out;
    if (!/\broute-path-anim\b/.test(out)) {
      out = out.replace(/<path(?=[^>]*stroke="#(?:8FD3F4|7CC4FA)")(?![^>]*\bclass=)[^>]*>/i, (tag) =>
        tag.replace(/<path\b/i, '<path class="route-path-anim" pathLength="100" stroke-dasharray="100"')
      );
    }
    if (!/\bbeacon-ring\b/.test(out)) {
      out = out.replace(/<circle(?=[^>]*\br="13")(?![^>]*\bclass=)[^>]*>/i, (tag) =>
        tag.replace(/<circle\b/i, '<circle class="beacon-ring"')
      );
    }
    // The server draws the map with its own fixed light blue; follow the active theme instead.
    out = out.replace(/#8FD3F4/gi, "var(--accent)").replace(/rgba\(\s*143\s*,\s*211\s*,\s*244\s*,/gi, "rgba(var(--accent-rgb),");
    return out;
  }

  function ingredientHtml(text) {
    const raw = String(text == null ? "" : text).trim();
    if (!raw) return "";
    const qty =
      "(?:\\d+(?:\\s+\\d+/\\d+|/\\d+)?(?:\\.\\d+)?|[¼½¾⅓⅔⅛⅜⅝⅞]|one|two|three|four|five|six|seven|eight|nine|ten|a|an)";
    const unit =
      "(?:cups?|tbsp|tablespoons?|tsp|teaspoons?|oz|ounces?|lbs?|pounds?|g|grams?|kg|ml|l|cloves?|cans?|slices?|pieces?|pinch(?:es)?|dash(?:es)?|bunch(?:es)?|stalks?|heads?|sprigs?)";
    const re = new RegExp("^(" + qty + "(?:\\s+" + unit + ")?)\\s+(.+)$", "i");
    const match = raw.match(re);
    if (!match) return `<span class="ing-name">${esc(raw)}</span>`;
    return `<span class="ing-qty">${esc(match[1].trim())}</span> <span class="ing-name">${esc(match[2].trim())}</span>`;
  }

  function timerLabel(secs, providedText) {
    if (providedText) {
      const clean = String(providedText)
        .replace(/\bminutes?\b/gi, "min")
        .replace(/\bseconds?\b/gi, "sec")
        .trim();
      if (clean) return clean;
    }
    const s = Math.max(1, Math.round(Number(secs) || 0));
    if (s % 60 === 0) return `${s / 60} min`;
    if (s < 60) return `${s} sec`;
    return fmtDuration(s);
  }

  function parseClockMinutes(text) {
    const m = String(text || "").match(/(\d{1,2}):(\d{2})\s*(AM|PM)?/i);
    if (!m) return null;
    let h = Number(m[1]);
    const min = Number(m[2]);
    const ap = (m[3] || "").toUpperCase();
    if (ap === "PM" && h !== 12) h += 12;
    if (ap === "AM" && h === 12) h = 0;
    return h * 60 + min;
  }

  function formatMinutesClock(total) {
    let mins = ((Math.round(total) % 1440) + 1440) % 1440;
    let h = Math.floor(mins / 60);
    const m = mins % 60;
    const ap = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    return `${h}:${pad2(m)} ${ap}`;
  }

  function leaveByFor(card) {
    if (card && (card.leave_by || card.depart_at || card.departure_time)) {
      return card.leave_by || card.depart_at || card.departure_time;
    }
    const etaMin = parseClockMinutes(card && card.eta);
    if (etaMin != null && card && card.duration_minutes != null) {
      return formatMinutesClock(etaMin - Number(card.duration_minutes || 0));
    }
    return "Now";
  }

  function initialsFor(name) {
    return String(name || "?")
      .replace(/[^A-Za-z0-9 ]/g, " ")
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((w) => w[0].toUpperCase())
      .join("");
  }

  function homeWinChance(card) {
    let series =
      card.win_probability ||
      card.win_probabilities ||
      card.win_prob_series ||
      card.win_probability_series ||
      card.win_prob ||
      card.probabilities;
    if (series && !Array.isArray(series) && typeof series === "object") {
      series = series.home || series.home_series || series.values || series.points || null;
    }
    if (!Array.isArray(series) && Array.isArray(card.quarters)) {
      series = card.quarters.map((q) => {
        if (typeof q === "number") return q;
        if (q && typeof q === "object") {
          const val =
            q.home_win_prob ?? q.home_win_probability ?? q.win_probability ?? q.home ?? q.prob;
          return typeof val === "number" ? val : 0.5;
        }
        return 0.5;
      });
    }
    if (!Array.isArray(series) || !series.length) return null; // never drawn from nothing
    const last = series[series.length - 1];
    const raw = typeof last === "number" ? last : last && (last.home_win_prob ?? last.home_win_probability ?? last.win_probability ?? last.home ?? last.prob ?? last.value);
    if (!hasNum(raw)) return null;
    return Math.max(0, Math.min(1, Number(raw) > 1 ? Number(raw) / 100 : Number(raw)));
  }

  function hasNum(v) {
    return v != null && v !== "" && Number.isFinite(Number(v));
  }

  function roundOr(v, fallback = "—") {
    return hasNum(v) ? String(Math.round(Number(v))) : fallback;
  }

  // Nothing to show, or something wrong: Torva's own eyes say which. Open means "ask me", closed means "I can't".
  function stateCard({ asleep = false, title, message, actions = "" }) {
    return `<div class="state">
      <span class="pair${asleep ? " asleep" : ""}" aria-hidden="true"><i></i><i></i></span>
      <strong>${esc(title || "Nothing to show")}</strong>
      ${message ? `<p>${esc(message)}</p>` : ""}
      ${actions}
    </div>`;
  }

  // Generic empty / error / offline cards. The per-card renderers keep their own richer empty states; these cover the
  // states a renderer cannot know about: a failed or timed-out request, a dead socket, and the dev preview.
  // What to say next, in the user's own words. "overflow" and "loading" are the other two states (see devSample, loading).
  const EMPTY_COPY = {
    weather: ["No forecast yet", "Ask for the weather"],
    timer: ["No timers or alarms", "Say \u201Cset a timer for ten minutes\u201D"],
    directions: ["Where to?", "Say \u201Cdirections to\u201D and a place"],
    recipe: ["What are we cooking?", "Say \u201Cgive me a recipe for\u201D and a dish"],
    music: ["Nothing playing", "Say \u201Cplay some music\u201D, or name a song"],
    lists: ["Your lists are empty", "Say \u201Cadd milk to my list\u201D"],
    home: ["No devices", "Home Assistant has not shared any"],
    devices: ["No devices", "Nothing matched"],
    energy: ["No readings", "Home Assistant has not shared any"],
    servers: ["No servers to watch", "Add them under tools, homelab, nodes in config.yaml"],
    gpu: ["No readings", ""],
    notice: ["Nothing new", ""],
    camera: ["No picture yet", "Say \u201Clook at the room\u201D"],
    sports: ["No game on", "Ask for a team by name"],
    briefing: ["Nothing on today", ""],
    search: ["No answer for that", "Try asking another way"],
    calendar: ["Nothing on the calendar", ""],
    sounds: ["No sounds", ""],
    news: ["No headlines right now", "Try again in a minute"],
    stopwatch: ["No stopwatch", "Say \u201Cstart a stopwatch\u201D"],
    chance: ["Nothing to show", "Say \u201Cflip a coin\u201D or \u201Croll two dice\u201D"],
  };
  const TYPE_ALIASES = { timers: "timer", recipes: "recipe", homelab: "home", sport: "sports" };

  function canonicalType(type) {
    const key = String(type || "").toLowerCase();
    return TYPE_ALIASES[key] || key;
  }

  function retryButton(type) {
    return `<button class="btn" type="button" data-action="open-card" data-card="${esc(type)}">Try again</button>`;
  }

  function stateMeta(type, kind, opts) {
    const key = canonicalType(type);
    const message = (opts && opts.message) || "";
    const title = titleFor(key);
    if (kind === "offline") {
      return { title, html: stateCard({ asleep: true, title: "I can't reach the server", message: message || "I keep trying on my own", actions: retryButton(key) }) };
    }
    if (kind === "error") {
      return { title, html: stateCard({ asleep: true, title: "That did not load", message, actions: retryButton(key) }) };
    }
    const copy = EMPTY_COPY[key] || ["Nothing to show", ""];
    return { title, html: stateCard({ title: copy[0], message: copy[1] }) };
  }

  let cardUiBound = false;
  function ensureCardUiEvents() {
    if (cardUiBound || typeof document === "undefined") return;
    cardUiBound = true;
    document.addEventListener("click", (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest("[data-card-toggle]") : null;
      if (!btn) return;
      const body = document.getElementById("card-body");
      if (!body || !body.contains(btn)) return;
      const mode = btn.getAttribute("data-card-toggle");
      if (mode === "weather-view") {
        const week = body.querySelector(".weather").classList.toggle("week");
        btn.textContent = week ? "Today" : "This week";
      } else if (mode === "list-tab") {
        const name = btn.getAttribute("data-list");
        body.querySelectorAll("[data-list]").forEach((el) => el.classList.toggle("active", el.getAttribute("data-list") === name));
        body.scrollTop = 0;
        showTab(body);
      } else if (mode === "device") {
        openDevice = btn.getAttribute("data-entity") || "";
        body.querySelectorAll("[data-panel]").forEach((el) => el.classList.toggle("active", el.getAttribute("data-panel") === openDevice));
        body.scrollTop = 0;
      } else if (mode === "directions-form") {
        const root = body.querySelector(".route");
        if (!root) return;
        const open = root.classList.toggle("show-form");
        if (open) {
          const inp = root.querySelector('input[name="destination"]');
          if (inp) setTimeout(() => inp.focus(), 20);
        }
      } else if (mode === "directions-steps") {
        const root = body.querySelector(".route");
        if (!root) return;
        const expanded = root.classList.toggle("steps-expanded");
        btn.textContent = expanded ? "Summary" : btn.getAttribute("data-more-label") || "All steps";
      } else if (mode === "music-lyrics") {
        const root = body.querySelector(".music");
        if (!root) return;
        musicLyricsOpen = root.classList.toggle("lyrics-open");
        btn.textContent = musicLyricsOpen ? "Hide lyrics" : "Lyrics";
        if (musicLyricsOpen) updateLive(body, Date.now());
      }
    });
  }

  // --------------------------------------------------------------- weather
  function shortHour(text) {
    return String(text || "").replace(":00", "").trim();
  }

  function isNightHour(text, card) {
    const at = /^now$/i.test(text) ? null : parseClockMinutes(text);
    if (at == null) return card.is_day === false;
    const rise = parseClockMinutes(card.sunrise);
    const set = parseClockMinutes(card.sunset);
    return at < (rise == null ? 420 : rise) || at >= (set == null ? 1140 : set);
  }

  // The hours ahead as one line, drawn through the temperatures.
  function hourLine(temps) {
    const w = 880;
    const h = 56;
    const lo = Math.min(...temps);
    const span = Math.max(6, Math.max(...temps) - lo);
    const pts = temps.map((t, i) => [((i + 0.5) / temps.length) * w, 6 + (1 - (t - lo) / span) * (h - 12)]);
    let d = `M${pts[0].map((n) => n.toFixed(1)).join(" ")}`;
    for (let i = 1; i < pts.length; i += 1) {
      const [x0, y0] = pts[i - 1];
      const [x1, y1] = pts[i];
      const mid = (x0 + x1) / 2;
      d += ` C${mid.toFixed(1)} ${y0.toFixed(1)} ${mid.toFixed(1)} ${y1.toFixed(1)} ${x1.toFixed(1)} ${y1.toFixed(1)}`;
    }
    return `<svg class="wx-line" viewBox="0 0 ${w} ${h}" aria-hidden="true"><path d="${d}"/>${pts.map((p) => `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="5"/>`).join("")}</svg>`;
  }

  function renderWeather(card) {
    if (!card || !hasNum(card.temperature)) {
      return card && card.error ? stateMeta("weather", "error", { message: card.error }) : stateMeta("weather", "empty");
    }
    const hours = (card.hourly || []).filter((x) => hasNum(x.temp)).slice(0, 6);
    const days = (card.daily || []).filter((x) => hasNum(x.high) && hasNum(x.low)).slice(0, 7);
    const week = days.length > 1 && (card.view === "days" || !hours.length); // asked about later days, so today steps back
    const daily = days.length > 1
      ? `<div class="wx-cols days">${days
          .map((x) => `<div>
              <span>${esc(x.day || "")}</span>
              ${weatherIcon(x.icon, false)}
              <strong>${Math.round(Number(x.high))}\u00B0</strong>
              <span class="low">${Math.round(Number(x.low))}\u00B0</span>
              <em>${Number(x.precip) >= 20 ? `${Math.round(Number(x.precip))}%` : ""}</em>
            </div>`)
          .join("")}</div>`
      : "";
    const hourly = hours.length
      ? `<div class="wx-hours">
          ${hourLine(hours.map((x) => Number(x.temp)))}
          <div class="wx-cols">${hours
            .map((x) => `<div>
              <strong>${Math.round(Number(x.temp))}\u00B0</strong>
              ${weatherIcon(x.icon, isNightHour(String(x.time || ""), card))}
              <span>${esc(shortHour(x.time))}</span>
              <em>${Number(x.precip) >= 20 ? `${Math.round(Number(x.precip))}%` : ""}</em>
            </div>`)
            .join("")}</div>
        </div>`
      : "";
    const facts = [
      ["Feels like", hasNum(card.feels_like) ? `${Math.round(Number(card.feels_like))}\u00B0` : ""],
      [/snow/i.test(`${card.condition} ${card.icon}`) ? "Snow" : "Rain", hasNum(card.precip_chance) ? `${Math.round(Number(card.precip_chance))}%` : ""],
      ["Wind", hasNum(card.wind_mph) ? `${Math.round(Number(card.wind_mph))} mph` : ""],
      isNightHour(fmtClock(Date.now() / 1000), card) ? ["Sunrise", card.sunrise] : ["Sunset", card.sunset],
    ].filter((f) => f[1]);
    return {
      title: card.location || "Weather",
      html: `<div class="weather${week ? " week" : ""}">
        <div class="wx-now">
          <span class="wx-temp">${Math.round(Number(card.temperature))}\u00B0</span>
          ${weatherIcon(card.icon, card.is_day === false)}
          <div class="wx-words">
            <strong>${esc(card.condition || "")}</strong>
            ${hasNum(card.high) && hasNum(card.low) ? `<span>High ${Math.round(Number(card.high))}\u00B0, low ${Math.round(Number(card.low))}\u00B0</span>` : ""}
          </div>
          ${daily && hourly ? `<button class="btn wx-switch" type="button" data-card-toggle="weather-view">${week ? "Today" : "This week"}</button>` : ""}
        </div>
        <dl class="wx-facts">${facts.map((f) => `<div><dt>${f[0]}</dt><dd>${esc(f[1])}</dd></div>`).join("")}</dl>
        ${hourly}${daily}
      </div>`,
    };
  }

  // ------------------------------------------------------ timers and alarms
  function capital(text) {
    const s = String(text || "");
    return s.charAt(0).toUpperCase() + s.slice(1);
  }

  // "10:00 PM", with the day in front when it is not today.
  function whenClock(seconds) {
    const at = new Date(Number(seconds) * 1000);
    const day = at.toDateString() === new Date().toDateString() ? "" : `${at.toLocaleDateString("en-US", { weekday: "long" })} at `;
    return `${day}${fmtClock(seconds)}`;
  }

  function timerArgs(args) {
    return `data-tool="timers" data-args='${esc(JSON.stringify(args))}'`;
  }

  function remainingOf(t) {
    if (t.paused) return Math.max(0, Number(t.paused_remaining ?? t.remaining_seconds ?? 0));
    if (hasNum(t.fire_at)) return Math.max(0, Number(t.fire_at) - Date.now() / 1000);
    return Math.max(0, Number(t.remaining_seconds || 0));
  }

  function liveAttrs(t) {
    return `data-fire-at="${t.paused ? "" : Number(t.fire_at) || ""}" data-total="${Math.max(1, t.total_seconds || 1)}" data-paused="${t.paused ? 1 : 0}" data-remaining="${Math.round(remainingOf(t))}"`;
  }

  function named(label, fallback) {
    return label && !/^(timer|alarm\b.*)$/i.test(label) ? label : fallback;
  }

  function renderTimer(card) {
    const timers = (card && card.timers) || [];
    const alarms = (card && card.alarms) || [];
    const reminders = (card && card.reminders) || [];
    const later = (card && card.later) || [];
    const main = timers[0];
    const rest = [
      ...timers.slice(1).map((t) => ({ ...t, kind: "timer" })),
      ...alarms.map((t) => ({ ...t, kind: "alarm" })),
      ...reminders.map((t) => ({ ...t, kind: "reminder" })),
    ];
    const quick = () => `<section class="quick"><div class="timer-name">Start a timer</div><div class="quick-grid">${[60, 180, 300, 600, 900, 1200, 1800, 3600]
      .map((s) => `<button class="btn" type="button" ${timerArgs({ action: "set_timer", duration_seconds: s })}>${s === 3600 ? "1 hour" : `${s / 60} min`}</button>`)
      .join("")}</div><div class="actions"><button class="btn" type="button" data-action="open-card" data-card="stopwatch">Stopwatch</button></div></section>`;
    const laterRow = (w) => `<div class="row">
        <span class="row-main"><strong>${esc(whenClock(w.fire_at))}</strong><span>${esc(capital(w.label))}</span></span>
        <button class="btn plain" type="button" aria-label="Don't ${esc(w.label)}" data-tool="later" data-args='${esc(JSON.stringify({ action: "cancel", id: w.id }))}'>Remove</button>
      </div>`;
    const rows = rest.map(rowOf).concat(later.map(laterRow)).join("");
    function rowOf(t) {
      const kind = t.kind === "alarm" ? t.repeat || (t.repeat_daily ? "every day" : "") : t.kind === "reminder" ? "reminder" : t.paused ? "paused" : "";
      const name = named(t.label, t.kind === "timer" ? "Timer" : "Alarm");
      const time = t.kind === "timer" ? `<strong data-countdown>${fmtDuration(remainingOf(t))}</strong>` : `<strong>${shortHour(fmtClock(t.fire_at))}</strong>`;
      return `<div class="row timer-item" ${liveAttrs(t)}>
        <span class="row-main">${time}<span>${esc([name, kind].filter(Boolean).join(", "))}</span></span>
        <button class="btn plain" type="button" aria-label="Remove ${esc(name)}" ${timerArgs({ action: "cancel", cancel_id: t.id })}>Remove</button>
      </div>`;
    }
    const left = main ? remainingOf(main) : 0;
    const hero = main
      ? `<section class="timer-hero" ${liveAttrs(main)}>
          <div class="timer-name">${esc(named(main.label, "Timer"))}</div>
          <div class="timer-hero-time${left >= 3600 ? " hours" : ""}" data-countdown>${fmtDuration(left)}</div>
          <div class="bar"><i data-hero-bar style="transform:scaleX(${Math.min(1, left / Math.max(1, main.total_seconds || 1)).toFixed(4)})"></i></div>
          <div class="timer-end">${main.paused ? "Paused" : `Ends at ${esc(fmtClock(main.fire_at))}`}</div>
          <div class="actions">
            <button class="btn" type="button" ${timerArgs({ action: main.paused ? "resume" : "pause", cancel_id: main.id })}>${main.paused ? "Resume" : "Pause"}</button>
            <button class="btn" type="button" ${timerArgs({ action: "extend", cancel_id: main.id, seconds: 60 })}>Add a minute</button>
            <button class="btn plain" type="button" ${timerArgs({ action: "cancel", cancel_id: main.id })}>Cancel</button>
          </div>
        </section>`
      : quick();
    return {
      title: main ? (timers.length > 1 ? "Timers" : "Timer") : alarms.length ? "Alarms" : reminders.length ? "Reminders" : "Timers",
      html: `<div class="timers${rows ? "" : " alone"}">${hero}${rows ? `<section class="rows">${rows}</section>` : ""}</div>`,
    };
  }

  // ------------------------------------------------------------ directions (phone only)
  function renderDirections(card) {
    const form = `<form class="ask-row" data-form="directions" autocomplete="off">
      <input class="field" name="destination" type="text" placeholder="Where to" value="${esc((card && card.destination) || "")}" aria-label="Destination" />
      <button class="btn" type="submit">Go</button>
    </form>`;
    if (!card || !card.destination || !hasNum(card.duration_minutes)) {
      return {
        title: "Directions",
        html: `<div class="route">${form}${stateCard(card && card.error ? { asleep: true, title: "No route", message: card.error } : { title: EMPTY_COPY.directions[0], message: EMPTY_COPY.directions[1] })}</div>`,
      };
    }
    const delta = card.traffic_delta_minutes ?? card.traffic_delay_minutes ?? card.traffic_delta;
    const traffic = hasNum(delta) ? (Number(delta) > 0 ? `${delta} min slower than usual` : Number(delta) < 0 ? `${Math.abs(delta)} min faster than usual` : "No delays") : card.traffic_status || "";
    const steps = card.steps || [];
    const canOpen = window.TorvaPhone && typeof window.TorvaPhone.openMaps === "function" && hasNum(card.dest_lat);
    return {
      title: card.destination,
      html: `<div class="route">
        <div class="route-time">${esc(card.duration || `${Math.round(Number(card.duration_minutes))} min`)}</div>
        <p class="route-sub">${[card.distance || (hasNum(card.distance_miles) ? `${card.distance_miles} mi` : ""), card.eta ? `there by ${card.eta}` : "", `leave ${leaveByFor(card).toLowerCase() === "now" ? "now" : `at ${leaveByFor(card)}`}`].filter(Boolean).map((part) => esc(part.replace(/ (?=[AP]M$)/, "\u00a0"))).join(", ")}</p>
        ${traffic ? `<p class="route-sub${Number(delta) > 2 ? " warn" : ""}">${esc(traffic)}</p>` : ""}
        ${canOpen ? `<button class="btn primary" type="button" data-action="open-maps" data-query="${esc(card.destination)}" data-lat="${esc(card.dest_lat)}" data-lon="${esc(card.dest_lon)}" data-mode="${{ walking: "w", cycling: "b" }[card.mode] || "d"}">Open in Maps</button>` : ""}
        ${card.map_svg ? `<div class="route-map">${decorateMapSvg(card.map_svg)}</div>` : ""}
        <ol class="rows">${steps.map((s) => `<li class="row"><span class="row-main"><strong>${esc(s.instruction || "Continue")}</strong></span>${s.distance ? `<span class="row-end">${esc(s.distance)}</span>` : ""}</li>`).join("")}</ol>
      </div>`,
    };
  }

  // ---------------------------------------------------------------- recipe
  function recipeButton(action, label, kind) {
    return `<button class="btn ${kind || ""}" type="button" data-tool="recipes" data-args='{"action":"${action}"}'>${label}</button>`;
  }

  function renderRecipe(card) {
    if (!card || !card.steps || !card.steps.length) {
      if (card && card.not_found) return { title: "Recipe", html: stateCard({ asleep: true, title: `No recipe for ${card.title}`, message: "Try another name for it" }) };
      return stateMeta("recipe", "empty");
    }
    const number = card.step_number || (card.step_index || 0) + 1;
    const count = card.step_count || card.steps.length;
    const step = String(card.step_text || "");
    const timer = (card.inline_timers || [])[0];
    const secs = timer ? timer.seconds || timer.duration_seconds || 0 : 0;
    const timerHtml = !timer
      ? ""
      : timer.started && timer.id
        ? `<span class="btn plain">Timer running, ${esc(timerLabel(secs, timer.text))}</span>`
        : `<button class="btn" type="button" ${timerArgs({ action: "set_timer", duration_seconds: secs, label: card.title || "Recipe" })}>Start ${esc(timerLabel(secs, timer.text))}</button>`;
    return {
      title: card.title || "Recipe",
      html: `<div class="recipe">
        <section class="recipe-step">
          <div class="recipe-count">Step ${number} of ${count}</div>
          <p class="recipe-text" data-len="${step.length > 220 ? "long" : step.length > 110 ? "mid" : "short"}">${esc(step)}</p>
          <div class="actions">
            ${recipeButton("next", card.complete ? "Done" : "Next", "primary")}
            ${number > 1 ? recipeButton("back", "Back") : ""}
            ${timerHtml}
            ${recipeButton("cancel", "End", "plain")}
          </div>
        </section>
        <aside class="recipe-needs">
          <div class="label">${card.servings ? `For ${esc(card.servings)}` : "Ingredients"}</div>
          <ul>${(card.ingredients || []).map((x) => `<li>${ingredientHtml(x)}</li>`).join("")}</ul>
        </aside>
      </div>`,
    };
  }

  // ----------------------------------------------------------------- music
  // Whether the lyrics are open survives the card being redrawn for the next track.
  let musicLyricsOpen = false;
  const lyricsCache = {};

  function lyricsKey(card) {
    return [card.title, card.artist, card.album, Math.round(Number(card.duration_seconds) || 0)].join("|");
  }

  function musicButton(action, label, paths, main) {
    return `<button class="btn round${main ? " primary main" : ""}" type="button" aria-label="${label}" data-tool="music" data-args='{"action":"${action}"}'><svg class="glyph" viewBox="0 0 24 24" aria-hidden="true">${paths}</svg></button>`;
  }

  function renderMusic(card) {
    const spotify = !!card && card.provider === "spotify";
    if (!card || card.online === false) {
      return { title: "Music", html: stateCard({ asleep: true, title: `${spotify ? "Spotify" : "Jellyfin"} is not answering`, message: (card && card.error) || "" }) };
    }
    const found = card.search_results || [];
    if (found.length || card.search_query) {
      if (!found.length) return { title: "Music", html: stateCard({ asleep: true, title: `Nothing called ${card.search_query}` }) };
      return {
        title: card.search_query || "Music",
        html: `<div class="rows">${found
          .slice(0, 8)
          .map((r) => `<button class="row" type="button" data-tool="music" data-args='${esc(
            JSON.stringify({ action: "play", query: `${r.title} ${r.artist || ""}`.trim(), item_id: r.id, ...(spotify ? { provider: "spotify", uri: r.uri || "" } : {}) })
          )}'><span class="row-main"><strong>${esc(r.title)}</strong><span>${esc(r.artist || r.type || "")}</span></span></button>`)
          .join("")}</div>`,
      };
    }
    if (!card.title || (!card.playing && card.title === "Nothing playing")) {
      return {
        title: "Music",
        html: stateCard({
          title: EMPTY_COPY.music[0], message: EMPTY_COPY.music[1],
          actions: `<div class="actions"><button class="btn" type="button" data-tool="music" data-args='{"action":"play","query":"play some music"}'>Play something</button><button class="btn" type="button" data-action="open-card" data-card="sounds">Sleep sounds</button></div>`,
        }),
      };
    }
    const duration = Number(card.duration_seconds) || 0;
    const position = Number(card.position_seconds) || 0;
    const playing = !!card.playing && !card.paused;
    if (typeof card.show_lyrics === "boolean") musicLyricsOpen = card.show_lyrics;
    const args = { title: card.title || "", artist: card.artist || "", album: card.album || "", duration: Math.round(duration), item_id: spotify ? "" : card.item_id || "" };
    const next = (card.queue || []).find((q) => String(q.title || "").toLowerCase() !== String(card.title || "").toLowerCase());
    return {
      title: playing ? "Now playing" : "Paused",
      html: `<div class="music${musicLyricsOpen ? " lyrics-open" : ""}">
        <div class="sleeve">${icon('<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>')}${card.art_url ? `<img src="${esc(card.art_url)}" alt="" onerror="this.remove()" />` : ""}</div>
        <div class="song">
          <strong class="song-title">${esc(card.title)}</strong>
          <span class="song-artist">${esc(card.artist || "")}</span>
          <div class="song-time" data-music-position="${position}" data-music-duration="${duration}" data-music-updated="${card.updated || Date.now() / 1000}" data-music-playing="${playing ? 1 : 0}">
            <div class="bar"><i data-music-bar style="transform:scaleX(${duration > 0 ? Math.min(1, position / duration).toFixed(4) : 0})"></i></div>
            <span data-music-current>${fmtMusicTime(position)}</span><span>${duration ? fmtMusicTime(duration) : ""}</span>
          </div>
          <div class="actions">
            ${musicButton("previous", "Previous", '<path d="M7 5v14M19 5.5v13L9.5 12Z"/>')}
            ${playing ? musicButton("pause", "Pause", '<path d="M8 5v14M16 5v14"/>', true) : musicButton("unpause", "Play", '<path d="M8 5l11 7-11 7Z"/>', true)}
            ${musicButton("next", "Next", '<path d="M17 5v14M5 5.5v13L14.5 12Z"/>')}
            <button class="btn plain" type="button" data-card-toggle="music-lyrics">${musicLyricsOpen ? "Hide lyrics" : "Lyrics"}</button>
          </div>
          ${next ? `<div class="song-next">Next, ${esc(next.title)}${next.artist ? ` by ${esc(next.artist)}` : ""}</div>` : ""}
        </div>
        <div class="lyrics" data-lyrics-key="${esc(lyricsKey(card))}" data-lyrics-args='${esc(JSON.stringify(args))}'><div class="lyrics-scroll" data-lyrics-body></div></div>
      </div>`,
    };
  }

  // ----------------------------------------------------------------- lists
  function listRow(tool, item, name, end) {
    return `<button class="row check${item.done || item.completed ? " done" : ""}" type="button" aria-label="Check off ${esc(name)}" data-tool="lists" data-args='${esc(JSON.stringify(tool))}'>
      <span class="box">${icon('<path d="M5 12.5l4.5 4.5L19 7.5"/>')}</span>
      <span class="row-main"><strong>${esc(name)}</strong></span>
      ${end ? `<span class="row-end">${esc(end)}</span>` : ""}
    </button>`;
  }

  function reminderRow(r) {
    return listRow({ action: r.completed ? "uncomplete_reminder" : "complete_reminder", item_id: r.id }, r, r.title, r.due);
  }

  function renderLists(card) {
    const groceries = (card && card.groceries) || [];
    const rem = (card && card.reminders) || {};
    const reminders = [...(rem.today || []), ...(rem.upcoming || [])];
    const named = (card && card.named) || [];
    if (!groceries.length && !reminders.length && !named.length) return stateMeta("lists", "empty");
    const open = groceries.filter((g) => !g.done);
    const rowsOf = (items) =>
      [...items.filter((g) => !g.done), ...items.filter((g) => g.done)]
        .map((g) => listRow({ action: g.done ? "uncheck_grocery" : "check_grocery", item_id: g.id }, g, g.name, g.qty)).join("");
    const shopping = rowsOf(groceries);
    if (named.length) return renderNamedLists(card, named, rowsOf, reminders);
    const counted = (title, n) => (n > 4 ? `${title}, ${n}` : title); // more than fits: say how many before scrolling
    const column = (title, rows) => (rows ? `<section><h3>${title}</h3><div class="rows">${rows}</div></section>` : "");
    const both = groceries.length && reminders.length;
    return {
      title: both ? "Lists" : groceries.length ? "Shopping" : "Reminders",
      html: `<div class="columns${both ? "" : " single"}">${column(both ? counted("Shopping", open.length) : "", shopping)}${column(both ? counted("Reminders", reminders.length) : "", reminders.map(reminderRow).join(""))}</div>`,
    };
  }

  // The open tab is on screen even when the row of tabs is wider than the display.
  function showTab(root) {
    const tab = root.querySelector(".tabs .active");
    if (tab) tab.parentElement.scrollLeft = tab.offsetLeft - 60;
  }

  // More than groceries and reminders: one tab for each, and one list on screen at a time.
  function renderNamedLists(card, named, rowsOf, reminders) {
    const lists = [{ name: "", title: "Shopping", items: card.groceries || [] }, ...named.map((l) => ({ ...l, title: capital(l.name) }))];
    const open = lists.some((l) => l.name === card.focus) ? card.focus : "";
    const count = (n) => (n ? `<span>${n}</span>` : "");
    const tab = (name, title, n) =>
      `<button class="btn${name === open ? " active" : ""}" type="button" data-card-toggle="list-tab" data-list="${esc(name)}">${esc(title)}${count(n)}</button>`;
    const pane = (l) => {
      const args = (action) => `data-tool="lists" data-args='${esc(JSON.stringify({ action, list: l.name }))}'`;
      const buttons = [
        l.items.some((g) => g.done) ? `<button class="btn plain" type="button" ${args("clear_completed_groceries")}>Remove finished</button>` : "",
        l.name ? `<button class="btn plain" type="button" data-confirm="Tap again to delete" ${args("delete_list")}><span class="dev-state">Delete list</span></button>` : "",
      ].join("");
      return `<section class="list-pane${l.name === open ? " active" : ""}" data-list="${esc(l.name)}">
        <div class="columns single"><div class="rows">${rowsOf(l.items)}</div></div>
        ${l.items.length ? "" : `<p class="list-none">Nothing here yet. Say \u201Cadd something to my ${esc(l.name || "shopping")} list\u201D</p>`}
        ${buttons ? `<div class="actions">${buttons}</div>` : ""}
      </section>`;
    };
    const left = (items) => items.filter((g) => !g.done).length;
    return {
      title: "Lists",
      html: `<div class="lists"><div class="tabs">${tab("", "Shopping", left(lists[0].items))}${reminders.length ? tab("#reminders", "Reminders", reminders.length) : ""}${lists.slice(1).map((l) => tab(l.name, l.title, left(l.items))).join("")}</div>
        ${lists.map(pane).join("")}
        ${reminders.length ? `<section class="list-pane" data-list="#reminders"><div class="columns single"><div class="rows">${reminders.map(reminderRow).join("")}</div></div></section>` : ""}</div>`,
    };
  }

  // ------------------------------------------------------------------ home
  // A stray touch on these does no harm. Everything else (PCs, plugs, locks, garage doors) takes a second tap.
  const CASUAL_DOMAINS = new Set(["light", "fan", "scene"]);
  let openDevice = ""; // the light or thermostat being adjusted, kept while the card redraws after each change

  function adjustable(d) {
    if (d.domain === "climate") return d.state !== "off" && hasNum(d.temperature);
    return d.domain === "light" && (hasNum(d.brightness) || (d.supported_color_modes || []).some((m) => !["onoff", "unknown"].includes(m)));
  }

  function devicePanel(d, on) {
    const args = (command, value) => `data-tool="home" data-args='${esc(JSON.stringify({ action: "control", entity_id: d.entity_id, query: d.name, command, value }))}'`;
    const climate = d.domain === "climate";
    const degrees = Math.round(Number(d.temperature));
    const level = on ? Math.max(1, Math.round(((Number(d.brightness) || 255) / 255) * 100)) : 0;
    const step = (by, label, path) =>
      `<button class="btn round" type="button" aria-label="${label}" ${args("set", degrees + by)}><svg class="glyph" viewBox="0 0 24 24" aria-hidden="true">${path}</svg></button>`;
    return `<section class="device-panel${openDevice === d.entity_id ? " active" : ""}" data-panel="${esc(d.entity_id)}">
      <strong>${esc(d.name || d.entity_id)}</strong>
      ${climate
        ? `<div class="panel-set">${step(-1, "Cooler", '<path d="M6 12h12"/>')}<span class="panel-value">${degrees}\u00B0</span>${step(1, "Warmer", '<path d="M6 12h12M12 6v12"/>')}</div>`
        : `<span class="panel-value" data-live="%">${on ? `${level}%` : "Off"}</span>
      <input type="range" min="1" max="100" value="${level}" aria-label="Brightness" ${args("set")} />`}
      <div class="actions">
        ${climate ? "" : `<button class="btn" type="button" ${args(on ? "off" : "on")}>Turn ${on ? "off" : "on"}</button>`}
        <button class="btn plain" type="button" data-card-toggle="device" data-entity="">All devices</button>
      </div>
    </section>`;
  }

  function deviceState(d) {
    const s = String(d.state || "off").toLowerCase();
    if (d.domain === "climate") return s === "off" ? "Off" : hasNum(d.temperature) ? `${Math.round(Number(d.temperature))}\u00B0` : "On";
    if (s === "on" && hasNum(d.brightness) && Number(d.brightness) > 0 && Number(d.brightness) < 250) return `${Math.round((Number(d.brightness) / 255) * 100)}%`;
    return s.charAt(0).toUpperCase() + s.slice(1);
  }

  function renderHome(card) {
    const ha = (card && card.ha) || {};
    const devices = ((card && card.devices) || []).slice(0, 12);
    if (!devices.length) {
      if (ha.configured && ha.online === false) return { title: "Home", html: stateCard({ asleep: true, title: "Home Assistant is not answering", actions: retryButton("home") }) };
      return stateMeta("home", "empty");
    }
    const isOn = (d) => (d.domain === "climate" ? d.state !== "off" : d.state === "on");
    const lit = devices.filter((d) => d.domain === "light" && d.state === "on").length;
    if (!devices.some((d) => d.entity_id === openDevice && adjustable(d))) openDevice = "";
    const allOff = `<button class="device-tile" type="button" data-tool="home" data-args='{"action":"control","query":"all the lights","command":"off"}'><strong>All the lights</strong><span class="dev-state">Turn off</span></button>`;
    return {
      title: devices.some((d) => d.domain === "light") ? (lit ? `${lit} light${lit === 1 ? "" : "s"} on` : "All lights off") : "Home",
      html: `<div class="devices${openDevice ? "" : " active"}" data-panel="">${lit > 1 ? allOff : ""}${devices
        .map((d) => {
          const on = isOn(d);
          const adjust = adjustable(d)
            ? `<button class="adjust" type="button" aria-label="Adjust ${esc(d.name)}" data-card-toggle="device" data-entity="${esc(d.entity_id)}">${icon('<path d="M4 8h9M19 8h1M4 16h1M11 16h9"/><circle cx="16" cy="8" r="2.6"/><circle cx="8" cy="16" r="2.6"/>')}</button>`
            : "";
          return `<div class="device"><button class="device-tile${on ? " on" : ""}" type="button"${CASUAL_DOMAINS.has(d.domain) ? "" : ` data-confirm="Tap again to turn ${on ? "off" : "on"}"`} data-tool="home" data-args='${esc(
            JSON.stringify({ action: "control", entity_id: d.entity_id, query: d.name, command: "toggle" })
          )}'><strong>${esc(d.name || d.entity_id)}</strong><span class="dev-state">${esc(deviceState(d))}</span></button>${adjust}</div>`;
        })
        .join("")}</div>${devices.filter(adjustable).map((d) => devicePanel(d, isOn(d))).join("")}`,
    };
  }

  function renderDevices(card) {
    if (card && card.error) return stateMeta("devices", "error", { message: card.error });
    const items = (card && card.items) || [];
    if (!items.length) return stateMeta("devices", "empty");
    const total = hasNum(card.total) ? Number(card.total) : items.length;
    return {
      title: card.title || `${total} device${total === 1 ? "" : "s"}`,
      html: `<div class="rows">${items
        .map((d) => `<div class="row"><span class="row-main"><strong>${esc(d.name || d.entity_id)}</strong><span>${esc(d.area || "")}</span></span><span class="row-end">${esc(deviceState(d))}</span></div>`)
        .join("")}</div>`,
    };
  }

  // -------------------------------------------------------------- readings
  // Machines and meters are tables: the same columns down the page, so the odd one out is easy to see.
  function percent(v) {
    return hasNum(v) ? `<td class="${Number(v) >= 85 ? "hot" : ""}">${Math.round(Number(v))}%</td>` : "<td></td>";
  }

  function renderServers(card) {
    const servers = (card && card.servers) || [];
    if (!servers.length) return stateMeta("servers", "empty");
    const down = servers.filter((s) => !s.online);
    const rows = servers.map((s) => {
      const name = `<th scope="row"><i class="dot${s.online ? "" : " down"}"></i>${esc(s.name)}</th>`;
      if (!s.online) return `<tr>${name}<td class="hot" colspan="3">Not answering</td></tr>`;
      if (!hasNum(s.cpu)) return `<tr>${name}<td class="quiet" colspan="3">Up, no readings</td></tr>`;
      const gpu = s.gpu || {};
      return `<tr>${name}${percent(s.cpu)}${percent(s.ram)}${percent(gpu.utilization_pct)}</tr>`;
    });
    return {
      title: down.length ? `${down.length} server${down.length === 1 ? "" : "s"} down` : "All servers up",
      html: `<table class="readings"><thead><tr><th></th><th>Processor</th><th>Memory</th><th>Graphics</th></tr></thead><tbody>${rows.join("")}</tbody></table>`,
    };
  }

  // Refreshed every two seconds by app.js while it is on screen.
  function renderGpu(card) {
    if (card && card.error) return stateMeta("gpu", "error", { message: card.error });
    if (!card || !hasNum(card.utilization_pct)) return stateMeta("gpu", "empty");
    const used = Number(card.memory_used_mib) || 0;
    const total = Math.max(1, Number(card.memory_total_mib) || 1);
    const gauge = (label, pct, value) =>
      `<div class="gauge"><div class="gauge-text"><strong>${esc(label)}</strong><span>${esc(value)}</span></div><div class="gauge-bar"><i style="width:${Math.max(0, Math.min(100, Math.round(pct)))}%"></i></div></div>`;
    return {
      title: `${card.name || "Server"} graphics`,
      html: `<div class="gauges">${gauge("Load", Number(card.utilization_pct), `${Math.round(Number(card.utilization_pct))}%`)}${gauge(
        "Memory", (used / total) * 100, `${(used / 1024).toFixed(1)} of ${(total / 1024).toFixed(1)} GB`
      )}${gauge("Temperature", Number(card.temperature_c), `${Math.round(Number(card.temperature_c))}\u00B0C`)}</div>`,
    };
  }

  function renderEnergy(card) {
    const metrics = (card && card.metrics) || [];
    if (!metrics.length) return stateMeta("energy", "empty");
    return {
      title: "Readings",
      html: `<div class="rows">${metrics
        .map((x) => `<div class="row"><span class="row-main"><strong>${esc(x.label || "")}</strong><span>${esc(x.sub || "")}</span></span><span class="row-end">${esc(x.value ?? "")}${x.unit ? ` ${esc(x.unit)}` : ""}</span></div>`)
        .join("")}</div>`,
    };
  }

  // A message that has to be seen: missed alarms, a leak, a door left open.
  function renderNotice(card) {
    return { title: (card && card.title) || "Notice", html: `<p class="answer">${esc((card && (card.message || card.subtitle)) || "")}</p>` };
  }

  // ---------------------------------------------------------------- camera
  function renderCamera(card) {
    const c = card || {};
    const url = c.data_url || c.image_url || "";
    const retake = `<button class="btn" type="button" data-action="look">${url ? "Take another" : "Take a picture"}</button>`;
    if (url) {
      const at = c.ts ? fmtClock(Number(c.ts)) : "";
      return { title: at ? `The room at ${at}` : "The room", html: `<div class="photo"><img src="${esc(url)}" alt="The room" /><div class="photo-side"><p>This picture stays on the display and is not saved</p>${retake}</div></div>` };
    }
    if (c.capturing) return { title: "The room", html: `<div class="state"><span class="pair busy" aria-hidden="true"><i></i><i></i></span><strong>Looking</strong></div>` };
    if (c.shutter_closed ?? c.shutterClosed) return { title: "The room", html: stateCard({ asleep: true, title: "The camera shutter is closed", message: "Slide it open on top of the display", actions: retake }) };
    if (c.error) return { title: "The room", html: stateCard({ asleep: true, title: "No picture", message: c.error, actions: retake }) };
    return { title: "The room", html: stateCard({ title: EMPTY_COPY.camera[0], message: EMPTY_COPY.camera[1], actions: retake }) };
  }

  // ---------------------------------------------------------------- sports
  function teamOf(card, side) {
    const raw = card[`${side}_team`] ?? card[side];
    const team = raw && typeof raw === "object" ? raw : { name: raw };
    const name = team.name || team.team || team.display_name || (side === "home" ? "Home" : "Away");
    return {
      name,
      short: team.abbreviation || team.abbr || team.short_name || initialsFor(name),
      color: /^#[0-9a-f]{3,8}$/i.test(team.color || team.primary_color || "") ? team.color || team.primary_color : "var(--text-3)",
      score: card[`${side}_score`] ?? team.score ?? 0,
    };
  }

  function renderSports(card) {
    if (!card || card.empty) return stateMeta("sports", "empty");
    if (card.online === false) return stateMeta("sports", "error", { message: card.error || "Scores need the internet" });
    const away = teamOf(card, "away");
    const home = teamOf(card, "home");
    const over = !!(card.complete || card.game_complete || /^final$/i.test(card.status || ""));
    const period = card.period ?? card.quarter ?? card.q ?? "";
    const clock = card.clock || card.game_clock || card.time_remaining || "";
    const status = over ? "Final" : [typeof period === "number" ? `Q${period}` : period, clock].filter(Boolean).join(", ") || card.status_detail || card.status || "Live";
    const drive = card.drive && typeof card.drive === "object" ? card.drive : {};
    const ball = String(card.possession || drive.possession || "").toLowerCase();
    const play = !over && (drive.description || drive.play || card.play || card.drive_description);
    const who = play ? drive.team || (ball.includes("away") ? away.short : ball.includes("home") ? home.short : "") : "";
    const chance = over ? null : homeWinChance(card);
    const side = (t, other) => `<div class="team${Number(t.score) >= Number(other.score) ? " ahead" : ""}"><i style="background:${esc(t.color)}"></i><span>${esc(t.name)}</span><strong>${esc(t.score)}</strong></div>`;
    return {
      title: [String(card.league || card.sport || "").toUpperCase(), status].filter(Boolean).join(", "),
      html: `<div class="game">
        ${side(away, home)}${side(home, away)}
        ${play ? `<p class="game-note">${who ? `${esc(who)} ball, ` : ""}${esc(play)}</p>` : ""}
        ${chance == null ? "" : `<p class="game-note">${esc(chance >= 0.5 ? home.name : away.name)} ${Math.round((chance >= 0.5 ? chance : 1 - chance) * 100)}% to win</p>`}
      </div>`,
    };
  }

  // -------------------------------------------------------------- the day
  function renderBriefing(card) {
    const c = card || {};
    const w = c.weather || {};
    const rem = (c.lists && c.lists.reminders) || {};
    const timers = (c.timers && c.timers.timers) || [];
    const alarms = (c.timers && c.timers.alarms) || [];
    if (c.error) return stateMeta("briefing", "error", { message: c.error });
    const plain = (name, end, attrs) => `<div class="row" ${attrs || ""}><span class="row-main"><strong>${esc(name)}</strong></span><span class="row-end"${attrs ? " data-countdown" : ""}>${esc(end || "")}</span></div>`;
    const rows = [
      ...(rem.today || []).map(reminderRow),
      ...timers.slice(0, 1).map((t) => plain(named(t.label, "Timer"), fmtDuration(remainingOf(t)), liveAttrs(t))),
      ...alarms.slice(0, 1).map((t) => plain(named(t.label, "Alarm"), shortHour(fmtClock(t.fire_at)))),
      ...(rem.upcoming || []).slice(0, 2).map(reminderRow),
    ];
    if (!hasNum(w.temperature) && !rows.length) return stateMeta("briefing", "empty");
    return {
      title: c.date || c.greeting || "Today",
      html: `<div class="day">
        ${hasNum(w.temperature) ? `<section class="day-sky">
          <div><span class="wx-temp">${Math.round(Number(w.temperature))}\u00B0</span>${weatherIcon(w.icon, w.is_day === false)}</div>
          <strong>${esc(w.condition || "")}</strong>
          ${hasNum(w.high) && hasNum(w.low) ? `<span>High ${Math.round(Number(w.high))}\u00B0, low ${Math.round(Number(w.low))}\u00B0</span>` : ""}
        </section>` : ""}
        <section><h3>Today</h3>${rows.length ? `<div class="rows">${rows.join("")}</div>` : `<p class="day-free">Nothing due</p>`}</section>
      </div>`,
    };
  }

  function renderSearch(card) {
    if (!card || !card.answer) return stateMeta("search", "empty");
    const answer = String(card.answer);
    const sources = (card.sources || []).slice(0, 2).map((s) => s.name || "a web page").join(" and ");
    const more = answer.length > 150 ? [] : (card.bullets || []).slice(0, 2);
    return {
      title: sources ? `From ${sources}` : "Answer",
      html: `<div class="found">
        <p class="answer" data-len="${answer.length > 260 ? "long" : answer.length > 120 ? "mid" : "short"}">${esc(answer)}</p>
        ${more.map((b) => `<p class="answer-more">${esc(b)}</p>`).join("")}
      </div>`,
    };
  }

  // -------------------------------------------------------------- calendar
  const CAL_COLOURS = ["var(--accent)", "#F2B84B", "#86C594", "#EB7466", "#C4A7E0", "#CFCAC1"];
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

  // Times in the card are ISO strings already in the household timezone; read them as text so the viewing device's
  // own timezone never shifts them.
  function calClock(iso) {
    const m = /T(\d{2}):(\d{2})/.exec(String(iso || ""));
    if (!m) return "";
    const h = Number(m[1]);
    return `${h % 12 || 12}${m[2] === "00" ? "" : `:${m[2]}`} ${h < 12 ? "AM" : "PM"}`;
  }

  function calDate(isoDate) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(isoDate || ""));
    return m ? `${MONTHS[Number(m[2]) - 1] || ""} ${Number(m[3])}` : "";
  }

  function renderCalendar(card) {
    if (card && card.error) return stateMeta("calendar", "error", { message: card.error });
    const days = (card && card.days) || [];
    if (!days.length) return stateMeta("calendar", "empty");
    const names = card.calendars || [];
    const event = (ev, day) => {
      const allDay = ev.all_day || String(ev.start || "").slice(0, 10) !== day.date;
      const colour = CAL_COLOURS[Math.max(0, names.indexOf(ev.calendar)) % CAL_COLOURS.length];
      const place = [ev.location, names.length > 1 ? ev.calendar : ""].filter(Boolean).join(", ");
      const where = esc(place.charAt(0).toUpperCase() + place.slice(1));
      return `<li class="row event${ev.past ? " past" : ""}"><span class="event-time">${allDay ? "All day" : esc(calClock(ev.start))}</span><i class="dot" style="background:${colour}"></i><span class="row-main"><strong>${esc(ev.title || "Event")}</strong>${where ? `<span>${where}</span>` : ""}</span></li>`;
    };
    const missing = (card.unavailable || []).length ? `<p class="quiet">Could not reach ${card.unavailable.map(esc).join(", ")}</p>` : "";
    return {
      title: card.title || "Calendar",
      html: `<div class="agenda">${missing}${days
        .map((day) => `${days.length > 1 ? `<h3>${esc(day.label)} <span>${esc(calDate(day.date))}</span></h3>` : ""}${
          (day.events || []).length ? `<ul class="rows">${day.events.map((ev) => event(ev, day)).join("")}</ul>` : `<p class="quiet">Nothing on</p>`
        }${day.more ? `<p class="quiet">${esc(day.more)} more</p>` : ""}`)
        .join("")}</div>`,
    };
  }

  // --------------------------------------------------------------- sleep sounds
  const SOUND_ICONS = {
    rain: '<path d="M7 15a4 4 0 0 1 .5-8 5 5 0 0 1 9.6 1.2A3.4 3.4 0 0 1 17 15"/><path d="M8.5 18l-.8 2M12.5 17l-1.2 3.4M16.3 18l-.8 2"/>',
    storm: '<path d="M7 14.5a4 4 0 0 1 .5-8 5 5 0 0 1 9.6 1.2 3.4 3.4 0 0 1-.1 6.8"/><path d="M12.8 11.5L10 16h3.4l-1.6 4.5"/>',
    ocean: '<path d="M3 9c2-2.4 4-2.4 6 0s4 2.4 6 0 4-2.4 6 0M3 15c2-2.4 4-2.4 6 0s4 2.4 6 0 4-2.4 6 0"/>',
    stream: '<path d="M7 3.5c-3 4 5 5 2 9s4 4.5 1.5 8M15 3.500c-3 4 5 5 2 9s4 4.5 1.5 8"/>',
    wind: '<path d="M3 9h10.500a2.6 2.6 0 1 0-2.5-3.400M3 13h15a2.6 2.6 0 1 1-2.5 3.400M3 17h7.500a2 2 0 1 1-1.9 2.6"/>',
    fire: '<path d="M12 3c.6 3.6 5.5 5.6 5.5 10.500a5.5 5.5 0 0 1-11 0c0-2.2 1.2-3.6 2.3-4.7.2 1.5.8 2.3 1.7 2.700C10.2 8.5 10.5 5.5 12 3Z"/>',
    fan: '<circle cx="12" cy="12" r="1.8"/><path d="M12 10.200C10 7 10.5 3.5 13.5 3.500S16 8 13.6 11.200M13.6 12.900c3.7.1 6.4 2.3 4.9 4.900s-5.2 1-6.2-2.700M10.4 12.900c-1.8 3.3-5 4.5-6.5 1.900s2-4.9 5.7-3.9"/>',
    white: '<path d="M4 10v4M7.2 7v10M10.4 9v6M13.6 5v14M16.8 8.500v7M20 10.500v3"/>',
    pink: '<path d="M4 6v12M7.2 7.500v9M10.4 8.500v7M13.6 9.500v5M16.8 10.300v3.400M20 11v2"/>',
    brown: '<path d="M4 4v16M7.2 7v10M10.4 9.300v5.400M13.6 10.600v2.800M16.8 11.300v1.400M20 11.700v.6"/>',
  };

  function renderSounds(card) {
    const sounds = (card && card.sounds) || [];
    if (!sounds.length) return stateMeta("sounds", "empty");
    const args = (a) => `data-tool="sounds" data-args='${esc(JSON.stringify(a))}'`;
    const on = card.playing ? card.current : "";
    const later = (minutes, label) => `<button class="btn" type="button" ${args({ action: "sleep_timer", minutes })}>${label}</button>`;
    return {
      title: on ? `${card.title}${card.paused ? ", paused" : ""}` : "Sleep sounds",
      html: `<div class="sounds"><div class="sound-grid">${sounds
        .map((s) => `<button class="sound${s.id === on ? " active" : ""}" type="button" aria-pressed="${s.id === on}" ${args(s.id === on ? { action: "stop" } : { action: "play", sound: s.id })}>${icon(SOUND_ICONS[s.id] || SOUND_ICONS.white)}<span>${esc(s.name)}</span></button>`)
        .join("")}</div>
        <div class="actions">${on
          ? `<button class="btn primary" type="button" ${args({ action: "stop" })}>Stop</button><span class="sound-until">${card.stops_at ? `Until ${esc(fmtClock(card.stops_at))}` : "Plays on"}</span>${later(30, "30 min")}${later(60, "1 hour")}${card.stops_at ? later(0, "All night") : later(480, "8 hours")}`
          : `<span class="sound-until">Plays until you stop it</span>`}</div></div>`,
    };
  }

  // ----------------------------------------------------------------------- news
  function ago(seconds) {
    if (!hasNum(seconds)) return "";
    const minutes = Math.max(0, Math.round((Date.now() / 1000 - Number(seconds)) / 60));
    if (minutes < 60) return `${Math.max(1, minutes)} min ago`;
    if (minutes < 1440) return `${Math.round(minutes / 60)} h ago`;
    const days = Math.round(minutes / 1440);
    return days === 1 ? "Yesterday" : `${days} days ago`;
  }

  function renderNews(card) {
    const stories = (card && card.stories) || [];
    if (!stories.length) return stateMeta("news", "empty");
    const args = (a) => `data-tool="news" data-args='${esc(JSON.stringify(a))}'`;
    const story = hasNum(card.reading) ? stories[card.reading] : null;
    if (story) {
      const next = Number(card.reading) + 1;
      return {
        title: [card.source, ago(story.published)].filter(Boolean).join(", "),
        html: `<article class="story"><p class="answer" data-len="mid">${esc(story.title)}</p><p class="answer-more">${esc(story.summary || "That is all the feed says about it.")}</p>
          <div class="actions">${next < stories.length ? `<button class="btn" type="button" ${args({ action: "read", number: next + 1 })}>Next story</button>` : ""}<button class="btn plain" type="button" ${args({ action: "headlines", topic: card.topic })}>All headlines</button></div></article>`,
      };
    }
    return {
      title: card.source || "News",
      html: `<div class="tabs">${(card.topics || []).map((t) => `<button class="btn${t === card.topic ? " active" : ""}" type="button" ${args({ action: "headlines", topic: t })}>${esc(t === "ai" ? "AI" : capital(t))}</button>`).join("")}</div>
        <div class="rows headlines">${stories
          .map((s, i) => `<button class="row" type="button" ${args({ action: "read", number: i + 1 })}><span class="row-main"><strong>${esc(s.title)}</strong></span><span class="row-end">${esc(ago(s.published))}</span></button>`)
          .join("")}</div>`,
    };
  }

  // ------------------------------------------------------------ stopwatch, chance
  function renderStopwatch(card) {
    if (!card) return stateMeta("stopwatch", "empty");
    const button = (action, label, kind) => `<button class="btn${kind || ""}" type="button" data-tool="stopwatch" data-args='{"action":"${action}"}'>${label}</button>`;
    const laps = card.laps || [];
    const fresh = !card.running && !Number(card.elapsed);
    return {
      title: "Stopwatch",
      html: `<div class="timers${laps.length ? "" : " alone"}"><section class="timer-hero">
          <div class="timer-name">${card.running ? "Running" : fresh ? "Ready" : "Stopped"}</div>
          <div class="timer-hero-time${Number(card.elapsed) >= 3600 ? " hours" : ""}" data-since="${card.running ? Number(card.since) || "" : ""}">${fmtDuration(Number(card.elapsed) || 0)}</div>
          <div class="actions">${button(card.running ? "stop" : "start", card.running ? "Stop" : fresh ? "Start" : "Carry on", " primary")}${card.running ? button("lap", "Lap") : ""}${fresh ? "" : button("reset", "Reset", " plain")}</div>
        </section>${laps.length ? `<section class="rows">${laps.map((s, i) => `<div class="row"><span class="row-main"><strong>Lap ${i + 1}</strong></span><span class="row-end">${fmtDuration(s)}</span></div>`).reverse().join("")}</section>` : ""}</div>`,
    };
  }

  const PIPS = { 1: [4], 2: [2, 6], 3: [2, 4, 6], 4: [0, 2, 6, 8], 5: [0, 2, 4, 6, 8], 6: [0, 2, 3, 5, 6, 8] };

  function die(n) {
    return `<svg class="die" viewBox="0 0 24 24" aria-hidden="true"><rect x="1" y="1" width="22" height="22" rx="5"/>${PIPS[n].map((p) => `<circle cx="${6 + (p % 3) * 6}" cy="${6 + Math.floor(p / 3) * 6}" r="2"/>`).join("")}</svg>`;
  }

  function renderChance(card) {
    if (!card || !card.result) return stateMeta("chance", "empty");
    const dice = card.dice || [];
    const drawn = dice.length && Number(card.sides) === 6;
    const label = { coin: "Flip again", dice: "Roll again", number: "Another number", choose: "Pick again" }[card.kind] || "Again";
    const result = capital(card.result);
    return {
      title: { coin: "Coin", dice: dice.length > 1 ? "Dice" : "Die", number: "Random number", choose: "Picked for you" }[card.kind] || "Chance",
      html: `<div class="chance">${drawn ? `<div class="dice">${dice.map(die).join("")}</div>` : `<strong class="chance-result" data-len="${result.length > 12 ? "long" : ""}">${esc(result)}</strong>`}
        ${dice.length > 1 ? `<p>${drawn ? `${esc(card.result)} in all` : dice.map(esc).join(" + ")}</p>` : ""}
        <button class="btn" type="button" data-tool="chance" data-args='${esc(JSON.stringify(card.again || { action: card.kind }))}'>${label}</button></div>`,
    };
  }

  const RENDERERS = {
    sounds: renderSounds,
    news: renderNews,
    stopwatch: renderStopwatch,
    chance: renderChance,
    calendar: renderCalendar,
    weather: renderWeather,
    briefing: renderBriefing,
    search: renderSearch,
    timer: renderTimer,
    timers: renderTimer,
    directions: renderDirections,
    recipe: renderRecipe,
    recipes: renderRecipe,
    music: renderMusic,
    lists: renderLists,
    home: renderHome,
    homelab: renderHome,
    devices: renderDevices,
    energy: renderEnergy,
    servers: renderServers,
    gpu: renderGpu,
    notice: renderNotice,
    camera: renderCamera,
    sports: renderSports,
    sport: renderSports,
  };

  function loading(type) {
    if (canonicalType(type) === "home") openDevice = ""; // opened afresh, so on the whole house
    return { title: titleFor(canonicalType(type)), html: `<div class="state"><span class="pair busy" aria-hidden="true"><i></i><i></i></span></div>` };
  }

  function titleFor(type) {
    const titles = {
      weather: "Weather", briefing: "Today", search: "Search", calendar: "Calendar", timer: "Timers", directions: "Directions",
      recipe: "Recipe", music: "Music", lists: "Lists", home: "Home", devices: "Devices", energy: "Readings", servers: "Servers", gpu: "Graphics",
      camera: "The room", sports: "Sports", notice: "Notice", sounds: "Sleep sounds", news: "News", stopwatch: "Stopwatch", chance: "Chance",
    };
    return titles[type] || "Torva";
  }

  // Dev preview only (app.js reads it behind the ?_state=overflow gate): every card with text and lists far past
  // what the layout expects, so truncation and scrolling can be checked on both orientations.
  function devSample(type) {
    const key = canonicalType(type);
    const now = Date.now() / 1000;
    const word = "Supercalifragilisticexpialidocious";
    const text = "This is an intentionally long line that keeps going well past the width of the screen to test truncation";
    const many = (n, make) => Array.from({ length: n }, (_, i) => make(i + 1));
    const timerRow = (i) => ({ id: `t${i}`, label: `${text} ${i}`, total_seconds: 600, remaining_seconds: 300, fire_at: now + 300 + i * 60 });
    const samples = {
      weather: () => ({
        type: "weather", location: text, temperature: 72, unit: "F", condition: text, high: 80, low: 60, feels_like: 70,
        humidity: 40, wind_mph: 5, precip_chance: 20, icon: "rain",
        hourly: many(8, (i) => ({ time: i === 1 ? "Now" : `${i} PM`, temp: 70 + i, icon: "cloudy", precip: 10 * i })),
      }),
      timer: () => ({ type: "timer", timers: many(6, timerRow), alarms: many(3, (i) => ({ ...timerRow(i), kind: "alarm" })), reminders: [] }),
      directions: () => ({
        type: "directions", destination: text, origin: text, mode: "driving", duration_minutes: 25, duration: "25 min",
        distance: "12 mi", eta: "5:10 PM", steps: many(14, (i) => ({ instruction: `${text} ${i}`, distance: "0.5 mi" })),
      }),
      recipe: () => ({
        type: "recipe", title: text, step_index: 0, step_count: 12, step_number: 1, progress: 0.1, servings: 4,
        steps: [text], step_text: `${text}. ${text}. ${text}. ${text}.`, next_step: text,
        ingredients: many(24, (i) => `${i} cups ${word} ${i}`), inline_timers: many(3, (i) => ({ text: `${i * 10} minutes`, seconds: i * 600 })),
      }),
      music: () => ({
        type: "music", online: true, provider: "jellyfin", title: text, artist: text, album: text, playing: true,
        duration_seconds: 240, position_seconds: 30, updated: now,
        queue: many(10, (i) => ({ id: `q${i}`, title: `${text} ${i}`, artist: text })),
      }),
      lists: () => ({
        type: "lists",
        groceries: many(20, (i) => ({ id: `g${i}`, name: `${text} ${i}`, qty: `${i} x ${word}`, done: i % 3 === 0 })),
        reminders: {
          today: many(8, (i) => ({ id: `a${i}`, title: `${text} ${i}`, due: "today 5pm" })),
          upcoming: many(8, (i) => ({ id: `b${i}`, title: `${text} ${i}`, due: "Friday" })),
          completed: many(8, (i) => ({ id: `c${i}`, title: `${text} ${i}`, completed: true })),
        },
        named: many(7, (i) => ({ name: `${word} ${i}`, items: many(i * 3, (j) => ({ id: `n${i}-${j}`, name: `${text} ${j}`, done: j % 4 === 0 })) })),
      }),
      home: () => ({
        type: "home", ha: { configured: true, online: true },
        devices: many(14, (i) => ({ entity_id: `light.l${i}`, name: `${text} ${i}`, domain: "light", state: i % 2 ? "on" : "off", brightness: 128 })),
        nodes: many(6, (i) => ({ name: `node-${i}`, online: true })),
      }),
      devices: () => ({
        type: "devices", title: text, total: 60,
        items: many(40, (i) => ({ entity_id: `light.d${i}`, name: `${text} ${i}`, domain: "light", area: i % 2 ? text : "Kitchen", state: i % 3 ? "on" : "off" })),
      }),
      servers: () => ({
        type: "servers",
        servers: many(6, (i) => ({ name: `${word} ${i}`, online: i !== 4, cpu: i * 17, ram: 30 + i * 11, gpu: i === 1 ? { utilization_pct: 100, temperature_c: 71 } : null })),
      }),
      gpu: () => ({ type: "gpu", name: word, utilization_pct: 100, memory_used_mib: 12288, memory_total_mib: 12288, temperature_c: 88 }),
      notice: () => ({ type: "notice", title: text, message: `${text}. ${text}.` }),
      sounds: () => ({
        type: "sounds", playing: true, current: "s2", title: text, stops_at: now + 3600, sounds: many(14, (i) => ({ id: `s${i}`, name: `${word} ${i}` })),
      }),
      news: () => ({
        type: "news", source: text, topic: "t1", topics: many(12, (i) => `t${i} topic`),
        stories: many(15, (i) => ({ title: `${text} ${i}. ${text}`, summary: `${text}. ${text}.`, published: now - i * 9000 })),
      }),
      stopwatch: () => ({ type: "stopwatch", running: true, elapsed: 37215, since: now - 37215, laps: many(20, (i) => i * 61) }),
      chance: () => ({ type: "chance", kind: "choose", result: text, again: { action: "coin" } }),
      energy: () => ({
        type: "energy",
        metrics: many(8, (i) => ({ label: `${text} ${i}`, value: String(i), unit: word, sub: text, pct: i * 10 })),
      }),
      camera: () => ({ type: "camera", error: `${text}. ${text}.`, shutter_closed: false }),
      sports: () => ({
        type: "sports", league: word, home_team: { name: text, abbreviation: "HOM" }, away_team: { name: text, abbreviation: "AWY" },
        home_score: 99, away_score: 21, period: 4, clock: "2:00",
      }),
      briefing: () => ({
        type: "briefing", greeting: text, date: word,
        weather: { temperature: 70, unit: "F", condition: text, location: text, high: 80, low: 60 },
        lists: {
          reminders: {
            today: many(10, (i) => ({ id: `r${i}`, title: `${text} ${i}`, due: "5pm" })),
            upcoming: many(5, (i) => ({ id: `u${i}`, title: `${text} ${i}`, due: "Fri" })),
          },
        },
        timers: { timers: [timerRow(1)], alarms: [] },
      }),
      calendar: () => ({
        type: "calendar", title: text, range: "week", total: 63, calendars: [text, "Kids", word, "Work"], unavailable: [text],
        days: many(7, (i) => ({
          label: i === 1 ? "Today" : i === 2 ? "Tomorrow" : `Day ${i}`, date: `2026-03-${String(8 + i).padStart(2, "0")}`,
          more: i === 3 ? 4 : 0,
          events: i === 5 ? [] : many(9, (j) => ({
            title: `${text} ${j}`, all_day: j === 1, calendar: [text, "Kids", word, "Work"][j % 4], location: j % 2 ? word : "",
            start: `2026-03-${String(8 + i).padStart(2, "0")}T${String(7 + j).padStart(2, "0")}:30:00-06:00`,
            end: `2026-03-${String(8 + i).padStart(2, "0")}T${String(8 + j).padStart(2, "0")}:00:00-06:00`, past: i === 1 && j < 3,
          })),
        })),
      }),
      search: () => ({
        type: "search", query: text, title: text, answer: many(6, () => text).join(". "), bullets: many(3, () => text),
        sources: many(3, () => ({ name: text, url: `https://example.com/${word}` })),
      }),
    };
    return (samples[key] || samples.weather)();
  }

  function render(card) {
    ensureCardUiEvents();
    const type = String(card?.type || "").toLowerCase();
    const fn = RENDERERS[type];
    if (!fn) {
      return { title: "Torva", html: stateCard({ asleep: true, title: "I don't know how to show that" }) };
    }
    return fn(card);
  }

  function updateLive(root, now) {
    if (!root) return;
    const nowSec = now / 1000;
    root.querySelectorAll("[data-fire-at]").forEach((el) => {
      const paused = el.getAttribute("data-paused") === "1";
      const fireAt = Number(el.getAttribute("data-fire-at")) || 0;
      const total = Math.max(1, Number(el.getAttribute("data-total")) || 1);
      const rem = paused
        ? Math.max(0, Number(el.getAttribute("data-remaining")) || 0)
        : Math.max(0, fireAt - nowSec);
      const cd = el.querySelector("[data-countdown]");
      if (cd) {
        cd.textContent = fmtDuration(rem);
        cd.classList.toggle("hours", rem >= 3600);
      }
      const bar = el.querySelector("[data-hero-bar]");
      if (bar) bar.style.transform = `scaleX(${Math.max(0, Math.min(1, rem / total)).toFixed(4)})`;
      if (el.classList.contains("timer-hero")) el.classList.toggle("urgent", rem <= 10 && !paused);
    });
    const watch = root.querySelector("[data-since]");
    if (watch && watch.getAttribute("data-since")) {
      const run = Math.max(0, nowSec - Number(watch.getAttribute("data-since")));
      watch.textContent = fmtDuration(run);
      watch.classList.toggle("hours", run >= 3600);
    }
    const musicRow = root.querySelector("[data-music-position]");
    if (musicRow) {
      const base = Number(musicRow.getAttribute("data-music-position")) || 0;
      const duration = Number(musicRow.getAttribute("data-music-duration")) || 0;
      const updated = Number(musicRow.getAttribute("data-music-updated")) || nowSec;
      const playing = musicRow.getAttribute("data-music-playing") === "1";
      let pos = base + (playing ? Math.max(0, nowSec - updated) : 0);
      if (duration > 0) pos = Math.min(duration, pos);
      const bar = musicRow.querySelector("[data-music-bar]");
      const cur = musicRow.querySelector("[data-music-current]");
      if (bar && duration > 0) bar.style.transform = `scaleX(${Math.max(0, Math.min(1, pos / duration)).toFixed(4)})`;
      if (cur) cur.textContent = fmtMusicTime(pos);
      tickLyrics(root, pos);
    }
  }

  // Lyrics are fetched once per track when the panel is open, then the current line is highlighted as it plays.
  function tickLyrics(root, pos) {
    const pane = root.querySelector(".music.lyrics-open .lyrics");
    if (!pane) return;
    const key = pane.getAttribute("data-lyrics-key");
    const body = pane.querySelector("[data-lyrics-body]");
    const entry = lyricsCache[key];
    if (entry === undefined) {
      lyricsCache[key] = { loading: true };
      let args = {};
      try { args = JSON.parse(pane.getAttribute("data-lyrics-args") || "{}"); } catch (err) { /* empty */ }
      const qs = Object.keys(args).filter((k) => args[k] !== "" && args[k] != null)
        .map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(args[k])}`).join("&");
      fetch(`/api/music/lyrics?${qs}`)
        .then((r) => r.json())
        .then((data) => {
          lyricsCache[key] = data;
          if (!data.found) setTimeout(() => { delete lyricsCache[key]; }, 20000); // a miss may just be the network
        })
        .catch(() => {
          lyricsCache[key] = { found: false, error: true };
          setTimeout(() => { delete lyricsCache[key]; }, 20000);
        });
      return;
    }
    if (entry.loading) return;
    if (pane.getAttribute("data-painted") !== key) paintLyrics(pane, body, entry, key);
    const lines = pane._lines;
    if (!lines || !lines.length) return;
    const live = window.TorvaPlayer && typeof window.TorvaPlayer.position === "function" ? window.TorvaPlayer.position() : null;
    const at = (live === null ? pos : live) + 0.3;
    let idx = -1;
    for (let i = 0; i < lines.length; i += 1) {
      if (lines[i].t <= at) idx = i;
      else break;
    }
    if (idx === pane._idx) return;
    pane._idx = idx;
    lines.forEach((l, i) => l.el.classList.toggle("on", i === idx));
    if (idx >= 0) {
      const el = lines[idx].el;
      body.scrollTop = Math.max(0, el.offsetTop - body.clientHeight / 2 + el.offsetHeight / 2);
    }
  }

  function paintLyrics(pane, body, data, key) {
    pane.setAttribute("data-painted", key);
    pane._lines = null;
    pane._idx = -2;
    body.scrollTop = 0;
    if (!data.found) {
      body.innerHTML = `<p class="quiet">${data.error ? "The lyrics did not load" : "No lyrics for this one"}</p>`;
      return;
    }
    if (data.instrumental) {
      body.innerHTML = `<p class="quiet">Instrumental</p>`;
      return;
    }
    if (data.synced && data.synced.length) {
      body.innerHTML = data.synced.map((l) => `<p class="lyric-line${l.text ? "" : " gap"}">${esc(l.text)}</p>`).join("");
      const els = body.querySelectorAll(".lyric-line");
      pane._lines = data.synced.map((l, i) => ({ t: l.t, el: els[i] }));
      return;
    }
    body.innerHTML = String(data.plain || "")
      .split("\n")
      .map((l) => `<p class="lyric-line plain${l.trim() ? "" : " gap"}">${esc(l)}</p>`)
      .join("");
  }

  window.TorvaCards = {
    render,
    loading,
    titleFor,
    updateLive,
    showTab,
    weatherIcon,
    stateMeta,
    devSample,
    formatClock: fmtClock,
    formatDuration: fmtDuration,
    formatMusicTime: fmtMusicTime,
  };
})();
