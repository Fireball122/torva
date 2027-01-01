/* Torva Canvas Eye Rig — Costa Creates–style butler eyes
 * 60 fps HTML5 canvas at 960x480. Two layers make every movement:
 *   springs  carry posture: where the eyes are, how open they are, where they look, for each state;
 *   clips    carry acting: every expression and gesture is keyed by hand (CLIPS) with an anticipation, a hit that
 *            overshoots, a settle and a release, and is added on top.
 * Both layers are continuous, and a clip that is interrupted eases out from wherever it was. Drawing reads only these
 * values, never "is an expression running", so nothing can switch on or off between two frames.
 */
(() => {
  "use strict";

  const W = 960;
  const H = 480;
  // One shape in every state: a soft, symmetrical pill. Closing, smiling and heart eyes are the same outline, reshaped.
  const EYE_W = 88;
  const EYE_H = 124;
  const EYE_GAP = 44;
  const EYE_RADIUS = 42;
  const LID_LINE = 8; // thickness of a shut eye
  const SMILE_LINE = 15; // thickness of a smiling eye
  const SMILE_ARCH = 30; // how far a smiling eye curves
  const SHUT_CURVE = 2; // a shut lid sags a little in the middle
  const STATES = ["idle", "listening", "thinking", "speaking", "sleeping", "happy"];
  // Gaze travel in px per unit of look (scaled by eye size). Shared by eyes and brows so they stay in step.
  const LOOK_X = 14;
  const LOOK_Y = 10;
  const EMOTES = [
    "happy", "love", "wink", "alert", "curious", "skeptical", "confused", "chuckle", "peek", "ponder",
    "stretch", "sleepy", "lookaround", "surprised", "apologetic", "excited", "proud", "relieved", "daydream",
    "doubletake", "yawn", "smirk", "sway", "wonder",
  ];
  // Theme palette (see theme.js). Module-level so every draw routine reads the live colours; setTheme() rewrites them.
  let ACCENT = "#7CC4FA";
  let PEACH = "#F7B28B";
  let ACCENT_RGB = "124, 196, 250";
  let PEACH_RGB = "247, 178, 139";
  let WHISPER = { top: "#6B9CBF", mid: "#4E7FA3", bot: "#3D6B8A", rgb: "78, 127, 163" };
  const SLEEP_BAR = "#3A4250";
  const PALE = "#FFFFFF";
  // How the posture springs feel on entering each state: [stiffness, damping ratio]. Listening snaps in with a little
  // overshoot (it is paying attention), idle settles slowly with none (it is relaxed).
  const FEEL = {
    idle: [85, 1.0],
    listening: [240, 0.72],
    thinking: [130, 0.9],
    speaking: [170, 0.85],
    sleeping: [60, 1.1],
    happy: [200, 0.65],
  };

  // ------------------------------------------------------------------ clips
  // What a clip can move. Everything is an offset from the posture underneath, so 0 always means "no change".
  //   h w hL hR        height and width (both eyes, or one)         x y      px, down and right are positive
  //   tilt             head tilt in radians                         lookX lookY   gaze
  //   shut             lids closing on both eyes, 0 to 1            smile winkR   closing into a smiling arch
  //   lidL lidR low    upper lids and lower lids, share of the eye  lidA     upper lid slant, + is a soft, sorry slant
  //   browAL browAR    brow opacity                                 browL browR   brow lift in px   browT  inner ends up
  //   heart            pill to heart                                mark     the question mark
  const CHANNELS = [
    "h", "w", "hL", "hR", "x", "y", "tilt", "lookX", "lookY", "shut", "smile", "winkR", "lidL", "lidR", "low", "lidA",
    "browAL", "browAR", "browL", "browR", "browT", "heart", "mark",
  ];
  // Each channel lists time, value, time, value... in seconds. After HOLD the times count back from the end, so a clip can
  // be held for longer without slowing its attack or its release. Every channel starts and ends at 0.
  const HOLD = "hold";
  const CLIPS = {
    // --- expressions
    happy: {
      h: [0.08, 0.06, 0.22, 0, HOLD, 0.2, 0, 0.09, 0.05],
      w: [0.08, -0.02, 0.24, 0.1, 0.42, 0.04, HOLD, 0.3, 0.04, 0.12, -0.02],
      y: [0.08, 4, 0.24, -10, 0.4, 2, 0.54, 0],
      smile: [0.06, 0, 0.23, 1.08, 0.38, 1, HOLD, 0.34, 1, 0.14, 0],
      live: (t, e, p) => { p.y += 1.6 * Math.sin(t * 5.2) * e; p.tilt += 0.014 * Math.sin(t * 2.6) * e; },
      cues: [[0.2, (rig) => rig._burstHearts(5)]],
      motes: 0.34,
    },
    love: {
      h: [0.09, -0.12, 0.26, 0.05, 0.42, 0, HOLD, 0.3, 0, 0.1, 0.04],
      w: [0.09, 0.06, 0.26, 0.06, 0.42, 0],
      y: [0.09, 5, 0.26, -9, 0.44, 0],
      heart: [0.08, 0, 0.27, 1, HOLD, 0.34, 1, 0.1, 0],
      live: (t, e, p) => {
        // A heartbeat: two quick swells, then a rest.
        const b = (t * 1.15) % 1;
        const beat = Math.exp(-Math.pow((b - 0.16) / 0.06, 2)) + 0.6 * Math.exp(-Math.pow((b - 0.38) / 0.07, 2));
        p.h += 0.07 * beat * e;
        p.w += 0.07 * beat * e;
      },
      cues: [[0.24, (rig) => rig._burstHearts(7)]],
    },
    wink: {
      winkR: [0.06, 0, 0.17, 1.06, 0.3, 1, HOLD, 0.24, 1, 0.07, 0],
      tilt: [0.06, -0.015, 0.2, 0.075, 0.36, 0.06, HOLD, 0.26, 0.06, 0.06, -0.006],
      hL: [0.07, -0.05, 0.2, 0.06, 0.36, 0.03, HOLD, 0.26, 0.03],
      y: [0.07, 3, 0.19, -6, 0.36, 0],
      browAL: [0.05, 0, 0.17, 1, HOLD, 0.26, 1, 0.08, 0],
      browL: [0.05, 0, 0.2, 9, 0.36, 5, HOLD, 0.26, 5],
      cues: [[0.16, (rig) => rig._spark(1)]],
    },
    alert: {
      h: [0.07, -0.12, 0.2, 0.2, 0.36, 0.12, HOLD, 0.3, 0.12, 0.1, -0.02],
      w: [0.07, 0.05, 0.2, 0.02, 0.36, 0.04, HOLD, 0.3, 0.04],
      y: [0.07, 6, 0.2, -10, 0.36, -3, HOLD, 0.3, -3],
      browAL: [0.06, 0, 0.18, 1, HOLD, 0.3, 1, 0.08, 0],
      browAR: [0.06, 0, 0.18, 1, HOLD, 0.3, 1, 0.08, 0],
      browL: [0.06, 0, 0.2, 14, 0.38, 8, HOLD, 0.3, 8],
      browR: [0.06, 0, 0.2, 14, 0.38, 8, HOLD, 0.3, 8],
      live: (t, e, p) => {
        // Rings like a bell: a rattle that dies away, a breath, and again.
        const b = (t * 1.5) % 1;
        const ring = Math.sin(Math.PI * Math.min(1, b / 0.7)) * (b < 0.7 ? 1 : 0);
        p.x += 3.2 * Math.sin(t * 34) * ring * e;
        p.h += 0.04 * ring * e;
        p.browL += 2.5 * ring * e;
        p.browR += 2.5 * ring * e;
      },
    },
    curious: {
      tilt: [0.1, -0.02, 0.32, 0.12, 0.5, 0.095, HOLD, 0.42, 0.095, 0.1, -0.01],
      lookX: [0.1, -0.15, 0.3, 0.75, 0.46, 0.6, HOLD, 0.42, 0.6],
      lookY: [0.1, 0.15, 0.3, -0.7, 0.46, -0.55, HOLD, 0.42, -0.55],
      y: [0.1, 4, 0.3, -6, 0.5, -3, HOLD, 0.42, -3, 0.12, 1.5],
      hR: [0.12, 0, 0.34, 0.12, 0.5, 0.09, HOLD, 0.42, 0.09],
      hL: [0.12, 0, 0.34, -0.06, HOLD, 0.42, -0.06],
      browAR: [0.12, 0, 0.28, 1, HOLD, 0.4, 1, 0.14, 0],
      browR: [0.12, 0, 0.34, 11, 0.5, 7, HOLD, 0.4, 7],
      live: (t, e, p) => { p.tilt += 0.012 * Math.sin(t * 2.1) * e; },
    },
    skeptical: {
      lidL: [0.12, 0, 0.42, 0.38, HOLD, 0.34, 0.38, 0.08, 0],
      lidR: [0.12, 0, 0.42, 0.15, HOLD, 0.34, 0.15, 0.08, 0],
      low: [0.16, 0, 0.44, 0.13, HOLD, 0.34, 0.13, 0.08, 0],
      lookX: [0.12, 0.2, 0.42, -0.75, HOLD, 0.34, -0.75],
      tilt: [0.12, 0.012, 0.44, -0.06, HOLD, 0.34, -0.06, 0.08, 0.004],
      y: [0.12, -2, 0.42, 3, HOLD, 0.34, 3],
      browAL: [0.14, 0, 0.32, 1, HOLD, 0.32, 1, 0.1, 0],
      browAR: [0.14, 0, 0.32, 1, HOLD, 0.32, 1, 0.1, 0],
      browR: [0.2, 0, 0.46, 13, 0.62, 10, HOLD, 0.32, 10],
      browL: [0.2, 0, 0.46, -2, HOLD, 0.32, -2],
    },
    confused: {
      tilt: [0.1, 0.015, 0.32, -0.09, 0.78, -0.08, 1.04, 0.08, HOLD, 0.34, 0.07, 0.08, -0.006],
      lookX: [0.1, 0.1, 0.32, -0.9, 0.74, -0.85, 1.0, 0.85, HOLD, 0.36, 0.8],
      lookY: [0.1, 0.1, 0.32, -0.35, 0.74, -0.3, 0.88, 0.2, 1.02, -0.35, HOLD, 0.36, -0.3],
      shut: [0.76, 0, 0.85, 0.96, 0.88, 0.96, 1.04, 0],
      hL: [0.12, 0, 0.34, 0.09, 0.78, 0.08, 1.04, -0.06, HOLD, 0.34, -0.06],
      hR: [0.12, 0, 0.34, -0.07, 0.78, -0.06, 1.04, 0.09, HOLD, 0.34, 0.08],
      browAL: [0.14, 0, 0.3, 1, HOLD, 0.32, 1, 0.1, 0],
      browAR: [0.14, 0, 0.3, 1, HOLD, 0.32, 1, 0.1, 0],
      browL: [0.14, 0, 0.36, 11, 0.78, 9, 1.06, -3, HOLD, 0.32, -3],
      browR: [0.14, 0, 0.36, -3, 0.78, -3, 1.08, 11, HOLD, 0.32, 9],
      mark: [0.26, 0, 0.44, 1.18, 0.58, 1, HOLD, 0.34, 1, 0.12, 0],
    },
    chuckle: {
      h: [0.07, 0.05, 0.2, 0],
      w: [0.07, -0.02, 0.22, 0.08, HOLD, 0.3, 0.05, 0.1, -0.01],
      smile: [0.05, 0, 0.2, 1.05, 0.32, 0.96, HOLD, 0.32, 0.96, 0.1, 0],
      tilt: [0.07, 0, 0.3, 0.045, HOLD, 0.4, 0.03],
      // Ha-ha-ha... ha: each one smaller, the last a beat late.
      y: [0.07, 4, 0.2, -9, 0.31, 3, 0.43, -7.5, 0.54, 2.5, 0.66, -5.5, 0.78, 1.5, 1.0, 1, 1.12, -3.5, 1.28, 0],
    },
    // Pleased with himself: the whole face swings side to side, smiling, leaning into each side and lifting at the
    // ends, each swing smaller than the last.
    sway: {
      x: [0.55, -40, 1.45, 40, 2.35, -32, 3.15, 20],
      y: [0.55, -7, 1.0, 3, 1.45, -7, 1.9, 3, 2.35, -5, 2.75, 2, 3.15, -3],
      tilt: [0.62, -0.08, 1.52, 0.08, 2.42, -0.06, 3.2, 0.038],
      smile: [0.12, 0, 0.45, 1, 2.9, 1, 3.4, 0],
    },
    // Wondering about something: a slower lean to one side and the other, eyes open, the near one a little bigger.
    wonder: {
      x: [0.7, -34, 1.35, -32, 2.3, 34, 2.95, 32],
      y: [0.7, -5, 1.5, 2, 2.3, -5, 2.95, -4],
      tilt: [0.8, -0.1, 1.4, -0.09, 2.4, 0.1, 3.0, 0.09],
      lookX: [0.55, -0.55, 1.35, -0.5, 2.15, 0.55, 2.95, 0.5],
      hL: [0.75, 0.1, 1.35, 0.09, 2.25, -0.04, 2.95, -0.03],
      hR: [0.75, -0.04, 1.35, -0.03, 2.25, 0.1, 2.95, 0.09],
    },
    // One corner of the mouth, if he had one.
    smirk: {
      smile: [0.08, 0, 0.26, 0.3, HOLD, 0.34, 0.3, 0.1, 0],
      winkR: [0.08, 0, 0.28, 0.7, HOLD, 0.34, 0.7, 0.1, 0],
      tilt: [0.08, 0.012, 0.3, -0.06, HOLD, 0.36, -0.05, 0.08, 0.004],
      lookX: [0.1, -0.1, 0.3, 0.45, HOLD, 0.36, 0.4],
      y: [0.08, 2, 0.26, -4, 0.42, 0],
      browAL: [0.1, 0, 0.24, 1, HOLD, 0.34, 1, 0.1, 0],
      browL: [0.1, 0, 0.3, 11, 0.46, 8, HOLD, 0.34, 8],
    },
    peek: {
      h: [0.24, -0.56, 0.72, -0.54, 0.92, 0.1, 1.14, 0],
      w: [0.24, 0, 0.72, 0, 0.92, 0.02, 1.14, 0],
      y: [0.24, 32, 0.72, 30, 0.93, -8, 1.18, 0],
      lookX: [0.2, 0, 0.36, 1.1, 0.5, 1.1, 0.64, -0.8, 0.78, -0.8, 1.0, 0],
      browAL: [0.8, 0, 0.94, 1, 1.16, 1, 1.36, 0],
      browAR: [0.8, 0, 0.94, 1, 1.16, 1, 1.36, 0],
      browL: [0.8, 0, 0.96, 9, 1.12, 5, 1.36, 0],
      browR: [0.8, 0, 0.96, 9, 1.12, 5, 1.36, 0],
    },
    ponder: {
      lookX: [0.12, 0.15, 0.42, -0.9, HOLD, 0.62, -0.8, 0.34, 0],
      lookY: [0.12, 0.2, 0.42, -0.95, HOLD, 0.62, -0.9, 0.34, 0],
      tilt: [0.12, 0.012, 0.46, -0.075, HOLD, 0.62, -0.06, 0.3, 0.01],
      low: [0.2, 0, 0.5, 0.14, HOLD, 0.62, 0.14, 0.4, 0],
      browAR: [0.18, 0, 0.36, 1, HOLD, 0.4, 1, 0.14, 0],
      browAL: [0.18, 0, 0.36, 1, HOLD, 0.4, 1, 0.14, 0],
      browR: [0.2, 0, 0.5, 9, HOLD, 0.6, 8, 0.42, 12],
      browL: [0.2, 0, 0.5, -1, HOLD, 0.6, 0, 0.42, 12],
      // ...and there it is: a small "ah".
      h: [HOLD, 0.56, 0, 0.4, 0.09, 0.22, 0.02],
      y: [HOLD, 0.6, 0, 0.52, 2, 0.38, -5],
    },
    stretch: {
      shut: [0.34, 0.98, 0.78, 0.98, 1.0, 0],
      w: [0.34, 0.08, 0.72, 0.1, 1.02, -0.07, 1.42, -0.07, 1.62, 0.05, 1.84, 0],
      h: [0.72, 0, 1.02, 0.2, 1.42, 0.22, 1.62, -0.06, 1.84, 0],
      y: [0.34, 9, 0.74, 10, 1.02, -9, 1.42, -10, 1.64, 4, 1.86, 0],
      tilt: [0.74, 0, 1.06, 0.035, 1.42, 0.04, 1.7, 0],
    },
    sleepy: {
      lidL: [0.6, 0.42, 0.85, 0.34, 1.32, 0.68, 1.5, 0.05, 1.7, 0.12, 2.1, 0],
      lidR: [0.62, 0.41, 0.87, 0.33, 1.33, 0.67, 1.52, 0.05, 1.7, 0.12, 2.1, 0],
      y: [0.6, 5, 0.85, 4, 1.36, 13, 1.5, -5, 1.68, 0],
      tilt: [0.8, 0.02, 1.36, 0.06, 1.52, -0.01, 1.7, 0],
      lookY: [0.6, 0.4, 1.36, 0.9, 1.5, -0.2, 1.75, 0],
      h: [1.36, 0, 1.5, 0.08, 1.7, 0],
      shut: [1.86, 0, 1.95, 1, 1.98, 1, 2.14, 0],
    },
    lookaround: {
      lookX: [0.1, 0.2, 0.32, -1.5, 0.95, -1.4, 1.24, 1.5, 1.85, 1.4, 2.15, 0],
      lookY: [0.1, 0.1, 0.32, -0.25, 0.95, -0.2, 1.1, 0.4, 1.24, -0.35, 1.85, -0.3, 2.0, 0.15, 2.15, 0],
      tilt: [0.34, -0.03, 0.95, -0.03, 1.28, 0.035, 1.85, 0.03, 2.2, 0],
      shut: [0.98, 0, 1.08, 0.97, 1.11, 0.97, 1.27, 0],
      h: [0.12, -0.03, 0.34, 0.03, 0.95, 0.02, 1.26, 0.05, 1.85, 0.04, 2.1, -0.02, 2.25, 0],
    },
    surprised: {
      shut: [0.075, 0.24, 0.17, 0],
      h: [0.075, -0.12, 0.2, 0.26, 0.38, 0.14, HOLD, 0.36, 0.13, 0.1, -0.02],
      w: [0.075, 0.08, 0.2, 0.13, 0.38, 0.08, HOLD, 0.36, 0.07],
      y: [0.075, 7, 0.2, -14, 0.38, -5, HOLD, 0.36, -5, 0.12, 2],
      browAL: [0.08, 0, 0.18, 1, HOLD, 0.34, 1, 0.1, 0],
      browAR: [0.08, 0, 0.18, 1, HOLD, 0.34, 1, 0.1, 0],
      browL: [0.08, 0, 0.23, 19, 0.42, 11, HOLD, 0.34, 11],
      browR: [0.08, 0, 0.23, 19, 0.42, 11, HOLD, 0.34, 11],
    },
    apologetic: {
      lidL: [0.12, 0, 0.44, 0.24, HOLD, 0.4, 0.24, 0.1, 0],
      lidR: [0.12, 0, 0.44, 0.24, HOLD, 0.4, 0.24, 0.1, 0],
      lidA: [0.12, 0, 0.44, 0.24, HOLD, 0.4, 0.24, 0.1, 0],
      browT: [0.14, 0, 0.46, 0.34, HOLD, 0.4, 0.34, 0.1, 0],
      browAL: [0.14, 0, 0.34, 1, HOLD, 0.38, 1, 0.12, 0],
      browAR: [0.14, 0, 0.34, 1, HOLD, 0.38, 1, 0.12, 0],
      y: [0.12, -2, 0.46, 7, HOLD, 0.4, 6],
      h: [0.46, -0.05, HOLD, 0.4, -0.04],
      // Down and away, one small look up to see if it is all right, then down again.
      lookX: [0.12, 0, 0.44, -0.55, 0.74, -0.5, 0.92, 0.05, HOLD, 0.5, 0.05, 0.34, -0.3],
      lookY: [0.12, -0.1, 0.44, 0.95, 0.74, 0.9, 0.92, -0.2, HOLD, 0.5, -0.2, 0.34, 0.7],
    },
    excited: {
      y: [0.09, 8, 0.24, -22, 0.39, 6, 0.53, -16, 0.67, 5, 0.8, -9, 0.94, 2, 1.08, 0],
      h: [0.09, -0.16, 0.22, 0.16, 0.39, -0.14, 0.52, 0.12, 0.67, -0.1, 0.8, 0.06, 0.95, 0],
      w: [0.09, 0.08, 0.22, -0.05, 0.39, 0.08, 0.52, -0.04, 0.67, 0.06, 0.8, -0.02, 0.95, 0.03, HOLD, 0.3, 0.03],
      smile: [0.8, 0, 1.0, 1.06, 1.14, 1, HOLD, 0.34, 1, 0.12, 0],
      tilt: [0.24, -0.04, 0.53, 0.045, 0.8, -0.03, 1.0, 0],
      browAL: [0.1, 0, 0.2, 1, 0.8, 1, 0.98, 0],
      browAR: [0.1, 0, 0.2, 1, 0.8, 1, 0.98, 0],
      browL: [0.1, 0, 0.24, 11, 0.8, 7, 1.0, 0],
      browR: [0.1, 0, 0.24, 11, 0.8, 7, 1.0, 0],
      cues: [[0.22, (rig) => rig._spark(3)], [0.52, (rig) => rig._spark(3)], [1.0, (rig) => rig._burstHearts(4)]],
    },
    proud: {
      smile: [0.12, 0, 0.42, 1, HOLD, 0.4, 1, 0.12, 0],
      y: [0.14, 5, 0.46, -10, 0.64, -7, 0.88, -1, 1.12, -7, HOLD, 0.4, -6, 0.1, 1.5],
      tilt: [0.14, 0.01, 0.48, -0.05, HOLD, 0.4, -0.045],
      w: [0.44, 0.06, HOLD, 0.4, 0.04],
      h: [HOLD, 0.2, 0, 0.09, 0.04],
      cues: [[0.44, (rig) => rig._spark(2)]],
    },
    relieved: {
      // Breath in, and let it go.
      y: [0.42, -9, 0.6, -9, 1.15, 7, 1.7, 0],
      h: [0.42, 0.08, 0.6, 0.07, 1.1, -0.04, 1.8, 0],
      shut: [0.62, 0, 0.92, 1, 1.35, 1, 1.75, 0],
      browT: [0.12, 0, 0.42, 0.26, 1.2, 0.12, 1.6, 0],
      browAL: [0.1, 0, 0.28, 1, 1.25, 1, 1.6, 0],
      browAR: [0.1, 0, 0.28, 1, 1.25, 1, 1.6, 0],
      browL: [0.42, 7, 1.2, -1, 1.6, 0],
      browR: [0.42, 7, 1.2, -1, 1.6, 0],
    },
    daydream: {
      lookX: [0.2, -0.1, 0.8, 0.95, HOLD, 0.8, 1.0, 0.3, 0],
      lookY: [0.2, 0.15, 0.8, -1.0, HOLD, 0.8, -0.95, 0.3, 0],
      tilt: [0.2, -0.01, 0.9, 0.06, HOLD, 0.8, 0.06, 0.24, -0.005],
      lidL: [0.5, 0, 1.0, 0.16, HOLD, 0.9, 0.18, 0.5, 0],
      lidR: [0.5, 0, 1.0, 0.16, HOLD, 0.9, 0.18, 0.5, 0],
      shut: [HOLD, 0.66, 0, 0.54, 1, 0.48, 1, 0.26, 0], // comes back to the room with a blink
      live: (t, e, p) => { p.y += 2.2 * Math.sin(t * 1.7) * e; p.lookX += 0.12 * Math.sin(t * 1.1) * e; },
    },
    doubletake: {
      lookX: [0.26, -0.9, 0.52, -0.9, 0.78, 0.1, 0.96, 0.1, 1.1, -1.4, HOLD, 0.42, -1.3],
      shut: [0.54, 0, 0.63, 1, 0.66, 1, 0.8, 0],
      h: [0.94, 0, 1.0, -0.08, 1.12, 0.22, 1.3, 0.13, HOLD, 0.4, 0.12, 0.1, -0.02],
      y: [0.94, 0, 1.0, 5, 1.13, -11, 1.3, -3, HOLD, 0.4, -3],
      tilt: [1.0, 0, 1.16, -0.05, HOLD, 0.4, -0.04],
      browAL: [1.0, 0, 1.1, 1, HOLD, 0.38, 1, 0.12, 0],
      browAR: [1.0, 0, 1.1, 1, HOLD, 0.38, 1, 0.12, 0],
      browL: [1.0, 0, 1.15, 16, 1.32, 9, HOLD, 0.38, 9],
      browR: [1.0, 0, 1.15, 16, 1.32, 9, HOLD, 0.38, 9],
    },
    yawn: {
      h: [0.5, 0.1, 0.72, 0.06, 1.7, 0],
      y: [0.5, -7, 0.95, -12, 1.35, -12, 1.8, 6, 2.2, 0],
      shut: [0.5, 0, 0.86, 1, 1.45, 1, 1.82, 0.36, 2.05, 0.34, 2.4, 0],
      w: [0.5, -0.03, 0.95, 0.1, 1.4, 0.12, 1.85, 0],
      tilt: [0.5, 0, 1.1, -0.055, 1.4, -0.055, 1.9, 0],
      browT: [0.4, 0, 0.9, 0.3, 1.4, 0.3, 1.9, 0],
      browAL: [0.3, 0, 0.55, 1, 1.5, 1, 1.85, 0],
      browAR: [0.3, 0, 0.55, 1, 1.5, 1, 1.85, 0],
      browL: [0.5, 5, 1.0, 9, 1.4, 9, 1.85, 0],
      browR: [0.5, 5, 1.0, 9, 1.4, 9, 1.85, 0],
    },
    // --- gestures: short, and free to play over an expression
    nod: {
      y: [0.1, -4, 0.25, 11, 0.42, -2.5, 0.58, 0],
      lookY: [0.08, -0.15, 0.22, 0.5, 0.4, -0.05, 0.56, 0],
      h: [0.1, 0.02, 0.25, -0.07, 0.42, 0.015, 0.58, 0],
    },
    nods: {
      y: [0.1, -4, 0.24, 11, 0.4, -5, 0.55, 8, 0.72, -1.5, 0.86, 0],
      lookY: [0.08, -0.15, 0.21, 0.5, 0.37, -0.2, 0.52, 0.35, 0.7, 0],
      h: [0.1, 0.02, 0.24, -0.07, 0.4, 0.02, 0.55, -0.05, 0.72, 0.01, 0.86, 0],
    },
    shake: {
      lookX: [0.06, 0.25, 0.17, -0.9, 0.32, 0.85, 0.47, -0.55, 0.62, 0.2, 0.78, 0],
      x: [0.08, 2.5, 0.2, -10, 0.35, 9, 0.5, -6, 0.65, 2.5, 0.82, 0],
      tilt: [0.2, -0.02, 0.35, 0.02, 0.5, -0.012, 0.7, 0],
      shut: [0.16, 0.2, 0.5, 0.16, 0.78, 0],
    },
    hop: {
      y: [0.08, 5, 0.2, -11, 0.33, 3, 0.46, 0],
      h: [0.08, -0.09, 0.19, 0.06, 0.33, -0.045, 0.48, 0],
      w: [0.08, 0.05, 0.19, -0.025, 0.33, 0.03, 0.48, 0],
    },
    // "Yes?": the wake word was heard. A lift and the eyes come up to meet you, a touch of head tilt, no brow flash.
    ready: {
      y: [0.08, 3, 0.24, -8, 0.46, -2, 0.68, 0],
      h: [0.08, -0.05, 0.24, 0.09, 0.46, 0.03, 0.68, 0],
      hR: [0.1, 0, 0.26, 0.05, 0.46, 0.03, 0.68, 0],
      w: [0.08, 0.025, 0.24, -0.01, 0.46, 0],
      tilt: [0.08, -0.01, 0.28, 0.04, 0.56, 0.025, 0.78, 0],
    },
    // Still listening, nobody is talking: "go on?"
    goon: {
      y: [0.1, 1, 0.28, -4, 0.55, -1.5, 0.95, 0],
      h: [0.28, 0.05, 0.55, 0.02, 0.95, 0],
      tilt: [0.1, -0.006, 0.34, 0.045, 0.85, 0.04, 1.15, 0],
      lookX: [0.24, 0.2, 0.85, 0.18, 1.1, 0],
    },
    // Weighing it up: one eye narrows on the thought.
    weigh: {
      tilt: [0.1, 0.01, 0.36, -0.045, HOLD, 0.4, -0.04, 0.1, 0.004],
      lidR: [0.14, 0, 0.44, 0.2, HOLD, 0.4, 0.2, 0.1, 0],
      low: [0.16, 0, 0.46, 0.09, HOLD, 0.4, 0.09, 0.1, 0],
      y: [0.1, -2, 0.38, 2, HOLD, 0.4, 2],
    },
    // Somebody started to speak.
    hear: { h: [0.13, 0.06, 0.4, 0], w: [0.13, 0.025, 0.4, 0], y: [0.13, -3, 0.4, 0] },
    // Done talking: a slow, contented blink.
    settle: { shut: [0.1, 0, 0.3, 1, 0.37, 1, 0.72, 0], y: [0.3, 3.5, 0.75, 0], w: [0.3, 0.03, 0.7, 0] },
    // An answer lands: the lids dip most of the way and rise again, a nod of the eyes rather than a blink.
    atEase: {
      y: [0.14, -2, 0.42, 5.5, 0.78, 4.5, 1.12, 0],
      h: [0.14, 0.02, 0.42, -0.08, 0.78, -0.07, 1.12, 0],
      w: [0.42, 0.035, 0.78, 0.03, 1.12, 0],
      shut: [0.18, 0, 0.4, 0.72, 0.54, 0.72, 0.88, 0],
    },
    // A long quiet spell: a slow look to the side, one eye narrowing on something, then back to you.
    dryCheck: {
      lookX: [0.28, 0, 0.78, 0.62, HOLD, 0.9, 0.58, 0.52, 0],
      lookY: [0.28, 0, 0.78, -0.14, HOLD, 0.9, -0.12, 0.52, 0],
      tilt: [0.34, 0, 0.88, 0.045, HOLD, 0.86, 0.04, 0.56, 0],
      hR: [0.55, 0, 0.92, -0.09, HOLD, 0.8, -0.08, 0.48, 0],
      y: [0.34, 0, 0.88, 2, HOLD, 0.8, 2, 0.52, 0],
    },
    wake: {
      // Heavy lids: they peel halfway, close once more, and then he is up.
      shut: [0.08, 0.9, 0.24, 0.92, 0.6, 0.42, 0.74, 0.46, 0.87, 1, 0.92, 1, 1.14, 0],
      h: [0.94, 0, 1.24, 0.1, 1.55, 0],
      y: [0.4, 5, 0.94, 3, 1.24, -7, 1.6, 0],
    },
    // A long thought pays off.
    aha: {
      h: [0.08, -0.09, 0.2, 0.13, 0.36, 0.02, 0.52, 0],
      w: [0.08, 0.05, 0.2, -0.03, 0.36, 0.02, 0.52, 0],
      y: [0.08, 4, 0.2, -11, 0.36, 1.5, 0.52, 0],
      tilt: [0.08, 0.01, 0.22, -0.04, 0.4, 0.008, 0.56, 0],
    },
    // "At your service": down with the eyes closed, a moment there, and up.
    bow: {
      y: [0.12, -3, 0.4, 12, 0.72, 12, 1.06, -1.5, 1.24, 0],
      h: [0.12, 0.02, 0.4, -0.05, 0.72, -0.05, 1.06, 0.015, 1.24, 0],
      lookY: [0.12, -0.1, 0.4, 0.6, 0.72, 0.6, 1.04, 0],
      shut: [0.14, 0, 0.38, 1, 0.68, 1, 0.98, 0],
      w: [0.14, 0, 0.4, 0.04, 0.72, 0.04, 1.06, 0],
    },
    tilt: {
      tilt: [0.12, -0.18, 0.4, 1.12, 0.6, 1, HOLD, 0.45, 1, 0.12, -0.08],
      lookX: [0.08, 0, 0.3, 4, 0.5, 3.2, HOLD, 0.45, 3.2, 0.1, 0], // the eyes get there before the head
    },
  };

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function rand(min, max) {
    return min + Math.random() * (max - min);
  }

  function parseHex(hex) {
    const h = String(hex).replace("#", "");
    return [
      parseInt(h.slice(0, 2), 16),
      parseInt(h.slice(2, 4), 16),
      parseInt(h.slice(4, 6), 16),
    ];
  }

  function lerpHex(a, b, t) {
    const ca = parseHex(a);
    const cb = parseHex(b);
    const k = clamp(t, 0, 1);
    const r = Math.round(ca[0] + (cb[0] - ca[0]) * k);
    const g = Math.round(ca[1] + (cb[1] - ca[1]) * k);
    const bl = Math.round(ca[2] + (cb[2] - ca[2]) * k);
    return "#" + ((1 << 24) | (r << 16) | (g << 8) | bl).toString(16).slice(1);
  }

  function hexTriple(hex) {
    return parseHex(hex).join(", ");
  }

  function colorWithAlpha(hex, alpha) {
    const c = parseHex(hex);
    return `rgba(${c[0]},${c[1]},${c[2]},${clamp(alpha, 0, 1).toFixed(3)})`;
  }

  class Spring {
    constructor(value, stiffness = 170, damping = 24) {
      this.value = value;
      this.target = value;
      this.velocity = 0;
      this.k = stiffness;
      this.d = damping;
    }
    set(target) {
      this.target = target;
    }
    snap(value) {
      this.value = value;
      this.target = value;
      this.velocity = 0;
    }
    update(dt) {
      const a = (this.target - this.value) * this.k - this.velocity * this.d;
      this.velocity += a * dt;
      this.value += this.velocity * dt;
    }
  }

  function smooth(k) {
    const u = clamp(k, 0, 1);
    return u * u * (3 - 2 * u);
  }

  // Times and values to a curve with a soft tangent at every key: it eases into each extreme and glides through the rest,
  // and it never swings past a key that did not ask for it (monotone cubic).
  function makeCurve(times, values) {
    const n = times.length;
    const slopes = [];
    for (let i = 0; i < n - 1; i++) slopes.push((values[i + 1] - values[i]) / (times[i + 1] - times[i]));
    const tangents = [0];
    for (let i = 1; i < n - 1; i++) {
      const a = slopes[i - 1];
      const b = slopes[i];
      tangents.push(a * b <= 0 ? 0 : (2 * a * b) / (a + b));
    }
    tangents.push(0);
    return { times, values, tangents };
  }

  function readCurve(c, t) {
    const T = c.times;
    const last = T.length - 1;
    if (t <= T[0]) return c.values[0];
    if (t >= T[last]) return c.values[last];
    let i = 0;
    while (t > T[i + 1]) i++;
    const len = T[i + 1] - T[i];
    const u = (t - T[i]) / len;
    const u2 = u * u;
    const u3 = u2 * u;
    return (
      c.values[i] * (2 * u3 - 3 * u2 + 1) +
      c.tangents[i] * len * (u3 - 2 * u2 + u) +
      c.values[i + 1] * (3 * u2 - 2 * u3) +
      c.tangents[i + 1] * len * (u3 - u2)
    );
  }

  // A clip stretched to `seconds`: only the held part gets longer, and it never gets shorter than its keys need.
  function buildClip(name, seconds) {
    const def = CLIPS[name];
    const parts = [];
    let need = 0;
    let holds = false;
    for (const key of CHANNELS) {
      if (!def[key]) continue;
      const at = def[key].indexOf(HOLD);
      const head = at < 0 ? def[key] : def[key].slice(0, at);
      const tail = at < 0 ? [] : def[key].slice(at + 1);
      if (tail.length) holds = true;
      need = Math.max(need, (head.length ? head[head.length - 2] : 0) + (tail.length ? tail[0] : 0) + 0.04);
      parts.push([key, head, tail]);
    }
    const dur = holds ? Math.max(need, seconds || 0) : need;
    const curves = parts.map(([key, head, tail]) => {
      const times = [0];
      const values = [0];
      for (let i = 0; i < head.length; i += 2) {
        times.push(head[i]);
        values.push(head[i + 1]);
      }
      for (let i = 0; i < tail.length; i += 2) {
        times.push(dur - tail[i]);
        values.push(tail[i + 1]);
      }
      times.push(dur);
      values.push(0);
      return [key, makeCurve(times, values)];
    });
    return {
      name,
      dur,
      curves,
      live: def.live,
      cues: def.cues || [],
      motes: def.motes || 0,
      lids: !!(def.shut || def.smile || def.winkR || def.heart || def.lidL || def.lidR), // it acts with the lids, so no blink on top
    };
  }

  function emptyPose() {
    const p = {};
    for (const key of CHANNELS) p[key] = 0;
    return p;
  }

  // Plays one clip at a time. Cutting to another keeps the position and speed of the old one and lets them die away
  // under the new clip, so an interruption looks like a change of mind and not like a jump.
  const CUT_EASE = 15;
  class Track {
    constructor() {
      this.clip = null;
      this.start = 0;
      this.amp = 1;
      this.pose = emptyPose();
      this._speed = emptyPose();
      this._from = emptyPose();
      this._fromSpeed = emptyPose();
      this._cutAt = -10;
      this._cue = 0;
      this.playedAt = 0;
    }
    play(clip, t, amp) {
      Object.assign(this._from, this.pose);
      Object.assign(this._fromSpeed, this._speed);
      this._cutAt = t;
      this.clip = clip;
      this.start = t;
      this.amp = amp == null ? 1 : amp;
      this._cue = 0;
      this.playedAt = performance.now();
    }
    release(t) {
      if (this.clip) this.play(null, t);
    }
    clear() {
      this.clip = null;
      for (const key of CHANNELS) this.pose[key] = this._speed[key] = this._from[key] = this._fromSpeed[key] = 0;
    }
    update(t, dt, rig) {
      const pose = this.pose;
      const old = Track._old;
      Object.assign(old, pose);
      const since = t - this._cutAt;
      const fade = since < 1 ? Math.exp(-CUT_EASE * since) : 0;
      for (const key of CHANNELS) {
        pose[key] = fade ? (this._from[key] + (this._fromSpeed[key] + CUT_EASE * this._from[key]) * since) * fade : 0;
      }
      const clip = this.clip;
      if (clip) {
        const age = t - this.start;
        const add = Track._add;
        for (const key of CHANNELS) add[key] = 0;
        for (const part of clip.curves) add[part[0]] = readCurve(part[1], age);
        if (clip.live) clip.live(age, smooth(age / 0.3) * smooth((clip.dur - age) / 0.3), add, clip.dur);
        for (const key of CHANNELS) pose[key] += add[key] * this.amp;
        while (this._cue < clip.cues.length && age >= clip.cues[this._cue][0]) clip.cues[this._cue++][1](rig);
        if (age >= clip.dur) this.clip = null;
      }
      for (const key of CHANNELS) this._speed[key] = (pose[key] - old[key]) / dt;
    }
  }
  Track._old = emptyPose();
  Track._add = emptyPose();

  // The blink: down in 105 ms, a 55 ms rest at 90 % shut so a bar stays, up in 200 ms,
  // and no overshoot: the pop taller than rest at the end was half of what looked unsettling.
  const BLINK = makeCurve([0, 0.105, 0.16, 0.36], [0, 0.90, 0.90, 0]);
  const BLINK_LEN = 0.36;
  const BLINK_GAP = 0.14; // between the two of a double blink
  const BLINK_LAG = 0; // both pills together; a frame apart read as crooked
  // The closest a blink may come after any lids finish, whichever source asked for it (a gaze shift, a thought, the
  // end of a phrase), and how long to rest afterwards before the next random one.
  const BLINK_MIN_GAP = { idle: 2.8, thinking: 2.2, speaking: 2.2, listening: 3.0, happy: 2.8 };
  const BLINK_RATE = { idle: [4.5, 8.5], thinking: [3.8, 6.2], speaking: [3.5, 6.0], listening: [5.5, 9.0], happy: [4.5, 8.5] };

  // ---------------------------------------------------------------- outline
  // The eye is one closed outline, walked clockwise from the middle of its top edge with the same number of points
  // whatever the pose, so any shape can turn into any other.
  const CORNER = 9;
  const SIDE = 6;
  const POINTS = 4 * (CORNER + 1) + 4 * SIDE;

  // A pill between `top` and `bottom`, half `hw` wide, with its own corner radius above and below.
  function pillOutline(out, hw, top, bottom, rTop, rBottom) {
    let n = 0;
    const put = (x, y) => {
      out[n++] = x;
      out[n++] = y;
    };
    const line = (x0, y0, x1, y1, count) => {
      for (let i = 0; i < count; i++) put(x0 + ((x1 - x0) * i) / count, y0 + ((y1 - y0) * i) / count);
    };
    // A quarter turn around the corner (cx, cy), from the edge going (ax, ay) to the edge going (bx, by).
    const corner = (cx, cy, ax, ay, bx, by) => {
      for (let i = 0; i <= CORNER; i++) {
        const u = i / CORNER;
        const a = (1 - u) * (1 - u);
        const b = u * u;
        put(cx + ax * a + bx * b, cy + ay * a + by * b);
      }
    };
    line(0, top, hw - rTop, top, SIDE / 2);
    corner(hw, top, -rTop, 0, 0, rTop);
    line(hw, top + rTop, hw, bottom - rBottom, SIDE);
    corner(hw, bottom, 0, -rBottom, -rBottom, 0);
    line(hw - rBottom, bottom, -hw + rBottom, bottom, SIDE);
    corner(-hw, bottom, rBottom, 0, 0, -rBottom);
    line(-hw, bottom - rBottom, -hw, top + rTop, SIDE);
    corner(-hw, top, 0, rTop, rTop, 0);
    line(-hw + rTop, top, 0, top, SIDE / 2);
  }

  // A heart with the same number of points, spaced like the pill's so the two line up as one turns into the other.
  const HEART = (() => {
    const pill = new Float32Array(POINTS * 2);
    pillOutline(pill, EYE_W / 2, -EYE_H / 2, EYE_H / 2, EYE_RADIUS, EYE_RADIUS);
    const walk = (pts, n) => {
      const d = [0];
      for (let i = 1; i <= n; i++) {
        const j = (i % n) * 2;
        d.push(d[i - 1] + Math.hypot(pts[j] - pts[i * 2 - 2], pts[j + 1] - pts[i * 2 - 1]));
      }
      return d;
    };
    const fine = [];
    const FINE = 400;
    for (let i = 0; i < FINE; i++) {
      const a = (i / FINE) * Math.PI * 2;
      const s = Math.sin(a);
      fine.push(
        3.1 * 16 * s * s * s,
        -3.1 * (13 * Math.cos(a) - 5 * Math.cos(2 * a) - 2 * Math.cos(3 * a) - Math.cos(4 * a)) - 8
      );
    }
    const pd = walk(pill, POINTS);
    const fd = walk(fine, FINE);
    const out = new Float32Array(POINTS * 2);
    let j = 0;
    for (let i = 0; i < POINTS; i++) {
      const want = (pd[i] / pd[POINTS]) * fd[FINE];
      while (j < FINE - 1 && fd[j + 1] < want) j++;
      out[i * 2] = fine[j * 2];
      out[i * 2 + 1] = fine[j * 2 + 1];
    }
    return out;
  })();

  class TorvaEyes {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.time = 0; // seconds of animation; all choreography below is timed on this clock
      this.lastFrame = performance.now();
      this.state = "idle";
      this.prevState = "idle";
      this.stateSince = 0;
      this.audio = 0;
      this.audioSmooth = 0;
      this.lastAudioAt = performance.now();
      this.gaze = { x: 0, y: 0 };
      this.gazeTarget = { x: 0, y: 0 };
      this.compactTarget = 0;
      this.particles = [];
      this.heartTimer = 0;
      this.face = new Track(); // the expression
      this.body = new Track(); // nods, hops and other small gestures, over the expression
      this.pose = emptyPose(); // the two added up, what gets drawn
      this.blinkL = 0;
      this.blinkR = 0;
      this._blink = null;
      this._lastBlinkEnd = -10; // when the last blink of any kind finished
      this._lastLidEnd = -10; // when the last expression or gesture using the lids finished
      this._nextBlink = rand(2.4, 5);
      this._nextSaccade = rand(1.8, 4.2);
      this.saccade = { x: 0, y: 0 };
      this._thought = null;
      this.musicPlaying = false;
      this.whisperMode = false;
      this._wasCompact = false;
      this._glanceAt = -10;
      this._glanceTravel = { x: 0, y: 0 };
      this._glanceDone = true;
      this._land = 0;
      // Live-tunable from the dev console (setTune). Defaults are the shipped look.
      this.tune = { size: 1, energy: 1, speed: 1, glow: 1, indicator: false };
      this._idleSince = 0;
      this._nextEventAt = rand(20, 40);
      this._recentEvents = [];
      this._lookK = 150;
      this._speech = null;
      this._speakEnv = 0;
      this._phraseOpen = false;
      this._lastOnset = -10;
      this._feelName = "";
      this._mini = false;
      this._nextSpeakNod = 0;
      this._nextWeigh = 0;
      this._heardAt = 0;
      this._nextNightCheck = 0;
      this.nightTarget = 0;
      this._dimEl = null;
      this._stageEl = null;
      this.breathPhase = 0;
      this.breathAmp = 0.011;
      this._lowRate = false;
      this._outline = new Float32Array(POINTS * 2);
      this._fill = "";
      this._fillKey = "";
      this.w = W;
      this.h = H;
      this.portrait = false;
      this._prof = null;
      this._hidden = false;

      // Position & scale springs (centered idle vs. split-stage left 30%).
      this.cx = new Spring(480, 95, 19.5);
      this.cy = new Spring(242, 95, 19.5);
      this.scale = new Spring(1, 110, 20);
      this.eyeH = new Spring(1, 150, 22);
      this.eyeW = new Spring(1, 150, 22);
      this.gap = new Spring(1, 150, 22);
      this.smile = new Spring(0, 190, 26);
      this.lookX = new Spring(0, 90, 20);
      this.lookY = new Spring(0, 90, 20);
      this.glanceX = new Spring(0, 170, 24);
      this.glanceY = new Spring(0, 170, 24);
      this.bounce = new Spring(0, 220, 26);
      this.sleepDim = new Spring(0, 80, 20);
      this.lean = new Spring(0, 120, 20);
      this.night = new Spring(0, 30, 11);
      this.indL = new Spring(0, 110, 18);
      this.indS = new Spring(0, 110, 18);
      this.browLag = new Spring(0, 300, 21); // brows trail the eyes by a frame or two and settle after them
      this._springs = [
        this.cx, this.cy, this.scale, this.eyeH, this.eyeW, this.gap, this.smile, this.lookX, this.lookY,
        this.glanceX, this.glanceY, this.bounce, this.sleepDim, this.lean, this.night, this.indL, this.indS, this.browLag,
      ];
      this._applyFeel("idle");

      this._resize();
      window.addEventListener("resize", () => this._resize());
      this._boundTick = this._tick.bind(this);
      this._paused = false;
      this._stoppedAt = 0;
      this._raf = requestAnimationFrame(this._boundTick);
      // Do not burn frames while the page is hidden.
      document.addEventListener("visibilitychange", () => {
        this._hidden = !!document.hidden;
        this._syncRun();
      });
    }

    _syncRun() {
      if (this._paused || this._hidden) {
        if (this._raf) {
          cancelAnimationFrame(this._raf);
          this._raf = 0;
          this._stoppedAt = performance.now();
        }
      } else if (!this._raf) {
        const now = performance.now();
        this.lastFrame = now;
        // Nobody saw the end of a clip that was cut off by a view opening; do not finish it now.
        for (const track of [this.face, this.body]) {
          if (track.clip && now - track.playedAt > (track.clip.dur * 1000) / this.tune.speed) track.clear();
        }
        // Back after a while: be in place already and open the eyes, instead of sliding in from wherever they were.
        if (now - this._stoppedAt > 700) this._land = 1;
        this._raf = requestAnimationFrame(this._boundTick);
      }
    }

    setPaused(paused) {
      const next = !!paused;
      if (this._paused === next) return;
      this._paused = next;
      this._syncRun();
    }

    _resize() {
      // Echow Show 5 Mali-T720: lock to 1:1 pixels for a steady 60 fps.
      const w = this.w || W;
      const h = this.h || H;
      this.dpr = 1;
      this.canvas.width = w;
      this.canvas.height = h;
      this.canvas.style.width = w + "px";
      this.canvas.style.height = h + "px";
      this.ctx.setTransform(1, 0, 0, 1, 0, 0);
    }

    _targetCenter(compact, mini) {
      if (this.portrait) {
        if (compact) return mini ? { x: 62, y: 910 } : { x: 240, y: 280 };
        return { x: 240, y: 640 };
      }
      if (compact) return mini ? { x: 62, y: 434 } : { x: 180, y: 232 };
      return { x: 700, y: 232 }; // right of the clock
    }

    _targetScale(compact, mini) {
      if (this.portrait) {
        if (compact) return mini ? 0.34 : 0.85;
        return this.tune.size * 1.1;
      }
      return compact && mini ? 0.36 : this.tune.size * 1.12; // the same size wherever they are
    }

    setViewport(w, h, portrait) {
      const nw = Number(w) || W;
      const nh = Number(h) || H;
      const np = !!portrait;
      const changed = nw !== this.w || nh !== this.h || np !== this.portrait;
      this.w = nw;
      this.h = nh;
      this.portrait = np;
      if (changed) {
        this._resize();
        const pos = this._targetCenter(this.compactTarget > 0.5, this._mini);
        this.cx.snap(pos.x);
        this.cy.snap(pos.y);
        this.scale.snap(this._targetScale(this.compactTarget > 0.5, this._mini));
      }
    }


    // ------------------------------------------------------------- public API
    setState(name) {
      if (!STATES.includes(name)) name = "idle";
      if (name === this.state) return;
      const from = this.state;
      const since = this.time - this.stateSince;
      this.prevState = from;
      this.state = name;
      this.stateSince = this.time;
      if (from === "speaking") this._speech = null;
      if (name !== "idle") this.face.release(this.time); // a daydream ends when there is work to do
      if (name === "idle") {
        this._idleSince = this.time;
        this._nextEventAt = this.time + rand(28, 55) / Math.max(0.3, this.tune.energy);
        if (from === "sleeping") this._act("wake");
        else if (from === "speaking") this._act("atEase"); // the answer has landed: a small dip of the lids
      } else if (name === "listening") {
        this._act("ready");
      } else if (name === "thinking") {
        this._act("nod", 0.55); // "got it"
        this._thought = null;
        this._nextWeigh = this.time + rand(2.6, 3.8);
      } else if (name === "speaking") {
        this._phraseOpen = false;
        if (from === "thinking") { // "ah, here it is"
          if (since > 1.8) this._act("aha");
          else this._act("hop", 0.6);
        }
      } else if (name === "sleeping") {
        this.particles = [];
        this.heartTimer = 0;
        this.body.release(this.time);
      } else if (name === "happy") {
        this._burstHearts(5);
      }
    }

    // Play an expression. `duration` (ms) stretches how long it is held, never how fast it moves.
    emote(name, duration = 1700) {
      if (!EMOTES.includes(name)) return;
      this.face.play(buildClip(name, duration / 1000), this.time);
    }

    // Play a small gesture over whatever the face is doing.
    _act(name, amp, seconds) {
      this.body.play(buildClip(name, seconds), this.time, amp);
    }

    // compact = eyes leave the centre; mini = they shrink into the bottom-left corner (a full-screen view is open).
    setCompact(compact, mini) {
      this.compactTarget = compact ? 1 : 0;
      this._mini = !!(compact && mini);
    }

    // Recolour the rig from a theme.js palette. 
    setTheme(p) {
      if (!p) return;
      ACCENT = p.accent;
      PEACH = p.alt;
      ACCENT_RGB = p.accentRgb;
      PEACH_RGB = p.altRgb;
      WHISPER = { top: p.whisper.top, mid: p.whisper.mid, bot: p.whisper.bot, rgb: p.whisper.mid ? hexTriple(p.whisper.mid) : WHISPER.rgb };
    }

    setWhisper(enabled) {
      this.whisperMode = !!enabled;
    }

    setAudioLevel(level) {
      const prev = this.audio;
      const next = clamp(Number(level) || 0, 0, 1);
      if (this.state === "listening" && prev < 0.15 && next > 0.35 && this.time - this._lastOnset > 1.5) {
        // Speech onset from silence: the eyes open a touch (at most once per phrase, and not on top of the perk).
        this._lastOnset = this.time;
        if (!this.body.clip) this._act("hear");
      }
      this.audio = next;
      this.lastAudioAt = performance.now();
    }

    setGaze(nx, ny) {
      this.gazeTarget.x = clamp(nx, -1, 1);
      this.gazeTarget.y = clamp(ny, -1, 1);
    }

    // Look toward the card (right of the compact eyes), hold, and come back with a blink.
    _glanceToCard() {
      if (this.time - this._glanceAt < 0.4) return;
      this._glanceAt = this.time - 0.3; // no journey to look ahead of
      this._glanceTravel = { x: 0, y: 0 };
      this._glanceDone = false;
    }

    // Convenience: set a long-lived mood by name (a state, or an emote held for `ms`).
    setMood(name, ms) {
      if (STATES.includes(name)) {
        this.setState(name);
      } else if (EMOTES.includes(name)) {
        this.emote(name, ms || 2400);
      }
    }

    gesture(name) {
      const n = String(name || "").toLowerCase();
      if (n === "nod" || n === "shake" || n === "bow") {
        this._act(n);
      } else if (n === "ask") {
        this._act("tilt", (Math.random() < 0.5 ? -1 : 1) * 0.06, 1.5); // head on one side, waiting for the answer
      } else if (n === "skeptical") {
        this.emote("skeptical", 1200);
      } else if (n === "impressed") {
        this.emote("excited", 1700);
      } else if (n === "startled") {
        this.emote("surprised", 1100);
      }
    }

    reactToCard(type, data) {
      const t = String(type || "").toLowerCase();
      const d = data || {};
      if (t !== "music" && t !== "timer" && t !== "timer_fired" && t !== "timer_alert") {
        this.musicPlaying = false;
      }
      if (this.compactTarget > 0.5) this._glanceToCard();
      if (t === "sports" || t === "sport") {
        const scoring = !!(
          d.scoring_play ||
          d.touchdown ||
          (d.drive && (d.drive.scoring_play || d.drive.touchdown))
        );
        if (scoring) this.emote("excited", 2000);
      } else if (t === "timer_fired" || t === "timer_alert") {
        this.emote("alert", 1900);
      } else if (t === "music") {
        this.musicPlaying = !!(d.playing && !d.paused);
      } else if (t === "error") {
        this.gesture("shake");
        this.emote("apologetic", 1700);
      } else if (t === "cancelled") {
        this.gesture("nod"); // "all right": being told to stop is not something to frown at
      } else if (t === "lists" && (d.checked || d.completed)) {
        this.gesture("nod");
      } else if (t === "close" || t === "idle") {
        this.musicPlaying = false;
      }
    }

    // ------------------------------------------------- tuning, speech rhythm, idle director
    setTune(p) {
      if (!p) return;
      const t = this.tune;
      const num = (v, lo, hi, d) => (Number.isFinite(Number(v)) ? clamp(Number(v), lo, hi) : d);
      if (p.size != null) t.size = num(p.size, 0.6, 1.6, 1);
      if (p.energy != null) t.energy = num(p.energy, 0, 1.6, 1);
      if (p.speed != null) t.speed = num(p.speed, 0.5, 1.6, 1);
      if (p.glow != null) t.glow = num(p.glow, 0.5, 1.5, 1);
      if (p.indicator != null) t.indicator = !!p.indicator;
    }

    getTune() {
      return Object.assign({}, this.tune);
    }

    _applyFeel(name) {
      const f = FEEL[name] || FEEL.idle;
      for (const spring of [this.eyeH, this.eyeW, this.gap, this.lean]) {
        spring.k = f[0];
        spring.d = 2 * f[1] * Math.sqrt(f[0]);
      }
      this._feelName = name;
    }

    // Queue the rhythm of a sentence: one pulse per syllable, longer gaps at commas and full stops. Used when there is
    // no real audio level to follow, so the eyes move with the words rather than a fixed wobble.
    feedSpeech(text) {
      const words = String(text || "").replace(/\s+/g, " ").trim().split(" ").filter(Boolean);
      if (!words.length) return;
      const now = performance.now();
      if (!this._speech || this._speech.end < now) this._speech = { segs: [], end: now + 120 };
      const sp = this._speech;
      let seed = 0;
      for (let i = 0; i < text.length; i++) seed = (seed * 31 + text.charCodeAt(i)) >>> 0;
      const rnd = () => {
        seed = (seed * 1664525 + 1013904223) >>> 0;
        return seed / 4294967296;
      };
      let t = sp.end;
      for (const w of words) {
        const core = w.replace(/[^A-Za-z0-9']/g, "");
        const syl = Math.max(1, Math.round(core.length / 3.2));
        const wordMs = Math.max(150, (core.length / 15.5) * 1000 * 1.05 + 40);
        const per = wordMs / syl;
        for (let i = 0; i < syl; i++) {
          const stress = i === 0 ? 1 : 0.7;
          const small = core.length <= 2 ? 0.6 : 1;
          sp.segs.push({ t: t + i * per, d: per * 0.92, a: (0.5 + 0.5 * rnd()) * stress * small });
        }
        t += wordMs;
        if (/[,;:]$/.test(w)) t += 230;
        else if (/[.!?]$/.test(w)) t += 430;
      }
      sp.end = t;
    }

    cancelSpeech() {
      this._speech = null;
    }

    _speechLevel(now) {
      const sp = this._speech;
      if (!sp) return 0;
      while (sp.segs.length && now > sp.segs[0].t + sp.segs[0].d) sp.segs.shift();
      if (!sp.segs.length) {
        if (now > sp.end) this._speech = null;
        return 0;
      }
      const s = sp.segs[0];
      if (now < s.t) return 0;
      const k = clamp((now - s.t) / s.d, 0, 1);
      const u = k < 0.3 ? k / 0.3 : 1 - (k - 0.3) / 0.7; // quick attack, slower release
      return s.a * u * u * (3 - 2 * u);
    }

    // The only unprompted behaviour in idle: one gentle event every 28 to 55 seconds by day, 45 to 90 at night,
    // never the same one twice in a row. Darts, crouched side-eyes and snaps at nothing are left out: in a dark
    // bedroom they read as creepy, not as character.
    _idleEvent() {
      const en = Math.max(0.3, this.tune.energy);
      const night = this.night.value > 0.5;
      this._nextEventAt = this.time + (night ? rand(45, 90) : rand(28, 55)) / en;
      const pool = night
        ? [["sleepy", 0, 3], ["yawn", 0, 1], ["settle", 0, 3], ["atEase", 0, 1]]
        : [
          ["curious", 1700, 3], ["ponder", 2300, 2], ["tilt", 1900, 2], ["daydream", 3600, 1], ["settle", 0, 2],
          ["stretch", 0, 1], ["dryCheck", 2800, 2], ["happy", 1300, 1], ["sway", 0, 3], ["wonder", 0, 3],
        ];
      const fresh = pool.filter((p) => !this._recentEvents.includes(p[0]));
      const options = fresh.filter((p) => p[0] !== "dryCheck" || this.time - this._idleSince > 90);
      const from = options.length ? options : fresh.length ? fresh : pool;
      let r = Math.random() * from.reduce((sum, p) => sum + p[2], 0);
      const pick = from.find((p) => (r -= p[2]) <= 0) || from[0];
      this._recentEvents.push(pick[0]);
      if (this._recentEvents.length > 3) this._recentEvents.shift();
      if (EMOTES.includes(pick[0])) this.emote(pick[0], pick[1]);
      else this._act(pick[0], pick[0] === "tilt" ? (Math.random() < 0.5 ? -1 : 1) * rand(0.07, 0.1) : 1, pick[1] / 1000);
    }

    // Under the eyes: a line that stretches with your voice (listening) or bars that pulse with Torva's (speaking).
    _drawVoice(cx, cy, scale) {
      const L = this.indL.value;
      const S = this.indS.value;
      // In the corner (a view is open) the eyes are too small for this; the screen-edge light bar carries the cue.
      if (this._mini || (L < 0.02 && S < 0.02)) return;
      const ctx = this.ctx;
      const y = cy + (EYE_H * 0.5 * this.eyeH.value + 46) * scale;
      const col = this.whisperMode ? WHISPER.mid : ACCENT;
      ctx.save();
      ctx.lineCap = "round";
      if (L >= 0.02) {
        const lvl = this.audioSmooth;
        const half = (70 + lvl * 170) * scale;
        const a = clamp(L, 0, 1) * (0.34 + 0.6 * lvl);
        ctx.beginPath();
        ctx.moveTo(cx - half, y);
        ctx.lineTo(cx + half, y);
        ctx.strokeStyle = colorWithAlpha(col, a * 0.2);
        ctx.lineWidth = 15 * scale;
        ctx.stroke();
        ctx.strokeStyle = colorWithAlpha(col, a);
        ctx.lineWidth = 5 * scale;
        ctx.stroke();
      }
      if (S >= 0.02) {
        const n = 7;
        const step = 18 * scale;
        const lvl = this._speakEnv;
        const warm = this.whisperMode ? col : lerpHex(ACCENT, PEACH, 0.78);
        ctx.strokeStyle = colorWithAlpha(warm, clamp(S, 0, 1) * (0.5 + 0.45 * lvl));
        ctx.lineWidth = 6 * scale;
        for (let i = 0; i < n; i++) {
          const c = i - (n - 1) / 2;
          const bell = 1 - (0.5 * Math.abs(c)) / ((n - 1) / 2);
          const wave = 0.55 + 0.45 * Math.sin(this.time * 9 + i * 1.3);
          const bh = (3 + lvl * 34 * bell * wave) * scale;
          const x = cx + c * step;
          ctx.beginPath();
          ctx.moveTo(x, y - bh / 2);
          ctx.lineTo(x, y + bh / 2);
          ctx.stroke();
        }
      }
      ctx.restore();
    }

    // --------------------------------------------------------------- particles
    _addMote(mote) {
      this.particles.push(Object.assign({ life: 0 }, mote));
      if (this.particles.length > 48) this.particles.splice(0, this.particles.length - 48);
    }

    // Hearts rise from above the eyes and fan out as they go.
    _heart() {
      const s = this.scale.value;
      const fan = rand(-1, 1);
      this._addMote({
        kind: "heart",
        color: Math.random() < 0.38 ? ACCENT : PEACH,
        x: this.cx.value + fan * 78 * s,
        y: this.cy.value - rand(34, 52) * s,
        vx: fan * 13,
        vy: rand(-40, -26),
        size: rand(5.5, 9.5),
        maxLife: rand(1.4, 2.1),
        alpha: rand(0.65, 0.95),
      });
    }

    _burstHearts(count) {
      for (let i = 0; i < count; i++) this._heart();
    }

    // Sparkles at the outer corner of each eye, thrown outwards.
    _spark(count) {
      const s = this.scale.value;
      for (let i = 0; i < count; i++) {
        const side = count === 1 || i % 2 ? 1 : -1;
        this._addMote({
          kind: "sparkle",
          color: PEACH,
          x: this.cx.value + side * rand(116, 130) * s,
          y: this.cy.value - rand(40, 66) * s,
          vx: side * rand(10, 26),
          vy: rand(-26, -10),
          size: rand(6, 9.5),
          maxLife: rand(0.55, 0.85),
          alpha: 0.95,
        });
      }
    }

    _updateParticles(dt) {
      const clip = this.face.clip;
      const every = this.state === "happy" ? 0.34 : clip ? clip.motes : 0;
      if (every && (!clip || this.time - this.face.start < clip.dur - 0.6)) {
        this.heartTimer -= dt;
        if (this.heartTimer <= 0) {
          this.heartTimer = every;
          this._heart();
        }
      } else {
        this.heartTimer = 0.5;
      }
      const list = this.particles;
      for (let i = list.length - 1; i >= 0; i--) {
        const p = list[i];
        p.life += dt;
        p.x += (p.vx + Math.sin(p.life * 3.4 + p.size) * 9) * dt;
        p.y += p.vy * dt;
        p.vy *= Math.pow(0.6, dt);
        if (p.life >= p.maxLife || p.y < -28) list.splice(i, 1);
      }
    }

    // ------------------------------------------------------------------ blinks
    // A blink always finishes: whatever happens next, the lids come back up at their own pace.
    // One blink at a time, never over an expression or a move that uses the lids, and never two close together:
    // the timer, a gaze shift, a thought and the end of a phrase all come through here.
    _blinkNow(slow, count, force) {
      const t = this.time;
      if (this._blink) return false;
      const gesture = this.body.clip;
      const busy =
        this.face.clip ||
        (gesture && gesture.lids) ||
        this.state === "sleeping" ||
        (this.state === "listening" && this.audioSmooth > 0.2);
      if (busy && !force) return false;
      const last = Math.max(this._lastBlinkEnd, this._lastLidEnd);
      const minGap = force ? 0.6 : (BLINK_MIN_GAP[this.state] || BLINK_MIN_GAP.idle);
      if (t - last < minGap) return false;
      const s = slow || 1;
      const c = count || 1;
      this._blink = { start: t, slow: s, count: c };
      const end = t + (c * BLINK_LEN + (c - 1) * BLINK_GAP) * s + BLINK_LAG;
      const range = BLINK_RATE[this.state] || BLINK_RATE.idle;
      this._nextBlink = end + rand(range[0], range[1]) * (1 + 0.35 * this.night.value) + (c > 1 ? 1.0 : 0);
      return true;
    }

    _lidAt(t) {
      const b = this._blink;
      if (!b || t < b.start) return 0;
      const step = (BLINK_LEN + BLINK_GAP) * b.slow;
      const local = t - b.start;
      const i = Math.floor(local / step);
      if (i >= b.count) return 0;
      const u = (local - i * step) / b.slow;
      return u >= BLINK_LEN ? 0 : readCurve(BLINK, u);
    }

    _updateBlink(night) {
      const t = this.time;
      // An expression brings its own blinks; a random one in the middle of it would step on the acting.
      const gesture = this.body.clip;
      const busy = this.face.clip || (gesture && gesture.lids) || this.state === "sleeping" || (this.state === "listening" && this.audioSmooth > 0.2);
      if (this._blink) {
        const b = this._blink;
        const end = b.start + (b.count * BLINK_LEN + (b.count - 1) * BLINK_GAP) * b.slow + BLINK_LAG;
        if (t >= end) {
          this._lastBlinkEnd = t;
          this._blink = null;
        }
      } else if (busy) {
        this._lastLidEnd = t;
        this._nextBlink = Math.max(this._nextBlink, t + (BLINK_MIN_GAP[this.state] || BLINK_MIN_GAP.idle));
      } else if (t >= this._nextBlink) {
        const double = this.state !== "thinking" && this.state !== "listening" && night < 0.25 && Math.random() < 0.04;
        this._blinkNow(1 + 0.3 * night, double ? 2 : 1);
      }
      this.blinkL = this._lidAt(t);
      this.blinkR = this.blinkL;
    }

    // Eyes that think move in fixations: look somewhere, rest there a while, move on, often behind a blink.
    _think() {
      const t = this.time;
      const th = this._thought;
      if (th && t < th.until) return th;
      const first = !th;
      const side = first ? (Math.random() < 0.5 ? -1 : 1) : -Math.sign(th.x || 1) * (Math.random() < 0.6 ? 1 : -1);
      const next = {
        x: first ? 0.12 * side : side * rand(0.55, 0.95),
        y: first ? 0.1 : -rand(0.5, 1.0),
        until: t + (first ? 0.36 : rand(0.8, 2.0)),
      };
      // Now and then only a small shift, as if checking a detail of the same thought.
      if (!first && th.y < -0.4 && Math.random() < 0.28) {
        next.x = th.x * rand(0.45, 0.75);
        next.y = -rand(0.2, 0.45);
        next.until = t + rand(0.5, 0.9);
      }
      if (!first && Math.abs(next.x - th.x) > 0.9 && Math.random() < 0.55) this._blinkNow();
      this._thought = next;
      return next;
    }

    // ------------------------------------------------------------------ motion
    _updateMotion(dt) {
      const now = performance.now();
      const t = this.time;
      const st = this.state;

      this.face.update(t, dt, this);
      this.body.update(t, dt, this);
      const pose = this.pose;
      for (const key of CHANNELS) pose[key] = this.face.pose[key] + this.body.pose[key];

      // Night: a dimmed stage makes Torva drowsy. Sampled twice a second; the night spring does the easing.
      if (now >= this._nextNightCheck) {
        this._nextNightCheck = now + 500;
        if (!this._dimEl) this._dimEl = document.getElementById("dim-overlay");
        if (!this._stageEl) this._stageEl = document.getElementById("stage");
        let dim = this._dimEl ? parseFloat(this._dimEl.style.opacity) : 0;
        if (!(dim > 0)) dim = 0;
        const nightIdle = !!this._stageEl && this._stageEl.classList.contains("night-idle");
        this.nightTarget = nightIdle ? 1 : clamp((dim - 0.22) / 0.4, 0, 1);
      }
      const night = this.night.value;

      // Moving across the screen: the gaze goes first, the eyes follow it, then they turn to what is there.
      const compact = this.compactTarget > 0.5;
      const center = this._targetCenter(compact, this._mini);
      if (compact !== this._wasCompact) {
        this._wasCompact = compact;
        const dx = center.x - this.cx.value;
        const dy = center.y - this.cy.value;
        const far = Math.hypot(dx, dy);
        this._glanceTravel = far > 40 ? { x: dx / far, y: dy / far } : { x: 0, y: 0 };
        this._glanceAt = t;
        this._glanceDone = false;
        if (far > 40) this._blinkNow(1, 1, true);
      }
      this.cx.set(center.x);
      this.cy.set(center.y);
      this.scale.set(this._targetScale(compact, this._mini));

      const g = t - this._glanceAt;
      let glanceX = 0;
      let glanceY = 0;
      if (g < 0.3) {
        glanceX = this._glanceTravel.x * 1.2;
        glanceY = this._glanceTravel.y;
      } else if (compact && g < 1.35) {
        glanceX = this.portrait ? (this._mini ? 0.7 : 0) : 0.6;
        glanceY = this.portrait ? (this._mini ? -0.8 : 0.75) : this._mini ? -0.6 : 0.1;
      } else if (!this._glanceDone && g < 2) {
        this._glanceDone = true;
        if (compact) this._blinkNow();
        else if (this._glanceTravel.x || this._glanceTravel.y) {
          if (!this.body.clip) this._act("hop", 0.5); // touch down
        }
      }
      this.glanceX.set(glanceX);
      this.glanceY.set(glanceY);

      let h = 1;
      let w = 1;
      let gap = 1;
      let smile = 0;
      let sleepDim = 0;
      let lookX = 0;
      let lookY = 0;
      let lean = 0;
      let lookK = 100;
      // One breath moves everything: he rises a little after he swells, in quicker than out.
      const breath = Math.sin(this.breathPhase + 0.4 * Math.sin(this.breathPhase));
      let bounce = -1.5 * Math.sin(this.breathPhase - 0.5 + 0.4 * Math.sin(this.breathPhase - 0.5)) * (1 - 0.5 * night);
      let asleep = false;

      // Slow, always-on micro drift so the gaze is never frozen (two incommensurate sines per axis).
      const driftX = 0.09 * Math.sin(t * 0.61) + 0.05 * Math.sin(t * 1.93 + 1.1);
      const driftY = 0.05 * Math.sin(t * 0.87 + 2.0) + 0.03 * Math.sin(t * 2.3);

      // Idle saccades: small shifts of attention, and now and then a longer look into a corner of the room.
      if (st === "idle" && t > this._nextSaccade && !this.face.clip) {
        const en = this.tune.energy;
        const corner = Math.random() < 0.12 && !compact;
        const reach = corner ? [rand(0.65, 0.9), rand(0.3, 0.6)] : [rand(0.05, 0.4), rand(0, 0.24)];
        this._nextSaccade = t + (corner ? rand(1.1, 1.8) : Math.random() < 0.35 ? rand(0.7, 1.8) : rand(3.2, 7.5)) / Math.max(0.4, en);
        const next = {
          x: (Math.random() < 0.5 ? -1 : 1) * reach[0] * en,
          y: (Math.random() < 0.5 ? -1 : 1) * reach[1] * en,
        };
        // Bigger gaze shifts are often accompanied by a blink, as in people.
        const shift = Math.abs(next.x - this.saccade.x);
        if (shift > 0.75 || (shift > 0.4 && Math.random() < 0.35)) this._blinkNow();
        this.saccade = next;
      }
      const gx = clamp(this.gaze.x * 0.58 + this.saccade.x, -1, 1);
      const gy = clamp(this.gaze.y * 0.48 + this.saccade.y, -1, 1);

      if (st === "idle") {
        // Calm and low-energy: slow breathing. Anything livelier comes from the director.
        const e = this.tune.energy;
        lookK = 260;
        h = 1.0 + breath * 0.008 - 0.03 * night;
        // An expression has its own gaze; let it lead.
        const own = this.face.clip ? 0.35 : 1;
        lookX = (gx + driftX * e) * own;
        lookY = (gy * 0.7 + driftY * e) * own;
        if (!compact && !this.face.clip && !this.body.clip && e > 0 && t >= this._nextEventAt && t - this._idleSince > 7) {
          this._idleEvent();
        }
      } else if (st === "listening") {
        // Attentive: eyes wide and tall, bright and still. The mic level swells them so you can see you are heard.
        const lvl = this.audioSmooth;
        lookK = 200;
        h = 1.03 + lvl * 0.10 + Math.sin(t * 3.2) * 0.004 - 0.01 * night;
        w = 1.06 + lvl * 0.02;
        gap = 1.06;
        lookX = gx * 0.16 + driftX * 0.1;
        lookY = -0.06 + gy * 0.12 + driftY * 0.1;
        lean = 1;
        bounce = -lvl * 1.2;
        if (lvl > 0.12) this._heardAt = t;
        if (t - Math.max(this._heardAt, this.stateSince) > 2.6 && !this.body.clip) {
          this._heardAt = t + 4;
          this._act("goon");
        }
      } else if (st === "thinking") {
        const th = this._think();
        lookK = 300;
        lookX = th.x + driftX * 0.6;
        lookY = th.y + driftY * 0.6;
        h = 0.985 + 0.012 * Math.sin(t * 1.3) - 0.03 * night;
        if (t >= this._nextWeigh && !this.body.clip) {
          this._nextWeigh = t + rand(5, 8);
          this._act("weigh", 1, rand(1.5, 2.1));
        }
      } else if (st === "speaking") {
        // Real audio level when the rig is being fed one; otherwise the rhythm of the words being said.
        const real = now - this.lastAudioAt < 220 && this.audioSmooth > 0.05 ? this.audioSmooth : -1;
        const target = real >= 0 ? real : this._speech ? this._speechLevel(now) : 0.16 + 0.24 * Math.max(0, Math.sin(t * 13)) * (0.6 + 0.4 * Math.sin(t * 1.9));
        this._speakEnv += (target - this._speakEnv) * (1 - Math.exp(-dt * (target > this._speakEnv ? 22 : 9)));
        const lvl = this._speakEnv;
        lookK = 140;
        h = 1.0 + lvl * 0.17 - 0.03 * night;
        w = 1.05 - lvl * 0.07;
        lookX = 0.05 * Math.sin(t * 0.9) + gx * 0.16 + driftX * 0.5;
        lookY = 0.02 * Math.cos(t * 0.8) + gy * 0.12 + driftY * 0.5;
        bounce = -lvl * 3;
        // Phrases: a small emphasis nod as one starts after a pause, sometimes a blink as one ends.
        if (lvl > 0.35 && !this._phraseOpen) {
          this._phraseOpen = true;
          if (t >= this._nextSpeakNod && !this.body.clip) {
            this._nextSpeakNod = t + 1.6;
            this._act("nod", rand(0.3, 0.5));
          }
        } else if (lvl < 0.07 && this._phraseOpen) {
          this._phraseOpen = false;
          if (Math.random() < 0.45) this._blinkNow();
        }
      } else if (st === "sleeping") {
        const sa = t - this.stateSince;
        asleep = sa > 1.15 && !this.face.clip;
        if (!asleep) {
          // Nodding off: the lids sink, are pulled up once more, and lose. (Asleep but spoken to: half awake.)
          h = this.face.clip ? 0.9 : sa < 0.5 ? 0.45 : 0.86;
          lookY = 0.5;
          bounce = sa < 0.5 ? 5 : 1;
        } else {
          const br = Math.sin(this.breathPhase);
          h = 0.056 + 0.010 * br;
          w = 0.74 + 0.02 * br;
          sleepDim = 1;
          bounce = 4 + 1.5 * br;
        }
      } else if (st === "happy") {
        smile = 1;
        w = 1.06;
        bounce = Math.sin(t * 6.0) * 3.2;
        lookK = 150;
      }

      this._updateBlink(night);

      if (st !== this._feelName) this._applyFeel(st);
      this.eyeH.set(h);
      this.eyeW.set(w);
      this.gap.set(gap);
      this.smile.set(smile);
      this.sleepDim.set(sleepDim);
      this._lookK += (lookK - this._lookK) * Math.min(1, dt * 7);
      this.lookX.k = this.lookY.k = this._lookK;
      this.lookX.d = this.lookY.d = 1.85 * Math.sqrt(this._lookK);
      this.lookX.set(compact && !this.portrait ? lookX * 0.6 : lookX); // the words start right beside him
      this.lookY.set(lookY);
      this.lean.set(lean);
      this.night.set(this.nightTarget);
      this.indL.set(st === "listening" && this.tune.indicator ? 1 : 0);
      this.indS.set(st === "speaking" && this.tune.indicator ? 1 : 0);
      this.bounce.set(bounce);
      this.browLag.set(this.bounce.value + pose.y);

      // Breathing: slow, very slight scale. Deeper and slower while asleep.
      this.breathPhase += dt * (asleep ? 0.85 : 1.5);
      const ampT = asleep ? 0.02 : night > 0.5 ? 0.016 : 0.011;
      this.breathAmp += (ampT - this.breathAmp) * Math.min(1, dt * 1.5);

      const sp = this._springs;
      if (this._land) {
        this._land = 0;
        for (const spring of sp) spring.snap(spring.target);
        this._glanceAt = t - 10;
        if (st !== "sleeping") this._blink = { start: t - 0.105 * 1.5, slow: 1.5, count: 1 }; // shut at the 90 % rest, about to open
      }
      // Fixed sub-steps keep the springs stable and identical at any frame rate (the Echo dips below 60 fps).
      const steps = Math.max(1, Math.ceil(dt / (1 / 120)));
      const sdt = dt / steps;
      for (let s = 0; s < steps; s++) {
        for (let i = 0; i < sp.length; i++) sp[i].update(sdt);
      }
      this.audioSmooth += (this.audio - this.audioSmooth) * (1 - Math.exp(-dt * 12));
      if (now - this.lastAudioAt > 400) this.audio *= 0.92;

      // Sleeping and deep-night idle need no more than 30 fps, except while something is moving.
      const still = !this.face.clip && !this.body.clip && !this._blink;
      this._lowRate = still && ((asleep && this.sleepDim.value > 0.98) || (st === "idle" && night > 0.9));
    }

    // ----------------------------------------------------------------- drawing
    _drawBackground() {
      // Pure-black stage under a transparent canvas — no gradients or vignette.
      this.ctx.clearRect(0, 0, this.w || W, this.h || H);
    }

    _drawHeart(x, y, s) {
      const ctx = this.ctx;
      ctx.beginPath();
      ctx.moveTo(x, y + s * 0.9);
      ctx.bezierCurveTo(x - s * 1.5, y - s * 0.1, x - s * 0.8, y - s * 1.2, x, y - s * 0.35);
      ctx.bezierCurveTo(x + s * 0.8, y - s * 1.2, x + s * 1.5, y - s * 0.1, x, y + s * 0.9);
      ctx.closePath();
      ctx.fill();
    }

    _drawSparkle(x, y, s) {
      const ctx = this.ctx;
      ctx.beginPath();
      for (let i = 0; i < 8; i++) {
        const a = (Math.PI * i) / 4 - Math.PI / 2;
        const r = i % 2 === 0 ? s : s * 0.34;
        const px = x + Math.cos(a) * r;
        const py = y + Math.sin(a) * r;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.closePath();
      ctx.fill();
    }

    _drawParticles() {
      const ctx = this.ctx;
      for (const p of this.particles) {
        // Grow in with a little overshoot, drift, and fade out over the second half.
        const grow = p.life < 0.18 ? 1.12 * smooth(p.life / 0.18) : 1 + 0.12 * (1 - smooth((p.life - 0.18) / 0.16));
        ctx.globalAlpha = smooth(p.life / 0.12) * smooth((p.maxLife - p.life) / (p.maxLife * 0.55));
        ctx.fillStyle = colorWithAlpha(p.color, p.alpha);
        if (p.kind === "sparkle") this._drawSparkle(p.x, p.y, p.size * grow);
        else this._drawHeart(p.x, p.y, p.size * grow);
      }
      ctx.globalAlpha = 1;
    }

    // Z glyphs only: the sleeping eyes themselves are the normal eye shapes collapsed to slim bars.
    _drawSleeping(cx, cy, scale) {
      const k = clamp((this.sleepDim.value - 0.5) * 2, 0, 1);
      if (k <= 0.01) return;
      const ctx = this.ctx;
      const separation = (EYE_W + EYE_GAP) * this.gap.value * scale;
      const rightX = cx + separation * 0.5;
      const baseY = cy - EYE_H * scale * 0.36;
      ctx.save();
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      for (let i = 0; i < 2; i++) {
        const big = i === 0;
        const t = (this.time * 0.16 + (big ? 0 : 0.48)) % 1;
        const x = rightX + (6 + t * 10) * scale;
        const y = baseY - t * 34 * scale;
        const alpha = Math.sin(Math.PI * clamp(t, 0, 1)) * (big ? 0.52 : 0.34) * k;
        ctx.font = `600 ${((big ? 17 : 12) * scale).toFixed(1)}px Figtree, sans-serif`;
        ctx.fillStyle = `rgba(${ACCENT_RGB}, ${alpha.toFixed(3)})`;
        ctx.fillText(big ? "Z" : "z", x, y);
      }
      ctx.restore();
    }

    _drawQuestionMark(scale) {
      const mark = this.pose.mark;
      if (mark < 0.02) return;
      const ctx = this.ctx;
      const x = ((EYE_W + EYE_GAP) * 0.5 + EYE_W * 0.5 + 20) * scale; // off the corner, clear of the brow
      const y = -(EYE_H * 0.5 + 30 - 10 * (1 - mark)) * scale + Math.sin(this.time * 2.4) * 3 * scale;
      ctx.globalAlpha = clamp(mark, 0, 1) * 0.9;
      ctx.font = `600 ${(30 * scale * mark).toFixed(1)}px Figtree, sans-serif`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = ACCENT;
      ctx.fillText("?", x, y);
      ctx.globalAlpha = 1;
    }

    _eyeColor(heart, sleep) {
      const awake = this.whisperMode ? WHISPER.mid : ACCENT;
      const key = `${awake}${PEACH}${heart.toFixed(2)}${sleep.toFixed(2)}`;
      if (key !== this._fillKey) {
        this._fillKey = key;
        // Halfway between the two colours is grey; a pale blush on the way keeps it alive.
        const mix = lerpHex(lerpHex(awake, PEACH, heart), PALE, 2.4 * heart * (1 - heart));
        this._fill = lerpHex(mix, SLEEP_BAR, sleep);
      }
      return this._fill;
    }

    // One eye as a single filled outline, in px at scale 1 around its own centre.
    _shapeEye(left) {
      const pose = this.pose;
      const side = left ? -1 : 1;
      const look = this.lookX.value + this.glanceX.value + pose.lookX;
      const smile = this.smile.value + pose.smile + (left ? 0 : pose.winkR);
      const s = clamp(smile, 0, 1);
      const lids = left ? this.blinkL : this.blinkR;
      const blink = pose.shut > 0.001 ? Math.max(lids, pose.shut) : lids; // below 0 is the small stretch after a blink
      const b = blink * (1 - s);
      const shut = clamp(b, 0, 1);
      const sleep = clamp(this.sleepDim.value, 0, 1);
      const heart = clamp(pose.heart, 0, 1);

      // Fast sideways travel smears the shape a little in the direction it moves.
      const smear = Math.min(0.1, Math.abs(this.cx.velocity) / 12000);
      const tall = (this.eyeH.value + pose.h + (left ? pose.hL : pose.hR)) * (1 - smear * 0.6) * (b < 0 ? 1 - b : 1);
      // A touch of foreshortening as the gaze swings: the eye on the far side narrows.
      const wide = (this.eyeW.value + pose.w) * (1 + smear) * (1 + side * clamp(look, -1.6, 1.6) * 0.05) * (1 + 0.02 * shut);
      const hw = (EYE_W * wide) / 2;
      const full = Math.max(LID_LINE, EYE_H * tall);

      // Upper and lower lids take their share, then a smile or a blink brings the two together.
      const lid = clamp(left ? pose.lidL : pose.lidR, 0, 0.8);
      const low = clamp(pose.low, 0, 0.5);
      let top = -full / 2 + lid * full;
      let bottom = full / 2 - low * full;
      top += (-SMILE_LINE / 2 - top) * s;
      bottom += (SMILE_LINE / 2 - bottom) * s;
      const meet = full * 0.08; // the upper lid does most of the travelling
      top += (meet - LID_LINE / 2 - top) * shut;
      bottom += (meet + LID_LINE / 2 - bottom) * shut;
      const tallNow = bottom - top;
      const limit = Math.min(hw, tallNow / 2);
      // A lid that cuts across the eye is flatter than the pill, but its corners stay soft.
      const rTop = Math.min(limit, EYE_RADIUS * (1 - 0.62 * smooth(lid / 0.3)));
      const rBottom = Math.min(limit, EYE_RADIUS * (1 - 0.55 * smooth(low / 0.14)));
      const pts = this._outline;
      pillOutline(pts, hw, top, bottom, rTop, rBottom);

      const arch = SMILE_ARCH * smile * s - SHUT_CURVE * Math.max(shut, sleep) * (1 - s);
      const thin = Math.max(s, shut, sleep); // a thin line keeps its thickness through the curve; a full eye just leans
      const slant = pose.lidA * side * (1 - thin);
      const mid = (top + bottom) / 2;
      for (let i = 0; i < pts.length; i += 2) {
        let x = pts[i];
        let y = pts[i + 1];
        const n = x / hw;
        if (slant) y += slant * x * ((bottom - y) / tallNow);
        if (arch) {
          const slope = (2 * arch * n) / hw;
          const len = Math.sqrt(1 + slope * slope);
          const off = y - mid;
          x -= (off * slope * thin) / len;
          y = mid + off * (1 + (1 / len - 1) * thin) + arch * (n * n - 0.47);
        }
        if (heart) {
          x += (HEART[i] * wide - x) * heart;
          y += (HEART[i + 1] * tall - y) * heart;
        }
        pts[i] = x;
        pts[i + 1] = y;
      }
      const dim = sleep * (1 - smooth((tall - 0.12) / 0.4)); // only a shut eye goes grey, an open one is always lit
      return { pts, look, heart, dim, smile: s, shut, full, lid, hw };
    }

    // Draws one eye and its brow. The canvas is already centred and tilted with the head.
    _drawEye(side, scale) {
      const ctx = this.ctx;
      const pose = this.pose;
      const left = side < 0;
      const eye = this._shapeEye(left);
      const musicBob =
        this.musicPlaying && this.state === "idle" && this.compactTarget > 0.5
          ? Math.sin(this.time * 4.2) * 1.4
          : 0;
      const x = side * (EYE_W + EYE_GAP) * this.gap.value * 0.5 * scale + (eye.look * LOOK_X + pose.x) * scale;
      const lookY = (this.lookY.value + this.glanceY.value + pose.lookY) * LOOK_Y * scale;
      const y = (this.bounce.value + pose.y) * scale + musicBob + lookY;

      const pts = eye.pts;
      ctx.beginPath();
      ctx.moveTo(x + pts[0] * scale, y + pts[1] * scale);
      for (let i = 2; i < pts.length; i += 2) ctx.lineTo(x + pts[i] * scale, y + pts[i + 1] * scale);
      ctx.closePath();
      ctx.fillStyle = this._eyeColor(eye.heart, eye.dim);
      ctx.fill();

      const show = clamp(left ? pose.browAL : pose.browAR, 0, 1);
      if (show < 0.01) return;
      // The brow sits above the lid it belongs to, rises out of it as it appears, and dips a little when the eye shuts.
      const edge = (eye.full / 2) * (1 - 0.5 * eye.smile) - eye.lid * eye.full * 0.7 - 9 * eye.shut;
      const lift = 15 + (left ? pose.browL : pose.browR) - 9 * (1 - show);
      const by = (this.browLag.value - edge - lift) * scale + lookY + musicBob;
      const bw = eye.hw * 0.68 * scale;
      ctx.save();
      ctx.translate(x, by);
      ctx.rotate(pose.browT * side);
      ctx.globalAlpha = show;
      ctx.strokeStyle = this._eyeColor(eye.heart, eye.dim);
      ctx.lineCap = "round";
      ctx.lineWidth = 6.5 * scale;
      ctx.beginPath();
      ctx.moveTo(-bw, 2 * scale);
      ctx.quadraticCurveTo(0, -7.5 * scale, bw, 2 * scale);
      ctx.stroke();
      ctx.restore();
    }

    _draw() {
      this._drawBackground();
      // Breathing + lean-in: a slight uniform scale about the eye centre.
      const breath = 1 + this.breathAmp * Math.sin(this.breathPhase);
      const lean = this.lean.value;
      const cx = this.cx.value;
      const cy = this.cy.value - lean * 4;
      const scale = this.scale.value * breath * (1 + lean * 0.045);

      // Both eyes, brows and the question mark turn together, as a head does.
      this.ctx.save();
      this.ctx.translate(cx, cy);
      this.ctx.rotate(this.pose.tilt);
      this._drawEye(-1, scale);
      this._drawEye(1, scale);
      this._drawQuestionMark(scale);
      this.ctx.restore();
      this._drawVoice(cx, cy, scale);
      this._drawSleeping(cx, cy, scale);
      this._drawParticles();
    }

    // Per-frame cost sampling for the profiler: startProfile() ... stopProfile() -> {n, median, p95} in ms.
    startProfile() {
      this._prof = [];
    }

    stopProfile() {
      const s = this._prof || [];
      this._prof = null;
      s.sort((a, b) => a - b);
      const n = s.length;
      return { n, median: n ? s[n >> 1] : 0, p95: n ? s[Math.min(n - 1, Math.floor(n * 0.95))] : 0 };
    }

    _tick(now) {
      this._raf = 0;
      if (this._paused || this._hidden) return;
      if (this._lowRate && now - this.lastFrame < 30) {
        this._raf = requestAnimationFrame(this._boundTick);
        return;
      }
      const t0 = this._prof ? performance.now() : 0;
      const dt = Math.min(0.05, Math.max(0.001, (now - this.lastFrame) / 1000)) * this.tune.speed;
      this.lastFrame = now;
      this.time += dt;

      const follow = 1 - Math.exp(-dt * 6);
      this.gaze.x += (this.gazeTarget.x - this.gaze.x) * follow;
      this.gaze.y += (this.gazeTarget.y - this.gaze.y) * follow;

      this._updateMotion(dt);
      this._updateParticles(dt);
      this._draw();
      if (this._prof) this._prof.push(performance.now() - t0);
      this._raf = requestAnimationFrame(this._boundTick);
    }
  }

  window.TorvaEyes = TorvaEyes;
  window.TorvaEyeStates = STATES;
  window.TorvaEyeEmotes = EMOTES;
})();
