"""Outcome classification, success rate and the 'could not do' list, using example requests."""
import time

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.interaction_log import InteractionLog, classify, fold, report, similar_request


def _turn(text: str, reply: str = "", tools: list | None = None, route: str = "llm", cancelled: bool = False, errors: list | None = None, t: float = 0.0, device: str = "echo") -> dict:
    return {
        "id": "x", "t": t, "source": "voice", "device": device, "text": text, "raw": None, "route": route, "reply": reply,
        "tools": tools or [], "errors": errors or [], "cancelled": cancelled, "total_ms": 1200, "first_audio_ms": 800,
        "failure_reasons": [], "audio": None,
    }


@pytest.mark.parametrize(
    "turn,expected",
    [
        # Replies that mean Torva has no way to do it.
        (_turn("Why can't I see the album art?", "I can't display images from here, only play the audio."), "unsupported"),
        (_turn("End the night mode.", "I don't have a tool for ending night mode. You can switch it off in the settings."), "unsupported"),
        (_turn("Can you show me my utilization?", "One sec. I don't have a dashboard for that installed yet."), "unsupported"),
        (_turn("Build a utilization dashboard", "ok", tools=[{"tool": "capabilities", "ok": True, "summary": "capabilities: I don't have Home Assistant yet. Want me to build that out?"}]), "unsupported"),
        # Tried and could not find it: usually a mishearing.
        (_turn("Play Emperor's new group", "Nothing.", tools=[{"tool": "music", "ok": True, "summary": "I couldn't find “emperor's new group” in your Jellyfin library."}]), "not_found"),
        # Something broke.
        (_turn("Display my server stats", "Here is the rundown", tools=[{"tool": "server_disk", "ok": False, "summary": "Connection refused"}]), "error"),
        (_turn("what time is it", "", errors=["boom"]), "error"),
        # Interrupted by the user: not a failure.
        (_turn("tell me a story", "Once upon", cancelled=True), "cancelled"),
        # Fine.
        (_turn("What's the weather", "Sunny and 72.", tools=[{"tool": "weather", "ok": True, "summary": "72 and sunny"}], route="router:weather"), "ok"),
        (_turn("Set a timer for ten minutes", "Timer set for 10 minutes.", route="router:timer"), "ok"),
    ],
)
def test_classify_real_examples(turn: dict, expected: str) -> None:
    assert classify(turn) == expected


def test_a_successful_music_play_that_mentions_a_failure_word_elsewhere_is_not_unsupported() -> None:
    turn = _turn("play from the start", "Playing From the Start by Laufey now.", tools=[{"tool": "music", "ok": True, "summary": "Playing From the Start"}])
    assert classify(turn) == "ok"


@pytest.mark.parametrize(
    "a,b,same",
    [
        ("Play Bewitched by Lorthy", "Play Bewitched by Laufey", True),
        ("play from the start", "I want you to play the song from the start", True),
        ("what's the weather", "set a timer for five minutes", False),
        ("turn on the kitchen lights", "turn off the kitchen lights", True),  # a correction counts: the first try was wrong
        ("yes", "no", False),
    ],
)
def test_second_try_detection(a: str, b: str, same: bool) -> None:
    assert similar_request(a, b) is same


def _events(log_path, rows):
    log = InteractionLog(log_path)
    for text, reply, offset, extra in rows:
        turn = log.begin(text, source="voice", device="echo")
        turn.reply(reply)
        if extra.get("tool"):
            turn.tool(*extra["tool"])
        turn.end(bool(extra.get("cancel")))
    return log


def test_report_counts_success_gaps_and_retries(tmp_path) -> None:
    log = _events(
        tmp_path / "i.jsonl",
        [
            ("what is the weather", "Sunny.", 0, {}),
            ("set a timer for ten minutes", "Timer set.", 0, {}),
            ("play bewitched by lorthy", "Sorry, nothing.", 0, {"tool": ("music", {}, 5, True, "I couldn't find “bewitched by lorthy” in your Jellyfin library.")}),
            ("play bewitched by laufey", "Playing.", 0, {}),
            ("show me the album art", "I can't display images from here.", 0, {}),
            ("show me the album art", "I can't display images from here.", 0, {}),
            ("stop talking", "ok", 0, {"cancel": True}),
        ],
    )
    turns = fold(log.read_events())
    rep = report(turns, [], now=time.time())
    assert rep["turns"] == 7
    assert rep["counted"] == 6, "the interrupted turn is not counted for or against"
    assert rep["outcomes"]["cancelled"] == 1
    assert rep["cant_do"] and rep["cant_do"][0]["count"] == 2
    assert "album art" in rep["cant_do"][0]["text"].lower()
    # The lorthy request was followed at once by the right one, so the first is marked as repeated.
    assert rep["retried"] >= 1
    assert rep["not_found"], "the failed lookup is listed"
    assert 0 <= rep["success_rate"] <= 100
    only_typed = report(turns, [], source="ui")
    assert only_typed["turns"] == 0 and only_typed["success_rate"] is None


def test_wake_counts_and_window(tmp_path) -> None:
    now = time.time()
    wakes = [{"t": now, "ok": True}, {"t": now, "ok": False}, {"t": now - 99999, "ok": False}]
    rep = report([], wakes, since=now - 60)
    assert rep["wake"] == {"accepted": 1, "rejected": 1}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        c.app.state.runtime.cfg["data_dir"] = str(tmp_path)
        yield c


def test_report_endpoints_and_page(client: TestClient) -> None:
    assert client.get("/report").status_code == 200
    body = client.get("/api/report?hours=0").json()
    for key in ("success_rate", "cant_do", "not_found", "errors", "retries", "by_day", "by_route", "wake"):
        assert key in body
    assert client.get("/api/report/turns?outcome=unsupported&limit=5").json() == {"turns": []}
    assert client.get("/api/report/turns?limit=0").status_code == 422


@pytest.mark.parametrize("bad", ["../x.wav", "u_1.wav", "u_1797000000000.wav", "%2e%2e%2fx", "u_1797000000000.wav/../a"])
def test_utterance_route_refuses_anything_but_real_recordings(client: TestClient, bad: str) -> None:
    assert client.get("/api/utterance/" + bad).status_code == 404


def test_saved_utterance_is_playable_and_capped(client: TestClient, tmp_path, monkeypatch) -> None:
    import asyncio

    runtime = client.app.state.runtime
    monkeypatch.setattr(runtime, "utterance_dir", lambda: tmp_path / "utterances")
    monkeypatch.setattr(main_mod.LOG, "path", tmp_path / "log.jsonl")
    monkeypatch.setattr(main_mod, "UTTERANCE_MAX_FILES", 3)
    runtime.cfg["logging"] = {"keep_audio": True}
    pcm = b"\x10\x00" * 8000
    names = []
    for _ in range(5):
        names.append(asyncio.run(runtime.save_utterance(pcm)))
        time.sleep(0.003)  # files are named by the millisecond
    assert all(names)
    left = sorted(p.name for p in (tmp_path / "utterances").glob("u_*.wav"))
    assert len(left) == 3 and left == sorted(left)
    played = client.get(f"/api/utterance/{names[-1]}")
    assert played.status_code == 200 and played.headers["content-type"] == "audio/wav" and played.content[:4] == b"RIFF"
    assert client.get(f"/api/utterance/{names[0]}").status_code == 404, "the oldest recording was dropped by the cap"
    runtime.cfg["logging"] = {"keep_audio": False}
    assert asyncio.run(runtime.save_utterance(pcm)) is None
