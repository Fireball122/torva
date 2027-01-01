"""Runtime wiring added with the overnight hardening: missed-alarm notice and log pruning."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod


@pytest.fixture
def client():
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app) as local:
        yield app.state.runtime, local


def test_missed_alarm_card_goes_to_the_first_tagged_display_only(client) -> None:
    runtime, local = client
    state = {"waiting": [{"label": "alarm"}], "peeks": 0, "pops": 0}

    def fake_peek() -> list:
        state["peeks"] += 1
        return list(state["waiting"])

    def fake_pop() -> list:
        state["pops"] += 1
        taken, state["waiting"] = state["waiting"], []
        return taken

    runtime.timers.peek_missed = fake_peek  # type: ignore[method-assign]
    runtime.timers.pop_missed = fake_pop  # type: ignore[method-assign]
    runtime.timers.describe_missed = lambda items: "While I was away you missed a 7am alarm."  # type: ignore[method-assign]

    with local.websocket_connect("/ws") as ws:  # a stray browser tab: no device tag
        assert ws.receive_json()["type"] == "init"
    assert state["peeks"] == 0 and state["pops"] == 0  # it must not consume the notice

    with local.websocket_connect("/ws?device_id=echo-show-5") as ws:
        assert ws.receive_json()["type"] == "init"
        card = ws.receive_json()
        assert card["type"] == "card" and card["card"]["title"] == "While I was away"
        assert "7am alarm" in card["card"]["subtitle"]
    assert state["pops"] == 1  # marked announced only after the card went out

    with local.websocket_connect("/ws?device_id=echo-show-5") as ws:  # second connect: nothing left to say
        assert ws.receive_json()["type"] == "init"
        ws.send_json({"type": "ping"})
    assert state["pops"] == 1


def test_missed_alarm_failure_does_not_break_the_socket(client) -> None:
    runtime, local = client

    def boom() -> list:
        raise RuntimeError("db locked")

    runtime.timers.peek_missed = boom  # type: ignore[method-assign]
    with local.websocket_connect("/ws?device_id=echo-show-5") as ws:
        assert ws.receive_json()["type"] == "init"
        ws.send_json({"type": "ping"})  # the socket is still alive and handling frames


@pytest.mark.asyncio
async def test_maintenance_loop_prunes_and_survives_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    app = main_mod.create_app(preload_stt=False)
    runtime = app.state.runtime
    results: list = [[Path("a.gz"), Path("b.gz")], RuntimeError("disk gone")]
    calls = {"n": 0}

    def fake_prune(days: float):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        outcome = results[calls["n"] - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(main_mod.LOG, "prune_old", fake_prune)
    task = asyncio.create_task(runtime.maintenance_loop(every_s=0.01))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls["n"] >= 2  # the first error did not stop the loop
    await runtime.close()
