"""Web knowledge lookup tool: Wikimedia core API + DuckDuckGo fallback."""

from __future__ import annotations

import html
import os
import re
import time
from collections.abc import Awaitable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from server.config import Settings, load_runtime_config

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search",
        "description": (
            "Search the web for current facts, definitions, people, places, or general knowledge. General news is the news tool. "
            "Uses Wikimedia/Wikipedia and DuckDuckGo. Call this when the answer requires fresh or "
            "verifiable information not available in local tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look up."},
                "action": {"type": "string", "enum": ["search"], "default": "search"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_DEFAULT_UA = "TorvaAssistant/2.0 (homelab; contact: torva@localhost)"


def _extra_keys() -> dict[str, str]:
    """Read optional provider keys from env or ~/.api_keys.env (values never logged)."""
    keys: dict[str, str] = {}
    path = Path.home() / ".api_keys.env"
    text = ""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export ") :]
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v:
                keys[k] = v
    for name in ("TAVILY_API_KEY", "EXA_API_KEY", "JINA_API_KEY"):
        if os.environ.get(name):
            keys[name] = os.environ[name]
    return keys


async def _tavily(client: httpx.AsyncClient, query: str, api_key: str) -> dict[str, Any] | None:
    try:
        resp = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "include_answer": True,
                "max_results": 4,
                "topic": "general",
            },
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        answer = str(data.get("answer") or "").strip()
        bullets: list[str] = []
        sources: list[dict[str, str]] = []
        for item in data.get("results") or []:
            url = str(item.get("url") or "")
            title = str(item.get("title") or "")
            content = " ".join(str(item.get("content") or "").split())
            if title:
                bullets.append(f"{title}: {content[:180]}" if content else title)
            if url:
                host = urlparse(url).netloc.replace("www.", "")
                sources.append({"name": host or "Web", "url": url, "title": title})
            if len(bullets) >= 4:
                break
        if not answer and not bullets:
            return None
        return {
            "title": sources[0]["title"] if sources else query,
            "answer": answer,
            "bullets": bullets,
            "sources": sources,
            "source": "Tavily",
        }
    except httpx.TransportError:
        raise
    except Exception:
        return None


def _strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = html.unescape(clean)
    return " ".join(clean.split())


def _strip_wikitext(src: str) -> str:
    """Extract readable lead prose from MediaWiki wikitext."""
    text = src or ""
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<ref[^>]*?/>", " ", text, flags=re.I)
    text = re.sub(r"<ref[^>]*?>.*?</ref>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    # Remove tables and file/image blocks.
    text = re.sub(r"\{\|.*?\|\}", " ", text, flags=re.S)
    text = re.sub(r"\[\[(?:File|Image|Media|Category):[^\]]*\]\]", " ", text, flags=re.I)
    # Collapse nested templates iteratively.
    for _ in range(25):
        new_text = re.sub(r"\{\{[^{}]*\}\}", " ", text)
        if new_text == text:
            break
        text = new_text
    # Wiki links -> label/text
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[(?:https?:)?//[^\s\]]+\s+([^\]]+)\]", r"\1", text)
    text = re.sub(r"\[(?:https?:)?//[^\s\]]+\]", " ", text)
    text = text.replace("'''", "").replace("''", "")
    # Drop headings, list markers, and HTML entities.
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            lines.append("")
            continue
        if line.startswith("==") or line.startswith("*") or line.startswith("#") or line.startswith("|"):
            continue
        if re.match(r"^(thumb|right|left|upright|frameless|border|alt=)", line, flags=re.I):
            continue
        lines.append(line)
    text = "\n".join(lines)
    text = html.unescape(text)
    paragraphs = []
    for para in re.split(r"\n\s*\n", text):
        clean = " ".join(para.split())
        if len(clean) < 70:
            continue
        if clean.lower().startswith(("this article", "this is a list", "see also", "references")):
            continue
        paragraphs.append(clean)
        if len(paragraphs) >= 3:
            break
    return "\n".join(paragraphs)


async def _wikimedia(
    client: httpx.AsyncClient, query: str
) -> dict[str, Any] | None:
    """Search Wikimedia core API and fetch the lead of the best matching page."""
    try:
        search_resp = await client.get(
            "https://api.wikimedia.org/core/v1/wikipedia/en/search/page",
            params={"q": query, "limit": 3},
        )
        if search_resp.status_code != 200:
            return None
        pages = (search_resp.json().get("pages")) or []
        if not pages:
            return None
        top = pages[0]
        key = str(top.get("key") or top.get("title") or "")
        if not key:
            return None
        excerpt = _strip_html(str(top.get("excerpt") or ""))
        description = str(top.get("description") or "").strip()
        page_resp = await client.get(
            f"https://api.wikimedia.org/core/v1/wikipedia/en/page/{quote(key, safe='')}"
        )
        source = ""
        if page_resp.status_code == 200:
            data = page_resp.json()
            source = str(data.get("source") or "")
            if not description:
                description = str(data.get("description") or "").strip()
        lead = _strip_wikitext(source)
        if len(lead) > 900:
            lead = lead[:897].rsplit(" ", 1)[0] + "..."
        if not lead and excerpt:
            lead = excerpt
        if not lead and not description:
            return None
        bullets: list[str] = []
        if description and description.lower() not in lead.lower():
            bullets.append(description)
        for p in lead.split("\n")[1:3]:
            if p and len(p) > 50:
                bullets.append(p[:220])
        return {
            "title": str(top.get("title") or key.replace("_", " ")),
            "extract": (f"{description}. {lead}" if description and description.lower() not in lead.lower() else lead).strip(),
            "excerpt": excerpt,
            "bullets": bullets,
            "url": f"https://en.wikipedia.org/wiki/{quote(key.replace(' ', '_'), safe='_()')}",
            "source": "Wikipedia",
        }
    except httpx.TransportError:
        raise
    except Exception:
        return None


async def _duckduckgo(client: httpx.AsyncClient, query: str) -> dict[str, Any] | None:
    try:
        resp = await client.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        abstract = _strip_html(str(data.get("AbstractText") or data.get("Answer") or ""))
        bullets: list[str] = []
        for topic in data.get("RelatedTopics") or []:
            if isinstance(topic, dict) and topic.get("Text"):
                bullets.append(_strip_html(str(topic["Text"]))[:220])
            if len(bullets) >= 4:
                break
        if not abstract and not bullets:
            return None
        return {
            "title": data.get("Heading") or "",
            "extract": abstract,
            "bullets": bullets,
            "url": data.get("AbstractURL") or "",
            "source": "DuckDuckGo",
        }
    except httpx.TransportError:
        raise
    except Exception:
        return None


async def _ask(source: Awaitable[dict[str, Any] | None], unreachable: list[bool]) -> dict[str, Any] | None:
    """One source's answer. "It had nothing" and "it could not be reached" are kept apart, to be told apart aloud."""
    try:
        found = await source
    except httpx.TransportError:
        unreachable.append(True)
        return None
    unreachable.append(False)
    return found


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Look up a query and return a spoken summary + rich search card."""
    query = " ".join(str(args.get("query") or "").split())
    if not query:
        return {
            "summary": "What would you like me to look up?",
            "card": {"type": "search", "query": "", "answer": "", "bullets": []},
        }
    now = time.time()
    cached = _cache.get(query.lower())
    if cached and now - cached[0] < 600:
        result = cached[1]
    else:
        cfg = load_runtime_config()
        ua = str(cfg.get("tools", {}).get("search", {}).get("user_agent") or _DEFAULT_UA)
        provider = str(cfg.get("tools", {}).get("search", {}).get("provider") or "auto").lower()
        keys = _extra_keys()
        unreachable: list[bool] = []
        async with httpx.AsyncClient(
            timeout=8.0, headers={"User-Agent": ua}, follow_redirects=True
        ) as client:
            tavily = None
            if keys.get("TAVILY_API_KEY") and provider in {"auto", "tavily"}:
                tavily = await _ask(_tavily(client, query, keys["TAVILY_API_KEY"]), unreachable)
            wiki = await _ask(_wikimedia(client, query), unreachable)
            ddg = await _ask(_duckduckgo(client, query), unreachable) if not (tavily or wiki) else None
        offline = all(unreachable)
        parts: list[str] = []
        bullets: list[str] = []
        sources: list[dict[str, str]] = []
        if tavily:
            if tavily.get("answer"):
                parts.append(tavily["answer"])
            bullets.extend(tavily.get("bullets") or [])
            sources.extend(tavily.get("sources") or [])
        if wiki:
            if not tavily:
                parts.append(wiki["extract"])
            if wiki.get("bullets"):
                bullets.extend(wiki["bullets"])
            url = wiki["url"]
            if not any(s.get("url") == url for s in sources):
                sources.append({"name": "Wikipedia", "url": url, "title": wiki["title"]})
            if tavily and wiki.get("extract") and len(" ".join(parts)) < 320:
                # Add a brief encyclopedic anchor when the answer is very short.
                parts.append(wiki["extract"][:280])
        if ddg:
            if ddg["extract"] and ddg["extract"] not in " ".join(parts):
                parts.append(ddg["extract"])
            bullets.extend(ddg.get("bullets") or [])
            if ddg.get("url"):
                sources.append({"name": "DuckDuckGo", "url": ddg["url"], "title": ddg.get("title") or query})
        answer = " ".join(parts).strip()
        if len(answer) > 950:
            answer = answer[:947].rsplit(" ", 1)[0] + "..."
        # De-duplicate bullets while keeping order.
        seen: set[str] = set()
        uniq_bullets: list[str] = []
        for b in bullets:
            low = b.lower()
            if low and low not in seen and low not in answer.lower():
                seen.add(low)
                uniq_bullets.append(b)
        card = {
            "type": "search",
            "query": query,
            "title": (tavily or wiki or ddg or {}).get("title") or query,
            "answer": answer or ("The internet can't be reached right now." if offline else "I couldn't find a direct answer online."),
            "bullets": uniq_bullets[:5],
            "sources": sources,
            "found": bool(answer),
            "updated": now,
        }
        result = {
            "card": card,
            "summary": answer[:560]
            or ("I can't reach the internet right now, so I couldn't look that up." if offline else f"I couldn't find a clear answer for {query}."),
            "telemetry": {
                "title": "Web Search",
                "subtitle": query[:40],
                "status": "ok" if answer else "idle",
                "metrics": [{"label": "Sources", "value": str(len(sources))}],
            },
        }
        if not offline:  # an outage must not be remembered as "nothing found"
            _cache[query.lower()] = (now, result)

    card = result["card"]
    if card.get("found"):
        lead = card["answer"]
        if len(lead) > 520:
            # Prefer ending on a sentence boundary for speech.
            cut = lead[:517]
            dot = cut.rfind(". ")
            lead = (cut[: dot + 1] if dot > 140 else cut.rsplit(" ", 1)[0]) + "..."
        summary = lead
    else:
        summary = result["summary"]
    return {
        "summary": summary,
        "card": card,
        "data": card,
        "telemetry": result.get("telemetry"),
    }
