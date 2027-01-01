/* Torva on-device media player.
 *
 * The server owns the queue (server/local_player.py) and sends {type:"player", op, ...} frames.
 * This module plays the current item in an <audio> or full-screen <video> element and reports back
 * {type:"player_state"} so the server knows position, pause state, and when to advance.
 * Only transform/opacity are animated (60 fps budget on the Mali-T720).
 */
(function () {
  "use strict";

  const DUCK_LEVEL = 0.2; // while Torva is listening or speaking
  const UNDUCK_DELAY_MS = 700;
  const REPORT_EVERY_MS = 1000;

  let send = () => false;
  let runTool = () => {};
  let onVideo = () => {};
  let videoActive = false;
  let item = null; // current queue item from the server
  let audioEl = null;
  let videoEl = null;
  let overlay = null;
  let titleEl = null;
  let playBtn = null;
  let hudTimer = 0;
  let unduckTimer = 0;
  let lastReport = 0;
  let ducked = false;
  let userVolume = 1;

  const ICON_PLAY = '<svg viewBox="0 0 24 24"><path d="M8 5l11 7-11 7V5Z"/></svg>';
  const ICON_PAUSE = '<svg viewBox="0 0 24 24"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>';

  function el() {
    return item && item.kind === "video" ? videoEl : audioEl;
  }

  // Tell the app only when full-screen video starts or stops, so it can park the eyes animation.
  function setVideoActive(active) {
    if (active === videoActive) return;
    videoActive = active;
    onVideo(active);
  }

  function report(extra) {
    const media = el();
    const payload = Object.assign(
      {
        type: "player_state",
        item_id: item ? item.id : null,
        title: item ? item.title : "",
        artist: item ? item.artist || "" : "",
        kind: item ? item.kind : "",
        status: media ? (media.paused ? "paused" : "playing") : "idle",
        position: media && isFinite(media.currentTime) ? media.currentTime : 0,
        duration: media && isFinite(media.duration) ? media.duration : 0,
      },
      extra || {}
    );
    send(payload);
  }

  function applyVolume() {
    const level = ducked ? Math.min(userVolume, DUCK_LEVEL) : userVolume;
    if (audioEl) audioEl.volume = level;
    if (videoEl) videoEl.volume = level;
  }

  function wire(media) {
    // Events are async: the element we just halted still fires pause/error after `item` has moved on.
    const live = () => item !== null && media === el() && media.getAttribute("src");
    media.addEventListener("playing", () => {
      if (!live()) return;
      if (playBtn) playBtn.innerHTML = ICON_PAUSE;
      report({ status: "playing" });
    });
    media.addEventListener("pause", () => {
      if (!live() || media.ended) return;
      if (playBtn) playBtn.innerHTML = ICON_PLAY;
      report({ status: "paused" });
    });
    media.addEventListener("waiting", () => {
      if (live()) report({ status: "loading" });
    });
    media.addEventListener("ended", () => {
      if (live()) report({ status: "idle", ended: true });
    });
    media.addEventListener("timeupdate", () => {
      if (!live()) return;
      const now = performance.now();
      if (now - lastReport < REPORT_EVERY_MS) return;
      lastReport = now;
      report();
    });
    media.addEventListener("error", () => {
      if (!live()) return;
      const err = media.error;
      report({ status: "idle", error: err ? `media error ${err.code}${err.message ? ": " + err.message : ""}` : "media error" });
    });
  }

  function build() {
    if (audioEl) return;
    audioEl = document.createElement("audio");
    audioEl.preload = "auto";
    wire(audioEl);

    overlay = document.createElement("div");
    overlay.id = "torva-video";
    overlay.className = "video-overlay";
    overlay.hidden = true;
    let savedFit = "cover";
    try { savedFit = localStorage.getItem("torva.videoFit") || "cover"; } catch (e) { /* default */ }
    overlay.setAttribute("data-fit", savedFit);
    overlay.innerHTML =
      '<video playsinline></video>' +
      '<div class="video-hud" data-visible="1">' +
      '  <div class="video-title"></div>' +
      '  <div class="video-controls">' +
      '    <button type="button" class="video-btn" data-act="back" aria-label="Back 10 seconds"><svg viewBox="0 0 24 24"><path d="M12 5a7 7 0 1 1-6.6 4.7M12 5V1.5M12 5L8.5 8"/></svg></button>' +
      '    <button type="button" class="video-btn video-btn-main" data-act="toggle" aria-label="Play or pause"></button>' +
      '    <button type="button" class="video-btn" data-act="fwd" aria-label="Forward 10 seconds"><svg viewBox="0 0 24 24"><path d="M12 5a7 7 0 1 0 6.6 4.7M12 5V1.5M12 5l3.5 3"/></svg></button>' +
      '    <button type="button" class="video-btn" data-act="fit" aria-label="Fit or fill screen"><svg viewBox="0 0 24 24"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg></button>' +
      '    <button type="button" class="video-btn" data-act="close" aria-label="Stop"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button>' +
      "  </div>" +
      '  <div class="video-progress"><span data-video-bar></span></div>' +
      "</div>";
    document.body.appendChild(overlay);
    videoEl = overlay.querySelector("video");
    titleEl = overlay.querySelector(".video-title");
    playBtn = overlay.querySelector('[data-act="toggle"]');
    playBtn.innerHTML = ICON_PAUSE;
    wire(videoEl);

    videoEl.addEventListener("timeupdate", () => {
      const bar = overlay.querySelector("[data-video-bar]");
      if (bar && videoEl.duration > 0) bar.style.transform = `scaleX(${Math.min(1, videoEl.currentTime / videoEl.duration)})`;
    });
    overlay.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-act]");
      if (!btn) {
        showHud();
        return;
      }
      const act = btn.getAttribute("data-act");
      if (act === "toggle") runTool("music", { action: videoEl.paused ? "unpause" : "pause" });
      else if (act === "close") runTool("music", { action: "stop" });
      else if (act === "fit") {
        setFit(overlay.getAttribute("data-fit") === "contain" ? "cover" : "contain");
      } else if (act === "back") videoEl.currentTime = Math.max(0, videoEl.currentTime - 10);
      else if (act === "fwd") videoEl.currentTime = Math.min(videoEl.duration || 1e9, videoEl.currentTime + 10);
      showHud();
    });
  }

  // "cover" fills the screen and crops the edges, "contain" shows the whole picture.
  function setFit(fit) {
    build();
    overlay.setAttribute("data-fit", fit);
    try { localStorage.setItem("torva.videoFit", fit); } catch (e) { /* storage may be unavailable */ }
  }

  function showHud() {
    const hud = overlay && overlay.querySelector(".video-hud");
    if (!hud) return;
    hud.setAttribute("data-visible", "1");
    clearTimeout(hudTimer);
    hudTimer = setTimeout(() => hud.setAttribute("data-visible", "0"), 4000);
  }

  function haltAll() {
    for (const media of [audioEl, videoEl]) {
      if (!media) continue;
      media.pause();
      media.removeAttribute("src");
      media.load();
    }
    if (overlay) overlay.hidden = true;
    document.documentElement.classList.remove("video-playing");
    setVideoActive(false);
  }

  function load(next, start) {
    build();
    item = next;
    // Silence the element we are NOT switching to; the target just gets a new src (which aborts the old
    // load without a pause event, so no stale "paused" report reaches the server).
    const other = item.kind === "video" ? audioEl : videoEl;
    other.pause();
    other.removeAttribute("src");
    other.load();
    if (item.kind !== "video") {
      overlay.hidden = true;
      document.documentElement.classList.remove("video-playing");
      setVideoActive(false);
    }
    applyVolume();
    const media = el();
    if (start > 0) {
      media.addEventListener("loadedmetadata", () => { if (item === next) media.currentTime = start; }, { once: true });
    }
    media.src = item.url;
    if (item.kind === "video") {
      titleEl.textContent = item.title || "";
      playBtn.innerHTML = ICON_PAUSE;
      overlay.hidden = false;
      document.documentElement.classList.add("video-playing");
      setVideoActive(true);
      showHud();
    }
    report({ status: "loading" });
    const started = media.play();
    if (started && started.catch) {
      started.catch((err) => {
        // AbortError = a newer load() replaced this one; not a failure.
        if (err && err.name === "AbortError") return;
        report({ status: "idle", error: `play() rejected: ${err && err.name ? err.name : err}` });
      });
    }
  }

  function handle(msg) {
    build();
    const media = el();
    switch (msg.op) {
      case "load":
        if (msg.item && msg.item.url) load(msg.item, Number(msg.start) || 0);
        break;
      case "pause":
        if (media) media.pause();
        break;
      case "resume":
        if (media) {
          const p = media.play();
          if (p && p.catch) p.catch(() => {});
        }
        break;
      case "stop":
        haltAll();
        item = null;
        report({ status: "idle" });
        break;
      case "seek":
        if (media && isFinite(msg.position)) media.currentTime = msg.position;
        break;
      case "volume":
        userVolume = Math.max(0, Math.min(1, Number(msg.level)));
        applyVolume();
        break;
      default:
        break;
    }
  }

  // Quiet the media while Torva is listening or talking, then bring it back.
  function onPhase(phase) {
    const busy = phase === "listening" || phase === "thinking" || phase === "speaking";
    clearTimeout(unduckTimer);
    if (busy) {
      ducked = true;
      applyVolume();
    } else {
      unduckTimer = setTimeout(() => {
        ducked = false;
        applyVolume();
      }, UNDUCK_DELAY_MS);
    }
  }

  window.TorvaPlayer = {
    init(opts) {
      send = (opts && opts.send) || send;
      runTool = (opts && opts.runTool) || runTool;
      onVideo = (opts && opts.onVideo) || onVideo;
      build();
    },
    handle,
    onPhase,
    setFit,
    get active() {
      return !!item;
    },
    // Playback position in seconds of what this display is playing, or null; the lyrics follow it.
    position() {
      const media = item ? el() : null;
      return media && media.getAttribute("src") && isFinite(media.currentTime) ? media.currentTime : null;
    },
  };
})();
