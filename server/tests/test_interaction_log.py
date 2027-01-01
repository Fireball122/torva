"""Interaction log: event folding, failure/slow detection, filters, and the REST endpoints."""
import pytest

from server.interaction_log import InteractionLog, fold, looks_like_failure, query_turns, summarize


def _log(tmp_path) -> InteractionLog:
    return InteractionLog(tmp_path / "interactions.jsonl")


def test_a_working_turn_is_recorded_end_to_end(tmp_path) -> None:
    log = _log(tmp_path)
    turn = log.begin("what time is it", source="voice", device="echo", raw="What time is it?", stt_ms=96)
    turn.route("router:time")
    turn.reply("It's 12:26 AM.")
    turn.end()
    [t] = fold(log.read_events())
    assert t["text"] == "what time is it" and t["raw"] == "What time is it?" and t["stt_ms"] == 96
    assert t["route"] == "router:time" and t["reply"] == "It's 12:26 AM." and not t["failed"]
    assert t["first_audio_ms"] is not None and t["total_ms"] is not None


def test_a_tool_that_says_it_could_not_marks_the_turn_failed(tmp_path) -> None:
    log = _log(tmp_path)
    turn = log.begin("turn off the bedroom lights", source="voice")
    turn.route("router:home")
    turn.tool("home", {"action": "control", "query": "bedroom lights"}, 80, True, "I couldn't find a smart home device matching the bedroom lights.")
    turn.reply("I couldn't find a smart home device matching the bedroom lights.")
    turn.end()
    [t] = fold(log.read_events())
    assert t["failed"] and "home" in t["failure_reasons"][0] and t["tools"][0]["args"]["query"] == "bedroom lights"


def test_raised_tool_errors_and_silence_are_failures(tmp_path) -> None:
    log = _log(tmp_path)
    a = log.begin("x", source="ui")
    a.tool("weather", {}, 10, False, "boom")
    a.end()
    b = log.begin("something", source="ui")
    b.route("llm")
    b.end()
    turns = fold(log.read_events())
    assert turns[0]["failed"] and "raised" in turns[0]["failure_reasons"][0]
    assert turns[1]["failed"] and turns[1]["failure_reasons"] == ["no spoken reply"]


def test_cancelled_and_noop_turns_are_not_failures(tmp_path) -> None:
    log = _log(tmp_path)
    a = log.begin("stop", source="voice")
    a.route("router:cancel")
    a.end(cancelled=True)
    b = log.begin("", source="voice")
    b.route("noop")
    b.end()
    assert not any(t["failed"] for t in fold(log.read_events()))


def test_slow_first_word_is_flagged() -> None:
    events = [
        {"t": 1, "ev": "start", "turn": "a", "source": "ui", "text": "hi"},
        {"t": 1, "ev": "latency", "turn": "a", "first_audio_ms": 5200},
        {"t": 1, "ev": "reply", "turn": "a", "text": "hello"},
        {"t": 1, "ev": "end", "turn": "a", "total_ms": 6000, "cancelled": False},
    ]
    [t] = fold(events)
    assert t["slow"] and not t["failed"]


def test_tool_calls_after_the_turn_ended_still_attach_to_it(tmp_path) -> None:
    """A background agent job keeps calling tools after Torva said 'on it'."""
    log = _log(tmp_path)
    turn = log.begin("set two alarms", source="voice")
    turn.route("agent_job")
    turn.reply("On it.")
    turn.end()
    turn.tool("timers", {"action": "set_alarm"}, 400, True, "Alarm set for 6:30 AM.")
    [t] = fold(log.read_events())
    assert [x["tool"] for x in t["tools"]] == ["timers"] and not t["failed"]


def test_filters_search_and_summary(tmp_path) -> None:
    log = _log(tmp_path)
    for text, ok in (("play music", True), ("take a picture", False)):
        t = log.begin(text, source="voice")
        t.route("router:x")
        t.tool("music" if ok else "camera", {}, 50, ok, "Playing." if ok else "The display isn't connected, so I can't reach the camera.")
        t.reply("ok")
        t.end()
    log.wake(True, "Torva?", 0.97, 70)
    log.wake(False, "banana", 0.91, 66)
    events = log.read_events()
    turns = fold(events)
    assert [t["text"] for t in query_turns(turns, limit=10, flt="failed", query="", since=0)] == ["take a picture"]
    assert [t["text"] for t in query_turns(turns, limit=10, flt="all", query="MUSIC", since=0)] == ["play music"]
    s = summarize(turns, [e for e in events if e["ev"] == "wake"])
    assert s["turns"] == 2 and s["failed"] == 1 and s["wake_accepted"] == 1 and s["wake_rejected"] == 1
    assert {x["tool"]: x["failed"] for x in s["tools"]} == {"music": 0, "camera": 1}


def test_logging_never_raises_and_is_a_noop_without_a_path() -> None:
    quiet = InteractionLog(None)
    turn = quiet.begin("hello", source="ui")
    turn.reply("hi")
    turn.end()
    assert quiet.read_events() == []


def test_corrupt_lines_are_skipped(tmp_path) -> None:
    log = _log(tmp_path)
    log.begin("ok", source="ui").end()
    with log.path.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    assert len(fold(log.read_events())) == 1


@pytest.mark.parametrize("text,expected", [("I couldn't find that.", True), ("The display isn't connected.", True), ("Paused.", False), ("", False)])
def test_failure_wording(text: str, expected: bool) -> None:
    assert looks_like_failure(text) is expected


def test_rest_endpoints_serve_the_page_and_data(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    import server.main as main_module
    from server.main import create_app

    log = InteractionLog(tmp_path / "i.jsonl")
    monkeypatch.setattr(main_module, "LOG", log)
    t = log.begin("what is the weather", source="ui")
    t.route("router:weather")
    t.tool("weather", {}, 250, True, "It's 21 degrees.")
    t.reply("It's 21 degrees.")
    t.end()
    with TestClient(create_app(preload_stt=False)) as client:
        page = client.get("/log")
        assert page.status_code == 200 and "Torva" in page.text
        data = client.get("/api/interactions?hours=1").json()
        assert data["summary"]["turns"] == 1 and data["turns"][0]["tools"][0]["tool"] == "weather"
        assert client.get("/api/interactions?filter=failed").json()["turns"] == []
        cat = client.get("/api/toolcatalog").json()["tools"]
        assert {"weather", "camera", "music"} <= {x["name"] for x in cat}
        assert next(x for x in cat if x["name"] == "weather")["calls"] == 1
        assert client.get("/api/interactions/export").status_code == 200
