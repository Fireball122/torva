/* Torva theme engine.
 *
 * One accent choice drives the whole UI: CSS custom properties for the web UI, and a palette object
 * handed to the eye canvas (which cannot read CSS variables). Palettes are hand-tuned rather than
 * generated, because a single lightness formula makes red and amber look washed out.
 * The choice is stored in localStorage and, when set by voice, by the server (frame {type:"theme"}).
 */
(function () {
  "use strict";

  const STORAGE_KEY = "torva.theme";
  const DEFAULT = "blue";

  // accent = main colour, bright = highlights / gradient top, deep = gradient bottom,
  // alt = warm counter-colour used by the eyes' thinking shimmer and heart particles.
  const THEMES = {
    blue: { label: "Blue", accent: "#7CC4FA", bright: "#A9DCFF", deep: "#5FAFF5", alt: "#F7B28B" },
    green: { label: "Green", accent: "#5EDB93", bright: "#9AF0BE", deep: "#3CC47A", alt: "#F1E58C" },
    teal: { label: "Teal", accent: "#4FD8D0", bright: "#8FF0EA", deep: "#2FBDB4", alt: "#F7C58B" },
    purple: { label: "Purple", accent: "#B69CFF", bright: "#D3C2FF", deep: "#9677F5", alt: "#FFA9C8" },
    pink: { label: "Pink", accent: "#FF8FC7", bright: "#FFB8DC", deep: "#F46AAE", alt: "#FFC18A" },
    red: { label: "Red", accent: "#FF7A70", bright: "#FFA8A0", deep: "#F0544A", alt: "#FFCF8A" },
    orange: { label: "Orange", accent: "#FFA85C", bright: "#FFC794", deep: "#F58A2E", alt: "#FFE08A" },
    amber: { label: "Amber", accent: "#F5C84C", bright: "#FFE08A", deep: "#E3AE1F", alt: "#F7A98B" },
    white: { label: "White", accent: "#E6EAF0", bright: "#FFFFFF", deep: "#B9C0CC", alt: "#F7B28B" },
  };

  // Spoken and typed synonyms -> theme key. The server router mirrors this list.
  const ALIASES = {
    default: "blue", original: "blue", sky: "blue", cyan: "blue",
    emerald: "green", lime: "green", mint: "green",
    turquoise: "teal", aqua: "teal",
    violet: "purple", lavender: "purple", indigo: "purple",
    magenta: "pink", rose: "pink", fuchsia: "pink",
    crimson: "red", scarlet: "red", coral: "red",
    tangerine: "orange", gold: "amber", yellow: "amber",
    silver: "white", grey: "white", gray: "white", mono: "white", monochrome: "white",
  };

  let current = DEFAULT;
  const listeners = [];

  function rgb(hex) {
    const h = hex.replace("#", "");
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  }
  function triple(hex) {
    return rgb(hex).join(", ");
  }
  function mix(a, b, t) {
    const x = rgb(a);
    const y = rgb(b);
    const c = x.map((v, i) => Math.round(v + (y[i] - v) * t));
    return "#" + c.map((v) => v.toString(16).padStart(2, "0")).join("").toUpperCase();
  }

  // Whispered turns dim the eyes to a cool, low-glare version of the same hue.
  function whisperOf(theme) {
    const slate = "#5B6672";
    return {
      top: mix(theme.accent, slate, 0.55),
      mid: mix(theme.accent, slate, 0.68),
      bot: mix(theme.accent, slate, 0.78),
      text: mix(theme.accent, slate, 0.5),
      bright: mix(theme.bright, slate, 0.4),
    };
  }

  function resolve(name) {
    const key = String(name || "").toLowerCase().trim();
    if (THEMES[key]) return key;
    if (ALIASES[key]) return ALIASES[key];
    return null;
  }

  function palette(key) {
    const t = THEMES[key];
    return Object.assign({ key }, t, {
      accentRgb: triple(t.accent),
      brightRgb: triple(t.bright),
      deepRgb: triple(t.deep),
      altRgb: triple(t.alt),
      whisper: whisperOf(t),
    });
  }

  function apply(name, opts) {
    const key = resolve(name) || DEFAULT;
    const p = palette(key);
    const root = document.documentElement.style;
    root.setProperty("--accent", p.accent);
    root.setProperty("--accent-bright", p.bright);
    root.setProperty("--accent-deep", p.deep);
    root.setProperty("--accent-rgb", p.accentRgb);
    root.setProperty("--accent-bright-rgb", p.brightRgb);
    root.setProperty("--accent-deep-rgb", p.deepRgb);
    root.setProperty("--accent-dim", `rgba(${p.accentRgb}, 0.14)`);
    root.setProperty("--alt", p.alt);
    root.setProperty("--alt-rgb", p.altRgb);
    root.setProperty("--whisper", p.whisper.text);
    root.setProperty("--whisper-bright", p.whisper.bright);
    root.setProperty("--whisper-rgb", triple(p.whisper.mid));
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", "#000000");
    document.documentElement.setAttribute("data-theme", key);
    const changed = key !== current;
    current = key;
    if (!opts || opts.persist !== false) {
      try {
        localStorage.setItem(STORAGE_KEY, key);
      } catch (e) {
        /* storage may be unavailable in kiosk WebViews */
      }
    }
    if (changed || (opts && opts.force)) listeners.forEach((fn) => fn(p));
    return p;
  }

  function saved() {
    try {
      return localStorage.getItem(STORAGE_KEY);
    } catch (e) {
      return null;
    }
  }

  window.TorvaTheme = {
    THEMES,
    ALIASES,
    names: () => Object.keys(THEMES),
    get current() {
      return current;
    },
    palette: () => palette(current),
    resolve,
    apply,
    onChange(fn) {
      listeners.push(fn);
    },
  };

  // Apply before first paint so the UI never flashes the default blue.
  apply(saved() || DEFAULT, { persist: false, force: true });
})();
