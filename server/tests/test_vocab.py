"""Vocabulary prompt, conservative post-ASR corrector and the Jellyfin refresh helper."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from server.vocab import VOCAB, Vocabulary, current_prompt, refresh_from_jellyfin

ARTISTS = [
    "Laufey", "Adele", "Billie Eilish", "Taylor Swift", "Lorde", "Radiohead", "Queen", "Fleetwood Mac",
    "Arctic Monkeys", "Good Kid", "Hozier", "Khruangbin", "Tame Impala", "Mitski", "Phoebe Bridgers",
    "Sabrina Carpenter", "Chappell Roan", "Gracie Abrams", "Olivia Rodrigo", "Dua Lipa", "Muse", "Yes", "Cher",
    "Drake", "Prince", "Sade", "Bastille", "Beck", "Blur", "Pulp", "Oasis", "Genesis", "Kansas", "Boston",
]
ALBUMS = ["Bewitched", "Everything I Know About Love", "Folklore", "Rumours", "Emperor's New Groove", "Thriller"]


@pytest.fixture()
def vocab() -> Vocabulary:
    v = Vocabulary()
    v.register("artist", ARTISTS)
    v.register("album", ALBUMS)
    v.register("room", ["Kitchen", "Living Room", "Bedroom", "Bathroom"])
    return v


# -- required regressions ------------------------------------------------------------------------------------------


def test_pet_dye_becomes_pad_thai(vocab: Vocabulary) -> None:
    assert vocab.correct("pet dye recipe") == "pad thai recipe"
    assert vocab.correct("what is the pet dye recipe") == "what is the pad thai recipe"
    assert vocab.correct("Give me a recipe for pet dye.") == "Give me a recipe for pad thai."


@pytest.mark.parametrize("heard", ["lowfey", "lafay", "laufy", "lowfy"])
def test_laufey_mishearings_are_corrected(vocab: Vocabulary, heard: str) -> None:
    assert vocab.correct(f"play from the start by {heard}") == "play from the start by laufey"


def test_laufey_keeps_sentence_case(vocab: Vocabulary) -> None:
    assert vocab.correct("Play something by Lafay.") == "Play something by Laufey."


def test_plain_sentence_is_byte_identical(vocab: Vocabulary) -> None:
    for text in ("what is the weather today", "What is the weather today?", "  odd   spacing  here "):
        assert vocab.correct(text) == text


@pytest.mark.parametrize(
    "heard,expected",
    [
        ("how do I make tick a masala", "how do I make tikka masala"),
        ("recipe for car bonara", "recipe for carbonara"),
        ("give me a bee beam bop recipe", "give me a bibimbap recipe"),
        ("recipe for shock shoka", "recipe for shakshuka"),
        ("how to make fuh", "how to make pho"),
        ("recipe for ram in", "recipe for ramen"),
        ("how do i make bun me", "how do i make banh mi"),
        ("recipe for chicken tick a masala", "recipe for chicken tikka masala"),
        ("play some radio head", "play some radiohead"),
        ("play something by billy ilish", "play something by Billie Eilish"),
        ("who is lowfey", "who is laufey"),
        ("play bewitch by lowfey", "play bewitch by laufey"),
        # Hypotheses actually produced by distil-small.en on degraded synthetic Echo audio (offline eval).
        ("Play from the start by LORFIE", "Play from the start by Laufey"),
        ("Play something by LORFY.", "Play something by Laufey."),
        ("Play from the Start by Laufi.", "Play from the Start by Laufey."),
        ("Play some hosier.", "Play some hozier."),
        ("What is the recipe for bibimbab?", "What is the recipe for bibimbap?"),
        ("recipe for ban my sandwiches.", "recipe for banh mi sandwiches."),
        ("Give me a recipe for chicken teaker masala.", "Give me a recipe for chicken tikka masala."),
        ("Give me a Kim Chai fried rice recipe.", "Give me a Kimchi fried rice recipe."),
        ("Play the album Rumors by Fleetwood Mac.", "Play the album Rumours by Fleetwood Mac."),
        ("Show me a foe recipe.", "Show me a pho recipe."),
        ("How do you make Philafel?", "How do you make Falafel?"),
    ],
)
def test_more_real_style_mishearings(vocab: Vocabulary, heard: str, expected: str) -> None:
    assert vocab.correct(heard) == expected


def test_correct_detailed_reports_what_changed(vocab: Vocabulary) -> None:
    text, fixes = vocab.correct_detailed("what is the pet dye recipe")
    assert text == "what is the pad thai recipe"
    assert [(f.original, f.replacement, f.category) for f in fixes] == [("pet dye", "pad thai", "dish")]


def test_correct_without_registered_name_does_nothing() -> None:
    bare = Vocabulary()
    assert bare.correct("play from the start by lowfey") == "play from the start by lowfey"
    # Dishes are static, so the recipe case still works on a bare vocabulary.
    assert bare.correct("pet dye recipe") == "pad thai recipe"


def test_empty_vocabulary_is_a_noop() -> None:
    empty = Vocabulary(load_static=False)
    assert empty.correct("pet dye recipe") == "pet dye recipe"
    assert empty.current_prompt().startswith("Glossary: Torva")


# -- context and false positives ------------------------------------------------------------------------------------

ORDINARY_SENTENCES = [
    "what is the weather today",
    "what time is it",
    "turn on the kitchen lights",
    "turn off the bedroom lights",
    "set a timer for ten minutes",
    "set an alarm for seven thirty",
    "what is the bad day forecast",
    "bad day at work",
    "I had a really bad day",
    "how long do I cook rice",
    "how long should I roast a chicken",
    "roast a chicken for dinner",
    "what should I make for dinner tonight",
    "what is a good recipe for dinner",
    "give me a recipe for banana bread",
    "how do I make a cup of tea",
    "make me a sandwich",
    "order a pizza for lunch",
    "I want to eat something spicy",
    "what is in the fridge",
    "remind me to make dinner at six",
    "play the next song",
    "play some music",
    "play something relaxing",
    "play some lofi",
    "play some jazz",
    "play the lord of the rings soundtrack",
    "play something by queen",
    "play the king of queens",
    "play the news",
    "pause the music",
    "skip this song",
    "turn the volume up",
    "who is the president",
    "who is the tallest person in the world",
    "who is in charge here",
    "who wrote the book of the same name",
    "what is the capital of france",
    "how far is the airport",
    "take me to the nearest gas station",
    "call my mother",
    "what is two plus two",
    "tell me a joke",
    "how many ounces in a cup",
    "what is the temperature outside",
    "read me the headlines",
    "is it going to rain tomorrow",
    "good morning",
    "stop",
    "what did the doctor say about the baby",
    "I love listening to the radio in the morning",
    "put on the heating",
    "play something by boston",
    "make dinner reservations for friday",
    "what is the recipe for happiness",
    "play the song that goes la la la",
    "how do I make roman numerals",
    "what is a good foe to have",
    "the recipe for success is hard work",
    "play something by the lord",
    "my foe is making dinner",
    "how do you cook with a wok",
    "listen to this",
    "hear me out",
    "what is a good book by a new author",
    "I am going to bake a cake for her birthday",
    "show me pictures of my dog",
]


def test_false_positive_table_is_large_enough() -> None:
    assert len(ORDINARY_SENTENCES) >= 40


@pytest.mark.parametrize("text", ORDINARY_SENTENCES)
def test_ordinary_sentences_stay_byte_identical(vocab: Vocabulary, text: str) -> None:
    assert vocab.correct(text) == text


@pytest.mark.parametrize("text", ORDINARY_SENTENCES)
def test_ordinary_sentences_stay_identical_with_a_big_library(text: str) -> None:
    big = Vocabulary()
    big.register("artist", ARTISTS + [f"Band Number {n}" for n in range(300)])
    big.register("album", ALBUMS + [f"Album Title {n}" for n in range(300)])
    assert big.correct(text) == text


def test_dish_names_are_ignored_without_recipe_context(vocab: Vocabulary) -> None:
    # "bad day" sounds exactly like "pad thai", but nobody asked about food.
    assert vocab.correct("I had a bad day") == "I had a bad day"
    assert vocab.correct("recipe for bad day cake") == "recipe for pad thai cake"


def test_artist_names_are_ignored_without_music_context(vocab: Vocabulary) -> None:
    assert vocab.correct("my cousin lowfey is coming") == "my cousin lowfey is coming"


def test_single_word_needs_a_lead_in(vocab: Vocabulary) -> None:
    assert vocab.correct("play the lowfey one") == "play the lowfey one"
    assert vocab.correct("play lowfey") == "play laufey"


def test_at_most_three_spans_change(vocab: Vocabulary) -> None:
    text = "recipe for pet dye and pet dye and pet dye and pet dye"
    out, fixes = vocab.correct_detailed(text)
    assert len(fixes) == 3
    assert out.count("pad thai") == 3


def test_exact_registered_name_is_left_alone(vocab: Vocabulary) -> None:
    assert vocab.correct("play Laufey") == "play Laufey"
    assert vocab.correct("play something by queen") == "play something by queen"


def test_correct_is_fast_with_a_large_library() -> None:
    big = Vocabulary()
    big.register("artist", [f"Artist Number {n}" for n in range(300)])
    big.register("album", [f"Album Title {n}" for n in range(300)])
    started = time.perf_counter()
    for _ in range(20):
        big.correct("play something nice by the band and also give me a recipe for dinner tonight please")
    per_call_ms = (time.perf_counter() - started) * 1000 / 20
    assert per_call_ms < 40


# -- prompt ---------------------------------------------------------------------------------------------------------


def test_prompt_contains_wake_word_and_registered_names(vocab: Vocabulary) -> None:
    prompt = vocab.current_prompt(300)
    assert "Torva" in prompt
    assert "Laufey" in prompt
    assert "Kitchen" in prompt
    assert len(prompt) <= 300


def test_prompt_respects_budget_and_never_cuts_a_name(vocab: Vocabulary) -> None:
    prompt = vocab.current_prompt(60)
    assert len(prompt) <= 60
    assert prompt.startswith("Glossary: Torva")
    assert not prompt.rstrip(".").endswith(",")


def test_prompt_mixes_categories_instead_of_one_filling_it(vocab: Vocabulary) -> None:
    prompt = vocab.current_prompt(200)
    assert "Laufey" in prompt and "Kitchen" in prompt and "pad thai" in prompt


def test_hotwords_lead_with_the_wake_word(vocab: Vocabulary) -> None:
    hot = vocab.hotwords(60)
    assert hot.startswith("Torva")
    assert len(hot) <= 60


def test_register_replaces_a_category_and_clear_removes_it(vocab: Vocabulary) -> None:
    vocab.register("timer", ["pasta", "laundry"])
    assert "laundry" in vocab.current_prompt(400)
    vocab.register("timer", ["tea"])
    assert "laundry" not in vocab.current_prompt(400)
    vocab.clear("timer")
    assert vocab.names("timer") == ()


def test_module_level_helpers_use_the_shared_instance() -> None:
    assert VOCAB.correct("pet dye recipe") == "pad thai recipe"
    assert "Torva" in current_prompt(100)


def test_static_dish_list_is_large() -> None:
    assert len(VOCAB.names("dish")) >= 250


# -- Jellyfin refresh -----------------------------------------------------------------------------------------------


def _jellyfin_client(calls: list[httpx.Request], *, fail: bool = False) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if fail:
            raise httpx.ConnectError("down", request=request)
        kind = request.url.params["IncludeItemTypes"]
        # Jellyfin answers 500 to a PlayCount sort without a user; the real server did exactly that.
        if "PlayCount" in request.url.params.get("SortBy", ""):
            return httpx.Response(500)
        names = {
            "MusicArtist": ["Laufey", "Hozier", "Mitski"],
            "MusicAlbum": ["Bewitched", "Folklore"],
            "Audio": ["From the Start", "Take Me to Church"],
        }[kind]
        return httpx.Response(200, json={"Items": [{"Name": n, "Id": str(i)} for i, n in enumerate(names)]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_refresh_registers_artists_and_albums_and_writes_cache(tmp_path) -> None:
    v = Vocabulary()
    calls: list[httpx.Request] = []
    cache = tmp_path / "vocab_jellyfin.json"
    async with _jellyfin_client(calls) as client:
        result = await refresh_from_jellyfin(
            "http://jf:8096/", {"Authorization": "token"}, vocab=v, cache_path=cache, client=client, now=1000.0, limit=300
        )
    assert result == {"source": "network", "artists": 3, "albums": 2, "tracks": 2}
    assert v.names("artist") == ("Laufey", "Hozier", "Mitski")
    assert v.names("track") == ("From the Start", "Take Me to Church")
    assert len(calls) == 3
    assert all(c.headers["Authorization"] == "token" for c in calls)
    assert all(c.url.params["Limit"] == "300" for c in calls)
    assert all(str(c.url).startswith("http://jf:8096/Items") for c in calls)
    assert json.loads(cache.read_text())["artists"] == ["Laufey", "Hozier", "Mitski"]
    assert v.correct("play from the start by lowfey") == "play from the start by laufey"


@pytest.mark.asyncio
async def test_refresh_uses_a_fresh_cache_without_the_network(tmp_path) -> None:
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"fetched": 1000.0, "artists": ["Laufey"], "albums": []}))
    v = Vocabulary()
    calls: list[httpx.Request] = []
    async with _jellyfin_client(calls) as client:
        result = await refresh_from_jellyfin("http://jf", {}, vocab=v, cache_path=cache, client=client, now=1000.0 + 3600)
    assert result["source"] == "cache"
    assert calls == []
    assert v.names("artist") == ("Laufey",)


@pytest.mark.asyncio
async def test_refresh_refetches_after_a_day(tmp_path) -> None:
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"fetched": 1000.0, "artists": ["Old"], "albums": []}))
    v = Vocabulary()
    calls: list[httpx.Request] = []
    async with _jellyfin_client(calls) as client:
        result = await refresh_from_jellyfin("http://jf", {}, vocab=v, cache_path=cache, client=client, now=1000.0 + 90000)
    assert result["source"] == "network"
    assert v.names("artist")[0] == "Laufey"


@pytest.mark.asyncio
async def test_refresh_falls_back_to_stale_cache_when_jellyfin_is_down(tmp_path) -> None:
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"fetched": 1.0, "artists": ["Stale Artist"], "albums": []}))
    v = Vocabulary()
    async with _jellyfin_client([], fail=True) as client:
        result = await refresh_from_jellyfin("http://jf", {}, vocab=v, cache_path=cache, client=client, now=10**6)
    assert result["source"] == "stale-cache"
    assert v.names("artist") == ("Stale Artist",)


@pytest.mark.asyncio
async def test_refresh_raises_when_down_and_no_cache(tmp_path) -> None:
    v = Vocabulary()
    async with _jellyfin_client([], fail=True) as client:
        with pytest.raises(httpx.ConnectError):
            await refresh_from_jellyfin("http://jf", {}, vocab=v, cache_path=tmp_path / "none.json", client=client)
    assert v.names("artist") == ()
