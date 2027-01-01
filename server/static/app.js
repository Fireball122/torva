/* Torva Smart Display client: WebSocket state machine, audio playback, PTT/mic,
 * rich cards, quick dock, menu drawer, and walk-around wake-word enrollment.
 */
(() => {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const TRIGGER_SOUNDS = { wake: [880, 1174.66], done: [1174.66, 880], error: [329.63, 246.94] };

  // -------------------------------------------------------------- DOM refs
  const stage = $("#stage");
  const canvas = $("#eye-canvas");
  const clockEl = $("#clock");
  const ampmEl = $("#ampm");
  const dateEl = $("#date");
  const chromeWeatherEl = $("#chrome-weather");
  const menuBack = $("#menu-back");
  const menuTitle = $("#menu-title");
  const btnMic = $("#btn-mic");
  const timersFullToggle = $("#timers-full-toggle");
  const menuDrawer = $("#menu-drawer");
  const menuScrim = $("#menu-scrim");
  const menuClose = $("#menu-close");
  const drawerAskForm = $("#drawer-ask-form");
  const drawerAskInput = $("#drawer-ask-input");
  const responseColumn = $("#response-column");
  const conversationPromptEl = $("#conversation-prompt");
  const conversationReplyEl = $("#conversation-reply");
  const agentProgressEl = $("#agent-progress");
  const agentProgressTextEl = $("#agent-progress-text");
  const micBtn = $("#mic-btn");
  const micBtnLabel = $("#mic-btn-label");
  const notMeBtn = $("#not-me-btn");
  const appGrid = $("#app-grid");
  const turnStateEl = $("#turn-state");
  const cardPanel = $("#card-panel");
  const cardTitle = $("#card-title");
  const cardBody = $("#card-body");
  const cardClose = $("#card-close");
  const firedBanner = $("#fired-banner");
  const firedTitle = $("#fired-title");
  const firedSub = $("#fired-sub");
  const firedDismiss = $("#fired-dismiss");
  const firedSnooze = $("#fired-snooze");
  const slideshowOverlay = $("#slideshow-overlay");
  const slideImgA = $("#slide-img-a");
  const slideImgB = $("#slide-img-b");
  const slideshowCaption = $("#slideshow-caption");
  const ambientOverlay = $("#ambient-overlay");
  const ambientImgA = $("#ambient-img-a");
  const ambientImgB = $("#ambient-img-b");
  const ambientClockEl = $("#ambient-clock");
  const ambientAmpmEl = $("#ambient-ampm");
  const ambientDateEl = $("#ambient-date");
  const ambientWeatherEl = $("#ambient-weather");
  const btnWrongWake = $("#btn-wrong-wake");
  const toastEl = $("#toast");
  const dimOverlay = $("#dim-overlay");
  const volumeSlider = $("#volume-slider");
  const volumeValue = $("#volume-value");
  const dimSlider = $("#dim-slider");
  const dimValue = $("#dim-value");
  const btnSleep = $("#btn-sleep");
  const btnMute = $("#btn-mute");
  const drawerWakePhrase = $("#drawer-wake-phrase");
  const drawerServer = $("#drawer-server");
  const drawerLink = $("#drawer-link");
  const volumeHud = $("#volume-hud");
  const volumeHudFill = $("#volume-hud-fill");
  const volumeHudValue = $("#volume-hud-value");
  const autoBrightnessToggle = $("#auto-brightness-toggle");
  const drawerCameraCover = $("#drawer-camera-cover");
  const drawerMic = $("#drawer-mic");
  const drawerWifi = $("#drawer-wifi");
  const drawerDrops = $("#drawer-drops");
  const drawerDevice = $("#drawer-device");
  const btnOpenEnrollment = $("#btn-open-enrollment");
  const enrollmentModal = $("#enrollment-modal");
  const enrollStepSetup = $("#enroll-step-setup");
  const enrollStepNoise = $("#enroll-step-noise");
  const enrollStepCollect = $("#enroll-step-collect");
  const enrollStepTrain = $("#enroll-step-train");
  const enrollStepDone = $("#enroll-step-done");
  const enrollStepError = $("#enroll-step-error");
  const enrollPhraseInput = $("#enroll-phrase");
  const enrollBeginBtn = $("#enroll-begin");
  const enrollCancelBtn = $("#enroll-cancel");
  const enrollNoiseCount = $("#enroll-noise-count");
  const enrollNoiseTitle = $("#enroll-noise-title");
  const enrollNoiseSub = $("#enroll-noise-sub");
  const enrollCancelNoise = $("#enroll-cancel-noise");
  const enrollSkipNoise = $("#enroll-skip-noise");
  const enrollCancelCollect = $("#enroll-cancel-collect");
  const enrollFinishEarly = $("#enroll-finish-early");
  const enrollCountEl = $("#enroll-count");
  const enrollSaying = $("#enroll-saying");
  const enrollSayState = $("#enroll-say-state");
  const enrollWherePrompt = $("#enroll-where-prompt");
  const enrollLastTranscript = $("#enroll-last-transcript");
  const enrollLevelFill = $("#enroll-level-fill");
  const enrollStatusLine = $("#enroll-status-line");
  const enrollTrainState = $("#enroll-train-state");
  const enrollTrainDetail = $("#enroll-train-detail");
  const enrollTrainBarFill = $("#enroll-train-bar-fill");
  const enrollDoneTitle = $("#enroll-done-title");
  const enrollDoneLead = $("#enroll-done-lead");
  const enrollResultGrid = $("#enroll-result-grid");
  const enrollDoneClose = $("#enroll-done-close");
  const enrollErrorText = $("#enroll-error-text");
  const enrollErrorClose = $("#enroll-error-close");
  const enrollErrorRetry = $("#enroll-error-retry");
  const enrollClose = $("#enroll-close");
  const enrollSetupError = $("#enroll-setup-error");
  const micStateEl = $("#mic-state");
  const micStateLabel = $("#mic-state-label");
  const offlineBanner = $("#offline-banner");
  const chromeGlanceEl = $("#chrome-glance");
  const ambientGlanceEl = $("#ambient-glance");

  const rig = new window.TorvaEyes(canvas);
  // Theme: recolour the eyes now and on every change (the canvas cannot read CSS variables).
  if (window.TorvaTheme) {
    rig.setTheme(window.TorvaTheme.palette());
    window.TorvaTheme.onChange((palette) => rig.setTheme(palette));
  }
  rig.setState("idle");

  const nativeBridge =
    window.TorvaNative && typeof window.TorvaNative.startEnrollment === "function"
      ? window.TorvaNative
      : null;

  const state = {
    ws: null,
    connected: false,
    reconnectDelay: 1000,
    tools: [],
    mode: "home",
    phase: "idle",
    activeCard: null,
    cardData: null,
    promptText: "",
    replyText: "",
    replyGenId: null,
    turnPromptSet: false,
    sentence: "", // the part of the reply being spoken right now
    afterTurn: null, // runs once Torva has finished speaking
    nightPref: null, // {mode, until}: "night mode on/off" by voice or touch beats the clock until then
    timers: [],
    weather: null,
    wakeword: {},
    enrollment: {},
    config: {},
    volume: 0.8,
    muted: false,
    // Software mic mute for this screen. Persisted; announced to the server with {type: "mute", value}.
    micMuted: false,
    micProblem: null, // set by the server when this device is connected but no sound arrives from it
    wsFailed: false,
    cardLoadTimer: 0,
    dim: 0,
    sleeping: false,
    lastActivityAt: performance.now(),
    lastRms: 0,
    pingSentAt: 0,
    latencyMs: null,
    toastTimer: null,
    firedTimer: null,
    firedTimerObj: null,
    responseHoldUntil: 0,
    responseHoldTimer: null,
    pendingEmote: null,
    uiHash: null,
    agentJobId: null,
    agentProgress: null,
    agentProgressTimer: null,
    whisperMode: false,
    lux: null,
    autoBrightness: false,
    cameraCovered: false,
    cameraCoverSupported: false,
    hardwareInfo: null,
    volumeHudTimer: null,
    lookPending: false,
    cardHistory: [],
    cardHistoryIndex: -1,
    slideshowActive: false,
    slideshowImages: [],
    slideshowIndex: 0,
    slideshowIntervalMs: 60000,
    slideshowTimer: null,
    slideshowCrossTimer: null,
    slideshowSeq: 0,
    slideshowLayer: 1,
    slideshowToken: 0,
    ambientMode: "off",
    ambientImages: [],
    ambientIndex: 0,
    ambientLayer: 1,
    ambientTimer: null,
    ambientCrossTimer: null,
    ambientSeq: 0,
    ambientFetching: false,
    // audio playback
    audioCtx: null,
    audioGain: null,
    audioAnalyser: null,
    audioAnalysisData: null,
    audioQueue: [],
    audioPlaying: false,
    audioCurrent: null,
    audioEpoch: 0,
    serverTurnDone: false,
    simUntil: 0,
    // turn state
    generationId: 0,
    // ptt / mic
    pttActive: false,
    micStream: null,
    micCtx: null,
    micSource: null,
    micProc: null,
    micAccum: [],
    micAccumLen: 0,
    enrollWs: null,
    enrollStreaming: false,
    enrollmentStep: "setup",
    enrollNoiseDeadline: 0,
    enrollProgress: {},
    enrollUsingNative: false,
    menuOpen: false,
    menuPane: "controls",
    photoSource: "nature",
    timersFull: true, // may timers take over the screen? Alarms never do.
    // timer live updates
    tickHandle: 0,
  };

  // --------------------------------------------------------------- stage fit
  function fitStage() {
    const ae = document.activeElement;
    if (ae && (ae.tagName === "INPUT" || ae.tagName === "TEXTAREA")) return;
    const vw = window.innerWidth || 960;
    const vh = window.innerHeight || 480;
    const portrait = vw / vh < 0.85;
    const stageW = portrait ? 480 : 960;
    const stageH = portrait ? 960 : 480;
    stage.classList.toggle("portrait", portrait);
    stage.setAttribute("data-screen", `${stageW}x${stageH}`);
    if (rig && typeof rig.setViewport === "function") {
      rig.setViewport(stageW, stageH, portrait);
    }
    const scale = Math.min(vw / stageW, vh / stageH);
    const ox = Math.max(0, (vw - stageW * scale) / 2);
    const oy = Math.max(0, (vh - stageH * scale) / 2);
    stage.style.setProperty("--stage-scale", scale.toFixed(4));
    stage.style.position = "fixed";
    stage.style.left = "0";
    stage.style.top = "0";
    stage.style.transformOrigin = "0 0";
    stage.style.transform = `translate(${ox}px, ${oy}px) scale(${scale})`;
  }
  window.addEventListener("resize", fitStage);
  window.addEventListener("scroll", () => {
    if (window.scrollX !== 0 || window.scrollY !== 0) window.scrollTo(0, 0);
  }, { passive: true });
  stage.addEventListener("scroll", () => {
    if (stage.scrollLeft !== 0 || stage.scrollTop !== 0) {
      stage.scrollLeft = 0;
      stage.scrollTop = 0;
    }
  }, { passive: true });
  document.addEventListener("focusin", () => {
    setTimeout(() => {
      if (window.scrollX !== 0 || window.scrollY !== 0) window.scrollTo(0, 0);
      if (stage.scrollLeft !== 0 || stage.scrollTop !== 0) {
        stage.scrollLeft = 0;
        stage.scrollTop = 0;
      }
    }, 20);
  });
  fitStage();

  // ------------------------------------------------------------ dev overrides
  // ?_state=loading|empty|error|overflow|offline (plus &card=<type>, default weather) forces a state so the state
  // matrix can be screenshotted without a server. Off in production: it only exists on localhost, a file:// preview,
  // or a page that sets window.__TORVA_DEV__ before app.js loads.
  function devOverridesAllowed() {
    const host = location.hostname;
    return host === "localhost" || host === "127.0.0.1" || host === "[::1]" || location.protocol === "file:" || window.__TORVA_DEV__ === true;
  }
  const DEV_STATES = ["loading", "empty", "error", "overflow", "offline"];
  const devParams = (() => {
    const out = { state: "", card: "weather", cardGiven: false };
    if (!devOverridesAllowed()) return out;
    try {
      const q = new URLSearchParams(location.search);
      const wanted = q.get("_state") || "";
      if (DEV_STATES.indexOf(wanted) >= 0) out.state = wanted;
      if (q.get("card")) {
        out.card = String(q.get("card")).toLowerCase();
        out.cardGiven = true;
      }
    } catch (err) { /* old WebView without URLSearchParams: no override */ }
    return out;
  })();
  const devState = devParams.state;

  // Lengths and durations come from the CSS tokens (styles.css :root), not from literals here.
  function tokenNum(name) {
    const raw = window.getComputedStyle(stage).getPropertyValue(name);
    const n = parseFloat(raw);
    return Number.isFinite(n) ? n : 0;
  }

  // ------------------------------------------------------------------- utils
  function base64ToArrayBuffer(b64) {
    const bin = atob(b64);
    const len = bin.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
    return bytes.buffer;
  }

  function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(bin);
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function dimForLux(lux) {
    const v = Number(lux);
    if (!Number.isFinite(v)) return state.dim;
    if (v < 5) return 55;
    if (v < 25) return 40;
    if (v < 80) return 25;
    if (v < 200) return 12;
    return 0;
  }

  function effectiveDim() {
    if (state.autoBrightness && state.lux != null) return dimForLux(state.lux);
    return Number(state.dim || 0);
  }

  function syncNativeBrightness(dimPct, sleeping) {
    const bridge = window.TorvaNative;
    if (!bridge || typeof bridge.setBrightness !== "function") return;
    let brightness;
    if (state.ambientMode === "night") {
      brightness = 0.10;
    } else if (sleeping) {
      brightness = 0.02;
    } else {
      const dim = state.autoBrightness && state.lux != null ? effectiveDim() : Number(dimPct != null ? dimPct : state.dim) || 0;
      brightness = Math.max(0.08, 1 - dim / 100);
    }
    try {
      bridge.setBrightness(brightness);
    } catch (err) {}
  }

  function saveAutoBrightness() {
    try {
      localStorage.setItem("torva.autoBrightness", state.autoBrightness ? "1" : "0");
    } catch (err) {}
  }

  function formatLux(lux) {
    const v = Number(lux);
    if (!Number.isFinite(v)) return "";
    if (v >= 1000) return (v / 1000).toFixed(1) + "k lx";
    return Math.round(v) + " lx";
  }

  function updateDimUi() {
    const dim = clamp(effectiveDim(), 0, 85);
    if (dimOverlay) dimOverlay.style.opacity = String(dim / 100);
    if (dimValue) dimValue.textContent = Math.round(dim) + "%";
    if (dimSlider && document.activeElement !== dimSlider) dimSlider.value = String(Math.round(dim));
  }

  function updateHardwareStatus() {
    const info = state.hardwareInfo || {};
    if (drawerCameraCover) {
      if (state.cameraCoverSupported === false && info.camera_cover_supported === false) {
        drawerCameraCover.textContent = info.camera_supported === false ? "none" : "has a shutter";
      } else {
        drawerCameraCover.textContent = state.cameraCovered ? "shutter closed" : "open";
      }
    }
    updateDrawerMic();
    if (drawerWifi) {
      const parts = [];
      if (info.wifi_ssid) parts.push(info.wifi_ssid);
      if (info.wifi_rssi != null) parts.push(`${info.wifi_rssi} dBm`);
      if (info.ip) parts.push(info.ip);
      drawerWifi.textContent = parts.length ? parts.join(", ") : "not reported";
    }
    if (drawerDevice) {
      const bits = [];
      if (info.app_version) bits.push(`Torva ${info.app_version}`);
      if (info.model) bits.push(info.model);
      if (info.android) bits.push(`Android ${info.android}`);
      if (info.display) bits.push(info.display);
      drawerDevice.textContent = bits.length ? bits.join(", ") : "not reported";
    }
    if (autoBrightnessToggle) autoBrightnessToggle.checked = !!state.autoBrightness;
  }

  function refreshHardwareInfo() {
    const bridge = window.TorvaNative;
    if (!bridge || typeof bridge.getDeviceInfo !== "function") {
      updateHardwareStatus();
      return;
    }
    try {
      const raw = bridge.getDeviceInfo();
      const info = typeof raw === "string" ? JSON.parse(raw) : raw;
      if (info && typeof info === "object") {
        state.hardwareInfo = info;
        if (info.lux != null) state.lux = Number(info.lux);
        if (typeof info.camera_covered === "boolean") state.cameraCovered = info.camera_covered;
        if (typeof info.camera_cover_supported === "boolean") state.cameraCoverSupported = info.camera_cover_supported;
        if (info.volume_percent != null) state.volume = clamp(Number(info.volume_percent) / 100, 0, 1);
        if (typeof info.muted === "boolean") state.muted = info.muted;
      }
    } catch (err) {}
    updateHardwareStatus();
    if (state.autoBrightness && !state.sleeping && state.ambientMode === "off") {
      updateDimUi();
      syncNativeBrightness(effectiveDim(), false);
    }
  }

  function showVolumeHud() {
    if (!volumeHud || state.menuOpen) return; // the menu shows its own slider
    const pct = Math.round(state.volume * 100);
    volumeHud.classList.remove("hidden");
    volumeHud.classList.toggle("muted", state.muted);
    if (volumeHudFill) volumeHudFill.style.width = (state.muted ? 0 : pct) + "%";
    if (volumeHudValue) volumeHudValue.textContent = state.muted ? "Muted" : pct + "%";
    clearTimeout(state.volumeHudTimer);
    state.volumeHudTimer = setTimeout(() => volumeHud.classList.add("hidden"), 1400);
  }

  function handleLux(lux) {
    const v = Number(lux);
    if (!Number.isFinite(v)) return;
    state.lux = v;
    updateHardwareStatus();
    if (state.autoBrightness && !state.sleeping && state.ambientMode === "off") {
      updateDimUi();
      syncNativeBrightness(effectiveDim(), false);
    }
  }

  function handleVolumeState(detail) {
    if (!detail) return;
    if (detail.percent != null) state.volume = clamp(Number(detail.percent) / 100, 0, 1);
    if (detail.muted != null) state.muted = !!detail.muted;
    updateVolumeUi();
    updateHardwareStatus();
    showVolumeHud();
  }

  function setAutoBrightness(enabled) {
    state.autoBrightness = !!enabled;
    saveAutoBrightness();
    updateHardwareStatus();
    updateDimUi();
    syncNativeBrightness(effectiveDim(), state.sleeping);
    toast(state.autoBrightness ? "Matching the room's light" : "Brightness stays where you set it");
  }

  // Chosen by voice or slider: it holds until the next choice, so the light sensor stops deciding.
  function setScreenBrightness(percent) {
    if (state.autoBrightness) {
      state.autoBrightness = false;
      saveAutoBrightness();
      if (autoBrightnessToggle) autoBrightnessToggle.checked = false;
    }
    state.dim = clamp(100 - percent, 0, 85);
    updateDimUi();
    syncNativeBrightness(state.dim, state.sleeping);
  }

  function takeLook() {
    markActivity();
    const bridge = window.TorvaNative;
    if (state.cameraCovered) {
      presentCard({
        type: "camera",
        shutter_closed: true,
        error: "Open the physical camera shutter on the Echo Show to use the camera.",
      });
      toast("The camera shutter is closed");
      return;
    }
    if (!bridge || typeof bridge.captureSnapshot !== "function") {
      presentCard({ type: "camera", error: "The camera only works on the Echo Show." });
      return;
    }
    state.lookPending = true;
    presentCard({ type: "camera", capturing: true, shutter_closed: !!state.cameraCovered });
    try {
      bridge.captureSnapshot();
    } catch (err) {
      state.lookPending = false;
      presentCard({ type: "camera", error: err.message || "Camera failed." });
    }
  }

  function runRoutine(name) {
    const key = String(name || "").toLowerCase().trim();
    markActivity();
    closeMenu();
    if (key === "morning" || key === "good morning") {
      restoreScreen();
      requestCard("briefing");
      rig.emote("happy", 1400);
      return;
    }
    if (key === "night" || key === "good night") {
      afterTurn(() => setNight(true));
      return;
    }
    if (key === "movie" || key === "movie night") {
      if (state.ambientMode !== "off") exitAmbient();
      state.autoBrightness = false;
      saveAutoBrightness();
      state.dim = 35;
      if (dimSlider) dimSlider.value = "35";
      updateDimUi();
      syncNativeBrightness(state.dim, state.sleeping);
      rig.gesture("nod");
      rig.emote("wink", 900);
      toast("Screen dimmed for the movie");
      return;
    }
    if (key === "focus") {
      if (state.ambientMode !== "off") exitAmbient();
      state.autoBrightness = false;
      saveAutoBrightness();
      state.dim = 15;
      if (dimSlider) dimSlider.value = "15";
      updateDimUi();
      syncNativeBrightness(state.dim, state.sleeping);
      handleCardAction("timers", { action: "set_timer", duration_seconds: 1500, label: "Focus" });
      toast("25 minutes, starting now");
      return;
    }
    if (key === "away") {
      closeCard();
      afterTurn(sleepScreen);
      return;
    }
    if (key === "home" || key === "i'm home" || key === "im home") {
      state.sleeping = false;
      if (state.ambientMode !== "off") exitAmbient();
      state.dim = 0;
      if (dimSlider) dimSlider.value = "0";
      updateDimUi();
      syncNativeBrightness(0, false);
      if (state.phase === "idle") rig.setState("idle");
      refreshStageClasses();
      rig.emote("happy", 1200);
      toast("Welcome home");
      return;
    }
  }

  // Undo what "movie night" or "focus" did to the screen.
  function restoreScreen() {
    state.dim = 0;
    updateDimUi();
    syncNativeBrightness(0, false);
  }

  // Night clock on request, or off although it is late. Holds until the next switch-over time.
  function setNight(on) {
    const until = new Date();
    until.setHours(on ? 6 : 21, on ? 0 : 30, 0, 0);
    if (until.getTime() <= Date.now()) until.setDate(until.getDate() + 1);
    if (!on && new Date().getHours() < 6) until.setHours(21, 30, 0, 0);
    state.nightPref = { mode: on ? "night" : "day", until: until.getTime() };
    clearResponseHold(true);
    if (on) {
      closeMenu();
      closeCard();
      exitSlideshow();
      state.sleeping = false;
      enterAmbient("night");
    } else if (state.ambientMode === "night") {
      exitAmbient();
    }
  }

  function wantsNight() {
    if (state.nightPref && Date.now() < state.nightPref.until) return state.nightPref.mode === "night";
    state.nightPref = null;
    return isNightTime(new Date());
  }

  // Speaking counts as activity and wakes the screen, so anything that puts it to sleep waits for the last word.
  function afterTurn(fn) {
    if (state.phase === "idle") fn();
    else state.afterTurn = fn;
  }

  function sleepScreen() {
    clearResponseHold(true);
    state.sleeping = true;
    rig.setState("sleeping");
    syncNativeBrightness(state.dim, true);
    refreshStageClasses();
  }

  function markActivity() {
    state.lastActivityAt = performance.now();
    if (state.ambientMode !== "off") exitAmbient();
    if (state.sleeping) {
      state.sleeping = false;
      if (state.phase === "idle") rig.setState("idle");
    }
    syncNativeBrightness(state.dim, state.sleeping);
    refreshStageClasses();
  }

  function isSplitMode() {
    if (state.slideshowActive) return false;
    return state.phase === "thinking" || state.phase === "speaking" || !!state.activeCard || performance.now() < state.responseHoldUntil;
  }

  function isIdleHome() {
    return (
      state.phase === "idle" &&
      !state.activeCard &&
      performance.now() >= state.responseHoldUntil &&
      !state.sleeping &&
      !state.menuOpen &&
      enrollmentModal.classList.contains("hidden")
    );
  }

  // The conversation in words: what the microphone heard, what Torva is doing, what it says. Same data on every layout.
  function updateConversationHeader() {
    const phase = state.phase;
    const heard = String(state.promptText || "").trim();
    const reply = String(state.replyText || "").trim();
    const label = !state.activeCard ? "" : phase === "listening" ? "Listening" : phase === "thinking" ? "Thinking" : "";
    let small = "";
    let large = reply;
    if (phase === "listening") {
      large = "";
    } else if (phase === "thinking") {
      large = heard ? `\u201C${heard}\u201D` : "";
    } else if (state.activeCard) {
      large = phase === "speaking" ? state.sentence : ""; // one line of room beside a card: the sentence being said
    } else if (heard && reply) {
      small = `\u201C${heard}\u201D`;
    }
    turnStateEl.textContent = label;
    turnStateEl.classList.toggle("hidden", !label);
    conversationPromptEl.textContent = small;
    conversationPromptEl.classList.toggle("hidden", !small);
    if (conversationReplyEl.textContent !== large) {
      conversationReplyEl.textContent = large;
      conversationReplyEl.setAttribute("data-len", large.length > 210 ? "long" : large.length > 80 ? "mid" : "short");
      conversationReplyEl.scrollTop = conversationReplyEl.scrollHeight; // keep up with the words being spoken
    }
  }

  function updateAgentProgress(progress) {
    state.agentProgress = progress || null;
    if (!agentProgressEl || !agentProgressTextEl) return;
    clearTimeout(state.agentProgressTimer);
    if (!progress) {
      agentProgressEl.classList.add("hidden");
      agentProgressTextEl.textContent = "";
      return;
    }
    const text = progress.label || "Working on that...";
    agentProgressTextEl.textContent = text;
    agentProgressEl.classList.remove("hidden");
  }

  function setWhisperMode(enabled) {
    const on = !!enabled;
    state.whisperMode = on;
    if (stage) stage.classList.toggle("whisper-mode", on);
    if (document.body) document.body.classList.toggle("whisper-mode", on);
    if (rig && typeof rig.setWhisper === "function") rig.setWhisper(on);
  }

  function refreshStageClasses() {
    const split = isSplitMode();
    stage.classList.toggle("split-mode", split);
    stage.classList.toggle("no-card", !state.activeCard);
    stage.classList.toggle("listening", state.phase === "listening");
    stage.classList.toggle("thinking", state.phase === "thinking");
    stage.classList.toggle("speaking", state.phase === "speaking");
    stage.classList.toggle("idle-home", isIdleHome());
    // A card opens as a full-screen view that replaces the stage and keeps only the clock.
    stage.classList.toggle("view-mode", !!state.activeCard && !state.slideshowActive);
  }

  // The eyes redraw constantly, so they only run while they can be seen.
  function syncEyes() {
    rig.setPaused(!!state.activeCard || state.slideshowActive || state.ambientMode !== "off" || !!state.videoActive);
  }

  function syncStageMode() {
    const split = isSplitMode();
    refreshStageClasses();
    rig.setCompact(split, false);
    syncEyes();
    updateConversationHeader();
    updateTalkButton();
  }

  function toast(message) {
    if (!message) return;
    toastEl.textContent = message;
    toastEl.classList.remove("hidden");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 4200);
  }

  // A plain thank-you, nothing else: Torva bows as he answers.
  const THANKS_RE = /^(?:(?:all right|alright|ok(?:ay)?|great|perfect|cool|no)[\s,.!]+)*(?:thanks|thank you|cheers)\b[^?]{0,20}$/i;

  // Something is ringing. An alarm rings until somebody answers it, so its strip stays up just as long.
  const FIRED_VISIBLE_MS = { timer: 60000, reminder: 300000 };

  function showFiredBanner(timer, speech) {
    const kind = (timer && timer.kind) || "timer";
    const label = (timer && timer.label) || "";
    const named = label && !/^(timer|alarm\b.*|reminder)$/i.test(label) ? label : "";
    state.firedTimerObj = timer || null;
    if (kind === "alarm") {
      firedTitle.textContent = "Alarm"; // the clock above it already says the time
      firedSub.textContent = named;
    } else if (kind === "reminder") {
      firedTitle.textContent = named || "Reminder";
      firedSub.textContent = "Reminder";
    } else {
      firedTitle.textContent = named ? `${named} is done` : "Time's up";
      firedSub.textContent = named ? "Timer" : speech || "";
    }
    firedSnooze.textContent = kind === "timer" ? "1 more minute" : "Snooze";
    const strip = kind !== "timer" || !state.timersFull;
    firedBanner.classList.toggle("strip", strip);
    stage.classList.toggle("ringing-strip", strip); // the clock moves up to make room
    exitSlideshow();
    markActivity();
    firedBanner.classList.remove("hidden");
    clearTimeout(state.firedTimer);
    if (FIRED_VISIBLE_MS[kind]) state.firedTimer = setTimeout(hideFiredBanner, FIRED_VISIBLE_MS[kind]);
    rig.reactToCard("timer_fired", timer || {});
    // The Echo app plays the alarm itself; a chime on top would talk over the song.
    if (kind !== "alarm" || !window.TorvaNative) maybePlayLocalChime("done");
  }

  function hideFiredBanner() {
    clearTimeout(state.firedTimer);
    firedBanner.classList.add("hidden");
    stage.classList.remove("ringing-strip");
  }

  function answerFired(action) {
    const timer = state.firedTimerObj || {};
    const args = { action, cancel_id: timer.id };
    if (action === "snooze") args.seconds = timer.kind === "timer" ? 60 : 300;
    send({ type: "tool_action", tool: "timers", args });
    if (window.TorvaNative && typeof window.TorvaNative.stopAlert === "function") {
      try { window.TorvaNative.stopAlert(); } catch (err) {}
    }
    if (action === "snooze") rig.gesture("nod");
    else rig.emote("relieved");
    hideFiredBanner();
  }

  // ------------------------------------------------------------- slideshow

  function showSlideshowIndex(index) {
    const total = state.slideshowImages.length;
    if (!total || !slideImgA || !slideImgB) return;
    const normalized = ((index % total) + total) % total;
    const item = state.slideshowImages[normalized] || {};
    state.slideshowIndex = normalized;
    const current = state.slideshowLayer === 0 ? slideImgA : slideImgB;
    const next = state.slideshowLayer === 0 ? slideImgB : slideImgA;
    state.slideshowLayer = state.slideshowLayer === 0 ? 1 : 0;
    const seq = (state.slideshowSeq += 1);
    const url = item.url || "";
    next.onload = null;
    next.onerror = null;
    next.alt = item.caption || "Nature slideshow";
    next.classList.remove("active", "ken");
    next.style.zIndex = "2";
    current.style.zIndex = "1";
    const beginFade = () => {
      if (seq !== state.slideshowSeq || !state.slideshowActive) return;
      void next.offsetWidth;
      next.classList.add("ken");
      requestAnimationFrame(() => {
        if (seq !== state.slideshowSeq || !state.slideshowActive) return;
        next.classList.add("active");
      });
      clearTimeout(state.slideshowCrossTimer);
      state.slideshowCrossTimer = setTimeout(() => {
        if (seq !== state.slideshowSeq) return;
        current.classList.remove("active", "ken");
        current.style.zIndex = "";
        next.style.zIndex = "";
      }, 2100);
    };
    // Decode before fading so the crossfade never flashes a blank frame.
    if (!url) {
      beginFade();
    } else {
      next.onload = beginFade;
      next.onerror = beginFade;
      next.src = url;
      if (next.complete && next.naturalWidth > 0) {
        next.onload = null;
        beginFade();
      }
    }
    if (slideshowCaption) {
      slideshowCaption.textContent = item.caption || "";
      slideshowCaption.classList.toggle("hidden", !item.caption);
    }
  }

  function scheduleSlideshowNext(token) {
    clearTimeout(state.slideshowTimer);
    state.slideshowTimer = setTimeout(() => {
      if (token !== state.slideshowToken || !state.slideshowActive) return;
      if (!state.slideshowImages.length) return;
      showSlideshowIndex(state.slideshowIndex + 1);
      scheduleSlideshowNext(token);
    }, Math.max(10000, Number(state.slideshowIntervalMs) || 60000));
  }

  async function startSlideshow(source) {
    if (!slideshowOverlay) return;
    const chosen = String(source || state.photoSource).toLowerCase();
    state.photoSource = chosen;
    markActivity();
    stopAudio();
    clearResponseHold(false);
    state.responseHoldUntil = 0;
    state.activeCard = null;
    state.cardData = null;
    cardPanel.classList.add("hidden");
    if (state.menuOpen) closeMenu();
    if (state.phase === "idle") {
      state.promptText = "";
      state.replyText = "";
      state.replyGenId = null;
      state.turnPromptSet = false;
      updateConversationHeader();
      rig.setState(state.sleeping ? "sleeping" : "idle");
    }
    clearTimeout(state.slideshowTimer);
    state.slideshowToken += 1;
    const token = state.slideshowToken;
    state.slideshowActive = true;
    if (nativeBridge && typeof nativeBridge.setKeepAwake === "function") {
      try { nativeBridge.setKeepAwake(true); } catch (err) {}
    }
    state.slideshowImages = [];
    state.slideshowIndex = 0;
    state.slideshowLayer = 1;
    if (slideImgA) slideImgA.classList.remove("active", "ken");
    if (slideImgB) slideImgB.classList.remove("active", "ken");
    slideshowOverlay.classList.remove("hidden");
    slideshowOverlay.setAttribute("aria-hidden", "false");
    syncEyes();
    rig.setCompact(false);
    syncStageMode();
    refreshStageClasses();
    if (slideshowCaption) {
      slideshowCaption.textContent = "";
      slideshowCaption.classList.remove("hidden");
    }
    let payload;
    try {
      const resp = await fetch(`/api/slideshow/images?source=${encodeURIComponent(chosen)}`);
      payload = await resp.json();
    } catch (err) {
      toast("The photos did not load");
      exitSlideshow();
      return;
    }
    if (token !== state.slideshowToken || !state.slideshowActive) return;
    const images = (payload && payload.images) || [];
    if (!images.length) {
      toast("No photos to show");
      exitSlideshow();
      return;
    }
    state.slideshowImages = images;
    state.slideshowIntervalMs = Math.max(10000, Number(payload.interval_ms) || 60000);
    // Preload all frames so crossfades are instant.
    images.forEach((item) => {
      try {
        const pre = new Image();
        pre.src = item.url;
      } catch (err) {}
    });
    showSlideshowIndex(0);
    scheduleSlideshowNext(token);
  }

  function exitSlideshow(reason) {
    if (!state.slideshowActive && (!slideshowOverlay || slideshowOverlay.classList.contains("hidden"))) return;
    state.slideshowActive = false;
    if (nativeBridge && typeof nativeBridge.setKeepAwake === "function") {
      try { nativeBridge.setKeepAwake(false); } catch (err) {}
    }
    state.slideshowToken += 1;
    state.slideshowSeq += 1;
    clearTimeout(state.slideshowTimer);
    clearTimeout(state.slideshowCrossTimer);
    state.slideshowTimer = null;
    state.slideshowCrossTimer = null;
    if (slideshowOverlay) {
      slideshowOverlay.classList.add("hidden");
      slideshowOverlay.setAttribute("aria-hidden", "true");
    }
    [slideImgA, slideImgB].forEach((img) => {
      if (!img) return;
      img.classList.remove("active", "ken");
      img.removeAttribute("src");
      img.style.zIndex = "";
      img.onload = null;
      img.onerror = null;
    });
    if (slideshowCaption) {
      slideshowCaption.textContent = "";
      slideshowCaption.classList.add("hidden");
    }
    if (reason !== "wake") {
      rig.setState(state.sleeping ? "sleeping" : "idle");
    }
    syncEyes();
    refreshStageClasses();
  }

  // ------------------------------------------- ambient idle / night mode
  function isNightTime(now) {
    const h = now.getHours();
    const m = now.getMinutes();
    return (h > 21 || (h === 21 && m >= 30) || h < 6);
  }

  async function loadAmbientImages() {
    if (state.ambientImages.length || state.ambientFetching) return;
    state.ambientFetching = true;
    try {
      const resp = await fetch("/api/slideshow/images?source=nature");
      const payload = await resp.json();
      state.ambientImages = (payload && payload.images) || [];
      state.ambientImages.forEach((item) => {
        try { const pre = new Image(); pre.src = item.url; } catch (err) {}
      });
    } catch (err) {
      state.ambientImages = [];
    }
    state.ambientFetching = false;
  }

  function showAmbientIndex(index) {
    const total = state.ambientImages.length;
    if (!total || !ambientImgA || !ambientImgB) return;
    const normalized = ((index % total) + total) % total;
    const item = state.ambientImages[normalized] || {};
    state.ambientIndex = normalized;
    const current = state.ambientLayer === 0 ? ambientImgA : ambientImgB;
    const next = state.ambientLayer === 0 ? ambientImgB : ambientImgA;
    state.ambientLayer = state.ambientLayer === 0 ? 1 : 0;
    const seq = (state.ambientSeq += 1);
    const url = item.url || "";
    next.onload = null;
    next.onerror = null;
    next.classList.remove("active", "ken");
    next.style.zIndex = "2";
    current.style.zIndex = "1";
    const beginFade = () => {
      if (seq !== state.ambientSeq || state.ambientMode !== "wallpaper") return;
      void next.offsetWidth;
      next.classList.add("ken");
      requestAnimationFrame(() => {
        if (seq !== state.ambientSeq || state.ambientMode !== "wallpaper") return;
        next.classList.add("active");
      });
      clearTimeout(state.ambientCrossTimer);
      state.ambientCrossTimer = setTimeout(() => {
        if (seq !== state.ambientSeq) return;
        current.classList.remove("active", "ken");
        current.style.zIndex = "";
        next.style.zIndex = "";
      }, 2100);
    };
    if (!url) {
      beginFade();
    } else {
      next.onload = beginFade;
      next.onerror = beginFade;
      next.src = url;
      if (next.complete && next.naturalWidth > 0) {
        next.onload = null;
        beginFade();
      }
    }
  }

  function scheduleAmbientNext() {
    clearTimeout(state.ambientTimer);
    const cfgSec = Number(state.config && state.config.wallpaper_rotate_seconds) || 60;
    const holdMs = Math.max(20000, cfgSec * 1000);
    state.ambientTimer = setTimeout(() => {
      if (state.ambientMode !== "wallpaper") return;
      showAmbientIndex(state.ambientIndex + 1);
      scheduleAmbientNext();
    }, holdMs);
  }

  function updateAmbientClock() {
    const now = new Date();
    let h = now.getHours();
    const ampm = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    const text = `${h}:${String(now.getMinutes()).padStart(2, "0")}`;
    const date = `${WEEKDAYS[now.getDay()]}, ${MONTHS[now.getMonth()]} ${now.getDate()}`;
    if (ambientClockEl && ambientClockEl.textContent !== text) ambientClockEl.textContent = text;
    if (ambientAmpmEl && ambientAmpmEl.textContent !== ampm) ambientAmpmEl.textContent = ampm;
    if (ambientDateEl && ambientDateEl.textContent !== date) ambientDateEl.textContent = date;
    const w = state.weather;
    let wText = "";
    if (w && w.temperature != null) {
      const cond = w.condition || (w.card && w.card.condition) || "";
      const temp = w.temperature != null ? w.temperature : w.card && w.card.temperature;
      wText = `${Math.round(temp)}°${cond ? " " + cond : ""}`;
    }
    if (ambientWeatherEl && ambientWeatherEl.textContent !== wText) ambientWeatherEl.textContent = wText;
  }

  function enterAmbient(mode) {
    if (!ambientOverlay) return;
    if (state.ambientMode === mode) { updateAmbientClock(); return; }
    state.ambientMode = mode;
    state.lastActivityAt = performance.now();
    stage.classList.toggle("ambient-idle", mode === "wallpaper");
    stage.classList.toggle("night-idle", mode === "night");
    ambientOverlay.classList.remove("hidden");
    ambientOverlay.classList.toggle("night", mode === "night");
    ambientOverlay.setAttribute("aria-hidden", "false");
    syncEyes();
    updateAmbientClock();
    if (mode === "night") {
      clearTimeout(state.ambientTimer);
      state.ambientTimer = null;
      if (window.TorvaNative && typeof window.TorvaNative.setBrightness === "function") {
        try { window.TorvaNative.setBrightness(0.10); } catch (err) {}
      }
    } else {
      loadAmbientImages().then(() => {
        if (state.ambientMode !== "wallpaper") return;
        showAmbientIndex(state.ambientIndex);
        scheduleAmbientNext();
      });
    }
  }

  function exitAmbient() {
    if (state.ambientMode === "off") return;
    state.ambientMode = "off";
    state.ambientSeq += 1;
    clearTimeout(state.ambientTimer);
    clearTimeout(state.ambientCrossTimer);
    state.ambientTimer = null;
    state.ambientCrossTimer = null;
    if (ambientOverlay) {
      ambientOverlay.classList.add("hidden");
      ambientOverlay.classList.remove("night");
      ambientOverlay.setAttribute("aria-hidden", "true");
    }
    [ambientImgA, ambientImgB].forEach((img) => {
      if (!img) return;
      img.classList.remove("active", "ken");
      img.removeAttribute("src");
      img.style.zIndex = "";
      img.onload = null;
      img.onerror = null;
    });
    stage.classList.remove("ambient-idle", "night-idle");
    syncEyes();
    syncNativeBrightness(state.dim, state.sleeping);
  }

  // ----------------------------------------------------------- card history

  function pushCardHistory(type, card) {
    const entry = { type, card };
    const idx = state.cardHistoryIndex;
    const current = idx >= 0 ? state.cardHistory[idx] : null;
    const lastIndex = state.cardHistory.length - 1;
    const last = lastIndex >= 0 ? state.cardHistory[lastIndex] : null;
    if (current && current.type === type) {
      state.cardHistory[idx] = entry;
      state.cardHistoryIndex = idx;
    } else if (last && last.type === type) {
      state.cardHistory[lastIndex] = entry;
      state.cardHistoryIndex = lastIndex;
    } else {
      if (idx >= 0 && idx < lastIndex) state.cardHistory = state.cardHistory.slice(0, idx + 1);
      state.cardHistory.push(entry);
      if (state.cardHistory.length > 4) state.cardHistory.shift();
      state.cardHistoryIndex = state.cardHistory.length - 1;
    }
  }

  function navigateCardHistory(targetIndex) {
    const total = state.cardHistory.length;
    if (total <= 1) return;
    let idx = Number(targetIndex);
    if (!Number.isFinite(idx)) return;
    idx = ((idx % total) + total) % total;
    const entry = state.cardHistory[idx];
    if (!entry || !entry.card) return;
    state.cardHistoryIndex = idx;
    state.activeCard = entry.type;
    state.cardData = entry.card;
    clearResponseHold(false);
    state.responseHoldUntil = 0;
    if (state.phase === "idle") rig.setState(state.sleeping ? "sleeping" : "idle");
    markActivity();
    renderCard(entry.card);
    syncStageMode();
    rig.reactToCard(entry.type, entry.card);
  }

  function cycleCardHistory(delta) {
    if (state.cardHistory.length <= 1) return;
    navigateCardHistory(state.cardHistoryIndex + delta);
  }

  // ------------------------------------------------------------------ clock
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

  function updateClock() {
    const now = new Date();
    let h = now.getHours();
    const ampm = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    const mins = String(now.getMinutes()).padStart(2, "0");
    const text = `${h}:${mins}`;
    if (clockEl.textContent !== text) clockEl.textContent = text;
    if (ampmEl.textContent !== ampm) ampmEl.textContent = ampm;
    const dateText = `${WEEKDAYS[now.getDay()]}, ${MONTHS[now.getMonth()]} ${now.getDate()}`;
    if (dateEl.textContent !== dateText) dateEl.textContent = dateText;

    const w = state.weather;
    let wText = "";
    if (w && w.temperature != null) {
      const cond = w.condition || (w.card && w.card.condition) || "";
      const temp = w.temperature != null ? w.temperature : w.card && w.card.temperature;
      wText = cond ? `${Math.round(temp)}° ${cond}` : `${Math.round(temp)}°`;
    }
    if (chromeWeatherEl.textContent !== wText) chromeWeatherEl.textContent = wText;
    updateGlance();
    updateAmbientClock();
  }

  // --------------------------------------------------------------- status UI
  function updateWakeUi() {
    const ww = state.wakeword || {};
    const enabled = !!ww.enabled || !!ww.loaded;
    const phrase = ww.phrase || "";
    const name = phrase.replace(/\b\w/g, (c) => c.toUpperCase());
    drawerWakePhrase.textContent = !phrase ? "nothing yet" : enabled ? name : `${name}, once it has learned it`;
    updateMicState();
  }

  function updateConnectionUi() {
    const server = `${location.host}`;
    drawerServer.textContent = server || "localhost";
    drawerLink.textContent = state.connected ? "connected" : "reconnecting";
    drawerLink.style.color = state.connected ? "var(--ok)" : "var(--warn)";
    updateOfflineBanner();
  }

  // ------------------------------------------------------- mic state + mute
  // The mute switch says whether the microphone is on. What Torva is doing is told by the conversation and the button.
  function updateMicState() {
    if (!micStateEl) return;
    const key = state.micMuted ? "muted" : state.micProblem ? "broken" : "on";
    if (micStateEl.getAttribute("data-state") !== key) {
      micStateEl.setAttribute("data-state", key);
      micStateEl.setAttribute("aria-pressed", state.micMuted ? "true" : "false");
      micStateEl.setAttribute("aria-label", key === "muted" ? "Microphone off. Tap to turn it on." : key === "broken" ? "The microphone is not working. Tap for help." : "Microphone on. Tap to mute.");
      micStateLabel.textContent = key === "muted" ? "Mic off" : key === "broken" ? "Can't hear you" : "Mic on";
      btnMic.textContent = state.micMuted ? "Turn microphone on" : "Mute microphone";
      stage.classList.toggle("mic-muted", state.micMuted);
    }
  }

  function updateDrawerMic() {
    if (!drawerMic) return;
    drawerMic.textContent = state.micMuted ? "off" : state.micProblem ? "not working" : Number(state.lastRms || 0) > 0.01 ? "hearing something" : "quiet";
  }

  function setMicProblem(problem) {
    state.micProblem = problem || null;
    updateMicState();
    updateDrawerMic();
  }

  function updateTalkButton() {
    const busy = state.phase !== "idle";
    const label = state.pttActive ? "Done" : "Stop";
    if (micBtnLabel.textContent !== label) micBtnLabel.textContent = label;
    micBtn.classList.toggle("busy", busy || state.pttActive);
    if (!busy) state.voiceStarted = false;
    notMeBtn.classList.toggle("visible", busy && !!state.voiceStarted);
  }

  // It was not being spoken to: save the clip that woke it and go quiet.
  function markWrongWake() {
    send({ type: "wakeword_feedback", kind: "false_positive" });
    stopTurn();
    rig.gesture("shake");
  }

  function setMicMuted(value, opts) {
    const next = !!value;
    const options = opts || {};
    const changed = next !== state.micMuted;
    state.micMuted = next;
    try { localStorage.setItem("torva.micMuted", next ? "1" : "0"); } catch (err) { /* storage unavailable */ }
    if (next && state.pttActive) stopPtt();
    updateMicState();
    if (options.notify !== false) {
      if (nativeBridge && typeof nativeBridge.setMicMuted === "function") nativeBridge.setMicMuted(next); // mutes on the device and tells the server
      else send({ type: "mute", value: next });
    }
    if (changed && options.quiet !== true) toast(next ? "Microphone off" : "Microphone on");
  }

  // ----------------------------------------------------------------- offline
  function updateOfflineBanner() {
    if (!offlineBanner) return;
    const off = devState === "offline" || (state.wsFailed && !state.connected);
    offlineBanner.classList.toggle("hidden", !off);
    stage.classList.toggle("offline", off);
  }

  // ------------------------------------------------- ambient glance (item 51)
  // The first alarm and the running timer, from data this screen already receives. Everything else waits to be asked for.

  function glanceItems() {
    const nowSec = Date.now() / 1000;
    const next = (kind) => (state.timers || [])
      .filter((t) => t && t.kind === kind && !t.paused && Number(t.fire_at) > nowSec)
      .sort((a, b) => Number(a.fire_at) - Number(b.fire_at));
    const items = [];
    const alarms = next("alarm");
    if (alarms.length) {
      const time = window.TorvaCards.formatClock(Number(alarms[0].fire_at)).replace(":00", "");
      items.push({ kind: "timer", text: `${alarms.length > 1 ? "First alarm" : "Alarm"} ${time}` });
    }
    const timers = next("timer");
    if (timers.length) {
      items.push({ kind: "timer", text: `Timer ${window.TorvaCards.formatDuration(Number(timers[0].fire_at) - nowSec)}` });
    }
    return items;
  }

  function paintGlance(el, items) {
    if (!el) return;
    const key = items.map((i) => `${i.kind}:${i.text}`).join("|");
    if (el.getAttribute("data-key") === key) return;
    el.setAttribute("data-key", key);
    el.textContent = "";
    items.forEach((item) => {
      const span = document.createElement("button");
      span.type = "button";
      span.setAttribute("data-card", item.kind);
      span.className = `glance-item glance-${item.kind}`;
      span.textContent = item.text;
      el.appendChild(span);
    });
  }

  function updateGlance() {
    const items = glanceItems();
    paintGlance(chromeGlanceEl, items);
    paintGlance(ambientGlanceEl, items);
  }

  function updateEyesFromPhase() {
    if (state.phase === "listening") {
      rig.setState("listening");
    } else if (state.phase === "thinking") {
      rig.setState("thinking");
    } else if (state.phase === "speaking") {
      rig.setState("speaking");
    } else if (state.sleeping) {
      rig.setState("sleeping");
    } else {
      rig.setState("idle");
    }
    updateWakeUi();
    syncStageMode();
  }

  // ---------------------------------------------------------------- WebSocket
  function send(obj) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(obj));
      return true;
    }
    return false;
  }

  // Which display is this? ?device_id= (or ?room=) wins; the Echo's WebView has the native bridge and is the
  // echo-show-5 device. A plain browser tab (log page, preview, laptop) stays untagged so it never steers the Echo.
  function deviceScope() {
    try {
      const q = new URLSearchParams(location.search);
      const explicit = (q.get("device_id") || q.get("room") || "").trim();
      if (explicit) return explicit.slice(0, 64);
    } catch (err) { /* old WebView without URLSearchParams */ }
    const bridge = window.TorvaNative;
    if (bridge && typeof bridge.getDeviceId === "function") return bridge.getDeviceId(); // app 1.8: may be another tablet
    return bridge ? "echo-show-5" : "";
  }

  // Directions (map, steps, hand-off to Google Maps) belong to the phone; the Echo only gets a spoken answer.
  function isPhoneDisplay() {
    return !!window.TorvaPhone || deviceScope().indexOf("phone-") === 0;
  }

  function connect() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    let ws;
    try {
      const scope = deviceScope();
      ws = new WebSocket(`${proto}//${location.host}/ws${scope ? `?device_id=${encodeURIComponent(scope)}` : ""}`);
    } catch (err) {
      scheduleReconnect();
      return;
    }
    state.ws = ws;
    ws.onopen = () => {
      state.connected = true;
      state.reconnectDelay = 1000;
      updateConnectionUi();
      send({ type: "wakeword_status" });
      // The server forgets a mute across restarts; say it again on every (re)connect.
      if (state.micMuted) send({ type: "mute", value: true });
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data !== "string") return;
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (err) {
        return;
      }
      handleMessage(msg);
    };
    ws.onclose = () => {
      state.connected = false;
      state.wsFailed = true;
      state.ws = null;
      updateConnectionUi();
      scheduleReconnect();
    };
    ws.onerror = () => {};
  }

  function scheduleReconnect() {
    state.wsFailed = true;
    updateOfflineBanner();
    const delay = state.reconnectDelay;
    state.reconnectDelay = Math.min(8000, Math.round(state.reconnectDelay * 1.6));
    setTimeout(connect, delay);
  }

  function startPing() {
    if (state.pingTimer) return;
    state.pingTimer = setInterval(() => {
      if (!state.connected) return;
      state.pingSentAt = performance.now();
      send({ type: "ping" });
    }, 12000);
  }
  startPing();

  let appViewFallback = null;

  function handleAppView(msg) {
    const action = String((msg && msg.action) || "close").toLowerCase();
    if (action === "open") {
      const url = String((msg && msg.url) || "").trim();
      if (!/^https?:\/\//i.test(url)) return;
      const name = String((msg && msg.name) || "App");
      markActivity();
      if (window.TorvaNative && typeof window.TorvaNative.openWebApp === "function") {
        try {
          window.TorvaNative.openWebApp(url, name);
          return;
        } catch (err) {}
      }
      if (!appViewFallback) {
        const overlay = document.createElement("div");
        overlay.id = "app-view-overlay";
        overlay.style.cssText =
          "position:fixed;top:0;right:0;bottom:0;left:0;z-index:9999;background:#000;display:flex;flex-direction:column";
        const back = document.createElement("button");
        back.type = "button";
        back.className = "app-view-back";
        back.textContent = "Back to Torva";
        back.addEventListener("click", () => handleAppView({ action: "close" }));
        overlay.appendChild(back);
        const frame = document.createElement("iframe");
        frame.id = "app-view-frame";
        frame.style.cssText = "border:0;width:100%;height:100%;background:#000";
        frame.setAttribute("allow", "autoplay; fullscreen; encrypted-media");
        overlay.appendChild(frame);
        document.body.appendChild(overlay);
        appViewFallback = { overlay, frame };
      }
      appViewFallback.overlay.style.display = "flex";
      appViewFallback.frame.src = url;
    } else {
      exitSlideshow();
      if (state.activeCard) closeCard(); // "go back" means the home screen, whatever is in the way
      if (window.TorvaNative && typeof window.TorvaNative.closeWebApp === "function") {
        try {
          window.TorvaNative.closeWebApp();
        } catch (err) {}
      }
      if (appViewFallback) {
        appViewFallback.overlay.style.display = "none";
        appViewFallback.frame.src = "about:blank";
      }
    }
  }

  function handleMessage(msg) {
    switch (msg.type) {
      case "mute":
        // Server-pushed mic mute (another screen or a voice command); do not echo it back.
        if (typeof msg.value === "boolean") setMicMuted(msg.value, { notify: false });
        break;
      case "mic_health":
        setMicProblem(msg.problem);
        break;
      case "theme":
        if (window.TorvaTheme) window.TorvaTheme.apply(msg.name);
        break;
      case "ui_hash":
        // Pushed by the server when the files it serves change on disk (a deploy without a restart).
        if (state.uiHash && msg.ui_hash && msg.ui_hash !== state.uiHash) {
          location.reload();
        }
        break;
      case "init":
        if (state.uiHash && msg.ui_hash && msg.ui_hash !== state.uiHash) {
          location.reload();
          return;
        }
        // The server remembers the theme across devices and restarts; it wins over the local cache.
        if (msg.theme && window.TorvaTheme) window.TorvaTheme.apply(msg.theme);
        if (msg.ui_hash) state.uiHash = msg.ui_hash;
        state.timers = msg.timers || [];
        state.weather = msg.weather || null;
        state.wakeword = msg.wakeword || {};
        state.enrollment = msg.enrollment || {};
        state.tools = msg.tools || [];
        state.config = msg.config || {};
        setMicProblem(msg.mic_problem);
        if (msg.config && msg.config.location) {
          // no-op; location appears in cards
        }
        updateWakeUi();
        updateConnectionUi();
        updateClock();
        if (state.activeCard === "timer") refreshTimerCard();
        break;
      case "pong":
        if (state.pingSentAt) state.latencyMs = Math.round(performance.now() - state.pingSentAt);
        updateConnectionUi();
        break;
      case "state": {
        const wasListening = state.phase === "listening";
        state.mode = msg.mode || "home";
        state.phase = msg.phase || "idle";
        if (typeof msg.mic_muted === "boolean" && msg.mic_muted !== state.micMuted) setMicMuted(msg.mic_muted, { notify: false, quiet: true });
        if (window.TorvaPlayer) window.TorvaPlayer.onPhase(state.phase);
        if (state.phase === "idle" && state.afterTurn) runAfterTurn();
        if (typeof msg.whisper === "boolean") setWhisperMode(msg.whisper);
        if (state.phase === "idle") setWhisperMode(false);
        if (msg.generation_id != null) state.generationId = msg.generation_id;
        if (state.phase === "thinking" || state.phase === "listening") {
          state.serverTurnDone = false;
        }
        if (!wasListening && state.phase === "listening") {
          markActivity();
        }
        updateEyesFromPhase();
        break;
      }
      case "wake":
        state.tapped = false;
        state.voiceStarted = true;
        exitSlideshow("wake");
        stopAudio();
        clearResponseHold(false);
        state.responseHoldUntil = 0;
        state.serverTurnDone = false;
        state.pendingEmote = null;
        markActivity();
        if (msg.audio_b64) queueAudio(msg.audio_b64, msg.generation_id);
        state.promptText = "";
        state.replyText = "";
        state.replyGenId = null;
        state.turnPromptSet = false;
        updateConversationHeader();
        state.phase = "listening";
        updateEyesFromPhase();
        break;
      case "transcript":
        markActivity();
        if (msg.raw_text !== undefined && !state.tapped) state.voiceStarted = true; // heard, not typed or tapped
        if (typeof msg.whisper === "boolean") setWhisperMode(msg.whisper);
        if (msg.text) {
          state.promptText = msg.text;
          state.turnPromptSet = true;
          state.replyText = "";
          state.replyGenId = null;
          state.pendingEmote = null;
          rig.setState("thinking");
          state.phase = "thinking";
          syncStageMode();
        } else {
          state.promptText = "";
          state.turnPromptSet = false;
          updateConversationHeader();
          refreshStageClasses();
        }
        break;
      case "tts_chunk":
        markActivity();
        if (typeof msg.whisper === "boolean") setWhisperMode(msg.whisper);
        if (msg.emote && String(msg.emote).toLowerCase() !== "idle") {
          state.pendingEmote = String(msg.emote).toLowerCase();
        }
        if (msg.text) {
          state.sentence = msg.text;
          const gid = msg.generation_id != null ? msg.generation_id : state.generationId;
          const seq = Number(msg.seq || 1);
          if (state.replyGenId !== gid || seq <= 1) {
            state.replyText = msg.text;
            state.replyGenId = gid;
          } else if (state.replyText && !state.replyText.endsWith(msg.text)) {
            state.replyText = `${state.replyText} ${msg.text}`.trim();
          }
          updateConversationHeader();
        }
        state.phase = "speaking";
        rig.setState("speaking");
        if (msg.text && Number(msg.seq || 1) <= 1) {
          if (THANKS_RE.test(state.promptText)) rig.gesture("bow");
          else if (/\?\s*$/.test(msg.text)) rig.gesture("ask");
        }
        if (msg.text && typeof rig.feedSpeech === "function") rig.feedSpeech(msg.text);
        syncStageMode();
        if (msg.audio_b64) {
          queueAudio(msg.audio_b64, msg.generation_id);
        } else if (msg.text) {
          // The speaker is another process, so its progress is estimated. Sentences queue up behind each other.
          const estimated = Math.max(900, (String(msg.text).length / 14) * 1000);
          state.simUntil = Math.max(state.simUntil, performance.now()) + estimated;
        }
        break;
      case "tts_done":
        if (msg.emote && String(msg.emote).toLowerCase() !== "idle") {
          state.pendingEmote = String(msg.emote).toLowerCase();
        }
        if (msg.whisper === false) setWhisperMode(false);
        state.tapped = false;
        state.serverTurnDone = true;
        if (msg.generation_id != null) state.generationId = msg.generation_id;
        maybeFinishTurn();
        break;
      case "cancelled":
        if (typeof rig.cancelSpeech === "function") rig.cancelSpeech();
        stopAudio();
        setWhisperMode(false);
        clearResponseHold(false);
        state.responseHoldUntil = 0;
        state.phase = "idle";
        state.serverTurnDone = true;
        state.simUntil = 0;
        state.afterTurn = null;
        state.pendingEmote = null;
        state.promptText = "";
        state.replyText = "";
        state.replyGenId = null;
        state.turnPromptSet = false;
        updateConversationHeader();
        updateEyesFromPhase();
        rig.reactToCard("cancelled", msg);
        break;
      case "slideshow":
        if (String(msg.action || "start").toLowerCase() === "start") {
          startSlideshow(msg.source || undefined);
        } else {
          exitSlideshow();
        }
        break;
      case "app_view":
        handleAppView(msg);
        break;
      case "display_mode":
        if (msg.mode === "menu") openMenu();
        else if (msg.mode === "video_fill" || msg.mode === "video_fit") {
          if (state.activeCard) closeCard();
          if (window.TorvaPlayer) window.TorvaPlayer.setFit(msg.mode === "video_fill" ? "cover" : "contain");
        }
        else if (msg.mode === "brightness") setScreenBrightness(msg.level != null ? Number(msg.level) : 100 - effectiveDim() + Number(msg.delta || 0));
        else if (msg.mode === "mic_off") afterTurn(() => setMicMuted(true));
        else if (msg.mode === "timers_small" || msg.mode === "timers_full") setTimersFull(msg.mode === "timers_full");
        else afterTurn(() => setNight(msg.mode === "night"));
        break;
      case "duck":
        if (window.TorvaPlayer) window.TorvaPlayer.onPhase(msg.on ? "listening" : state.phase);
        break;
      case "timer_dismissed":
        if (!firedBanner.classList.contains("hidden")) rig.emote("relieved");
        hideFiredBanner();
        break;
      case "routine":
        runRoutine(msg.action || msg.name || msg.routine || "");
        break;
      case "open_card":
        if (msg.card_type) requestCard(String(msg.card_type));
        break;
      case "card":
        if (msg.intent === "set_timer" && !state.timersFull) break;
        if (msg.card) presentCard(msg.card);
        break;
      case "telemetry":
        // Legacy telemetry frame: upgrades an open card if it is the same type.
        if (msg.card && msg.card.type && state.activeCard && msg.card.type === state.activeCard) {
          presentCard(msg.card);
        }
        break;
      case "timers":
        state.timers = msg.timers || [];
        if (state.activeCard === "timer") {
          if (state.cardData) {
            state.cardData = {
              ...state.cardData,
              type: "timer",
              timers: state.timers.filter((t) => t.kind === "timer"),
              alarms: state.timers.filter((t) => t.kind === "alarm"),
              count: state.timers.length,
            };
            renderCard(state.cardData);
            rig.reactToCard("timer", state.cardData);
          } else {
            requestCard("timer");
          }
        }
        break;
      case "timer_fired":
        showFiredBanner(msg.timer || {}, msg.speech);
        if (state.activeCard === "timer") requestCard("timer");
        break;
      case "device_action":
        applyDeviceAction(msg.action);
        break;
      case "player":
        if (window.TorvaPlayer) window.TorvaPlayer.handle(msg);
        // A new track: redraw the open music card so the title, art and lyrics follow it.
        if (msg.op === "load" && state.activeCard === "music") {
          setTimeout(() => {
            if (state.activeCard === "music") send({ type: "card_request", card_type: "music" });
          }, 700);
        }
        break;
      case "enrollment_progress":
      case "enrollment_finalized":
        handleEnrollmentUpdate(msg);
        break;
      case "enrollment_ready":
        break;
      case "training_progress":
        handleTrainingProgress(msg);
        break;
      case "wakeword_status":
        state.wakeword = msg;
        updateWakeUi();
        updateConnectionUi();
        break;
      case "mic_rms":
        state.lastRms = msg.rms || 0;
        rig.setAudioLevel(clamp(state.lastRms * 4.5, 0, 1));
        updateEnrollmentLevel();
        if (state.menuOpen) updateDrawerMic();
        break;
      case "open_enrollment":
        closeMenu();
        openEnrollmentModal();
        break;
      case "sleep":
        afterTurn(sleepScreen);
        break;
      case "retrain_started":
        toast(msg.started ? "Learning from the latest recordings" : "It is already learning");
        break;
      case "feedback_saved":
        toast("Noted, it will learn from that");
        break;
      case "agent_job": {
        if (String(msg.status || "started") === "started") {
          state.agentJobId = msg.job_id || null;
          if (typeof msg.whisper === "boolean") setWhisperMode(msg.whisper);
          updateAgentProgress({
            step: 0,
            total: msg.estimated_total || 3,
            label: "Planning the steps...",
          });
        }
        break;
      }
      case "agent_step": {
        state.agentJobId = msg.job_id || state.agentJobId;
        const step = Number(msg.step || 0);
        const total = Math.max(step, Number(msg.total || 0));
        updateAgentProgress({
          step,
          total,
          label: `Step ${step} of ${total}: ${msg.label || "Working..."}`,
        });
        if (typeof msg.whisper === "boolean") setWhisperMode(msg.whisper);
        break;
      }
      case "agent_done": {
        if (msg.job_id && state.agentJobId && msg.job_id !== state.agentJobId) break;
        updateAgentProgress(null);
        state.agentJobId = null;
        if (String(msg.status || "") === "error" && msg.error) toast(msg.error);
        else if (String(msg.status || "") === "done") rig.emote("proud", 1500);
        break;
      }
      case "ha_alert": {
        // A leak or an open door has to stay up until somebody has seen it.
        presentCard({ type: "notice", title: msg.title || "Home alert", message: msg.message || "" });
        rig.emote("alert", 1200);
        break;
      }
      case "tool_result":
        if (msg.result && msg.result.card) presentCard(msg.result.card);
        if (msg.result && msg.result.summary && msg.tool === "home") toast(msg.result.summary);
        break;
      case "error":
        toast(msg.message || "Something went wrong");
        rig.reactToCard("error", msg);
        break;
      default:
        break;
    }
  }

  // ------------------------------------------------------------ audio playback
  function ensureAudio() {
    if (!state.audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      try {
        state.audioCtx = new Ctx();
        state.audioGain = state.audioCtx.createGain();
        state.audioAnalyser = state.audioCtx.createAnalyser();
        state.audioAnalyser.fftSize = 256;
        state.audioGain.gain.value = state.muted ? 0 : state.volume;
        state.audioGain.connect(state.audioAnalyser);
        state.audioAnalyser.connect(state.audioCtx.destination);
      } catch (err) {
        state.audioCtx = null;
      }
    }
    if (state.audioCtx && state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(() => {});
    }
    return state.audioCtx;
  }

  function queueAudio(b64, genId) {
    const ctx = ensureAudio();
    if (!ctx) {
      // No audio context: simulate speaking timing from duration unavailable; flag done later.
      state.simUntil = performance.now() + 1500;
      return;
    }
    const epoch = state.audioEpoch;
    let decoded;
    try {
      const buf = base64ToArrayBuffer(b64);
      decoded = ctx.decodeAudioData(buf.slice(0));
    } catch (err) {
      return;
    }
    state.audioQueue.push({ decoded, genId, epoch });
    pumpAudio();
  }

  async function pumpAudio() {
    if (state.audioPlaying) return;
    while (state.audioQueue.length) {
      const item = state.audioQueue[0];
      if (item.epoch !== state.audioEpoch) {
        state.audioQueue.shift();
        continue;
      }
      let buffer;
      try {
        buffer = await item.decoded;
      } catch (err) {
        state.audioQueue.shift();
        continue;
      }
      if (item.epoch !== state.audioEpoch) {
        state.audioQueue.shift();
        continue;
      }
      state.audioPlaying = true;
      const ctx = state.audioCtx;
      if (!ctx) {
        state.audioPlaying = false;
        state.audioQueue.shift();
        continue;
      }
      await new Promise((resolve) => {
        const src = ctx.createBufferSource();
        src.buffer = buffer;
        src.connect(state.audioGain);
        state.audioCurrent = src;
        src.onended = () => {
          state.audioCurrent = null;
          resolve();
        };
        try {
          src.start();
        } catch (err) {
          resolve();
        }
      });
      state.audioPlaying = false;
      state.audioQueue.shift();
    }
    maybeFinishTurn();
  }

  function stopAudio() {
    state.audioEpoch += 1;
    state.audioQueue = [];
    state.audioPlaying = false;
    if (state.audioCurrent) {
      try {
        state.audioCurrent.stop();
      } catch (err) {}
      state.audioCurrent.onended = null;
      state.audioCurrent = null;
    }
    if (state.audioAnalyser) rig.setAudioLevel(0);
  }

  function maybePlayLocalChime(kind) {
    const ctx = ensureAudio();
    if (!ctx) return;
    const notes = TRIGGER_SOUNDS[kind] || TRIGGER_SOUNDS.done;
    const now = ctx.currentTime;
    notes.forEach((freq, i) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, now + i * 0.09);
      gain.gain.exponentialRampToValueAtTime(0.16, now + i * 0.09 + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + i * 0.09 + 0.22);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + i * 0.09);
      osc.stop(now + i * 0.09 + 0.24);
    });
  }

  function maybeFinishTurn() {
    if (state.phase !== "speaking") return;
    const now = performance.now();
    if (!state.serverTurnDone) return;
    if (state.audioPlaying || state.audioQueue.length > 0) return;
    if (now < state.simUntil) return;
    finishTurn();
  }

  function clearResponseHold(clearText) {
    clearTimeout(state.responseHoldTimer);
    state.responseHoldTimer = null;
    state.responseHoldUntil = 0;
    if (clearText && !state.activeCard && state.phase === "idle") {
      state.promptText = "";
      state.replyText = "";
      state.replyGenId = null;
      state.turnPromptSet = false;
      updateConversationHeader();
    }
  }

  function finishTurn() {
    state.phase = "idle";
    state.mode = "home";
    state.serverTurnDone = false;
    state.simUntil = 0;
    state.turnPromptSet = false;
    setWhisperMode(false);
    if (window.TorvaPlayer) window.TorvaPlayer.onPhase("idle"); // no "idle" frame follows a reply: bring the music back up
    if (!state.activeCard) {
      if (state.replyText && String(state.replyText).trim()) {
        state.responseHoldUntil = performance.now() + 6500;
        clearTimeout(state.responseHoldTimer);
        state.responseHoldTimer = setTimeout(() => {
          state.responseHoldTimer = null;
          state.responseHoldUntil = 0;
          if (!state.activeCard && state.phase === "idle") {
            state.promptText = "";
            state.replyText = "";
            state.replyGenId = null;
            state.turnPromptSet = false;
            updateConversationHeader();
            if (state.sleeping) rig.setState("sleeping");
          }
          syncStageMode();
        }, 6500);
        updateConversationHeader();
      } else {
        clearResponseHold(false);
        state.promptText = "";
        state.replyText = "";
        state.replyGenId = null;
        updateConversationHeader();
      }
    } else {
      clearResponseHold(false);
      state.responseHoldUntil = 0;
    }
    rig.setState("idle");
    if (state.pendingEmote && state.pendingEmote !== "idle") {
      rig.emote(state.pendingEmote, 1500);
    }
    state.pendingEmote = null;
    syncStageMode();
    runAfterTurn();
  }

  function runAfterTurn() {
    const fn = state.afterTurn;
    state.afterTurn = null;
    if (fn) fn();
  }

  // audio level analyser loop
  function audioLevelTick() {
    if (state.phase === "speaking" && state.audioPlaying && state.audioAnalyser) {
      if (!state.audioAnalysisData || state.audioAnalysisData.length !== state.audioAnalyser.fftSize) {
        state.audioAnalysisData = new Uint8Array(state.audioAnalyser.fftSize);
      }
      const data = state.audioAnalysisData;
      state.audioAnalyser.getByteTimeDomainData(data);
      let sum = 0;
      for (let i = 0; i < data.length; i++) {
        const v = (data[i] - 128) / 128;
        sum += v * v;
      }
      const rms = Math.sqrt(sum / data.length);
      rig.setAudioLevel(clamp(rms * 2.4, 0, 1));
    }
    requestAnimationFrame(audioLevelTick);
  }
  requestAnimationFrame(audioLevelTick);

  // Drawer swatches: one button per palette, ringed when active. Choosing one tells the server so it sticks.
  function buildThemeSwatches() {
    const host = document.getElementById("theme-swatches");
    if (!host || !window.TorvaTheme) return;
    const T = window.TorvaTheme;
    host.innerHTML = "";
    T.names().forEach((name) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "theme-swatch";
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-label", T.THEMES[name].label);
      btn.dataset.theme = name;
      btn.style.setProperty("--swatch", T.THEMES[name].accent);
      btn.addEventListener("click", () => {
        T.apply(name);
        send({ type: "set_theme", name });
      });
      host.appendChild(btn);
    });
    const sync = () => {
      host.querySelectorAll(".theme-swatch").forEach((b) => b.setAttribute("aria-checked", b.dataset.theme === T.current ? "true" : "false"));
    };
    T.onChange(sync);
    sync();
  }

  function applyDeviceAction(action) {
    if (!action) return;
    if (action.action === "volume_set") {
      state.volume = clamp(Number(action.level) / 100, 0, 1);
      updateVolumeUi();
    } else if (action.action === "volume_delta") {
      state.volume = clamp(state.volume + Number(action.delta) / 100, 0, 1);
      updateVolumeUi();
    } else if (action.action === "volume_mute") {
      state.muted = !!action.muted;
      updateVolumeUi();
    }
  }

  function updateVolumeUi() {
    if (state.audioGain) state.audioGain.gain.value = state.muted ? 0 : state.volume;
    const pct = Math.round(state.volume * 100);
    volumeSlider.value = String(pct);
    volumeValue.textContent = state.muted ? "off" : `${pct}%`;
    btnMute.textContent = state.muted ? "Unmute speaker" : "Mute speaker";
  }

  // -------------------------------------------------------------------- cards
  function setCardChrome(meta) {
    cardTitle.textContent = meta.title || "";
  }

  function renderCard(card) {
    state.cardData = card;
    const rawType = String(card.type || "").toLowerCase();
    clearTimeout(state.cardLoadTimer);
    const meta = devMeta(card) || window.TorvaCards.render(card);
    setCardChrome(meta);
    cardBody.innerHTML = meta.html;
    cardPanel.classList.remove("hidden");
    cardBody.scrollTop = 0;
    TorvaCards.showTab(cardBody);
  }

  function presentCard(card) {
    if (!card || !card.type) return;
    if (String(card.type).toLowerCase() === "directions" && !isPhoneDisplay()) return;
    if (state.slideshowActive) exitSlideshow();
    clearResponseHold(false);
    state.responseHoldUntil = 0;
    let type = String(card.type).toLowerCase();
    if (type === "timers") type = "timer";
    if (type === "recipes") type = "recipe";
    if (type === "homelab") type = "home";
    if (type === "weather" && card.temperature != null) state.weather = card; // the home screen shows the same forecast
    state.activeCard = type;
    pushCardHistory(type, card);
    if (state.phase === "idle") rig.setState(state.sleeping ? "sleeping" : "idle");
    markActivity();
    renderCard(card);
    syncStageMode();
    rig.reactToCard(type, card);
  }

  // Dev preview (?_state=...): swaps what a card would show for the forced state.
  function devMeta(card) {
    if (!devState || devState === "offline" && !devParams.cardGiven) return null;
    const type = String((card && card.type) || devParams.card).toLowerCase();
    if (devState === "loading") return window.TorvaCards.loading(type);
    if (devState === "overflow") return window.TorvaCards.render(window.TorvaCards.devSample(type));
    return window.TorvaCards.stateMeta(type, devState);
  }

  // A request that failed or never answered must not leave the skeleton on screen forever.
  function showCardState(type, kind, message) {
    clearTimeout(state.cardLoadTimer);
    if (state.activeCard !== type) return;
    const meta = window.TorvaCards.stateMeta(type, kind, { message });
    setCardChrome(meta);
    cardBody.innerHTML = meta.html;
    cardPanel.classList.remove("hidden");
  }

  function cardFailed(type, err) {
    showCardState(type, state.connected ? "error" : "offline", err && err.message ? err.message : "");
  }

  function openCardLoading(type) {
    if (state.slideshowActive) exitSlideshow();
    clearResponseHold(false);
    state.responseHoldUntil = 0;
    state.activeCard = type;
    state.cardData = null;
    if (state.phase === "idle") rig.setState("idle");
    const meta = window.TorvaCards.loading(type);
    setCardChrome(meta);
    cardBody.innerHTML = meta.html;
    cardPanel.classList.remove("hidden");
    clearTimeout(state.cardLoadTimer);
    if (devState !== "loading") {
      state.cardLoadTimer = setTimeout(() => {
        if (state.activeCard === type && !state.cardData) cardFailed(type, { message: "Torva did not answer in time." });
      }, tokenNum("--card-load-timeout"));
    }
    syncStageMode();
  }

  function requestCard(type) {
    const requested = String(type || "").toLowerCase();
    if (requested === "directions" && !isPhoneDisplay()) return;
    if (requested === "camera") {
      takeLook();
      return;
    }
    openCardLoading(requested);
    if (requested === "energy") {
      clearResponseHold(false);
      state.responseHoldUntil = 0;
      fetch("/api/cards/home")
        .then((r) => r.json())
        .then((data) => {
          if (data && data.card) presentCard({ ...data.card, type: "energy" });
          else cardFailed("energy", { message: "No telemetry came back." });
        })
        .catch((err) => cardFailed("energy", err));
      return;
    }
    if (!send({ type: "card_request", card_type: requested })) {
      fetch(`/api/cards/${encodeURIComponent(requested)}`)
        .then((r) => r.json())
        .then((data) => {
          if (data && data.card) presentCard(data.card);
          else cardFailed(requested, { message: "The server returned no card." });
        })
        .catch((err) => cardFailed(requested, err));
    }
  }

  function closeCard() {
    clearTimeout(state.cardLoadTimer);
    clearResponseHold(false);
    state.responseHoldUntil = 0;
    state.activeCard = null;
    state.cardData = null;
    state.cardHistory = [];
    state.cardHistoryIndex = -1;
    cardPanel.classList.add("hidden");
    cardBody.textContent = ""; // hidden weather icons and progress bars would keep animating
    if (state.phase === "idle") {
      state.promptText = "";
      state.replyText = "";
      state.replyGenId = null;
      state.turnPromptSet = false;
      updateConversationHeader();
      rig.setState(state.sleeping ? "sleeping" : "idle");
    }
    markActivity();
    syncStageMode();
    rig.reactToCard("close", {});
  }

  function refreshTimerCard() {
    send({ type: "card_request", card_type: "timer" });
  }

  // Alexa-style hints on the idle home screen. They teach what Torva can do without a tutorial.
  const IDLE_TIPS = [
    'What\u2019s the weather?',
    'Set a timer for ten minutes',
    'Play some music',
    'Give me a recipe for pad thai',
    'Add milk to my shopping list',
    'What\u2019s my day look like?',
    'Show me my server stats',
    'Turn on night mode',
    'Play rain sounds for an hour',
    'What\u2019s the news?',
    'Add batteries to my hardware store list',
    'Start a stopwatch',
    'Turn off the lights in ten minutes',
    'Make it green',
    'How far is the airport?',
    'Tell me a joke',
    'Wake me up at six thirty with Pumped Up Kicks',
  ];
  let idleTipIndex = 0;
  let idleTipChangedAt = -1e9; // so the first hint appears right away

  // The "Try ..." hints can be switched off in the drawer; the choice survives restarts.
  function tipsEnabled() {
    try { return localStorage.getItem("torva.tips") === "on"; } catch (e) { return false; }
  }
  function initTipsToggle() {
    const box = document.getElementById("tips-toggle");
    if (!box) return;
    box.checked = tipsEnabled();
    box.addEventListener("change", () => {
      try { localStorage.setItem("torva.tips", box.checked ? "on" : "off"); } catch (e) { /* storage unavailable */ }
      idleTipChangedAt = -1e9;
      updateIdleTip();
    });
  }

  function updateIdleTip() {
    const el = document.getElementById("idle-tip");
    if (!el) return;
    if (!tipsEnabled()) {
      el.classList.remove("visible");
      return;
    }
    const home = state.phase === "idle" && !state.activeCard && !stage.classList.contains("split-mode") && !state.menuOpen;
    const now = performance.now();
    if (home && now - idleTipChangedAt > 14000) {
      // Fade out, swap the text while invisible, fade back in.
      idleTipChangedAt = now;
      el.classList.remove("visible");
      setTimeout(() => {
        const phrase = (state.wakeword && state.wakeword.phrase) || "Torva";
        const name = phrase.replace(/\b\w/g, (c) => c.toUpperCase());
        const tip = IDLE_TIPS[idleTipIndex % IDLE_TIPS.length];
        el.innerHTML = `Try \u201C<b>${name}, ${tip.charAt(0).toLowerCase()}${tip.slice(1)}</b>\u201D`;
        idleTipIndex += 1;
        if (state.phase === "idle" && !state.activeCard) el.classList.add("visible");
      }, 650);
    } else if (!home) {
      el.classList.remove("visible");
      idleTipChangedAt = Math.min(idleTipChangedAt, now - 13000); // reappear promptly after a conversation
    }
  }

  // A scrolling card gets a bottom fade while there is more below.

  async function handleCardAction(tool, args) {
    markActivity();
    if (!send({ type: "tool_action", tool, args })) {
      try {
        const resp = await fetch(`/api/tools/${encodeURIComponent(tool)}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(args || {}),
        });
        const result = await resp.json();
        if (result && result.card) presentCard(result.card);
        if (result && result.summary) toast(result.summary);
      } catch (err) {
        toast("That did not work");
      }
    }
  }

  function bindCardEvents() {
    cardBody.addEventListener("click", (ev) => {
      const actionBtn = ev.target.closest("[data-action]");
      if (actionBtn) {
        const action = actionBtn.getAttribute("data-action");
        if (action === "look") {
          takeLook();
          return;
        }
        if (action === "open-card") {
          const card = actionBtn.getAttribute("data-card");
          if (card) requestCard(card);
          return;
        }
        if (action === "open-maps") {
          if (window.TorvaPhone && typeof window.TorvaPhone.openMaps === "function") {
            window.TorvaPhone.openMaps(
              actionBtn.getAttribute("data-query") || "",
              Number(actionBtn.getAttribute("data-lat")),
              Number(actionBtn.getAttribute("data-lon")),
              actionBtn.getAttribute("data-mode") || "d"
            );
          }
          return;
        }
      }
      const btn = ev.target.closest("[data-tool]");
      if (btn && btn.hasAttribute("data-confirm") && !btn.classList.contains("armed")) {
        const label = $(".dev-state", btn);
        const before = label.textContent;
        btn.classList.add("armed");
        label.textContent = btn.getAttribute("data-confirm");
        setTimeout(() => {
          btn.classList.remove("armed");
          label.textContent = before;
        }, 4000);
        return;
      }
      if (btn) {
        let args = {};
        try {
          args = JSON.parse(btn.getAttribute("data-args") || "{}");
        } catch (err) {}
        if (args.action === "cancel" && args.cancel_id) {
          // Optimistic removal for instant feedback.
          if (state.activeCard === "timer") btn.closest(".timer-item")?.remove();
        }
        const toolName = btn.getAttribute("data-tool");
        if (toolName === "lists" && (args.action === "check_grocery" || args.action === "complete_reminder")) {
          rig.gesture("nod");
        }
        handleCardAction(toolName, args);
      }
    });
    // A slider on a card: the number follows the finger, the command goes out when it is let go.
    cardBody.addEventListener("input", (ev) => {
      const live = ev.target.type === "range" && ev.target.parentElement.querySelector("[data-live]");
      if (live) live.textContent = `${ev.target.value}${live.getAttribute("data-live")}`;
    });
    cardBody.addEventListener("change", (ev) => {
      if (ev.target.type !== "range" || !ev.target.hasAttribute("data-tool")) return;
      handleCardAction(ev.target.getAttribute("data-tool"), { ...JSON.parse(ev.target.getAttribute("data-args")), value: Number(ev.target.value) });
    });
    cardBody.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const form = ev.target.closest("form[data-form]");
      if (!form) return;
      const kind = form.getAttribute("data-form");
      const fd = new FormData(form);
      if (kind === "directions") {
        const destination = String(fd.get("destination") || "").trim();
        if (!destination) return;
        handleCardAction("directions", { destination });
      }
    });
  }

  // -------------------------------------------------------------------- menu
  // Personality picker in the drawer: marks the persona active for this display and switches it on tap.
  function refreshPersona() {
    fetch("/api/persona?device_id=" + encodeURIComponent(deviceScope()))
      .then((r) => (r.ok ? r.json() : null))
      .then((info) => {
        if (!info) return;
        document.querySelectorAll("[data-persona]").forEach((btn) => {
          btn.classList.toggle("active", btn.getAttribute("data-persona") === info.active);
        });
      })
      .catch(() => {});
  }

  const MENU_PANES = {
    controls: { title: "Menu" },
    apps: { title: "Apps", parent: "controls" },
    settings: { title: "Settings", parent: "controls" },
    look: { title: "Screen", parent: "settings" },
    colour: { title: "Colour", parent: "look" },
    photos: { title: "Show photos", parent: "look" },
    voice: { title: "Voice", parent: "settings" },
    routines: { title: "Routines", parent: "settings" },
    system: { title: "About", parent: "settings" },
    phone: { title: "Phone", parent: "settings" },
  };

  function showPane(name) {
    state.menuPane = name;
    $$("[data-pane]", menuDrawer).forEach((el) => el.classList.toggle("active", el.getAttribute("data-pane") === name));
    menuTitle.textContent = MENU_PANES[name].title;
    menuBack.classList.toggle("hidden", !MENU_PANES[name].parent);
    if (name === "routines") loadRoutines();
    if (name === "phone") renderPhonePane();
    if (name === "system") loadConnection();
  }

  // The last 24 hours of the connection, noted by the display and the server together.
  function loadConnection() {
    drawerDrops.textContent = "checking";
    fetch("/api/link?device_id=" + encodeURIComponent(deviceScope()))
      .then((r) => {
        if (!r.ok) throw new Error(`the connection record answered ${r.status}`);
        return r.json();
      })
      .then((link) => {
        if (!link.recorded) drawerDrops.textContent = "not recorded on this display";
        else drawerDrops.textContent = link.connected ? link.short : `Offline now. ${link.short}`;
      })
      .catch((err) => {
        console.warn("connection record", err);
        drawerDrops.textContent = "could not be read";
      });
  }

  // Only the phone app has these; a row disappears once Android has granted it.
  function renderPhonePane() {
    const bridge = window.TorvaPhone;
    if (!bridge || typeof bridge.phoneState !== "function") return;
    const phone = JSON.parse(bridge.phoneState());
    $$("[data-car-mode]", menuDrawer).forEach((btn) => btn.classList.toggle("active", btn.getAttribute("data-car-mode") === phone.carMode));
    ["overlay", "battery"].forEach((what) => $(`[data-allow="${what}"]`, menuDrawer).classList.toggle("hidden", phone[what]));
  }

  // The household's own routines: made by voice, looked after here.
  function loadRoutines(args) {
    const box = $("#own-routines");
    const ask = (body) =>
      fetch("/api/tools/routines", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) => {
        if (!r.ok) throw new Error(`routines answered ${r.status}`);
        return r.json();
      });
    (args ? ask(args).then((result) => { if (result.summary && args.action === "run") toast(result.summary); }) : Promise.resolve())
      .then(() => ask({ action: "list" }))
      .then((result) => {
        const list = (result.data && result.data.routines) || [];
        box.innerHTML = `<p class="routine-note">${list.length ? "Yours" : "Make your own: say \u201Cevery weekday at seven, turn on the kitchen lights\u201D"}</p>`;
        list.forEach((r) => {
          const row = document.createElement("div");
          row.className = `routine${r.enabled ? "" : " off"}`;
          row.innerHTML = `<span><strong></strong><small></small></span>
            <button class="btn" type="button" data-own="run">Run</button>
            <button class="btn plain" type="button" data-own="${r.enabled ? "pause" : "resume"}">${r.enabled ? "Pause" : "Resume"}</button>
            <button class="btn plain" type="button" data-own="delete">Delete</button>`;
          row.dataset.id = r.id;
          $("strong", row).textContent = r.name.charAt(0).toUpperCase() + r.name.slice(1);
          $("small", row).textContent = r.enabled ? r.when : `Paused, ${r.when}`;
          box.appendChild(row);
        });
      })
      .catch(() => { box.innerHTML = '<p class="routine-note">I could not load your routines</p>'; });
  }

  function ownRoutineTap(btn) {
    const action = btn.getAttribute("data-own");
    if (action === "delete" && !btn.classList.contains("armed")) {
      btn.classList.add("armed");
      btn.textContent = "Sure?";
      setTimeout(() => { btn.classList.remove("armed"); btn.textContent = "Delete"; }, 4000);
      return;
    }
    markActivity();
    loadRoutines({ action, name: btn.closest(".routine").dataset.id });
  }

  function setTimersFull(on) {
    state.timersFull = !!on;
    timersFullToggle.checked = state.timersFull;
    try { localStorage.setItem("torva.timersFull", on ? "1" : "0"); } catch (err) { /* storage unavailable */ }
    if (!on && state.activeCard === "timer") closeCard();
  }

  function openMenu() {
    state.menuOpen = true;
    showPane("controls");
    refreshPersona();
    menuDrawer.classList.remove("hidden");
    menuScrim.classList.remove("hidden");
    markActivity();
    refreshStageClasses();
    send({ type: "wakeword_status" });
    refreshHardwareInfo();
    if (window.TorvaNative && typeof window.TorvaNative.refreshHardware === "function") {
      try { window.TorvaNative.refreshHardware(); } catch (err) {}
    }
  }

  function closeMenu() {
    state.menuOpen = false;
    menuDrawer.classList.add("hidden");
    menuScrim.classList.add("hidden");
    refreshStageClasses();
  }

  function stageScaleNow() {
    return stage.offsetWidth ? stage.getBoundingClientRect().width / stage.offsetWidth : 1;
  }

  // The menu is hidden: swipe down anywhere on the home screen, or from the top edge while a card is open.
  function bindQuickSettingsGesture() {
    let pull = null;
    stage.addEventListener("touchstart", (ev) => {
      if (ev.touches.length !== 1 || state.menuOpen || state.slideshowActive || !enrollmentModal.classList.contains("hidden")) {
        pull = null;
        return;
      }
      const t = ev.touches[0];
      const rect = stage.getBoundingClientRect();
      const scale = stageScaleNow();
      pull = !state.activeCard || t.clientY - rect.top <= tokenNum("--gesture-edge") * scale ? { x: t.clientX, y: t.clientY, scale } : null;
    }, { passive: true });
    stage.addEventListener("touchend", (ev) => {
      if (!pull || !ev.changedTouches.length) {
        pull = null;
        return;
      }
      const t = ev.changedTouches[0];
      const dx = t.clientX - pull.x;
      const dy = t.clientY - pull.y;
      const travel = tokenNum("--gesture-travel") * pull.scale;
      pull = null;
      if (dy >= travel && Math.abs(dx) < dy) openMenu();
    }, { passive: true });
  }

  function bindMenuEvents() {
    bindQuickSettingsGesture();
    if (window.TorvaPhone && typeof window.TorvaPhone.phoneState === "function") {
      $("#phone-row").classList.remove("hidden");
      window.torvaPhoneRefresh = renderPhonePane;
    }
    btnMic.addEventListener("click", () => setMicMuted(!state.micMuted));
    micStateEl.addEventListener("click", () => {
      if (state.micMuted || !state.micProblem) setMicMuted(!state.micMuted);
      else toast("No sound from the microphone. Restart the display to fix it.");
    });
    menuBack.addEventListener("click", () => showPane(MENU_PANES[state.menuPane].parent));
    timersFullToggle.addEventListener("change", () => setTimersFull(timersFullToggle.checked));
    menuDrawer.addEventListener("click", (ev) => {
      const row = ev.target.closest("[data-open-pane]");
      if (row) showPane(row.getAttribute("data-open-pane"));
      const car = ev.target.closest("[data-car-mode]");
      if (car) {
        window.TorvaPhone.setCarMode(car.getAttribute("data-car-mode"));
        renderPhonePane();
      }
      const allow = ev.target.closest("[data-allow]");
      if (allow) window.TorvaPhone.allow(allow.getAttribute("data-allow"));
      const photos = ev.target.closest("[data-photos]");
      if (photos) {
        closeMenu();
        startSlideshow(photos.getAttribute("data-photos"));
      }
    });
    menuClose.addEventListener("click", closeMenu);
    menuScrim.addEventListener("click", closeMenu);
    if (nativeBridge) drawerAskForm.classList.add("hidden"); // nobody types on a wall display
    if (drawerAskForm) {
      drawerAskForm.addEventListener("submit", (ev) => {
        ev.preventDefault();
        const text = String((drawerAskInput && drawerAskInput.value) || "").trim();
        if (!text) return;
        send({ type: "text_query", text });
        if (drawerAskInput) drawerAskInput.value = "";
        closeMenu();
      });
    }
    volumeSlider.addEventListener("input", () => {
      state.volume = clamp(Number(volumeSlider.value) / 100, 0, 1);
      if (state.muted) {
        state.muted = false;
      }
      updateVolumeUi();
      if (window.TorvaNative && typeof window.TorvaNative.setVolume === "function") {
        try { window.TorvaNative.setVolume(state.volume); } catch (err) {}
      }
      showVolumeHud();
    });
    btnMute.addEventListener("click", () => {
      state.muted = !state.muted;
      updateVolumeUi();
      if (window.TorvaNative && typeof window.TorvaNative.setMuted === "function") {
        try { window.TorvaNative.setMuted(state.muted); } catch (err) {}
      }
      showVolumeHud();
    });
    dimSlider.addEventListener("input", () => {
      setScreenBrightness(100 - Number(dimSlider.value));
      if (state.dim > 35) rig.setState("sleeping");
      else if (state.phase === "idle") rig.setState("idle");
    });
    if (autoBrightnessToggle) {
      autoBrightnessToggle.addEventListener("change", () => {
        setAutoBrightness(autoBrightnessToggle.checked);
      });
    }
    // Any touch wakes the screen again, so this only ever has to turn it off, and only once the finger is up.
    btnSleep.addEventListener("click", () => {
      closeMenu();
      sleepScreen();
    });
    btnOpenEnrollment.addEventListener("click", () => {
      closeMenu();
      openEnrollmentModal();
    });
  }

  // ---------------------------------------------------------- enrollment flow
  function showEnrollStep(name) {
    state.enrollmentStep = name;
    const map = {
      setup: enrollStepSetup,
      noise: enrollStepNoise,
      collect: enrollStepCollect,
      train: enrollStepTrain,
      done: enrollStepDone,
      error: enrollStepError,
    };
    Object.entries(map).forEach(([key, el]) => el.classList.toggle("hidden", key !== name));
  }

  function openEnrollmentModal() {
    enrollSetupError.classList.add("hidden");
    enrollSetupError.textContent = "";
    const current = (state.wakeword && state.wakeword.phrase) || "";
    enrollPhraseInput.value = !current || current.toLowerCase() === "hey jarvis" ? "Torva" : current;
    enrollPhraseInput.disabled = false;
    enrollBeginBtn.disabled = false;
    showEnrollStep("setup");
    enrollmentModal.classList.remove("hidden");
    markActivity();
    refreshStageClasses();
  }

  function closeEnrollmentModal() {
    stopEnrollmentStreaming(true);
    enrollmentModal.classList.add("hidden");
    markActivity();
    refreshStageClasses();
  }

  function setTrainStep(step) {
    const order = ["preparing", "synthesizing", "augmenting", "featurizing", "training", "exporting", "activating", "done"];
    const at = Math.max(0, order.indexOf(step));
    enrollTrainBarFill.style.width = `${step === "done" ? 100 : Math.round(((at + 0.5) / (order.length - 1)) * 100)}%`;
  }

  const ENROLL_SPOTS = [
    "Close to the screen",
    "From the middle of the room",
    "From the left side",
    "From the right side",
    "From across the room",
    "Again, in your normal voice",
    "From somewhere new",
    "Once more, wherever you like",
  ];

  function updateEnrollSayPrompt(collected) {
    enrollSaying.textContent = enrollPhraseInput.value.trim() || (state.enrollProgress && state.enrollProgress.phrase_hint) || "";
    enrollWherePrompt.textContent = ENROLL_SPOTS[Math.min(Math.max(0, Number(collected) || 0), ENROLL_SPOTS.length - 1)];
    enrollSayState.textContent = "Say";
  }

  function startEnrollmentUi() {
    const phrase = enrollPhraseInput.value.trim();
    if (!phrase) {
      enrollSetupError.textContent = "Type the phrase you want to say first.";
      enrollSetupError.classList.remove("hidden");
      return;
    }
    enrollSetupError.classList.add("hidden");
    const target = Number((state.config && state.config.wakeword && state.config.wakeword.enrollment_samples) || 15);
    state.enrollProgress = { phrase_hint: phrase, target, collected: 0, state: "noise" };
    enrollSaying.textContent = phrase;
    enrollLastTranscript.textContent = "nothing yet";
    enrollCountEl.textContent = "0";
    updateRing(0, target);
    updateEnrollSayPrompt(0);
    showEnrollStep("noise");
    state.enrollNoiseDeadline = performance.now() + 3200;
    enrollNoiseCount.textContent = "3";
    enrollNoiseTitle.textContent = "Quiet for a moment";
    enrollNoiseSub.textContent = "It is learning what the room sounds like when nobody talks";
    state.enrollUsingNative = !!nativeBridge;
    if (nativeBridge) {
      try {
        nativeBridge.startEnrollment(phrase, target);
      } catch (err) {
        showEnrollError("Could not start the microphone: " + err.message);
        return;
      }
      fetch("/api/enrollment/status")
        .then((r) => r.json())
        .then((meta) => {
          if (meta && meta.state) handleEnrollmentUpdate({ ...meta, type: "enrollment_progress" });
        })
        .catch(() => {});
      return;
    }
    startBrowserEnrollmentStream(phrase, target);
  }

  function updateRing(collected) {
    enrollCountEl.textContent = String(collected);
  }

  function updateEnrollmentLevel() {
    if (state.enrollmentStep !== "collect" && state.enrollmentStep !== "noise") return;
    const pct = clamp(state.lastRms * 600, 0, 100);
    enrollLevelFill.style.width = pct.toFixed(0) + "%";
  }

  function handleEnrollmentUpdate(msg) {
    const prev = state.enrollProgress || {};
    const merged = { ...prev, ...msg };
    state.enrollProgress = merged;
    state.enrollment = merged;
    if (enrollmentModal.classList.contains("hidden")) {
      // Background updates still refresh wake status.
      if (merged.state === "done" || merged.state === "error") {
        toast(merged.state === "done" ? "The new wake word works" : "The wake word did not take");
        send({ type: "wakeword_status" });
      }
      return;
    }
    if (merged.phrase_hint) enrollSaying.textContent = merged.phrase_hint;
    if (merged.state === "noise") {
      showEnrollStep("noise");
      return;
    }
    if (merged.state === "collecting") {
      if (state.enrollmentStep !== "collect") {
        showEnrollStep("collect");
        if (!state.enrollStreaming && !nativeBridge) {
          // Server session may have been created by REST; nothing to do for native.
        }
      }
      const target = merged.target || 15;
      const collected = merged.collected || 0;
      updateRing(collected, target);
      updateEnrollSayPrompt(collected);
      enrollLastTranscript.textContent = merged.last_transcript || "nothing yet";
      if (merged.last_transcript) {
        const sim = merged.similarity;
        enrollStatusLine.textContent = sim == null || sim >= 0.45 ? "Got it" : sim >= 0.25 ? "Close, once more" : "That was something else";
      } else {
        enrollStatusLine.textContent = "Listening";
      }
      enrollFinishEarly.disabled = collected < (merged.min_samples || 5);
      if (collected >= target) {
        enrollStatusLine.textContent = "That is enough";
      }
      return;
    }
    if (merged.state === "labeling") {
      showEnrollStep("train");
      setTrainStep("preparing");
      enrollTrainState.textContent = "Listening back";
      enrollTrainDetail.textContent = "Checking each one";
      return;
    }
    if (merged.state === "training") {
      showEnrollStep("train");
      renderTraining(msg.training || merged.training || {});
      return;
    }
    if (merged.state === "done") {
      showEnrollStep("done");
      renderEnrollmentDone(merged);
      send({ type: "wakeword_status" });
      return;
    }
    if (merged.state === "error") {
      showEnrollError(merged.error || "Enrollment failed. Please try again.");
    }
  }

  function renderTraining(info) {
    showEnrollStep("train");
    const st = info.state || "preparing";
    setTrainStep(st);
    enrollTrainState.textContent = st === "done" ? "Done" : "Learning";
    enrollTrainDetail.textContent = "About a minute";
  }

  function renderEnrollmentDone(meta) {
    const result = meta.training && Object.keys(meta.training).length ? meta.training : meta;
    const metrics = result.metrics || {};
    const phrase = result.phrase || meta.phrase || state.enrollProgress.phrase_hint || "";
    enrollDoneTitle.textContent = `It answers to ${phrase} now`;
    enrollDoneLead.textContent = "Try it from across the room";
    enrollResultGrid.textContent = metrics.accuracy != null ? `Right ${Math.round(metrics.accuracy * 100)} times out of 100 in testing` : "";
  }

  function showEnrollError(text) {
    showEnrollStep("error");
    enrollErrorText.textContent = text || "Something went wrong.";
    stopEnrollmentStreaming(true);
  }

  function handleTrainingProgress(msg) {
    if (msg.state === "done" && msg.result) {
      state.enrollProgress = { ...(state.enrollProgress || {}), state: "done", training: msg.result, phrase: msg.result.phrase };
      if (!enrollmentModal.classList.contains("hidden")) {
        renderEnrollmentDone({ ...state.enrollProgress, training: msg.result, phrase: msg.result.phrase });
      }
      toast("It knows the wake word better now");
      send({ type: "wakeword_status" });
      return;
    }
    if (msg.state === "rejected") {
      toast("The new version was worse, so it kept the old one");
      send({ type: "wakeword_status" });
      return;
    }
    if (msg.state === "error") {
      if (!enrollmentModal.classList.contains("hidden") && state.enrollmentStep === "train") {
        showEnrollError(msg.error || "Training failed.");
      } else {
        toast("Learning did not work this time");
      }
      return;
    }
    if (state.enrollmentStep === "train") {
      renderTraining(msg);
    }
  }

  // Browser enrollment websocket
  function startBrowserEnrollmentStream(phrase, samples) {
    stopEnrollmentStreaming(false);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    let ws;
    try {
      ws = new WebSocket(`${proto}//${location.host}/ws/enrollment`);
    } catch (err) {
      showEnrollError("Could not connect to enrollment service: " + err.message);
      return;
    }
    state.enrollWs = ws;
    ws.onopen = async () => {
      ws.send(JSON.stringify({ type: "start", phrase, samples }));
      const ok = await startMicStream("enroll");
      if (!ok) {
        ws.send(JSON.stringify({ type: "cancel" }));
        showEnrollError("The browser would not share the microphone");
        return;
      }
      state.enrollStreaming = true;
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "enrollment_progress" || msg.type === "enrollment_finalized") {
          handleEnrollmentUpdate(msg);
        }
      } catch (err) {}
    };
    ws.onclose = () => {
      state.enrollWs = null;
      state.enrollStreaming = false;
    };
    ws.onerror = () => {};
  }

  function stopEnrollmentStreaming(cancel) {
    if (state.enrollWs) {
      try {
        if (cancel && state.enrollWs.readyState === WebSocket.OPEN) {
          state.enrollWs.send(JSON.stringify({ type: "cancel" }));
        }
        state.enrollWs.close();
      } catch (err) {}
      state.enrollWs = null;
    }
    if (state.enrollUsingNative && nativeBridge && typeof nativeBridge.stopEnrollment === "function") {
      try {
        nativeBridge.stopEnrollment();
      } catch (err) {}
    }
    state.enrollUsingNative = false;
    state.enrollStreaming = false;
    stopMicStream();
  }

  function skipNoisePhase() {
    if (state.enrollUsingNative) {
      fetch("/api/enrollment/skip_noise", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => {});
    } else if (state.enrollWs && state.enrollWs.readyState === WebSocket.OPEN) {
      state.enrollWs.send(JSON.stringify({ type: "skip_noise" }));
    }
  }

  async function finishEnrollmentEarly() {
    if (state.enrollUsingNative) {
      stopEnrollmentStreaming(false);
      try {
        const resp = await fetch("/api/enrollment/finish", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const meta = await resp.json();
        handleEnrollmentUpdate({ type: "enrollment_finalized", ...meta });
      } catch (err) {
        showEnrollError("Could not finish enrollment: " + err.message);
      }
      return;
    }
    if (state.enrollWs && state.enrollWs.readyState === WebSocket.OPEN) {
      const ws = state.enrollWs;
      stopMicStream();
      ws.send(JSON.stringify({ type: "finish" }));
      state.enrollStreaming = false;
      // Server broadcasts progress via /ws; close this streaming socket shortly after.
      setTimeout(() => {
        try {
          ws.close();
        } catch (err) {}
      }, 400);
    }
  }

  function bindEnrollmentEvents() {
    enrollClose.addEventListener("click", closeEnrollmentModal);
    enrollCancelBtn.addEventListener("click", closeEnrollmentModal);
    enrollCancelNoise.addEventListener("click", closeEnrollmentModal);
    enrollCancelCollect.addEventListener("click", closeEnrollmentModal);
    enrollDoneClose.addEventListener("click", closeEnrollmentModal);
    enrollErrorClose.addEventListener("click", closeEnrollmentModal);
    enrollBeginBtn.addEventListener("click", startEnrollmentUi);
    enrollPhraseInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") startEnrollmentUi();
    });
    enrollSkipNoise.addEventListener("click", skipNoisePhase);
    enrollFinishEarly.addEventListener("click", finishEnrollmentEarly);
    enrollFinishEarly.disabled = true;
    enrollErrorRetry.addEventListener("click", () => {
      showEnrollStep("setup");
      enrollBeginBtn.disabled = false;
    });
  }

  // --------------------------------------------------------------------- mic
  function downsampleTo16k(float32, srcRate) {
    const ratio = srcRate / 16000;
    if (Math.abs(ratio - 1) < 0.01) return float32;
    const outLen = Math.max(0, Math.floor(float32.length / ratio));
    const out = new Float32Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const start = Math.floor(i * ratio);
      const end = Math.min(float32.length, Math.max(start + 1, Math.floor((i + 1) * ratio)));
      let sum = 0;
      for (let j = start; j < end; j++) sum += float32[j];
      out[i] = sum / (end - start);
    }
    return out;
  }

  function floatToPcm16Base64(float32) {
    const buf = new ArrayBuffer(float32.length * 2);
    const view = new DataView(buf);
    for (let i = 0; i < float32.length; i++) {
      let s = clamp(float32[i], -1, 1);
      s = s < 0 ? s * 0x8000 : s * 0x7fff;
      view.setInt16(i * 2, Math.round(s), true);
    }
    return arrayBufferToBase64(buf);
  }

  function floatToPcm16ArrayBuffer(float32) {
    if (!float32.length) return new ArrayBuffer(0);
    const buf = new ArrayBuffer(float32.length * 2);
    const view = new DataView(buf);
    for (let i = 0; i < float32.length; i++) {
      let s = clamp(float32[i], -1, 1);
      s = s < 0 ? s * 0x8000 : s * 0x7fff;
      view.setInt16(i * 2, Math.round(s), true);
    }
    return buf;
  }

  async function startMicStream(mode) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast("This browser has no microphone");
      return false;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const Ctx = window.AudioContext || window.webkitAudioContext;
      const ctx = new Ctx();
      await ctx.resume();
      const source = ctx.createMediaStreamSource(stream);
      const proc = ctx.createScriptProcessor(2048, 1, 1);
      const muteGain = ctx.createGain();
      muteGain.gain.value = 0;
      state.micStream = stream;
      state.micCtx = ctx;
      state.micSource = source;
      state.micProc = proc;
      state.micAccum = [];
      state.micAccumLen = 0;
      let lastSendAt = performance.now();

      proc.onaudioprocess = (ev) => {
        const input = ev.inputBuffer.getChannelData(0);
        const copy = new Float32Array(input.length);
        copy.set(input);
        state.micAccum.push(copy);
        state.micAccumLen += copy.length;
        const needed = Math.max(1024, Math.floor(ctx.sampleRate * 0.12));
        if (state.micAccumLen < needed) return;
        const merged = new Float32Array(state.micAccumLen);
        let off = 0;
        for (const chunk of state.micAccum) {
          merged.set(chunk, off);
          off += chunk.length;
        }
        state.micAccum = [];
        state.micAccumLen = 0;
        const down = downsampleTo16k(merged, ctx.sampleRate);
        if (mode === "enroll") {
          if (state.enrollWs && state.enrollWs.readyState === WebSocket.OPEN) {
            const ab = floatToPcm16ArrayBuffer(down);
            if (ab.byteLength) state.enrollWs.send(ab);
          }
        } else {
          const b64 = floatToPcm16Base64(down);
          send({ type: "audio_chunk", pcm_b64: b64 });
        }
        lastSendAt = performance.now();
      };
      source.connect(proc);
      proc.connect(muteGain);
      muteGain.connect(ctx.destination);
      return true;
    } catch (err) {
      toast("The browser would not share the microphone");
      return false;
    }
  }

  function stopMicStream() {
    try {
      if (state.micProc) state.micProc.disconnect();
      if (state.micSource) state.micSource.disconnect();
    } catch (err) {}
    if (state.micStream) {
      state.micStream.getTracks().forEach((t) => {
        try {
          t.stop();
        } catch (err) {}
      });
    }
    if (state.micCtx) {
      try {
        state.micCtx.close();
      } catch (err) {}
    }
    state.micProc = null;
    state.micSource = null;
    state.micStream = null;
    state.micCtx = null;
    state.micAccum = [];
    state.micAccumLen = 0;
  }

  // One button for the voice: talk when Torva is idle, stop when it is doing anything at all.
  function talkOrStop() {
    markActivity();
    if (state.pttActive) stopPtt();
    else if (state.phase !== "idle" || state.audioPlaying) stopTurn();
    else startTalk();
  }

  function startTalk() {
    if (state.micMuted) {
      toast("The microphone is off");
      return;
    }
    state.tapped = true;
    state.voiceStarted = false;
    if (window.TorvaPhone && typeof window.TorvaPhone.startListening === "function") {
      window.TorvaPhone.startListening(); // the phone app owns its microphone
    } else if (nativeBridge) {
      // The Echo's microphone is always streaming to the server, which decides when it is listening.
      if (!send({ type: "talk" })) toast("Not connected yet");
    } else {
      startPtt();
    }
  }

  function stopTurn() {
    state.tapped = false;
    stopAudio();
    send({ type: "cancel" });
    state.phase = "idle";
    state.mode = "home";
    state.serverTurnDone = true;
    state.simUntil = 0;
    state.afterTurn = null;
    clearResponseHold(false);
    state.promptText = "";
    state.replyText = "";
    state.replyGenId = null;
    state.turnPromptSet = false;
    if (window.TorvaPlayer) window.TorvaPlayer.onPhase("idle");
    updateEyesFromPhase();
  }

  // Browser tab only: record here and send the clip.
  async function startPtt() {
    if (state.pttActive) return;
    state.pttActive = true;
    send({ type: "audio_start" });
    const ok = await startMicStream("ptt");
    if (!ok) {
      state.pttActive = false;
      send({ type: "audio_end" });
    }
    updateTalkButton();
  }

  function stopPtt() {
    if (!state.pttActive) return;
    state.pttActive = false;
    stopMicStream();
    send({ type: "audio_end" });
    updateTalkButton();
  }

  function bindMicEvents() {
    micBtn.addEventListener("click", talkOrStop);
    window.addEventListener("keydown", (ev) => {
      if (ev.code === "Space" && !ev.repeat) {
        const tag = (document.activeElement && document.activeElement.tagName) || "";
        if (/^(INPUT|TEXTAREA|BUTTON|SELECT|A)$/.test(tag) || !enrollmentModal.classList.contains("hidden")) return;
        ev.preventDefault();
        talkOrStop();
      } else if (ev.key === "Escape") {
        if (!enrollmentModal.classList.contains("hidden")) closeEnrollmentModal();
        else if (state.menuOpen) closeMenu();
        else if (state.slideshowActive) exitSlideshow();
        else if (state.phase !== "idle") stopTurn();
        else if (state.activeCard) closeCard();
      }
    });
  }

  // ------------------------------------------------------------- interactions
  function bindHardwareEvents() {
    window.addEventListener("torva-lux", (ev) => {
      handleLux(ev.detail && ev.detail.lux);
    });
    window.addEventListener("torva-volume", (ev) => {
      handleVolumeState(ev.detail);
    });
    window.addEventListener("torva-mic-mute", (ev) => {
      setMicMuted(!!(ev.detail && ev.detail.muted), { notify: false });
    });
    window.addEventListener("torva-camera-cover", (ev) => {
      const d = ev.detail || {};
      state.cameraCovered = !!d.covered;
      if (typeof d.supported === "boolean") state.cameraCoverSupported = d.supported;
      updateHardwareStatus();
      if (state.activeCard === "camera" && !state.lookPending) {
        presentCard({
          type: "camera",
          data_url: state.cardData && state.cardData.data_url ? state.cardData.data_url : "",
          error: state.cameraCovered ? "Privacy shutter is closed." : "",
          shutter_closed: state.cameraCovered,
          ts: state.cardData && state.cardData.ts,
        });
      }
      if (state.cameraCovered) toast("Camera shutter closed");
    });
    window.addEventListener("torva-device-info", (ev) => {
      const d = ev.detail;
      if (!d || typeof d !== "object") return;
      state.hardwareInfo = d;
      if (d.lux != null) state.lux = Number(d.lux);
      if (typeof d.camera_covered === "boolean") state.cameraCovered = d.camera_covered;
      if (typeof d.camera_cover_supported === "boolean") state.cameraCoverSupported = d.camera_cover_supported;
      if (d.volume_percent != null) state.volume = clamp(Number(d.volume_percent) / 100, 0, 1);
      if (typeof d.muted === "boolean") state.muted = d.muted;
      updateVolumeUi();
      updateHardwareStatus();
    });
    window.addEventListener("torva-snapshot", (ev) => {
      const d = ev.detail || {};
      state.lookPending = false;
      if (d.shutter_closed != null) state.cameraCovered = !!d.shutter_closed;
      if (state.activeCard === "camera" || d.ok) {
        presentCard({
          type: "camera",
          data_url: d.data_url || "",
          error: d.error || "",
          shutter_closed: state.cameraCovered,
          ts: d.ts,
          capturing: false,
        });
      }
      if (!d.ok && d.error) toast(d.error);
      updateHardwareStatus();
    });
  }

  function bindGlobalEvents() {
    document.addEventListener("click", (ev) => {
      const personaBtn = ev.target.closest("[data-persona]");
      if (personaBtn) {
        ev.preventDefault();
        fetch("/api/persona", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            persona: personaBtn.getAttribute("data-persona"),
            scope: "device",
            device_id: deviceScope(),
          }),
        }).then(refreshPersona).catch(() => {});
        return;
      }
      const ownBtn = ev.target.closest("[data-own]");
      if (ownBtn) {
        ownRoutineTap(ownBtn);
        return;
      }
      const routineBtn = ev.target.closest("[data-routine]");
      if (!routineBtn) return;
      ev.preventDefault();
      runRoutine(routineBtn.getAttribute("data-routine"));
    });
    let suppressClickUntil = 0;
    window.addEventListener("pointerdown", () => {
      // The touch that wakes the screen only wakes it; it must not also press whatever was underneath.
      if (state.ambientMode !== "off" || state.sleeping || state.slideshowActive) suppressClickUntil = performance.now() + 600;
      markActivity();
      ensureAudio();
    }, true);
    window.addEventListener("pointermove", (ev) => {
      const rect = stage.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
      const ny = ((ev.clientY - rect.top) / rect.height) * 2 - 1;
      rig.setGaze(nx, ny);
    });
    stage.addEventListener("pointerleave", () => rig.setGaze(0, 0));
    const dismissCardlessHold = () => {
      if (!state.activeCard && performance.now() < state.responseHoldUntil) {
        clearResponseHold(true);
        syncStageMode();
      }
    };
    canvas.addEventListener("click", () => {
      if (performance.now() < state.responseHoldUntil && !state.activeCard) {
        dismissCardlessHold();
        return;
      }
      if (state.phase === "idle" && !state.activeCard) startTalk(); // the eyes are a second, bigger Talk button
    });
    // Swipe from the far-right edge toward the left to open settings.
    let edgeSwipe = null;
    stage.addEventListener("click", (ev) => {
      if (performance.now() < suppressClickUntil) {
        ev.preventDefault();
        ev.stopPropagation();
      }
    }, true);
    window.addEventListener("pointerdown", (ev) => {
      if (state.menuOpen || state.slideshowActive || !enrollmentModal.classList.contains("hidden")) {
        edgeSwipe = null;
        return;
      }
      const rect = stage.getBoundingClientRect();
      if (!rect.width) { edgeSwipe = null; return; }
      const fromRightEdge = rect.right - ev.clientX;
      const edgeZone = 28 * stageScaleNow(); // the bezel only: swiping between cards starts further in
      edgeSwipe = fromRightEdge >= -12 && fromRightEdge <= edgeZone
        ? { x: ev.clientX, y: ev.clientY, pointerId: ev.pointerId }
        : null;
    });
    window.addEventListener("pointermove", (ev) => {
      if (!edgeSwipe) return;
      const dx = ev.clientX - edgeSwipe.x;
      const dy = ev.clientY - edgeSwipe.y;
      edgeSwipe.moved = Math.max(edgeSwipe.moved || 0, Math.abs(dx), Math.abs(dy));
      if (dx <= -55 && Math.abs(dy) <= 150) {
        edgeSwipe = null;
        suppressClickUntil = performance.now() + 500;
        openMenu();
      } else if (Math.abs(dx) > 240 || Math.abs(dy) > 240) {
        edgeSwipe = null;
      }
    });
    window.addEventListener("pointerup", () => {
      // Only a drag swallows the click that follows it. A plain tap in the edge zone (close button, mic pill) must land.
      if (edgeSwipe && (edgeSwipe.moved || 0) > tokenNum("--gesture-slop") * stageScaleNow()) {
        suppressClickUntil = performance.now() + 350;
      }
      edgeSwipe = null;
    });
    window.addEventListener("pointercancel", () => { edgeSwipe = null; });
    if (responseColumn) responseColumn.addEventListener("click", dismissCardlessHold);
    const mapsBtn = $('[data-card="directions"]', appGrid);
    if (mapsBtn && !isPhoneDisplay()) mapsBtn.remove();
    const cameraBtn = $('[data-card="camera"]', appGrid);
    if (cameraBtn && isPhoneDisplay()) cameraBtn.remove();
    const openFromButton = (ev) => {
      const btn = ev.target.closest("[data-card]");
      if (!btn) return;
      const type = btn.getAttribute("data-card");
      markActivity();
      closeMenu();
      if (type === "slideshow") startSlideshow();
      else requestCard(type);
    };
    [appGrid, chromeGlanceEl].forEach((el) => el.addEventListener("click", openFromButton));
    if (slideshowOverlay) {
      slideshowOverlay.addEventListener("click", () => exitSlideshow());
    }
    btnWrongWake.addEventListener("click", markWrongWake);
    notMeBtn.addEventListener("click", markWrongWake);
    // Horizontal swipe across the card cycles the card history stack.
    let cardTouchStart = null;
    cardPanel.addEventListener("touchstart", (ev) => {
      if (ev.touches.length !== 1) {
        cardTouchStart = null;
        return;
      }
      const t = ev.touches[0];
      cardTouchStart = { x: t.clientX, y: t.clientY };
    }, { passive: true });
    cardPanel.addEventListener("touchend", (ev) => {
      if (!cardTouchStart || !ev.changedTouches.length) {
        cardTouchStart = null;
        return;
      }
      const t = ev.changedTouches[0];
      const dx = t.clientX - cardTouchStart.x;
      const dy = t.clientY - cardTouchStart.y;
      cardTouchStart = null;
      if (Math.abs(dx) <= 55 || Math.abs(dx) <= Math.abs(dy) * 1.4) return;
      if (state.cardHistory.length <= 1) return;
      navigateCardHistory(state.cardHistoryIndex + (dx < 0 ? 1 : -1));
    }, { passive: true });
    cardClose.addEventListener("click", closeCard);
    firedSnooze.addEventListener("click", () => answerFired("snooze"));
    firedDismiss.addEventListener("click", () => answerFired("dismiss"));
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && !state.connected) {
        state.reconnectDelay = 1000;
        connect();
      }
    });
    // Deep sleep only after a very long idle; the ambient idle mode takes over first.
    setInterval(() => {
      const idleFor = performance.now() - state.lastActivityAt;
      const quiet = state.phase === "idle" && !state.activeCard && !state.menuOpen && enrollmentModal.classList.contains("hidden");
      if (quiet && state.ambientMode === "off" && !state.sleeping && idleFor > 900000) {
        sleepScreen();
      }
    }, 5000);
  }

  // --------------------------------------------------------------- render tick
  let lastWeatherRefresh = Date.now();
  let lastHardwareRefresh = 0;
  let lastGpuRefresh = 0;
  function renderTick() {
    updateClock();
    if (state.menuOpen && Date.now() - lastHardwareRefresh > 2000) {
      lastHardwareRefresh = Date.now();
      refreshHardwareInfo();
    }
    const idleFor = performance.now() - state.lastActivityAt;
    const quiet =
      state.phase === "idle" &&
      !state.activeCard &&
      !state.menuOpen &&
      enrollmentModal.classList.contains("hidden") &&
      !state.slideshowActive &&
      !state.sleeping &&
      !state.pttActive &&
      !state.enrollStreaming &&
      performance.now() >= state.responseHoldUntil &&
      firedBanner.classList.contains("hidden");
    // Cards that nobody is using go away on their own, like Alexa. In-use cards stay: a recipe being followed,
    // timers that are counting, music that is playing. The camera photo is private, so it leaves quickly.
    updateMicState();
    if (state.activeCard && state.phase === "idle" && !state.menuOpen && !devState && performance.now() >= state.responseHoldUntil) {
      const data = state.cardData || {};
      const inUse =
        state.activeCard === "recipe" ||
        (state.activeCard === "timer" && (Number(data.count) > 0 || state.timers.length > 0)) ||
        (["music", "sounds"].includes(state.activeCard) && !!data.playing) ||
        (state.activeCard === "stopwatch" && !!data.running);
      const limit = state.activeCard === "camera" ? 15000 : state.activeCard === "gpu" ? 600000 : 45000;
      if (!inUse && idleFor > limit) closeCard();
    }
    if (Date.now() - lastWeatherRefresh > 900000) {
      lastWeatherRefresh = Date.now();
      fetch("/api/cards/weather")
        .then((r) => r.json())
        .then((data) => { if (data && data.card && data.card.temperature != null) state.weather = data.card; })
        .catch(() => {}); // the last forecast stays up; the offline strip already says why
    }
    const ambientDelay = Math.max(45000, Number((state.config && state.config.idle_wallpaper_seconds) || 90) * 1000);
    if (quiet && idleFor > ambientDelay) {
      const want = wantsNight() ? "night" : "wallpaper";
      if (state.ambientMode !== want) enterAmbient(want);
    } else if (!quiet && state.ambientMode !== "off") {
      exitAmbient();
    }
    if (state.ambientMode !== "off") updateAmbientClock();
    if (state.activeCard && cardBody) {
      window.TorvaCards.updateLive(cardBody, Date.now());
    }
    // The GPU monitor is live. Redraw in place: presenting it again would count as activity and add to the history.
    if (state.activeCard === "gpu" && state.cardData && !devState && Date.now() - lastGpuRefresh > 2000) {
      lastGpuRefresh = Date.now();
      fetch("/api/cards/gpu")
        .then((r) => r.json())
        .then((data) => { if (state.activeCard === "gpu" && data && data.card) renderCard(data.card); })
        .catch((err) => { if (state.activeCard === "gpu") cardFailed("gpu", err); });
    }
    // Spotify plays on another device, so the card has to ask for the next track itself when the song ends.
    const live = state.activeCard === "music" ? state.cardData : null;
    if (live && live.provider === "spotify" && live.playing && !live.paused && Number(live.duration_seconds) > 0) {
      const endsAt = Number(live.updated || 0) + Number(live.duration_seconds) - Number(live.position_seconds || 0);
      if (Date.now() / 1000 > endsAt + 1 && performance.now() - (state.spotifyRefreshAt || 0) > 5000) {
        state.spotifyRefreshAt = performance.now();
        send({ type: "card_request", card_type: "music" });
      }
    }
    if (state.enrollmentStep === "noise" && !enrollmentModal.classList.contains("hidden")) {
      const remain = Math.max(0, state.enrollNoiseDeadline - performance.now());
      const sec = Math.ceil(remain / 1000);
      if (enrollNoiseCount.textContent !== String(sec)) enrollNoiseCount.textContent = String(sec);
      if (remain <= 0) {
        if (enrollNoiseCount.textContent !== "GO") enrollNoiseCount.textContent = "GO";
        enrollNoiseTitle.textContent = "Thank you";
        enrollNoiseSub.textContent = "Next, say it out loud";
      }
    }
    // Keep the timer card accurate even if the server timers frame is delayed.
    if (state.activeCard === "timer" && !state.cardData && state.timers.length) {
      presentCard({
        type: "timer",
        timers: state.timers.filter((t) => t.kind === "timer"),
        alarms: state.timers.filter((t) => t.kind === "alarm"),
        count: state.timers.length,
      });
    }
    if (state.phase === "speaking" && state.serverTurnDone) maybeFinishTurn();
  }

  // --------------------------------------------------------------------- boot
  function init() {
    try {
      state.autoBrightness = localStorage.getItem("torva.autoBrightness") === "1";
    } catch (err) {}
    try {
      state.micMuted = localStorage.getItem("torva.micMuted") === "1";
      setTimersFull(localStorage.getItem("torva.timersFull") !== "0");
    } catch (err) { /* storage unavailable: start unmuted */ }
    // The Echo app knows best: its Mute button works while another page is open.
    if (nativeBridge && typeof nativeBridge.isMicMuted === "function") state.micMuted = nativeBridge.isMicMuted();
    updateMicState();
    updateOfflineBanner();
    bindHardwareEvents();
    bindGlobalEvents();
    bindMenuEvents();
    bindEnrollmentEvents();
    bindMicEvents();
    bindCardEvents();
    updateVolumeUi();
    updateHardwareStatus();
    refreshHardwareInfo();
    updateClock();
    updateWakeUi();
    updateConnectionUi();
    syncStageMode();
    buildThemeSwatches();
    initTipsToggle();
    if (window.TorvaPlayer) {
      window.TorvaPlayer.init({
        send,
        runTool: handleCardAction,
        // The eyes keep a 60 fps loop going; stop it while a full-screen video decodes.
        onVideo: (active) => {
          state.videoActive = active;
          syncEyes();
        },
      });
    }
    connect();
    if (devState && (devState !== "offline" || devParams.cardGiven)) presentCard({ type: devParams.card });
    setInterval(renderTick, 250);
    setInterval(updateIdleTip, 1000);
    // Prompt audio unlock on first interaction.
    const unlock = () => {
      ensureAudio();
      window.removeEventListener("pointerdown", unlock);
    };
    window.addEventListener("pointerdown", unlock);
    // Expose for debugging / verification harnesses.
    window.TorvaApp = {
      state,
      rig,
      send,
      openCard: requestCard,
      presentCard,
      toast,
      syncStageMode,
      startSlideshow,
      exitSlideshow,
      enterAmbient,
      exitAmbient,
      isNightTime,
      syncNativeBrightness,
      navigateCardHistory,
      cycleCardHistory,
      runRoutine,
      takeLook,
      refreshHardwareInfo,
      setAutoBrightness,
      handleLux,
      handleVolumeState,
      dimForLux,
      effectiveDim,
      updateDimUi,
    };
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
