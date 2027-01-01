"""News headlines from public RSS feeds: no key, no account. Titles and summaries are shown and spoken as published."""
from __future__ import annotations

import asyncio
import html
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from server.config import Settings, load_runtime_config

# Replace or add topics under `tools.news.feeds` in config.yaml: {topic: [source name, feed URL]}. The local paper is
# NEWS_LOCAL_FEED in .env.
FEEDS: dict[str, tuple[str, str]] = {
    "top": ("NPR", "https://feeds.npr.org/1001/rss.xml"),
    "world": ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    "business": ("NPR", "https://feeds.npr.org/1006/rss.xml"),
    "technology": ("NPR", "https://feeds.npr.org/1019/rss.xml"),
    "ai": ("TechCrunch", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    "science": ("NPR", "https://feeds.npr.org/1007/rss.xml"),
    "health": ("NPR", "https://feeds.npr.org/1128/rss.xml"),
    "sports": ("ESPN", "https://www.espn.com/espn/rss/news"),
}

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "news",
        "description": (
            "Today's news. Use it for \"what's happening in the world\" (topic world), \"catch me up on tech\" (topic "
            "technology) and \"tell me about the second one\" (action read, number 2). Only news about one named person, "
            "company or event is search."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["headlines", "more", "read"]},
                "topic": {"type": "string", "enum": [*FEEDS, "local"]},
                "number": {"type": "integer", "description": "read: which headline, 1 is the first."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

KEEP_SECONDS = 600
MAX_FEED_BYTES = 2_000_000
MAX_STORIES = 15
SPOKEN = 3
# What the last headlines were, for "more" and "tell me about the second one".
_last: dict[str, Any] = {"topic": "", "source": "", "stories": [], "said": 0, "at": 0.0}
_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def recent() -> bool:
    """True while "the second one" can still mean a headline."""
    return bool(_last["stories"]) and time.time() - _last["at"] < KEEP_SECONDS


def _plain(text: str | None, limit: int) -> str:
    """Feed text without markup, cut at a sentence or a word."""
    plain = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", html.unescape(text or ""))).split())
    plain = re.sub(r" ([.,;:?!])(?= |$)", r"\1", plain)  # "<b>spring</b>." leaves a gap where the tag was
    if len(plain) <= limit:
        return plain
    cut = plain[:limit]
    stop = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return cut[: stop + 1] if stop > limit // 3 else f"{cut.rsplit(' ', 1)[0]}..."


def parse_feed(body: bytes) -> list[dict[str, Any]]:
    """The stories in an RSS document. Raises ValueError for anything that is not one."""
    if len(body) > MAX_FEED_BYTES or b"<!ENTITY" in body:
        raise ValueError("not a feed I will read")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError(f"not a feed: {exc}") from exc
    stories: list[dict[str, Any]] = []
    for entry in root.iter("item"):
        title = _plain(entry.findtext("title"), 200)
        if not title or any(s["title"] == title for s in stories):
            continue
        try:
            published = parsedate_to_datetime(entry.findtext("pubDate") or "").timestamp()
        except (TypeError, ValueError):
            published = None
        summary = _plain(entry.findtext("description"), 600)
        stories.append({"title": title, "summary": "" if summary == title else summary, "published": published})
        if len(stories) >= MAX_STORIES:
            break
    return stories


async def _download(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=7.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (Torva)"}) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            body = bytearray()
            async for piece in resp.aiter_bytes():
                body += piece
                if len(body) > MAX_FEED_BYTES:
                    raise ValueError("feed too large")
            return bytes(body)


async def _stories(url: str) -> list[dict[str, Any]]:
    kept = _cache.get(url)
    if kept and time.time() - kept[0] < KEEP_SECONDS:
        return kept[1]
    try:
        stories = parse_feed(await asyncio.wait_for(_download(url), 10))
    except (httpx.HTTPError, TimeoutError, ValueError):
        if kept and time.time() - kept[0] < 6 * 3600:
            return kept[1]  # this morning's headlines beat none; the card says how old each one is
        raise
    if stories:
        _cache[url] = (time.time(), stories)
    return stories


def _card(topics: list[str], reading: int | None = None) -> dict[str, Any]:
    return {
        "type": "news", "topic": _last["topic"], "source": _last["source"], "stories": _last["stories"],
        "topics": topics, "reading": reading, "updated": time.time(),
    }


_ORDER = ("First", "Second", "Third", "Fourth", "Fifth", "Sixth", "Seventh", "Eighth", "Ninth", "Tenth")


def _say(stories: list[dict[str, Any]], first: int) -> str:
    """Counted out, so "tell me more about the second one" is an obvious thing to say next."""
    names = [_ORDER[n] if n < len(_ORDER) else f"Number {n + 1}" for n in range(first - 1, first - 1 + len(stories))]
    return " ".join(f"{name}, {s['title'].rstrip('.')}{'' if s['title'][-1] in '?!' else '.'}" for name, s in zip(names, stories))


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    configured = ((load_runtime_config().get("tools") or {}).get("news") or {}).get("feeds") or {}
    feeds = {**FEEDS, **{str(k): tuple(v) for k, v in configured.items() if isinstance(v, (list, tuple)) and len(v) == 2}}
    topics = list(feeds)
    action = str(args.get("action") or "headlines")

    if action == "read" and _last["stories"]:
        try:
            number = int(args.get("number") or 1)
        except (TypeError, ValueError):
            number = 1
        if number == -1:
            number = _last["said"] or len(_last["stories"])
        if not 1 <= number <= len(_last["stories"]):
            return {"summary": f"I only have {len(_last['stories'])} headlines.", "card": _card(topics)}
        _last["at"] = time.time()
        story = _last["stories"][number - 1]
        return {"summary": story["summary"] or f"{story['title']}. That's all the feed says about it.", "card": _card(topics, number - 1)}

    if action == "more" and _last["stories"]:
        first = _last["said"]
        fresh = _last["stories"][first : first + SPOKEN]
        if not fresh:
            return {"summary": f"That's everything from {_last['source']} for now.", "card": _card(topics)}
        _last.update(said=first + len(fresh), at=time.time())
        return {"summary": _say(fresh, first + 1), "card": _card(topics)}

    topic = str(args.get("topic") or "top").lower()
    if topic == "local" and topic not in feeds:
        return {"summary": "I don't have a local paper yet. Add its feed to Torva's settings file.", "not_set_up": ["NEWS_LOCAL_FEED"]}
    if topic not in feeds:
        topic = "top"
    source, url = feeds[topic]
    try:
        stories = await _stories(str(url))
    except (httpx.HTTPError, TimeoutError, ValueError):
        stories = []
    if not stories:
        return {"summary": f"I couldn't get the news from {source} just now. Try again in a minute."}
    _last.update(topic=topic, source=source, stories=stories, said=min(SPOKEN, len(stories)), at=time.time())
    return {"summary": f"From {source}. {_say(stories[:SPOKEN], 1)}", "card": _card(topics)}
