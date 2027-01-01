"""Second-stage wake verification: how Whisper writes the name, and what it writes for everything else."""
import pytest

from server.wake_verify import decide_wake, is_near_miss, phrase_matches

REAL_POSITIVES = ["Torvone", "Torgel?", "Torvoe.", "Torva?", "Torva", "Torla?", "Torba.", "Torba", "hey torva", "Hey, Torva!"]
REAL_FALSE_WAKES = ["your volume up.", "Go to my homepage.", "", "to my ceiling fan.", "Banana.", "What do you play?"]


@pytest.mark.parametrize("text", REAL_POSITIVES)
def test_accepts_whisper_renderings_of_the_phrase(text: str) -> None:
    assert phrase_matches(text, "torva")


@pytest.mark.parametrize("text", REAL_FALSE_WAKES)
def test_rejects_real_false_wake_transcripts(text: str) -> None:
    assert not phrase_matches(text, "torva")


def test_garbled_real_take_is_near_miss_not_negative() -> None:
    # A clipped "Torva" take that Whisper wrote as "Tour go?".
    assert not phrase_matches("Tour go?", "torva")
    assert is_near_miss("Tour go?", "torva")


@pytest.mark.parametrize("text", ["Banana.", "What do you play?", "your volume up.", "", "and"])
def test_clear_false_wakes_are_not_near_misses(text: str) -> None:
    assert not is_near_miss(text, "torva")


def test_phrase_deep_in_sentence_is_not_a_wake() -> None:
    assert not phrase_matches("I was telling my friend about torva yesterday", "torva")


def test_empty_phrase_never_matches() -> None:
    assert not phrase_matches("torva", "")


@pytest.mark.parametrize("text", ["DORva.", "Thor va?", "A. Torva.", "Dorba", "Torbah"])
def test_sound_alike_spellings_match(text: str) -> None:
    assert phrase_matches(text, "torva")


@pytest.mark.parametrize("text", ["Thank you.", "Yeah.", "Anyway.", "behind you.", "leave every day."])
def test_ordinary_short_speech_still_does_not_match(text: str) -> None:
    assert not phrase_matches(text, "torva")


def test_strong_acoustic_score_is_accepted_even_when_whisper_garbles_the_name() -> None:
    # "Tour of me?" used to be in this list; the phonetic matcher now hears it as the phrase itself.
    for heard in ("Dauphin.", "Daughter.", "Lawn mower."):
        ok, why = decide_wake(heard, "torva", 0.97)
        assert ok and why == "strong acoustic match"


def test_middling_score_with_a_garbled_name_is_rejected_unless_repeated() -> None:
    assert decide_wake("Dauphin.", "torva", 0.88)[0] is False
    ok, why = decide_wake("Dauphin.", "torva", 0.88, seconds_since_reject=6.0)
    assert ok and why == "repeat attempt"
    assert decide_wake("Dauphin.", "torva", 0.88, seconds_since_reject=90.0)[0] is False
    assert decide_wake("Dauphin.", "torva", 0.8, seconds_since_reject=6.0)[0] is False


def test_short_garble_at_a_high_score_is_accepted_without_a_retry() -> None:
    for heard, score in (("Four hours.", 0.913), ("More clockwise.", 0.937), ("All right.", 0.923)):
        ok, why = decide_wake(heard, "torva", score)
        assert ok and why == "short garble", heard
    # Below the bar, or a sentence, or nothing heard at all, it is still not a wake.
    assert decide_wake("Never.", "torva", 0.786)[0] is False
    assert decide_wake("Yeah, sure.", "torva", 0.791)[0] is False
    assert decide_wake("There was left on.", "torva", 0.899)[0] is False
    assert decide_wake("", "torva", 0.93)[0] is False


def test_a_long_sentence_of_other_speech_is_never_a_wake() -> None:
    ok, why = decide_wake("so I was saying that the weather is nice", "torva", 0.99)
    assert not ok and why == "other speech"


# Wakes an exact or prefix match misses:
# Whisper hears "hey Torva" as "He tour of him", "He drove him", "Corbett" and so on.
REAL_REJECTED_WAKES = [
    "Torvah.", "Torvin.", "Torvut", "Torvone", "Torba", "Corvele", "Corbett", "He torqued", "He tour of him", "Torman",
    "Tour of me.", "He drove him.", "He twerv him.", "Turbou?", "Tour vote.", "Torville?", "Torvant.", "Torren?",
]


@pytest.mark.parametrize("text", REAL_REJECTED_WAKES)
def test_real_garbled_wakes_now_match(text: str) -> None:
    assert phrase_matches(text, "torva")
    assert decide_wake(text, "torva", 0.8)[1] == "phrase heard"


ORDINARY_OPENINGS = [
    "Right.", "It's a doorbell.", "Alexa? Rain.", "good kid.", "Georgia.", "stop", "Stop.", "music.", "Banana.",
    "Thank you.", "Yeah.", "Anyway.", "behind you.", "leave every day.", "your volume up.", "Go to my homepage.",
    "to my ceiling fan.", "What do you play?", "Tomorrow.", "Tuesday.", "Today.", "Turn it up.", "Turn on the lights.",
    "Tell me a joke.", "Tour guide.", "Tomato.", "Total.", "Target.", "Terrific.", "Turtle.", "Trouble.", "Travel.",
    "Tavern.", "Tarot.", "Toward the door.", "Two miles further than that", "Or something.", "Keep walking I guess.",
    "Hello.", "Okay.", "Hey Google", "What time is it", "Play some music", "Computer", "Cobra", "Carbon", "Cover",
    "Carver", "Courage", "Korea", "Corner", "Dorothy", "Thorough", "Tell the story again",
]


@pytest.mark.parametrize("text", ORDINARY_OPENINGS)
def test_ordinary_openings_do_not_match(text: str) -> None:
    assert not phrase_matches(text, "torva")


def test_phonetic_match_only_looks_at_the_opening_words() -> None:
    assert not phrase_matches("please tell everyone that the drove of cattle is leaving", "torva")
    assert not phrase_matches("I think he said corvele or something", "torva")


def test_phonetic_match_works_for_other_phrases_too() -> None:
    assert phrase_matches("Hey Jarvis", "jarvis")
    assert not phrase_matches("Hey there", "jarvis")
