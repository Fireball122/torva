"""Faults found by the December audit in the conversation loop, alarms, touch controls and the model layer."""
import asyncio
import json
import time
import types

import httpx
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.aec import AecConfig, AecManager
from server.config import Settings
from server import llm as llm_mod
from server.llm import _ACTION_CLAIM_RE, LEAK_FALLBACK, NOT_DONE_REPLY, LLMBrain, SentenceAccumulator
from server.stt import WhisperSTT
from server.timers import TimerEntry, TimerManager
from server.tools import homelab
from server.tools import timers as timers_tool
from server.tool_loader import ToolRegistry
from server.tests.test_follow_up_overlap import _wav_b64
from server.tests.test_planner_escalation import _brain, _call, _Registry, _run


class _Wire:
    """Stands in for a socket: remembers what was sent."""

    def __init__(self, kind: str = "device", device_id: str = "echo") -> None:
        self.kind, self.device_id, self.observer, self.ws = kind, device_id, None, object()
        self.sent: list[dict] = []

    async def send(self, payload: dict) -> None:
        if self.observer is not None:
            self.observer(payload)
        self.sent.append(payload)

    def types(self) -> list[str]:
        return [p["type"] for p in self.sent]


@pytest.fixture()
def runtime():
    app = main_mod.create_app()
    with TestClient(app):
        yield app.state.runtime


def _device(runtime, device_id: str = "echo"):
    return main_mod.DeviceSession(_Wire(device_id=device_id), runtime, device_id)


# ---------------------------------------------------------------- the endless question loop
def test_questions_reopen_the_mic_only_a_few_times_per_wake(runtime) -> None:
    s = _device(runtime)
    opened = [s._may_reopen_mic("Want me to play it?") for _ in range(6)]
    assert opened == [True, True, False, False, False, False]


@pytest.mark.parametrize(
    "reply",
    [  # replies to background talk
        "I'm not sure what you mean by that. Are we talking about a movie, or did I miss a part?",
        "I'm not quite sure what that means. Did you want to hear something else, or was that a slip of the tongue?",
        "Hmm, I'm not sure what you mean here, did the cat walk by, or was that a typo?",
    ],
)
def test_confused_reply_to_unprompted_talk_ends_the_conversation(runtime, reply: str) -> None:
    s = _device(runtime)
    s._turn_mode = "followup"
    assert not s._may_reopen_mic(reply)
    s._turn_mode = "wake"  # after a real wake word, asking again is right
    assert s._may_reopen_mic(reply)
    assert not s._may_reopen_mic(LEAK_FALLBACK)


def test_a_wake_word_or_a_tap_resets_the_limit_and_a_follow_up_does_not(runtime) -> None:
    async def go() -> list[int]:
        s = _device(runtime)
        seen = []
        for mode in ("followup", "wake"):
            s._auto_follow_ups = 2
            await s._begin_capture(mode=mode)
            seen.append(s._auto_follow_ups)
        return seen

    assert asyncio.run(go()) == [2, 0]


# ---------------------------------------------------------------- "stop"
@pytest.mark.parametrize("talking, expect_stop", [(False, True), (True, False)])
def test_stop_after_the_wake_word_stops_music_unless_torva_was_talking(runtime, monkeypatch, talking, expect_stop) -> None:
    stopped = []

    async def fake_stop() -> None:
        stopped.append(1)

    monkeypatch.setattr(main_mod.PLAYER, "stop", fake_stop)
    monkeypatch.setattr(type(main_mod.PLAYER), "active", property(lambda self: True))

    async def go() -> None:
        s = _device(runtime)
        if talking:
            await s.send({"type": "tts_chunk", "text": "hi", "audio_b64": _wav_b64(3.0)})
        await s._begin_capture(mode="wake")
        await s.send({"type": "state", "phase": "thinking"})  # what _finish_capture sends before the turn starts
        s.start_turn("stop")
        await s.active_task

    asyncio.run(go())
    assert bool(stopped) is expect_stop


# ---------------------------------------------------------------- alarms
async def _ringing_manager(**alarm) -> tuple[TimerManager, list]:
    now = {"t": time.time()}
    mgr = TimerManager(clock=lambda: now["t"])
    dismissed: list = []

    async def on_dismiss(entry) -> None:
        dismissed.append(entry.label)

    mgr.on_dismiss = on_dismiss
    ring = await mgr.add_alarm(6, 30, label="Work", **alarm)
    await mgr.add_alarm(9, 0, label="Later")
    ring.fire_at = now["t"] - 1
    await mgr.check_expired()
    return mgr, dismissed


@pytest.mark.parametrize(
    "text",
    ["turn off the alarm", "turn the alarm off", "turn it off.", "Cancel.", "Cancer.", "cancel my alarm",
     "can you cancel the alarm", "I'm awake"],
)
def test_turning_off_a_ringing_alarm_never_touches_the_next_one(runtime, monkeypatch, text: str) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager(repeat_daily=True)
        monkeypatch.setattr(runtime, "timers", mgr)
        handled = await _device(runtime)._maybe_stop_ringing(text, 1, False)
        return handled, dismissed, sorted(t["label"] for t in mgr.list_active()), mgr.ringing()

    handled, dismissed, left, ringing = asyncio.run(go())
    assert handled and dismissed == ["Work"]
    assert left == ["Later", "Work"], "tomorrow's daily alarm and the 9:00 one must survive"
    assert ringing is None


@pytest.mark.parametrize("text", ["stop", "Stop the alarm.", "okay, stop", "shut up"])
def test_stop_only_snoozes_a_ringing_alarm(runtime, monkeypatch, text: str) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager(repeat_daily=True, media={"type": "jellyfin_item", "item_id": "x"})
        monkeypatch.setattr(runtime, "timers", mgr)
        s = _device(runtime)
        handled = await s._maybe_stop_ringing(text, s.generation_id, False)
        work = [t for t in mgr.list_active() if t["label"] == "Work"]
        return handled, dismissed, work, s.history[-1]["content"]

    handled, dismissed, work, said = asyncio.run(go())
    assert handled and dismissed == ["Work"]
    snoozed = next(t for t in work if not t["repeat_daily"])
    assert len(work) == 2 and snoozed["media"]["item_id"] == "x" and 295 <= snoozed["remaining_seconds"] <= 300
    assert said.startswith("Snoozed for 5 minutes")


@pytest.mark.parametrize(
    "text",
    ["stop the music", "turn off the kitchen lights", "cancel the timer", "cancel my next alarm", "what time is it"],
)
def test_other_requests_while_an_alarm_rings_are_left_alone(runtime, monkeypatch, text: str) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager()
        monkeypatch.setattr(runtime, "timers", mgr)
        return await _device(runtime)._maybe_stop_ringing(text, 1, False), dismissed

    assert asyncio.run(go()) == (False, [])


def test_snooze_keeps_the_alarm_settings_and_silences_it(monkeypatch) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager(volume_level=7, ascending=True, media={"type": "track", "item_id": "x"})
        monkeypatch.setattr(timers_tool, "_manager", mgr)
        await timers_tool.run({"action": "snooze", "seconds": 300}, Settings())
        return dismissed, [t for t in mgr.list_active() if t["label"] == "Work"]

    dismissed, again = asyncio.run(go())
    assert dismissed == ["Work"] and len(again) == 1
    assert again[0]["kind"] == "alarm" and again[0]["volume_level"] == 7 and again[0]["ascending"]
    assert again[0]["media"]["item_id"] == "x" and not again[0]["repeat_daily"]
    assert 295 <= again[0]["remaining_seconds"] <= 300


def test_an_unanswered_alarm_stays_answerable_but_a_timer_does_not() -> None:
    async def go():
        now = {"t": 1_000_000.0}
        mgr = TimerManager(clock=lambda: now["t"])
        await mgr.add_alarm(6, 30, label="Work")
        await mgr.add_timer(60, label="Eggs")
        now["t"] += 100_000
        await mgr.check_expired()
        now["t"] += 3600
        return mgr.ringing(), mgr.ringing("timer")

    ringing, timer = asyncio.run(go())
    assert ringing is not None and ringing.label == "Work" and timer is None


def test_turning_off_the_alarm_while_a_timer_also_beeps_silences_the_alarm(runtime, monkeypatch) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager()
        egg = await mgr.add_timer(60, label="Eggs")
        egg.fire_at = time.time() - 1
        await mgr.check_expired()
        monkeypatch.setattr(runtime, "timers", mgr)
        s = _device(runtime)
        await s._maybe_stop_ringing("turn off the alarm", s.generation_id, False)
        return dismissed, mgr.ringing()

    dismissed, left = asyncio.run(go())
    assert dismissed == ["Work"] and left is not None and left.label == "Eggs"


def test_the_alarm_tool_turns_off_the_ringing_alarm_and_keeps_the_schedule(monkeypatch) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager(repeat_daily=True)
        monkeypatch.setattr(timers_tool, "_manager", mgr)
        said = await timers_tool.run({"action": "cancel_alarm"}, Settings())
        return said["summary"], dismissed, sorted(t["label"] for t in mgr.list_active())

    assert asyncio.run(go()) == ("Alarm off.", ["Work"], ["Later", "Work"])


@pytest.mark.parametrize("kind, stops", [("alarm", True), ("timer", False)])
def test_only_an_alarm_dismissal_silences_the_alarm_player(runtime, kind: str, stops: bool) -> None:
    wire = _Wire()

    async def go() -> None:
        session = main_mod.DeviceSession(wire, runtime, "echo")
        handle = runtime.hub.add(object(), kind="device", device_id="echo")
        handle.send = session.send
        try:
            await runtime._on_timer_dismiss(TimerEntry(id="a", kind=kind, label="x", total_seconds=1, fire_at=0, created_at=0))
        finally:
            runtime.hub.remove(handle.ws)

    asyncio.run(go())
    assert ("alarm_stop" in wire.types()) is stops and "cancelled" in wire.types()


@pytest.mark.parametrize("heard, handled", [("turn it off.", True), ("Cancel.", True), ("four hours", False)])
def test_a_ringing_alarm_is_answered_without_the_wake_name(runtime, monkeypatch, heard: str, handled: bool) -> None:
    async def go():
        mgr, dismissed = await _ringing_manager()
        monkeypatch.setattr(runtime, "timers", mgr)
        s = _device(runtime)
        answered = await s._answer_ringing_alarm(heard, 0.9, time.time())
        if s.active_task is not None:
            await s.active_task
        return answered, dismissed

    assert asyncio.run(go()) == (handled, ["Work"] if handled else [])


# ---------------------------------------------------------------- touch controls and sockets
def test_tapping_while_a_finished_reply_still_plays_silences_the_speaker(runtime) -> None:
    async def go():
        voice = _device(runtime)
        runtime.voice_sessions["echo"] = voice
        ui = main_mod.UiSession(_Wire("ui", "echo"), runtime)
        await voice.send({"type": "tts_chunk", "text": "hi", "audio_b64": _wav_b64(5.0)})
        await ui.handle_json({"type": "talk"})
        first = list(voice.handle.types())
        listening = voice.collecting
        await ui.handle_json({"type": "cancel"})
        return first, listening, voice.collecting, voice.aec.playback_remaining("echo")

    first, listening, after, remaining = asyncio.run(go())
    assert "cancelled" in first and listening
    assert not after and remaining == 0


def test_wrong_wake_saves_the_clip_that_woke_it(runtime, monkeypatch) -> None:
    saved: list = []
    monkeypatch.setattr(main_mod, "save_wake_feedback", lambda cfg, kind, pcm: saved.append((kind, pcm)) or "x")

    async def go():
        voice = _device(runtime)
        runtime.voice_sessions["echo"] = voice
        voice.wake_candidate = b"\x01\x02" * 1000
        ui = main_mod.UiSession(_Wire("ui", "echo"), runtime)
        await ui.handle_json({"type": "wakeword_feedback", "kind": "false_positive"})
        return voice.handle.types()

    types = asyncio.run(go())
    assert saved == [("false_positive", b"\x01\x02" * 1000)]
    assert "cancelled" in types


def test_a_display_that_stalls_is_disconnected_so_it_can_reconnect() -> None:
    class Slow:
        closed = False

        async def send_json(self, _p):
            raise asyncio.TimeoutError

        async def close(self, code: int = 1000) -> None:
            self.closed = True

    async def go():
        hub, ws = main_mod.ConnectionHub(), Slow()
        hub.add(ws, "ui", "echo")
        await hub.broadcast({"type": "x"}, device_id=main_mod.ALL_DEVICES)
        await asyncio.sleep(0.01)
        return ws.closed, hub.kinds()

    assert asyncio.run(go()) == (True, {})


@pytest.mark.parametrize("enabled", [True, False])
def test_an_interruption_resets_the_playback_clock(enabled: bool) -> None:
    aec = AecManager(AecConfig(enabled=enabled))
    aec.on_outgoing("echo", {"type": "tts_chunk", "audio_b64": _wav_b64(8.0)}, 100.0)
    aec.on_outgoing("echo", {"type": "wake", "audio_b64": _wav_b64(0.3)}, 101.0)
    assert aec.playback_remaining("echo", 101.0) == pytest.approx(0.3, abs=0.05)


def test_the_mute_button_on_the_device_stops_listening_everywhere(runtime) -> None:
    async def go():
        voice = _device(runtime)
        runtime.voice_sessions["echo"] = voice
        ws = object()
        runtime.hub._handles[ws] = _Wire("ui", "echo")
        await voice._begin_capture(mode="wake")
        await voice.handle_json({"type": "mute", "value": True})
        muted = ("echo" in runtime.muted_devices, voice.collecting)
        await voice.handle_json({"type": "mute", "value": False})
        frames = [p["value"] for p in runtime.hub._handles[ws].sent if p["type"] == "mute"]
        return muted, "echo" in runtime.muted_devices, frames

    assert asyncio.run(go()) == ((True, False), False, [True, False])


# ---------------------------------------------------------------- the model layer
def test_saying_it_was_done_without_doing_it_is_retried() -> None:
    reg = _Registry({"music": {"summary": "Skipping 3 tracks."}})
    brain = _brain(
        reg,
        [("Alright, skipping the next three. Anything else?", []), ("", [_call("music")]), ("Skipped three songs.", [])],
        [],
    )
    out, spoken, esc = asyncio.run(_run(brain))
    assert reg.calls and spoken == ["Skipped three songs."] and len(esc) == 1


@pytest.mark.parametrize(
    "said",
    [  # said with no tool behind it
        "I've set an alarm for 6:30 AM tomorrow morning at volume level 7.",
        "I've updated the alarm to 9:20 PM today, so it'll go off in about four minutes.",
        "I've set the alarm volume back to 40 percent.",
    ],
)
def test_a_claim_made_twice_without_a_tool_is_never_spoken(said: str) -> None:
    reg = _Registry({})
    brain = _brain(reg, [(said, []), (said, [])], [])
    out, spoken, esc = asyncio.run(_run(brain))
    assert spoken == [NOT_DONE_REPLY] and out == NOT_DONE_REPLY and len(esc) == 1 and not reg.calls


def test_an_announcement_with_its_tool_call_is_not_retried() -> None:
    reg = _Registry({"music": {"summary": "Playing Bewitched."}})
    brain = _brain(reg, [("Playing it now.", [_call("music")]), ("Here is Bewitched.", [])], [])
    out, spoken, esc = asyncio.run(_run(brain))
    assert esc == [] and len(reg.calls) == 1 and spoken == ["Here is Bewitched."]


@pytest.mark.parametrize("text", ["It's 72 and sunny.", "Playing cards were invented in China.", "Setting aside money helps."])
def test_which_openings_count_as_claims(text: str) -> None:
    # The two odd ones do match: they only cost one retry, while a false "Done." costs the user's trust.
    assert bool(_ACTION_CLAIM_RE.search(text)) is (not text.startswith("It's"))


def test_a_cut_off_tool_call_is_retried_instead_of_run_empty() -> None:
    reg = _Registry({"routines": {"summary": "Okay, morning runs at 6:45."}})
    brain = _brain(
        reg,
        [("", [_call("routines", '{"action": "create", "ste')]), ("", [_call("routines", '{"action": "create"}')]), ("All set.", [])],
        [],
    )
    asyncio.run(_run(brain))
    assert reg.calls == [("routines", {"action": "create"})]


def test_a_dead_model_server_is_skipped_but_never_the_last_one(monkeypatch) -> None:
    brain = _brain(_Registry({}), [], [])
    monkeypatch.setattr(brain, "_endpoint_specs", lambda: [{"base_url": "http://a"}, {"base_url": "http://b"}])
    brain._note_unreachable("http://a")
    brain._note_unreachable("http://b")
    assert "http://a" in brain._cooldowns and "http://b" not in brain._cooldowns
    assert issubclass(httpx.ReadTimeout, httpx.TransportError)


def test_first_words_are_spoken_without_waiting_for_a_long_sentence() -> None:
    acc = SentenceAccumulator()
    text = "The kitchen has been a bit warm today and the forecast says it will cool down by evening."
    out = [s for word in text.split(" ") for s in acc.feed(word + " ")] + [acc.flush() or ""]
    assert out[0] == "The kitchen has been a bit warm today"
    assert " ".join(x for x in out if x) == text
    short = SentenceAccumulator()
    assert [s for w in "Salt and pepper is fine. ".split(" ") for s in short.feed(w + " ")][0] == "Salt and pepper is fine."


def test_whisper_goes_back_to_the_gpu_after_a_while(monkeypatch) -> None:
    stt = WhisperSTT(Settings(whisper_device="cuda"))
    tries: list = []
    monkeypatch.setattr(stt, "_retry_gpu", lambda: tries.append(1))
    stt._maybe_retry_gpu()
    assert not tries  # healthy: nothing to retry
    stt._fallback_reason, stt._fallback_at = "out of memory", time.monotonic()
    stt._maybe_retry_gpu()
    assert not tries  # too soon
    stt._fallback_at -= 601
    stt._maybe_retry_gpu()
    stt._gpu_retry.join(2)
    assert tries == [1]


# ---------------------------------------------------------------- no dead ends on a screen without a Back button
@pytest.mark.parametrize("path", ["/log", "/report", "/wakelab", "/personas"])
def test_every_page_the_menu_links_to_leads_back(path: str) -> None:
    with TestClient(main_mod.create_app()) as client:
        page = client.get(path)
    assert page.status_code == 200 and 'href="/"' in page.text


def test_a_button_whose_tool_has_no_card_shows_the_answer_in_words(runtime, monkeypatch) -> None:
    async def execute(name, args=None):
        return {"summary": "I don't have a calendar linked yet.", "telemetry": {"title": "Calendar", "status": "warn"}}

    monkeypatch.setattr(runtime.registry, "execute", execute)
    ui = main_mod.UiSession(_Wire("ui", "echo"), runtime)
    asyncio.run(ui.handle_json({"type": "card_request", "card_type": "calendar"}))
    card = next(p["card"] for p in ui.handle.sent if p["type"] == "card")
    assert card == {"type": "notice", "title": "Calendar", "message": "I don't have a calendar linked yet."}


# ---------------------------------------------------------------- server stats
def test_servers_card_matches_machines_by_name_and_address(monkeypatch) -> None:
    async def states(*_a, **_k):
        values = {"homeserver_cpu": 26.4, "homeserver_ram": 69, "server_20_cpu": 8.8, "server_20_ram": 39, "desktop_cpu": 90, "desktop_ram": 60}
        return [{"entity_id": f"sensor.{k}", "state": str(v)} for k, v in values.items()]

    async def probe(node):
        return {"name": node["name"], "host": node["host"], "role": "", "online": node["name"] != "printserver"}

    nodes = [{"name": "homeserver", "host": "192.168.50.10"}, {"name": "mediaserver", "host": "192.168.50.20"}, {"name": "printserver", "host": "192.168.50.40"}]
    monkeypatch.setattr(homelab, "_cfg", lambda _s: ("http://ha", "token", {"tools": {"homelab": {"nodes": nodes}}}))
    monkeypatch.setattr(homelab, "_fetch_ha_states", states)
    monkeypatch.setattr(homelab, "_probe_node", probe)
    monkeypatch.setattr(homelab, "_gpu_telemetry", lambda: None)
    result = asyncio.run(homelab.run({"action": "servers"}, Settings()))
    by_name = {s["name"]: s for s in result["card"]["servers"]}
    assert by_name["mediaserver"]["cpu"] == 8.8 and by_name["printserver"]["cpu"] is None
    assert list(by_name) == ["homeserver", "mediaserver", "printserver", "desktop"]
    assert result["summary"] == "printserver is not answering. Desktop is the busiest at 90 percent CPU."
    json.dumps(result)


# ---------------------------------------------------------------- claims further into a reply
@pytest.mark.parametrize(
    "said",
    [
        "That song is a good one. I've set an alarm for 7:20 AM with it.",
        "Sure thing for tomorrow. Your alarm is now set.",
    ],
)
def test_a_claim_later_in_a_reply_without_a_tool_is_not_spoken(said: str) -> None:
    reg = _Registry({})
    brain = _brain(reg, [(said, []), (said, [])], [])
    out, spoken, esc = asyncio.run(_run(brain))
    assert len(esc) == 1 and not reg.calls and NOT_DONE_REPLY in out
    assert not any("alarm" in s.lower() and "set" in s.lower() and s != NOT_DONE_REPLY for s in spoken)


def test_cooking_steps_later_in_an_answer_are_not_claims() -> None:
    said = "Here is the trick. Adding the eggs off the heat keeps them creamy. Turning them too early breaks them."
    out, spoken, esc = asyncio.run(_run(_brain(_Registry({}), [(said, [])], [])))
    assert esc == [] and len(spoken) == 3


# ---------------------------------------------------------------- the model switch refusing for a moment
@pytest.mark.parametrize("refusals, tries, worked", [(1, 2, True), (2, 2, False)])
def test_a_gpu_spike_refusal_is_waited_out_once(monkeypatch, refusals: int, tries: int, worked: bool) -> None:
    seen: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) <= refusals:
            return httpx.Response(503, json={"error": {"message": "not switching: another AI process (python) is active"}})
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"Hi."}}]}\n\ndata: [DONE]\n\n')

    async def go() -> str:
        brain = LLMBrain(Settings(), ToolRegistry(Settings()))
        brain._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))

        async def on_token(_t: str) -> None:
            return None

        text, _calls = await brain._stream_once({"base_url": "http://x", "model": "m"}, [], on_token, asyncio.Event())
        return text

    monkeypatch.setattr(llm_mod, "GPU_SPIKE_WAIT_S", 0)
    if worked:
        assert asyncio.run(go()) == "Hi."
    else:
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(go())
    assert len(seen) == tries




def test_tool_that_answers_with_a_failure_is_logged_as_failed():
    """A summary like "I couldn't find ..." is a failed call, even though the tool raised nothing."""
    seen = []

    class Turn:
        def tool(self, name, args, ms, ok, summary):
            seen.append((name, ok))

    async def execute(name, args=None):
        return {"summary": "I couldn't find that in your Jellyfin library." if name == "music" else "Playing it."}

    runtime = types.SimpleNamespace(registry=types.SimpleNamespace(execute=execute))
    main_mod.ServerRuntime._wrap_registry_for_log(runtime)

    async def turn() -> None:
        main_mod.CURRENT_TURN.set(Turn())  # scoped to this asyncio.run
        await runtime.registry.execute("music", {})
        await runtime.registry.execute("weather", {})

    asyncio.run(turn())
    assert seen == [("music", False), ("weather", True)]




def test_answering_one_alarm_answers_the_older_one_too():
    clock = [1000.0]

    async def run() -> None:
        manager = TimerManager(clock=lambda: clock[0])
        for ident, fire_at in (("six", 1060.0), ("half", 1120.0)):
            manager._entries[ident] = TimerEntry(
                id=ident, label="alarm", total_seconds=60, fire_at=fire_at, created_at=1000.0, kind="alarm")
        clock[0] += 200
        await manager.check_expired()
        assert await manager.dismiss_ringing("alarm") is not None
        assert manager.ringing("alarm") is None

    asyncio.run(run())


@pytest.mark.parametrize("said,off", [("No, turn it off.", True), ("Remove the alarm.", True), ("Mute it.", False),
                                      ("Cancer.", True), ("No, stop.", False)])
def test_what_people_say_to_a_ringing_alarm_answers_it(said, off):
    assert main_mod._ring_command(said)[0] is off


@pytest.mark.parametrize("said", ["Don't turn it off.", "No, don't turn it off.", "Move the alarm.", "No."])
def test_what_does_not_silence_a_ringing_alarm(said):
    assert main_mod._ring_command(said) is None


@pytest.mark.parametrize("said", ["cancel the 8 am alarm", "cancel the 8 alarm"])
def test_a_named_time_is_not_the_ringing_alarm(said):
    command = main_mod._ring_command(said)
    assert command is None or main_mod._names_other(command[2], TimerEntry(
        id="a", label="alarm", total_seconds=60, fire_at=0.0, created_at=0.0, kind="alarm"))


@pytest.mark.parametrize("said,other", [("cancel my work alarm", True), ("turn off the rain sound", True),
                                        ("turn off the damn alarm", False), ("stop", False)])
def test_a_named_alarm_is_only_the_ringing_one_when_it_matches(said, other):
    entry = TimerEntry(id="a", label="morning", total_seconds=60, fire_at=0.0, created_at=0.0, kind="alarm")
    assert main_mod._names_other(main_mod._ring_command(said)[2], entry) is other
