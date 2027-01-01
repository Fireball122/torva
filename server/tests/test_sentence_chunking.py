"""Streaming TTS chunking: the first chunk may end at a clause so speech starts sooner."""
from server.llm import SentenceAccumulator, split_for_speech


def test_finished_reply_is_split_into_speakable_chunks() -> None:
    reply = "It's 21 degrees and clear sky in Denver, CO. Today's high is 38 with a low of 21."
    chunks = split_for_speech(reply)
    assert chunks[0].startswith("It's 21 degrees") and len(chunks) >= 2
    assert " ".join(chunks).replace("  ", " ") == reply


def test_single_short_reply_stays_one_chunk() -> None:
    assert split_for_speech("Paused.") == ["Paused."]


def _stream(text: str) -> list[str]:
    acc = SentenceAccumulator()
    out: list[str] = []
    for i in range(0, len(text), 3):  # small, token-sized pieces
        out += acc.feed(text[i : i + 3])
    tail = acc.flush()
    return out + ([tail] if tail else [])


def test_first_chunk_ends_at_a_clause_so_speech_starts_early() -> None:
    chunks = _stream("Mount Everest is about 8,849 meters tall, or roughly 29,032 feet. It sits in Nepal.")
    assert chunks[0] == "Mount Everest is about 8,849 meters tall,"
    assert chunks[1:] == ["or roughly 29,032 feet.", "It sits in Nepal."]


def test_only_the_first_chunk_is_split_early() -> None:
    chunks = _stream("The sky is blue because of scattering. Blue light, being short, scatters more, and so on.")
    assert chunks[0] == "The sky is blue because of scattering."
    assert chunks[1] == "Blue light, being short, scatters more, and so on."


def test_short_openers_are_not_chopped() -> None:
    assert _stream("Sure, I can do that.") == ["Sure, I can do that."]
    assert _stream("Yes, it is.") == ["Yes, it is."]


def test_no_cut_after_a_number() -> None:
    chunks = _stream("In 2020, the Lakers won the title again. Then they lost.")
    assert chunks[0] == "In 2020, the Lakers won the title again."


def test_decimals_and_ips_never_split() -> None:
    assert _stream("It is 3.5 degrees at 192.168.50.10 today.") == ["It is 3.5 degrees at 192.168.50.10 today."]
