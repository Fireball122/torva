// Plays every eye movement frame by frame on a stubbed canvas and fails when something jumps between two frames.
// Run: node scripts/eye_motion_check.mjs [path/to/eyes.js]
import { readFileSync } from "node:fs";
import vm from "node:vm";

const FILE = process.argv[2] || new URL("../ui-src/eyes.js", import.meta.url);
const FRAME = 1000 / 60;
// A jump is a frame that moves much further than the frames on both sides of it, in px of outline travel.
const MAX_JUMP = 9;
// Brows and marks may not appear or vanish at once.
const MAX_FADE = 0.45;

function load() {
  let seed = 7;
  const math = Object.create(Math);
  math.random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const frame = { eyes: [], strokes: [] };
  let clock = 0;
  let next = null;
  let path = [];
  let at = { x: 0, y: 0, a: 0, alpha: 1 };
  const stack = [];
  const put = (x, y) => {
    const c = Math.cos(at.a);
    const s = Math.sin(at.a);
    path.push(at.x + x * c - y * s, at.y + x * s + y * c);
  };
  const ctx = {
    save: () => stack.push({ ...at }),
    restore: () => { at = stack.pop(); },
    translate: (x, y) => { const p = path; path = []; put(x, y); [at.x, at.y] = path; path = p; },
    rotate: (a) => { at.a += a; },
    beginPath: () => { path = []; },
    moveTo: put,
    lineTo: put,
    quadraticCurveTo: (a, b, x, y) => put(x, y),
    bezierCurveTo: (a, b, c, d, x, y) => put(x, y),
    fill: () => { if (path.length > 60) frame.eyes.push(path); },
    stroke: () => frame.strokes.push({ alpha: at.alpha, left: path[0] < 700 }),
    set globalAlpha(v) { at.alpha = v; },
    get globalAlpha() { return at.alpha; },
  };
  for (const name of ["setTransform", "clearRect", "closePath", "fillText"]) ctx[name] = () => {};
  const document = { hidden: false, addEventListener() {}, getElementById: () => null };
  const window = { addEventListener() {} };
  const context = vm.createContext({
    window, document, Math: math, performance: { now: () => clock }, console,
    requestAnimationFrame: (fn) => { next = fn; return 1; },
    cancelAnimationFrame: () => { next = null; },
  });
  vm.runInContext(readFileSync(FILE, "utf8"), context);
  const rig = new window.TorvaEyes({ style: {}, getContext: () => ctx });
  const step = () => {
    clock += FRAME;
    frame.eyes = [];
    frame.strokes = [];
    const fn = next;
    next = null;
    fn(clock);
    const brow = (left) => Math.max(0, ...frame.strokes.filter((s) => s.left === left).map((s) => s.alpha));
    return { eyes: frame.eyes, brows: [brow(true), brow(false)] };
  };
  return { rig, step, emotes: window.TorvaEyeEmotes };
}

function travel(a, b) {
  if (a.length !== b.length) return 999; // an eye that is drawn another way than the frame before
  let far = 0;
  for (let e = 0; e < a.length; e++) {
    if (a[e].length !== b[e].length) return 999;
    for (let i = 0; i < a[e].length; i += 2) far = Math.max(far, Math.hypot(a[e][i] - b[e][i], a[e][i + 1] - b[e][i + 1]));
  }
  return far;
}

function check(name, script, ms) {
  const { rig, step } = load();
  for (let i = 0; i < 30; i++) step();
  const events = [...script];
  const moves = [];
  let fade = 0;
  let broken = 0;
  let before = step();
  for (let t = 0; t < ms; t += FRAME) {
    while (events.length && t >= events[0][0]) events.shift()[1](rig);
    const now = step();
    if (now.eyes.some((p) => p.some((v) => !Number.isFinite(v)))) broken++;
    moves.push(travel(before.eyes, now.eyes));
    fade = Math.max(fade, Math.abs(now.brows[0] - before.brows[0]), Math.abs(now.brows[1] - before.brows[1]));
    before = now;
  }
  let jump = 0;
  let when = 0;
  for (let i = 1; i < moves.length - 1; i++) {
    const d = moves[i] - Math.max(moves[i - 1], moves[i + 1]);
    if (d > jump) [jump, when] = [d, i * FRAME];
  }
  const ok = !broken && jump <= MAX_JUMP && fade <= MAX_FADE;
  const note = `jump ${jump.toFixed(1)} px at ${Math.round(when)} ms, fade ${fade.toFixed(2)}${broken ? `, ${broken} broken frames` : ""}`;
  if (!ok || process.env.VERBOSE) console.log(`${ok ? "ok  " : "FAIL"} ${name.padEnd(28)} ${note}`);
  return ok;
}

const { emotes } = load();
const results = [];
const run = (name, script, ms) => results.push(check(name, script, ms));
for (const name of emotes) run(name, [[0, (r) => r.emote(name, 1700)]], 4200);
for (const state of ["listening", "thinking", "speaking", "sleeping", "happy"]) {
  run(`${state} and back`, [[0, (r) => r.setState(state)], [4000, (r) => r.setState("idle")]], 7000);
}
for (const name of ["nod", "shake", "bow", "ask"]) run(name, [[0, (r) => r.gesture(name)]], 2500);
// Every expression cut off halfway through its attack and in its hold.
for (let i = 0; i < emotes.length; i++) {
  const other = emotes[(i + 5) % emotes.length];
  for (const at of [120, 700]) run(`${emotes[i]} cut at ${at}`, [[0, (r) => r.emote(emotes[i])], [at, (r) => r.emote(other)]], 3500);
  run(`${emotes[i]} then listening`, [[0, (r) => r.emote(emotes[i])], [600, (r) => r.setState("listening")]], 2500);
}
for (const at of [40, 80, 120]) {
  run(`listening ${at} ms into a blink`, [[0, (r) => r._blinkNow()], [at, (r) => r.setState("listening")]], 1500);
  run(`wink ${at} ms into a blink`, [[0, (r) => r._blinkNow()], [at, (r) => r.emote("wink")]], 1500);
}
run("a whole turn", [
  [0, (r) => r.setState("listening")], [900, (r) => r.setState("thinking")], [3400, (r) => r.setState("speaking")],
  [6000, (r) => r.setState("idle")],
], 8000);
run("a view opens and closes", [[0, (r) => r.setCompact(true, true)], [2500, (r) => r.setCompact(false, false)]], 5000);
run("two quiet minutes", [], 120000);

const bad = results.filter((ok) => !ok).length;
console.log(bad ? `eye motion: ${bad} of ${results.length} movements jump` : `eye motion: ${results.length} movements, no jumps`);
process.exit(bad ? 1 : 0);
