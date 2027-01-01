"""Requests that are easy to get wrong, and what they should do."""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server import day_facts, jellyfin_media, router
from server.action_safety import assess_action
from server.compound import StepResult, merge_reply
from server.llm import _ACTION_CLAIM_RE, _LATER_CLAIM_RE
from server.main import _BARE_REMARK_RE, _FORGET_CHAT_RE, _MORE_RE, _OFFERED_RE, _SPEAK_UP_RE
from server.timers import TimerManager
from server.tools import display, lists, memory, units, weather

FILMS = [
    "Rocky", "Rocky II", "Rocky V", "Spider-Man", "Spider-Man 2", "Ant-Man", "Ant-Man and the Wasp", "Aquaman", "Moana", "Moana 2",
    "Back to the Future", "Back to the Future Part II", "Back to the Future Part III", "The Avengers", "Avengers: Endgame",
    "Guardians of the Galaxy", "Guardians of the Galaxy Vol. 2", "The Emperor's New Groove", "10 Things I Hate About You", "Up",
    "Misery", "The Rock", "Rocketman", "Kung Fu Panda", "Kung Fu Panda 4", "Alvin and the Chipmunks - The Squeakquel (2009) [1080p] [BluRay]",
]
SONGS = {
    "Misery": "Maroon 5", "Good Kid - From The Start (Official Lyric Video)": "Good Kid",
    "Laufey - From The Start (Official Audio)": "", "Rocky Road": "Someone",
    "Elton John - Rocket Man (Official Music Video)": "",
}
ARTISTS = ["Laufey", "Lauv", "Good Kid", "Maroon 5"]


@pytest.fixture(autouse=True)
def _fresh_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jellyfin_media, "_NAME_CACHE", {})
    monkeypatch.setattr(jellyfin_media, "_GENRE_CACHE", {})


def _library() -> httpx.AsyncClient:
    items = [{"Id": f"f{i}", "Name": n, "Type": "Movie"} for i, n in enumerate(FILMS)]
    items += [{"Id": f"a{i}", "Name": n, "Type": "MusicArtist"} for i, n in enumerate(ARTISTS)]
    items.append({"Id": "e0", "Name": "Operation: Take Back the Government Office", "Type": "Episode"})
    items.append({"Id": "t0", "Name": "Severance", "Type": "Series"})
    items += [{"Id": f"s{i}", "Name": n, "Type": "Audio", "Artists": [a] if a else []} for i, (n, a) in enumerate(SONGS.items())]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/MusicGenres":
            return httpx.Response(200, json={"Items": [{"Name": "Rock"}]})
        params = dict(request.url.params)
        kinds = params.get("IncludeItemTypes", "").split(",")
        term = params.get("searchTerm", "").lower()
        found = [i for i in items if i["Type"] in kinds and term in i["Name"].lower()]
        if artist := params.get("ArtistIds"):
            name = next(i["Name"] for i in items if i["Id"] == artist)
            found = [i for i in found if name in i["Artists"]]
        return httpx.Response(200, json={"Items": found})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, plays",
    [
        ("play rocky 2", "Rocky II"), ("play rocky two", "Rocky II"), ("play rocky five", "Rocky V"), ("play rocky", "Rocky"),
        ("play spider man two", "Spider-Man 2"), ("play spider man to", "Spider-Man 2"), ("play spiderman", "Spider-Man"),
        ("play the movie spider man 2", "Spider-Man 2"), ("play back to the future", "Back to the Future"),
        ("play back to the future two", "Back to the Future Part II"), ("play back to the future part three", "Back to the Future Part III"),
        ("play guardians of the galaxy volume two", "Guardians of the Galaxy Vol. 2"), ("play kung fu panda four", "Kung Fu Panda 4"),
        ("play avengers end game", "Avengers: Endgame"), ("play ten things i hate about you", "10 Things I Hate About You"),
        ("play antman", "Ant-Man"), ("play antman and the wasp", "Ant-Man and the Wasp"), ("play rocky one", "Rocky"), ("play up", "Up"),
        ("play emperor snooker", "The Emperor's New Groove"), ("play edver's new groove", "The Emperor's New Groove"),
        ("play alvin and the chipmunks the squeakquel", FILMS[-1]),
    ],
)
async def test_a_film_is_found_however_its_name_was_written_down(said: str, plays: str) -> None:
    async with _library() as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, said)
    assert label == plays and [q["Name"] for q in queue] == [plays]


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["play rocky 7", "play moana three", "play amman", "play wild robot", "play the office"])
async def test_a_film_the_library_lacks_is_not_swapped_for_another(said: str) -> None:
    async with _library() as client:
        assert (await jellyfin_media.resolve(client, "http://jf", {}, said))[0] == []


@pytest.mark.asyncio
async def test_a_song_named_like_a_film_is_still_reachable() -> None:
    async with _library() as client:
        for said, kind in (("play the song misery", "Audio"), ("play misery by maroon 5", "Audio"), ("play the movie misery", "Movie")):
            queue, _label = await jellyfin_media.resolve(client, "http://jf", {}, said)
            assert queue[0]["Type"] == kind, said


@pytest.mark.asyncio
async def test_a_genre_or_a_ripped_song_is_not_the_film_that_sounds_like_it() -> None:
    async with _library() as client:
        for said in ("play some rock", "play rock"):
            queue, label = await jellyfin_media.resolve(client, "http://jf", {}, said)
            assert label == "some rock" and queue[0]["Type"] == "Audio", said
        assert (await jellyfin_media.resolve(client, "http://jf", {}, "play rocket man"))[1].startswith("Elton John")
        assert (await jellyfin_media.resolve(client, "http://jf", {}, "play the movie rocket man"))[1] == "Rocketman"


@pytest.mark.asyncio
async def test_a_season_number_is_not_a_sequel() -> None:
    async with _library() as client:
        assert (await jellyfin_media.resolve(client, "http://jf", {}, "play severance season 2"))[1] == "Severance"


@pytest.mark.asyncio
async def test_a_misheard_artist_still_picks_that_artists_version() -> None:
    async with _library() as client:
        for heard in ("laufey", "lalfi", "lufti"):
            _queue, label = await jellyfin_media.resolve(client, "http://jf", {}, f"play from the start by {heard}")
            assert label.startswith("Laufey"), heard


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["play from the start lofey", "play something by lufti", "play songs by lalfi"])
async def test_a_misheard_artist_is_found_by_sound(said: str) -> None:
    async with _library() as client:
        queue, _label = await jellyfin_media.resolve(client, "http://jf", {}, said)
    assert [q["Name"] for q in queue] == ["Laufey - From The Start (Official Audio)"]


@pytest.mark.asyncio
async def test_an_alarm_only_ever_gets_music() -> None:
    async with _library() as client:
        queue, _label = await jellyfin_media.resolve(client, "http://jf", {}, "misery", music_only=True)
        assert [q["Type"] for q in queue] == ["Audio"]
        assert (await jellyfin_media.resolve(client, "http://jf", {}, "moana", music_only=True))[0] == []


@pytest.mark.asyncio
async def test_a_miss_offers_the_names_that_sound_closest() -> None:
    async with _library() as client:
        assert await jellyfin_media.suggestions(client, "http://jf", {}, "play in-person a group") == ["The Emperor's New Groove"]
        assert {"Aquaman", "Ant-Man"} <= set(await jellyfin_media.suggestions(client, "http://jf", {}, "play amman"))
        assert await jellyfin_media.suggestions(client, "http://jf", {}, "play zzyzx qwrt") == []


@pytest.mark.parametrize("said, asks", [
    ("Let Him Knit.", True), ("Fair amount of gravel.", True), ("Play Bewitched by Laufey.", False), ("Yes.", False),
    ("Get me that song", False), ("Set an alarm for 9 to Yellow by Coldplay", False), ("", False),
])
def test_a_song_is_only_downloaded_when_someone_asked_for_one(said: str, asks: bool) -> None:
    assert (assess_action("media_grabber", {"query": "Let It Be The Beatles"}, said, {}) is not None) is asks


@pytest.mark.parametrize("line", ["Cranked it to 100 \u2014 should be plenty loud now.", "Bumped it up to 65.", "I grabbed that song for you."])
def test_more_ways_of_claiming_something_was_done(line: str) -> None:
    assert _ACTION_CLAIM_RE.search(line)


def test_noted_is_a_claim_wherever_it_is_said() -> None:
    assert _LATER_CLAIM_RE.search("I've noted your preference.")


@pytest.mark.parametrize(
    "said, heard",
    [
        ("Set an alarm for 10, 11 p.m.", "Set an alarm for 10:11 p.m."), ("alarm for 9.13 pm", "alarm for 9:13 pm"),
        ("set an alarm for 9-12 to the song", "set an alarm for 9:12 to the song"),
        ("set alarms for 10, 11 p.m.", "set alarms for 10, 11 p.m."), ("wake me at 6, 30 minutes of music", "wake me at 6, 30 minutes of music"),
        ("the score was 9-12", "the score was 9-12"),
    ],
)
def test_clock_times_split_by_speech_recognition_are_joined(said: str, heard: str) -> None:
    assert router.join_clock_times(said) == heard


EVENING = datetime(2026, 12, 29, 20, 5)


@pytest.mark.parametrize(
    "said, args, hour",
    [
        ("set an alarm for 9:12 to misery", {"hour": 9, "minute": 12}, 21),
        ("set an alarm for 945", {"hour": 9, "minute": 45}, 21),
        ("set an alarm for nine", {"hour": 9, "minute": 0}, 21),
        ("set an alarm for 7 to misery", {"hour": 19, "minute": 0}, 7),
        ("set an alarm for 9:12 a.m.", {"hour": 9, "minute": 12}, 9),
        ("wake me up at 9:12", {"hour": 9, "minute": 12}, 9),
        ("set an alarm for 9:12 tomorrow", {"hour": 9, "minute": 12}, 9),
        ("set an alarm for 9:12", {"hour": 9, "minute": 12, "date": "2026-12-30"}, 9),
        ("set an alarm for when the show starts", {"hour": 9, "minute": 0}, 9),
        ("set an alarm for 21:12", {"hour": 21, "minute": 12}, 21),
        ("set an alarm to play 19 at 9:30", {"hour": 9, "minute": 30}, 21),
    ],
)
def test_an_alarm_with_no_half_of_the_day_is_the_next_time_the_clock_reads_it(said: str, args: dict, hour: int) -> None:
    assert router.next_time_said({"action": "set_alarm", **args}, said, EVENING)["hour"] == hour


def test_only_new_alarms_are_moved() -> None:
    args = {"action": "update_alarm", "hour": 9, "minute": 12}
    assert router.next_time_said(args, "change it to 9:12", EVENING) is args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, place",
    [
        ("Navigate me to Colorado Springs, grab that bag, and off we go before I forget the keys.", "colorado springs"),
        ("Navigate me to Colorado Springs, Colorado.", "colorado springs colorado"),
        ("directions to 12 Main Street, Denver", "12 main street denver"),
        ("navigate to the place that sells wire", "place that sells wire"),
    ],
)
async def test_talk_after_a_place_is_not_part_of_it(said: str, place: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is not None and routed.tool_call["args"]["destination"].removeprefix("the ") == place


@pytest.mark.asyncio
async def test_asking_why_an_alarm_was_cancelled_cancels_nothing() -> None:
    assert await router.try_route("Why did you cancel the alarm? I never told you to do that.", TimerManager()) is None


def test_both_halves_of_a_volume_request_run() -> None:
    assert [c for c, _ in router.split_compound("Send volume to 20% and continue the song.")] == ["Send volume to 20%", "continue the song"]
    assert router.is_multi_step_request("Send volume to 20% and continue the song.")


def test_new_years_without_the_apostrophe() -> None:
    assert day_facts.answer("how many days until new years", EVENING) == "3 days. It's on Friday, January 1st, 2027."


def test_a_compound_reply_answers_the_question_and_reads_well() -> None:
    weather = StepResult("will it rain tomorrow", summary="Maybe. Tomorrow: overcast, high 47, 40 percent chance of rain.", intent="weather")
    play = StepResult("play moana", summary="Playing Moana.", intent="music_play")
    assert merge_reply([weather, play]) == "Maybe. Tomorrow: overcast, high 47, 40 percent chance of rain. Done: playing Moana."
    assert merge_reply([weather]) == weather.summary
    lost = StepResult("play x", ok=False, summary="Sorry, I couldn't find x.", reason="I couldn't find x")
    assert merge_reply([lost]) == "Sorry, I couldn't find x."
    assert merge_reply([StepResult("a", summary="Done."), StepResult("b", summary="Done.")]) == "Done."


@pytest.mark.parametrize("said", ["okay", "yeah okay", "no", "that's right"])
def test_bare_remarks(said: str) -> None:
    assert _BARE_REMARK_RE.fullmatch(said)


@pytest.mark.parametrize("said", ["no stop", "okay play music", "yes turn it off", "norway"])
def test_requests_are_not_bare_remarks(said: str) -> None:
    assert not _BARE_REMARK_RE.fullmatch(said)


def test_a_yes_to_an_offer_is_an_answer() -> None:
    assert _OFFERED_RE.search("I can show you server stats right now with the home tool.")
    assert not _OFFERED_RE.search("Two days until New Year's Eve.")


def test_clearing_the_chat() -> None:
    assert _FORGET_CHAT_RE.fullmatch("clear recent chat history") and _FORGET_CHAT_RE.fullmatch("forget this conversation")
    assert not _FORGET_CHAT_RE.fullmatch("clear the grocery list")


@pytest.mark.parametrize("said", ["i can't hear you you're whispering stop whispering", "you're still whispering", "why are you whispering"])
def test_a_complaint_about_whispering(said: str) -> None:
    assert _SPEAK_UP_RE.fullmatch(said)


def test_a_song_about_whispering_is_not_a_complaint() -> None:
    assert not _SPEAK_UP_RE.fullmatch("stop whispering and play some music")


@pytest.mark.parametrize(
    "said, title, due",
    [
        ("tomorrow morning to take out the trash", "take out the trash", (30, 9, 0)),
        ("to call mom tomorrow morning", "call mom", (30, 9, 0)),
        ("tomorrow at 7 in the morning to run", "run", (30, 7, 0)),
        ("at 7 tomorrow evening to cook", "cook", (30, 19, 0)),
        ("the day after tomorrow to call bob", "call bob", (31, 9, 0)),
        ("to take my medicine in the morning", "take my medicine", (30, 9, 0)),
        ("tomorrow at noon to eat", "eat", (30, 12, 0)),
        ("this evening to lock up", "lock up", (29, 21, 20)),  # 7 PM has gone, so an hour from now
        ("to say good morning to mom tomorrow", "say good morning to mom", (30, 9, 0)),
    ],
)
def test_reminders_for_a_part_of_the_day(said: str, title: str, due: tuple[int, int, int]) -> None:
    got, when = lists.split_due(said)
    at = datetime.fromtimestamp(lists.parse_due(when, datetime(2026, 12, 29, 20, 20))[0])
    assert (got, (at.day, at.hour, at.minute)) == (title, due)


def test_next_week_and_midnight_after_a_night_out() -> None:
    ref = datetime(2026, 12, 29, 20, 20)
    assert datetime.fromtimestamp(lists.parse_due("next week", ref)[0]) == datetime(2027, 1, 5, 9, 0)
    assert datetime.fromtimestamp(lists.parse_due("friday night at 12", ref)[0]) == datetime(2027, 1, 2, 0, 0)


@pytest.mark.asyncio
async def test_cancel_my_reminder(tmp_path) -> None:
    settings = SimpleNamespace(data_dir=str(tmp_path))
    routed = await router.try_route("cancel my reminder", TimerManager())
    assert routed.tool_call["args"] == {"action": "delete_reminder", "title": ""}

    async def run(**args):
        return (await lists.run(args, settings))["summary"]

    assert await run(action="delete_reminder", title="") == "You have no reminders."
    await run(action="add_reminder", title="pay rent")
    await run(action="add_reminder", title="call mom")
    assert await run(action="delete_reminder", title="") == "Which one: call mom or pay rent?"
    await run(action="delete_reminder", title="call mom")
    assert "pay rent" in await run(action="delete_reminder", title="")
    assert await run(action="delete_reminder", title="") == "You have no reminders."


@pytest.mark.asyncio
@pytest.mark.parametrize("said, intent", [("what reminders do I have", "reminder_show"), ("what is on my shopping list", "list_show")])
async def test_asking_for_a_list(said: str, intent: str) -> None:
    assert (await router.try_route(said, TimerManager())).intent == intent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, args, frame",
    [
        ("dim the screen", {"action": "brightness_change", "level": -25}, {"type": "display_mode", "mode": "brightness", "delta": -25}),
        ("make the screen a little brighter", {"action": "brightness_change", "level": 25}, {"type": "display_mode", "mode": "brightness", "delta": 25}),
        ("set the brightness to thirty percent", {"action": "brightness", "level": 30}, {"type": "display_mode", "mode": "brightness", "level": 30}),
        ("increase the brightness by 10", {"action": "brightness_change", "level": 10}, {"type": "display_mode", "mode": "brightness", "delta": 10}),
        ("turn off the screen", {"action": "screen_off"}, {"type": "sleep"}),
    ],
)
async def test_the_screen_by_voice(monkeypatch, said: str, args: dict, frame: dict) -> None:
    sent: list[dict] = []

    async def send(payload: dict) -> bool:
        sent.append(payload)
        return True

    monkeypatch.setattr(display.UI_BUS, "send", send)
    routed = await router.try_route(said, TimerManager())
    assert routed.tool_call == {"name": "display", "args": args}
    await display.run(args, SimpleNamespace())
    assert sent == [frame]


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["set the bedroom light brightness to 30", "turn off the tv screen", "dim the lights", "set the brightness of the lamp to 40"])
async def test_lights_are_not_the_screen(said: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is None or routed.intent != "display"


@pytest.mark.asyncio
async def test_half_volume() -> None:
    assert (await router.try_route("set the volume to half", TimerManager())).reply == "Volume set to 50 percent."


def test_checking_how_it_works_runs_nothing() -> None:
    said = "It goes on playing songs for me from the library when this one ends, right? Until I stop it."
    assert not router.is_multi_step_request(said)
    assert router.is_multi_step_request("turn off the lights and play some music")


def test_a_misheard_jellyfin_is_not_the_title() -> None:
    assert jellyfin_media.parse_request("play mr brightside from music and jelly fit").title == "mr brightside"


MORNING = datetime(2026, 12, 29, 9, 0)


@pytest.mark.parametrize(
    "said, hour, want",
    [
        ("set an alarm for 6am", 6, 6), ("set an alarm for 6:30am", 6, 6), ("alarm for 6a.m.", 6, 6),
        ("I need an alarm at 7 for the gym", 7, 7), ("I need an alarm at 11", 23, 11), ("I need an alarm at 2", 2, 14),
    ],
)
def test_the_half_of_the_day_is_kept(said: str, hour: int, want: int) -> None:
    minute = 30 if ":30" in said else 0
    assert router.next_time_said({"action": "set_alarm", "hour": hour, "minute": minute}, said, MORNING)["hour"] == want


@pytest.mark.parametrize(
    "said", ["remind me on January 5, 10 am to call mom", "change the alarm for 5-10 minutes later", "remind me on the 5, 10 am to call"]
)
def test_dates_and_ranges_are_not_clock_times(said: str) -> None:
    assert router.join_clock_times(said) == said


@pytest.mark.asyncio
async def test_a_range_of_minutes_sets_no_alarm() -> None:
    routed = await router.try_route("set an alarm for 5-10 minutes from now", TimerManager())
    assert routed is None or "5:10" not in routed.reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, place",
    [
        ("directions to the Shell station, off I-95", "shell station off i-95"),
        ("take me to Target, Oak Hill Mall", "target oak hill mall"),
        ("navigate to the corner of Oak, Elm and Main", "corner of oak elm and main"),
    ],
)
async def test_whole_addresses(said: str, place: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed.tool_call["args"]["destination"].removeprefix("the ").replace("i 95", "i-95") == place


@pytest.mark.parametrize(
    "said",
    [
        "play Keep Calm and Continue", "play Sit Down and Mute by Fall Out Boy",
        "what's the difference between increase and decrease", "add milk and increase to my shopping list",
    ],
)
def test_titles_stay_whole(said: str) -> None:
    assert len(router.split_compound(said)) == 1


def test_real_second_commands_still_split() -> None:
    assert len(router.split_compound("set the volume to 10 percent and continue the song")) == 2


@pytest.mark.parametrize("said", ["rip Hey Jude", "I want Too Sweet", "can you pull up Too Sweet", "the Hozier one", "more Hozier please"])
def test_asking_for_a_song_in_other_words(said: str) -> None:
    assert assess_action("media_grabber", {"query": "Too Sweet Hozier"}, said) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["why not cancel the alarm", "who cares, cancel the alarm"])
async def test_a_blunt_cancel_is_still_a_cancel(said: str) -> None:
    timers = TimerManager()
    await timers.add_alarm(7, 0)
    routed = await router.try_route(said, timers)
    assert routed is not None and routed.intent == "cancel_alarm"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, args",
    [
        ("weather this weekend", {"action": "forecast", "day": "weekend"}),
        ("what's the weather on friday", {"action": "forecast", "day": "friday"}),
        ("is it going to rain this weekend", {"action": "current", "day": "weekend", "ask": "rain"}),
        ("when is sunset", {"action": "current", "day": "today", "ask": "sunset"}),
        ("what time does the sun come up tomorrow", {"action": "current", "day": "tomorrow", "ask": "sunrise"}),
        ("what is the high today", {"action": "current", "day": "today"}),
        ("how cold will it get tonight", {"action": "current", "day": "tonight"}),
        ("is it cold out", {"action": "current"}),
        ("is it raining", {"action": "current"}),
    ],
)
async def test_weather_questions(said: str, args: dict[str, Any]) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is not None and routed.tool_call == {"name": "weather", "args": args}


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["is it cold", "weather in denver on friday", "weather next weekend"])
async def test_weather_questions_left_to_the_model(said: str) -> None:
    assert await router.try_route(said, TimerManager()) is None


def _day(when: str, precip: int = 0) -> dict[str, Any]:
    return {"date": when, "high": 45, "low": 30, "precip": precip, "icon": "cloudy", "condition": "Overcast", "snow_inches": 0,
            "sunrise": f"{when}T07:50", "sunset": f"{when}T17:05"}


def test_the_weekend_is_saturday_and_sunday() -> None:
    week = [_day(f"2026-12-{n}") for n in (29, 30, 31)] + [_day(f"2027-01-0{n}", 60 if n == 3 else 0) for n in range(1, 8)]
    card = {"daily": week}
    said = weather.forecast_summary(card, {"day": "weekend"}, date(2026, 12, 29))
    assert said.startswith("Saturday: ") and "Sunday: " in said and "Friday" not in said
    assert weather.forecast_summary(card, {"day": "weekend", "ask": "rain"}, date(2026, 12, 29)).startswith("Probably, yes. Sunday")
    on_sunday = weather.forecast_summary({"daily": week[5:]}, {"day": "weekend"}, date(2027, 1, 3))
    assert on_sunday.startswith("Today: ") and "Saturday" not in on_sunday


def test_sunset_and_sunrise() -> None:
    card = {"daily": [_day("2020-06-01"), _day("2020-06-02")]}
    assert weather.forecast_summary(card, {"day": "today", "ask": "sunset"}, date(2020, 6, 1)) == "The sun set at 5:05 PM."
    assert weather.forecast_summary(card, {"day": "today", "ask": "sunrise"}, date(2020, 6, 1)) == "The sun comes up at 7:50 AM tomorrow."
    assert weather.forecast_summary(card, {"day": "tomorrow", "ask": "sunset"}, date(2020, 6, 1)) == "The sun sets at 5:05 PM tomorrow."


@pytest.mark.asyncio
async def test_clear_my_reminders(tmp_path: Any) -> None:
    routed = await router.try_route("clear all my reminders", TimerManager())
    assert routed.tool_call == {"name": "lists", "args": {"action": "clear_reminders"}}
    settings = SimpleNamespace(data_dir=str(tmp_path))
    assert (await lists.run({"action": "clear_reminders"}, settings))["summary"] == "You have no reminders."
    for title in ("call mom", "take out the trash"):
        await lists.run({"action": "add_reminder", "title": title}, settings)
    assert (await lists.run({"action": "clear_reminders"}, settings))["summary"] == "Deleted all 2 reminders."
    assert (await lists.run({"action": "clear_reminders"}, settings))["summary"] == "You have no reminders."


@pytest.mark.parametrize("said", ["what's in my download queue", "did the download finish?", "is my download done", "how is the download going"])
def test_asking_after_a_download_starts_none(said: str) -> None:
    assert router.asks_about_downloads(said) and not router.is_multi_step_request(said)


@pytest.mark.parametrize("said", ["download the song too sweet by hozier", "can you download too sweet", "how do you download a song"])
def test_a_download_is_still_a_download(said: str) -> None:
    assert not router.asks_about_downloads(said)


def test_degrees_mean_the_other_scale() -> None:
    assert units.answer("72 degrees in celsius")["summary"] == "72 degrees Fahrenheit is 22.22 degrees Celsius."
    assert units.answer("20 degrees in fahrenheit")["summary"].startswith("20 degrees Celsius is 68 ")


@pytest.mark.parametrize("said, name", [("call me Dave", "Dave"), ("my name is Dave", "Dave"), ("call me mary ann", "Mary Ann")])
def test_a_name_is_remembered(said: str, name: str) -> None:
    intent, args = memory.parse_voice(said.lower(), said)
    assert intent == "memory_remember" and (args["key"], args["value"]) == ("name", name)


@pytest.mark.parametrize("said", ["call me back", "call me a cab", "call me when it is done", "my name is on the list"])
def test_other_calls_are_not_names(said: str) -> None:
    assert memory.parse_voice(said, said) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said", ["how much is left in the movie", "how much time is left in this episode", "how long is this movie", "when does this movie end"]
)
async def test_how_much_of_the_movie_is_left(said: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is not None and routed.tool_call == {"name": "music", "args": {"action": "time_left"}}


@pytest.mark.asyncio
async def test_small_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    async def send(frame: dict[str, Any]) -> bool:
        sent.append(frame)
        return True

    monkeypatch.setattr(display.UI_BUS, "send", send)
    routed = await router.try_route("turn off your microphone", TimerManager())
    await display.run(routed.tool_call["args"], SimpleNamespace())
    assert sent == [{"type": "display_mode", "mode": "mic_off"}]
    assert (await router.try_route("stop listening", TimerManager())).intent == "cancel"
    assert (await router.try_route("rewind a bit", TimerManager())).tool_call["args"] == {"action": "seek", "offset_seconds": -30}
    assert (await router.try_route("who sings this", TimerManager())).intent == "music_now"


def test_one_alarm_is_not_every_day() -> None:
    call = {"action": "set_alarm", "hour": 7, "minute": 0, "repeat_daily": True}
    assert "repeat_daily" not in router.next_time_said(call, "wake me up with something relaxing at 7")
    for said in ("wake me up at 7 every day", "an alarm for 7 on weekdays", "set a daily alarm for 7", "yes"):
        assert router.next_time_said(call, said)["repeat_daily"] is True


def test_the_time_difference() -> None:
    from zoneinfo import ZoneInfo

    here = datetime(2026, 12, 29, 20, 0, tzinfo=ZoneInfo("America/Denver")).astimezone()
    there = here.astimezone(ZoneInfo("Asia/Tokyo")).utcoffset() - here.utcoffset()
    said = day_facts.answer("what's the time difference between here and tokyo", here)
    assert said == f"Tokyo is {there.total_seconds() / 3600:g} hours ahead of us."
    assert day_facts.answer("what's the time difference between here and narnia", here) is None


def test_music_in_a_room_is_just_music() -> None:
    assert jellyfin_media.parse_request("play some music in the bedroom").title == ""
    assert "kitchen" in jellyfin_media.parse_request("play dinner in the kitchen").title


@pytest.mark.asyncio
async def test_weather_shortcuts_answer_the_whole_question() -> None:
    assert await router.try_route("tell me about the weather and the news", TimerManager()) is None
    routed = await router.try_route("is it going to be windy tomorrow", TimerManager())
    assert routed.tool_call["args"] == {"action": "current", "day": "tomorrow", "ask": "wind"}
    card = {"daily": [{**_day("2026-12-29"), "wind": 8}, {**_day("2026-12-30"), "wind": 24}]}
    assert weather.forecast_summary(card, routed.tool_call["args"], date(2026, 12, 29)) == "Yes, winds up to 24 miles an hour tomorrow."


@pytest.mark.asyncio
async def test_a_reminder_for_tomorrow_at_noon() -> None:
    routed = await router.try_route("set a reminder for tomorrow at noon to call the dentist", TimerManager())
    assert routed.tool_call["args"]["title"] == "call the dentist"


@pytest.mark.asyncio
async def test_taking_something_off_the_list_does_not_delete_a_list() -> None:
    routed = await router.try_route("delete the eggs from my list", TimerManager())
    assert routed.tool_call["args"]["action"] == "remove_grocery" and "eggs" in routed.tool_call["args"]["item"]
    routed = await router.try_route("delete the packing list", TimerManager())
    assert routed.tool_call["args"] == {"action": "delete_list", "list": "packing"}


@pytest.mark.asyncio
async def test_a_timer_with_a_name_but_no_length_asks() -> None:
    timers = TimerManager()
    routed = await router.try_route("set a timer for the pasta", timers)
    assert routed.reply == "How long should the pasta timer be?" and not timers.list_active()
    assert (await timers.add_timer(60, label="pasta timer")).label == "pasta"
    assert (await timers.add_timer(60, label="Timer")).label == "Timer"


@pytest.mark.asyncio
async def test_a_time_said_afterwards_belongs_to_the_same_reminder(tmp_path: Any) -> None:
    settings = SimpleNamespace(data_dir=str(tmp_path))
    await lists.run({"action": "add_reminder", "title": "call mom"}, settings)
    added = await lists.run({"action": "add_reminder", "title": "call mom", "due": "today at 12:01 am"}, settings)
    assert added["summary"] == "Reminder added: call mom for Tomorrow, 12:01 AM."  # that time is over for today
    assert (await lists.run({"action": "clear_reminders"}, settings))["summary"] == "Deleted reminder: call mom."
    assert (await lists.run({"action": "clear_reminders"}, settings))["summary"] == "You have no reminders."


@pytest.mark.asyncio
async def test_the_eggs_are_eggs(tmp_path: Any) -> None:
    settings = SimpleNamespace(data_dir=str(tmp_path))
    await lists.run({"action": "add_grocery", "item": "eggs"}, settings)
    assert (await lists.run({"action": "remove_grocery", "item": "the eggs"}, settings))["summary"] == "Removed eggs from your grocery list."


@pytest.mark.asyncio
async def test_pause_it_is_the_timer_when_nothing_plays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router, "_music_playing", lambda: False)
    timers = TimerManager()
    await timers.add_timer(300)
    assert "Paused your timer" in (await router.try_route("pause it", timers)).reply
    assert (await router.try_route("pause it", TimerManager())).intent == "media_pause"


@pytest.mark.asyncio
async def test_cancelled_names_read_well() -> None:
    timers = TimerManager()
    await timers.add_timer(300)
    assert (await router.try_route("cancel it", timers)).reply == "Cancelled your timer."
    await timers.add_alarm(6, 30)
    assert (await router.try_route("cancel it", timers)).reply == "Cancelled your 6:30 AM alarm."


def test_more_after_a_volume_change() -> None:
    for said in ("a little more", "more", "even more", "a bit more", "again", "keep going"):
        assert _MORE_RE.fullmatch(said), said
    for said in ("more milk", "play it again", "no", "a little"):
        assert not _MORE_RE.fullmatch(said), said


@pytest.mark.asyncio
@pytest.mark.parametrize(("said", "tool", "args"), [
    ("make a note buy new filters", "lists", {"action": "add_reminder", "title": "buy new filters", "due": ""}),
    ("make a note that i need to call the plumber", "lists", {"action": "add_reminder", "title": "call the plumber", "due": ""}),
    ("note to self call the bank", "lists", {"action": "add_reminder", "title": "call the bank", "due": ""}),
    ("what reminders do i have", "lists", {"action": "list_reminders"}),
    ("what notes do i have", "lists", {"action": "list_reminders"}),
    ("how do i get to walmart", "directions", {"destination": "walmart"}),
    ("is there traffic on the way to boulder", "directions", {"destination": "boulder"}),
    ("what's the uv index", "weather", {"action": "current", "day": "today", "ask": "uv"}),
    ("will i need sunscreen tomorrow", "weather", {"action": "current", "day": "tomorrow", "ask": "uv"}),
    ("what's the air quality", "weather", {"action": "current", "day": "today", "ask": "air"}),
    ("how's the air outside today", "weather", {"action": "current", "day": "today", "ask": "air"}),
    ("what's the weather in tokyo tomorrow", "weather", {"action": "current", "day": "tomorrow", "location": "tokyo"}),
    ("play it on repeat", "music", {"action": "repeat", "mode": "one"}),
    ("repeat the queue", "music", {"action": "repeat", "mode": "all"}),
    ("speak slower", "persona", {"action": "pace", "pace": "slower"}),
    ("talk a little faster", "persona", {"action": "pace", "pace": "faster"}),
    ("you're talking too quickly", "persona", {"action": "pace", "pace": "slower"}),
    ("you talk too slow", "persona", {"action": "pace", "pace": "faster"}),
])
async def test_a_tool_answers_instead_of_a_guess(said: str, tool: str, args: dict[str, Any]) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is not None and routed.tool_call == {"name": tool, "args": args}


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["how do i get to sleep", "how do i get to the next level", "slow down the fan", "what is air made of"])
async def test_not_directions_or_speech(said: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is None or (routed.tool_call or {}).get("name") not in {"directions", "persona", "weather"}


@pytest.mark.asyncio
async def test_my_photos_are_mine() -> None:
    for said in ("show me my photos", "how do i get to my photos", "can i see our pictures"):
        assert (await router.try_route(said, TimerManager())).extra["slideshow_source"] == "immich", said


@pytest.mark.asyncio
async def test_reminders_are_read_out(tmp_path: Any) -> None:
    settings = SimpleNamespace(data_dir=str(tmp_path))
    assert (await lists.run({"action": "list_reminders"}, settings))["summary"] == "You have no reminders."
    await lists.run({"action": "add_reminder", "title": "buy filters"}, settings)
    await lists.run({"action": "add_reminder", "title": "call mom", "due": "tomorrow at 5 pm"}, settings)
    said = (await lists.run({"action": "list_reminders"}, settings))["summary"]
    assert said == "You have 2 reminders: buy filters; call mom, Tomorrow, 5:00 PM."


def test_uv_answer() -> None:
    args = {"action": "current", "day": "tomorrow", "ask": "uv"}
    say = lambda uv: weather.forecast_summary({"daily": [_day("2026-12-29"), {**_day("2026-12-30"), "uv": uv}]}, args, date(2026, 12, 29))  # noqa: E731
    assert say(2) == "The UV index peaks at 2 tomorrow, which is low, so you won't need sunscreen."
    assert "wear sunscreen" in say(8)


@pytest.mark.asyncio
async def test_air_quality(monkeypatch: pytest.MonkeyPatch) -> None:
    real = httpx.AsyncClient

    def client(reply: httpx.Response) -> Any:
        return lambda **kw: real(transport=httpx.MockTransport(lambda request: reply))

    monkeypatch.setattr(weather.httpx, "AsyncClient", client(httpx.Response(200, json={"current": {"us_aqi": 59}})))
    assert (await weather._air_answer("")).endswith("is 59, which is moderate.")
    monkeypatch.setattr(weather.httpx, "AsyncClient", client(httpx.Response(200, json={"current": {"us_aqi": None}})))
    assert "no air quality reading" in await weather._air_answer("")


@pytest.mark.asyncio
async def test_speaking_pace_is_kept(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.personas import PersonaState
    from server.tools import persona

    state = PersonaState()
    state.attach(tmp_path / "persona.json", tmp_path)
    monkeypatch.setattr(persona, "PERSONA", state)
    before = state.for_device(None).speed
    assert "slower" in (await persona.run({"action": "pace", "pace": "slower"}, SimpleNamespace()))["summary"]
    assert state.for_device(None).speed == pytest.approx(before - 0.1)
    for _ in range(6):
        said = (await persona.run({"action": "pace", "pace": "slower"}, SimpleNamespace()))["summary"]
    assert said == "This is as slow as I can talk." and state.for_device(None).speed == 0.7


def test_seasons_and_height() -> None:
    assert "24 weeks and 6 days" in day_facts.answer("how many weeks until summer", datetime(2026, 12, 29, 12))
    assert units.quick("what's 5 feet 10 in centimeters") == "70 inches is 177.8 centimetres."
    assert units.quick("6 foot 2 inches to cm") == "74 inches is 187.96 centimetres."


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [
    "am i free on saturday", "what's on my calendar on saturday", "what do i have on saturday", "am i busy this saturday", "what am i doing saturday",
])
async def test_a_weekday_on_the_calendar(said: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed.tool_call == {"name": "calendar", "args": {"action": "day", "day": "saturday"}}


@pytest.mark.asyncio
async def test_the_calendar_answers_for_that_day(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    from server.tools import calendar as cal

    zone = ZoneInfo("America/Denver")
    monkeypatch.delenv(cal.ENV_VAR, raising=False)
    monkeypatch.setattr(cal, "_now", lambda tz: datetime(2026, 12, 29, 12, tzinfo=zone))  # a Tuesday
    monkeypatch.setattr(cal, "_tz_from_config", lambda: zone)
    asked: list[Any] = []

    def local(settings: Any, start: datetime, end: datetime, tz: Any) -> list[Any]:
        asked.append((start.date().isoformat(), (end - start).days))
        when = start.replace(hour=15)
        return [cal.Occurrence(title="Dentist", location="", start=when, end=when.replace(hour=16), all_day=False, calendar="Home")] if start.day == 2 else []

    monkeypatch.setattr(cal, "_local_events", local)
    settings = SimpleNamespace(data_dir=str(tmp_path))
    out = await cal.run({"action": "day", "day": "saturday"}, settings)
    assert out["summary"].startswith("You have 1 event on Saturday: Dentist") and out["card"]["title"] == "Saturday"
    assert asked == [("2027-01-02", 1)]
    assert "on Friday. You're free." in (await cal.run({"action": "free", "day": "on friday"}, settings))["summary"]
    assert (await cal.run({"action": "free", "day": "saturday", "time": "15:30"}, settings))["summary"].startswith("No, you have Dentist")
    assert "Friday, January 15" in (await cal.run({"action": "day", "day": "january 15"}, settings))["summary"]
    assert "Nothing on tomorrow" in (await cal.run({"action": "day", "day": "tomorrow"}, settings))["summary"]
    assert "couldn't work out" in (await cal.run({"action": "day", "day": "someday"}, settings))["summary"]


def test_forget_finds_the_fact_by_its_words(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from server import memory as store

    monkeypatch.setattr(store, "_DB_OVERRIDE", tmp_path / "memory.db")
    store.remember("car", "parked on level 3", "personal")
    store.remember("bike", "parked on level 4", "personal")
    assert store.forget("car parked level 9") == 0
    assert store.forget("car parked level 3") == 1
    assert [f["key"] for f in store.recall()] == ["bike"]


def test_no_sunscreen_after_dark() -> None:
    args = {"action": "current", "day": "today", "ask": "uv"}
    card = {"daily": [{**_day("2020-06-01"), "uv": 9, "sunset": "2020-06-01T20:50"}]}
    assert weather.forecast_summary(card, args, date(2020, 6, 1)) == "The sun is down, so no sunscreen needed. The UV index peaked at 9 today."


def test_a_movie_is_not_called_a_track() -> None:
    assert "track" not in router.fast_ack_for("download the movie dune") and "track" in router.fast_ack_for("download levitating")


@pytest.mark.asyncio
async def test_repeating_reminders_are_reminders_too(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.routines import ROUTINES, RoutineStore

    store = RoutineStore()
    daily = {"kind": "time", "time": "08:00", "days": list(range(7))}
    store.create("take my vitamins", daily, [{"say": "Reminder: take my vitamins."}])
    store.create("take out the trash", {**daily, "days": [3]}, [{"say": "Reminder: take out the trash."}])
    store.create("vitamins playlist", daily, [{"say": "Good morning."}])
    monkeypatch.setattr(ROUTINES, "store", store)
    settings = SimpleNamespace(data_dir=str(tmp_path))
    said = (await lists.run({"action": "list_reminders"}, settings))["summary"]
    assert said.startswith("You have 2 reminders: ") and "take my vitamins, every day at 8:00 AM" in said
    assert "Which one" in (await lists.run({"action": "delete_reminder", "title": "take"}, settings))["summary"]
    said = (await lists.run({"action": "delete_reminder", "title": "vitamins"}, settings))["summary"]
    assert said == "Deleted the repeating reminder: take my vitamins."
    assert sorted(r.name for r in store.list()) == ["take out the trash", "vitamins playlist"]


@pytest.mark.asyncio
async def test_the_last_reminder(tmp_path: Any) -> None:
    settings = SimpleNamespace(data_dir=str(tmp_path))
    await lists.run({"action": "add_reminder", "title": "buy filters"}, settings)
    await lists.run({"action": "add_reminder", "title": "call mom"}, settings)
    routed = await router.try_route("delete my last reminder", TimerManager())
    assert (await lists.run(routed.tool_call["args"], settings))["summary"] == "Deleted reminder: call mom."


@pytest.mark.asyncio
async def test_screen_on_is_not_a_light() -> None:
    for said in ("turn on the screen", "turn the screen back on", "please turn on the display"):
        routed = await router.try_route(said, TimerManager())
        assert routed.intent == "display" and routed.tool_call is None, said
    assert (await router.try_route("turn on the tv", TimerManager())).intent == "home_control"


@pytest.mark.parametrize(("due", "now", "hour", "day"), [
    ("at 1 at night", 20, 1, 30), ("tomorrow night at 2", 20, 2, 31), ("tonight at 2", 20, 2, 30), ("tonight at 2", 1, 2, 29),
    ("tonight at 9", 20, 21, 29), ("at 9 at night", 20, 21, 29), ("tomorrow night at 8", 20, 20, 30),
])
def test_the_small_hours_are_night(due: str, now: int, hour: int, day: int) -> None:
    when, _ = lists.parse_due(due, datetime(2026, 12, 29, now, 0))
    got = datetime.fromtimestamp(when)
    assert (got.hour, got.day) == (hour, day)


@pytest.mark.asyncio
async def test_a_note_keeps_a_time_that_was_said() -> None:
    for said in ("make a note to call mom tomorrow at 5pm", "take a note remind me to call mom tomorrow at 5pm"):
        args = (await router.try_route(said, TimerManager())).tool_call["args"]
        assert args["title"] == "call mom" and "tomorrow" in args["due"], said
    routed = await router.try_route("write this down and email it", TimerManager())
    assert routed is None or routed.intent != "reminder_add"


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [
    "how do i get to my photos", "how do i get to level 5 in this game", "how do i get to fall asleep", "how do i get to the lights",
    "traffic to my website is down",
])
async def test_not_a_drive(said: str) -> None:
    routed = await router.try_route(said, TimerManager())
    assert routed is None or routed.intent != "directions"


@pytest.mark.asyncio
async def test_a_place_and_a_day_is_not_the_weather_at_home() -> None:
    for said in ("what's the weather for boise on friday", "weather at yosemite saturday"):
        routed = await router.try_route(said, TimerManager())
        assert routed is None or "location" in routed.tool_call["args"], said
    assert (await router.try_route("what's the weather for friday", TimerManager())).tool_call["args"]["day"] == "friday"


def test_which_day_on_the_calendar() -> None:
    from server.tools.calendar import _which_day

    tuesday = date(2026, 12, 29)
    assert _which_day("tuesday", tuesday) == tuesday
    assert _which_day("next friday", tuesday) == date(2027, 1, 1)
    assert _which_day("2027-01-05", tuesday) == date(2027, 1, 5)
    assert _which_day("2027-13-05", tuesday) is None


@pytest.mark.asyncio
async def test_clearing_says_what_still_repeats(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.routines import ROUTINES, RoutineStore

    store = RoutineStore()
    monkeypatch.setattr(ROUTINES, "store", store)
    settings = SimpleNamespace(data_dir=str(tmp_path))
    store.create("take my vitamins", {"kind": "time", "time": "08:00", "days": list(range(7))}, [{"say": "Reminder: take my vitamins."}])
    await lists.run({"action": "add_reminder", "title": "call mom"}, settings)
    assert (await lists.run({"action": "delete_reminder"}, settings))["summary"] == "Which one: call mom or take my vitamins?"
    said = (await lists.run({"action": "clear_reminders"}, settings))["summary"]
    assert said == "Deleted reminder: call mom. Still repeating: take my vitamins, every day at 8:00 AM."
    assert "Nothing to clear. Still repeating" in (await lists.run({"action": "clear_reminders"}, settings))["summary"]
    assert (await lists.run({"action": "delete_reminder"}, settings))["summary"] == "Deleted the repeating reminder: take my vitamins."
