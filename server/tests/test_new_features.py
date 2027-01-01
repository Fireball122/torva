"""Sleep sounds, headlines, the stopwatch, coins and dice, lists with a name, and what the screens need to offer them."""

from __future__ import annotations

import sqlite3
import time

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server import sounds
from server.config import Settings
from server.later import LATER
from server.local_player import PLAYER
from server.router import try_route
from server.timers import TimerManager, timer_card
from server.tools import chance, lists, news, stopwatch
from server.tools import later as later_tool
from server.tools import sounds as sounds_tool


@pytest.fixture()
def client():
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def settings(tmp_path):
    return Settings(data_dir=str(tmp_path))


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(LATER, "manager", TimerManager())
    monkeypatch.setitem(stopwatch._state, "since", None)
    monkeypatch.setitem(stopwatch._state, "banked", 0.0)
    monkeypatch.setitem(stopwatch._state, "laps", [])
    monkeypatch.setattr(news, "_last", {"topic": "", "source": "", "stories": [], "said": 0, "at": 0.0})
    monkeypatch.setattr(news, "_cache", {})


# -------------------------------------------------------------------------------------------------------- sentences
@pytest.mark.parametrize(
    ("said", "tool", "args"),
    [
        ("play rain sounds", "sounds", {"action": "play", "sound": "rain"}),
        ("play white noise for an hour", "sounds", {"action": "play", "sound": "white", "minutes": 60}),
        ("play the sound of the ocean", "sounds", {"action": "play", "sound": "ocean"}),
        ("what's the news", "news", {"action": "headlines"}),
        ("give me the sports headlines", "news", {"action": "headlines", "topic": "sports"}),
        ("start a stopwatch", "stopwatch", {"action": "start"}),
        ("time how long this takes", "stopwatch", {"action": "restart"}),
        ("flip a coin", "chance", {"action": "coin"}),
        ("roll two dice", "chance", {"action": "dice", "count": 2}),
        ("add batteries to my hardware store list", "lists", {"action": "add_grocery", "list": "hardware store"}),
        ("make a packing list", "lists", {"action": "create_list", "list": "packing"}),
    ],
)
@pytest.mark.asyncio
async def test_sentences_reach_their_tool(said, tool, args):
    routed = await try_route(said, TimerManager())
    assert routed is not None and routed.tool_call is not None, said
    assert routed.tool_call["name"] == tool
    assert args.items() <= routed.tool_call["args"].items()


@pytest.mark.parametrize("said", ["play rain", "play purple rain", "play the news by huey lewis", "lap", "read the second one"])
@pytest.mark.asyncio
async def test_sentences_that_belong_to_something_else(said):
    routed = await try_route(said, TimerManager())
    assert routed is None or routed.tool_call is None or routed.tool_call["name"] not in {"sounds", "news", "stopwatch"}


# ----------------------------------------------------------------------------------------------------------- sounds
@pytest.mark.parametrize("name", list(sounds.SOUNDS))
def test_every_sound_is_audible_even_and_loops_without_a_click(name):
    pcm = np.frombuffer(sounds.loop_pcm(name), dtype="<i2").astype(np.float64) / 32768
    assert len(pcm) == sounds.SAMPLES
    assert 0.05 < np.sqrt(np.mean(pcm**2)) < 0.25
    assert np.abs(pcm).max() < 0.999
    steps = np.abs(np.diff(pcm))
    assert abs(pcm[0] - pcm[-1]) <= steps.max()  # the join is no bigger a step than any other


def test_sound_file_ranges(client):
    first = client.get("/api/sounds/rain", headers={"Range": "bytes=0-99"})
    assert first.status_code == 206 and len(first.content) == 100 and first.content[:4] == b"RIFF"
    assert first.headers["content-range"] == f"bytes 0-99/{sounds.TOTAL_BYTES}"
    # Across the end of the first minute the loop simply starts again.
    end = sounds.HEADER_BYTES + sounds.SAMPLES * 2
    joined = client.get("/api/sounds/rain", headers={"Range": f"bytes={end - 10}-{end + 9}"}).content
    pcm = sounds.loop_pcm("rain")
    assert joined == pcm[-10:] + pcm[:10]
    assert client.get("/api/sounds/rain", headers={"Range": f"bytes={sounds.TOTAL_BYTES}-"}).status_code == 416
    assert client.get("/api/sounds/nothing").status_code == 404


@pytest.mark.asyncio
async def test_sound_tool_says_when_the_display_is_away_and_keeps_one_sleep_timer(monkeypatch, settings):
    async def away(items, *a, **k):
        return False

    monkeypatch.setattr(PLAYER, "play", away)
    plain = await sounds_tool.run({"action": "play", "sound": "rain"}, settings)
    assert "isn't connected" in plain["summary"]
    said = await sounds_tool.run({"action": "play", "sound": "rain", "minutes": 30}, settings)
    assert "isn't connected" in said["summary"] and LATER.waiting() == []
    await sounds_tool._stop_after(30, settings)
    await sounds_tool._stop_after(60, settings)
    assert len(LATER.waiting()) == 1
    assert sounds.stops_at() == pytest.approx(time.time() + 3600, abs=5)
    await sounds_tool._stop_after(0, settings)
    assert LATER.waiting() == []


# ------------------------------------------------------------------------------------------------------------- news
FEED = b"""<?xml version="1.0"?><rss><channel>
<item><title>Park approved &amp; funded</title><description>&lt;p&gt;Work starts in &lt;b&gt;spring&lt;/b&gt;.&lt;/p&gt;</description><pubDate>Wed, 04 Mar 2026 12:00:00 GMT</pubDate></item>
<item><title>Is it going to snow?</title></item><item><title></title></item>
<item><title>Museum stays open</title></item><item><title>Trees planted</title></item></channel></rss>"""


@pytest.mark.asyncio
async def test_headlines_then_more_then_one_of_them(monkeypatch, settings):
    async def download(url):
        return FEED

    monkeypatch.setattr(news, "_download", download)
    said = await news.run({"action": "headlines"}, settings)
    assert "First, Park approved & funded. Second, Is it going to snow? Third, Museum stays open." in said["summary"]
    assert [s["title"] for s in said["card"]["stories"]][-1] == "Trees planted" and said["card"]["reading"] is None
    assert (await news.run({"action": "more"}, settings))["summary"] == "Fourth, Trees planted."
    assert "everything" in (await news.run({"action": "more"}, settings))["summary"]
    one = await news.run({"action": "read", "number": 1}, settings)
    assert one["summary"] == "Work starts in spring." and one["card"]["reading"] == 0
    assert "only have 4" in (await news.run({"action": "read", "number": 9}, settings))["summary"]
    routed = await try_route("read the second one", TimerManager())
    assert routed.tool_call["name"] == "news" and routed.tool_call["args"]["number"] == 2


@pytest.mark.parametrize("body", [b"<html>not a feed", b'<!DOCTYPE x [<!ENTITY a "b">]><rss>&a;</rss>', httpx.ConnectError("down")])
@pytest.mark.asyncio
async def test_no_news_is_said_plainly(monkeypatch, settings, body):
    async def download(url):
        if isinstance(body, Exception):
            raise body
        return body

    monkeypatch.setattr(news, "_download", download)
    said = await news.run({"action": "headlines"}, settings)
    assert said["summary"].startswith("I couldn't get the news from")


@pytest.mark.asyncio
async def test_old_headlines_when_the_feed_is_down(monkeypatch, settings):
    async def down(url):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(news, "_download", down)
    url = news.FEEDS["top"][1]
    news._cache[url] = (time.time() - 3 * 3600, news.parse_feed(FEED))
    assert "Park approved" in (await news.run({"action": "headlines"}, settings))["summary"]


# ------------------------------------------------------------------------------------------------ stopwatch, chance
@pytest.mark.asyncio
async def test_stopwatch_stops_carries_on_and_counts_laps(monkeypatch, settings):
    clock = [1000.0]
    monkeypatch.setattr(stopwatch.time, "time", lambda: clock[0])

    async def press(action, seconds=0.0):
        clock[0] += seconds
        return await stopwatch.run({"action": action}, settings)

    await press("start")
    assert (await press("lap", 10))["card"]["laps"] == [10]
    assert (await press("lap", 5))["card"]["laps"] == [10, 5]
    stopped = await press("stop", 5)
    assert stopped["summary"] == "Stopped at 20 seconds." and not stopped["card"]["running"]
    assert (await press("start", 100))["card"]["elapsed"] == 20
    assert (await press("show", 2))["card"]["elapsed"] == 22
    again = (await press("restart"))["card"]
    assert again["running"] and again["elapsed"] == 0 and again["laps"] == []
    assert (await press("reset"))["card"]["laps"] == [] and stopwatch.elapsed() == 0


@pytest.mark.asyncio
async def test_chance_stays_in_range(settings):
    for _ in range(60):
        rolled = (await chance.run({"action": "dice", "count": 3, "sides": 20}, settings))["card"]
        assert len(rolled["dice"]) == 3 and all(1 <= d <= 20 for d in rolled["dice"])
        assert rolled["result"] == str(sum(rolled["dice"])) and rolled["again"] == {"action": "dice", "count": 3, "sides": 20}
        assert 5 <= int((await chance.run({"action": "number", "low": 9, "high": 5}, settings))["card"]["result"]) <= 9
    seen = {(await chance.run({"action": "coin"}, settings))["card"]["result"] for _ in range(80)}
    assert seen == {"Heads", "Tails"}
    assert (await chance.run({"action": "choose", "options": ["pizza", "tacos"]}, settings))["card"]["result"] in {"pizza", "tacos"}
    assert "at least two" in (await chance.run({"action": "choose", "options": ["pizza"]}, settings))["summary"]


# ----------------------------------------------------------------------------------------------------------- lists
@pytest.mark.asyncio
async def test_a_named_list_is_apart_from_the_groceries(settings):
    async def do(action, **args):
        return await lists.run({"action": action, **args}, settings)

    await do("add_grocery", item="milk")
    added = await do("add_grocery", item="batteries", list="hardware store")
    assert added["card"]["focus"] == "hardware store"
    assert [g["name"].lower() for g in added["card"]["groceries"]] == ["milk"]
    assert [i["name"].lower() for i in added["card"]["named"][0]["items"]] == ["batteries"]
    short = await do("add_grocery", item="hooks", list="hardware")  # the only list that fits
    assert [n["name"] for n in short["card"]["named"]] == ["hardware store"]

    item = short["card"]["named"][0]["items"][0]
    ticked = await do("check_grocery", item_id=item["id"])
    assert ticked["card"]["focus"] == "hardware store"
    left = (await do("clear_completed_groceries", list="hardware store"))["card"]
    assert len(left["named"][0]["items"]) == 1 and len(left["groceries"]) == 1
    gone = (await do("delete_list", list="hardware store"))["card"]
    assert gone["named"] == [] and len(gone["groceries"]) == 1


@pytest.mark.asyncio
async def test_an_older_list_file_keeps_its_groceries(settings, tmp_path):
    with sqlite3.connect(tmp_path / "lists.db") as conn:
        conn.execute(
            "CREATE TABLE grocery_items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, qty TEXT NOT NULL DEFAULT '',"
            " checked INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, completed_at REAL)"
        )
        conn.execute("INSERT INTO grocery_items (name, created_at) VALUES ('Eggs', 1)")
    conn.close()
    card = (await lists.run({"action": "list"}, settings))["card"]
    assert [g["name"] for g in card["groceries"]] == ["Eggs"] and card["named"] == []


# ------------------------------------------------------------------------------------------------ what screens need
@pytest.mark.asyncio
async def test_timers_card_shows_and_cancels_a_command_for_later(settings):
    await later_tool.run({"action": "add", "command": "stop the music", "in_seconds": 1800}, settings)
    waiting = timer_card(TimerManager())["later"]
    assert [w["label"] for w in waiting] == ["stop the music"]
    undone = await later_tool.run({"action": "cancel", "id": waiting[0]["id"]}, settings)
    assert undone["card"]["type"] == "timer" and undone["card"]["later"] == [] and LATER.waiting() == []


def test_menu_can_list_routines(client):
    answer = client.post("/api/tools/routines", json={"action": "list"})
    assert answer.status_code == 200 and isinstance(answer.json()["data"]["routines"], list)


@pytest.mark.parametrize("card_type", ["sounds", "stopwatch", "chance"])
def test_new_cards_open_from_the_screen(client, card_type):
    assert client.get(f"/api/cards/{card_type}").json()["card"]["type"] == card_type
