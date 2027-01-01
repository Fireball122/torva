"""Turn a spoken "play ..." request into a queue the display can play on its own.

Handles movies, shows, albums, artists and single tracks, and picks a sensible default when the
request is just "play music". Authentication is the server's API key; the display never sees it
(media is fetched through Torva's own /api/music/* and /api/jf/* routes).
"""
from __future__ import annotations

import random
import re
import time
import uuid
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import quote

import httpx

VIDEO_TYPES = {"Movie", "Series", "Episode"}
SEARCH_TYPES = "Movie,Series,Episode,Audio,MusicAlbum,MusicArtist"
MIN_SCORE = 60.0
DEFAULT_MIX_SIZE = 30

_PREFIX = re.compile(
    r"^(?:please\s+)?(?:can|could|would|will)?\s*(?:you\s+)?(?:please\s+)?"
    r"(?:(?:i\s+)?(?:want|wanna|would like|'d like)\s+to\s+(?:hear|listen\s+to)|let'?s\s+(?:hear|listen\s+to)|"
    r"play|put on|turn on|listen\s+to|watch|start|stream|shuffle)\s+(?:me\s+)?",
    re.I,
)
_SUFFIX = re.compile(r"(?:^|(?<!\s)\s+)(?:on|from|in|using|via|off)\s+(?:my\s+|the\s+)?(?:music\s+(?:and|on|in|from)\s+)?(?:jelly\s*fi[nt]|jelly\s*fan|jellyfish)\b.*$", re.I)
# Words that say "just play something" rather than naming a title. If nothing else is left, the request is generic.
_FILLER = frozenset(
    "a an the some any my me us random randomly shuffle shuffled shuffling mix mixed something anything whatever "
    "good nice cool great decent stuff music song songs tune tunes track tracks playlist favorite favourite "
    "favorites favourites on jellyfin jelly fin fan of from in to for please you can could would just "
    "i want wanna like love listen hear lets let's let put start turn".split()
)
_TITLE_LIKE_FILLER = re.compile(r"\bfrom the (?:start|beginning)\b", re.I)
_RANDOM_WORDS = frozenset({"random", "randomly", "shuffle", "shuffled", "shuffling", "mix", "mixed", "whatever"})
_KIND_LEAD = re.compile(
    r"^(?:the\s+|a\s+|some\s+)?(movie|film|show|series|episode|song|songs|track|album|artist|band)\s+"
    r"(?:(?:that|which)\s+is\s+|that'?s\s+)?(?:called\s+|named\s+)?",
    re.I,
)
# Rambling after the title ("play the song from the start like that's the song name"): not part of it.
# (?<!\s) so a long run of spaces is tried from its first space only, not from every one of them.
# "play music in the bedroom": only counts when nothing else names a title, so "In the Kitchen" can still be a song.
_ROOM_TAIL = re.compile(r"\s+(?:in|on)\s+(?:here|this\s+(?:display|speaker|screen)|(?:the|my)\s+(?:living\s*room|bed\s*room|kitchen|bath\s*room|office|garage|basement|room|echo|speaker|display))\W*$", re.I)
_EXPLAIN_TAIL = re.compile(
    r"(?<!\s)\s+(?:like\s+(?:that'?s|that\s+is|it'?s|its)|(?:that'?s|that\s+is)\s+the\s+(?:song\s+)?name)\b.*$", re.I
)
# A "title" that is just one of these words or one of these phrases is speech debris ("that's the", "it", "that is
# named"). It is only treated as junk when the library has no song, album or artist with exactly that name, since
# "It's", "This" and "Yeah" are real titles.
_JUNK_TITLE_WORDS = frozenset("that thats that's this these those it its it's is are was named name called song songs track which um uh".split())
_JUNK_PHRASES = frozenset(
    {"that's the", "that is the", "that is named", "that's named", "that is", "is named", "it is", "it's the", "that is called", "that's called"}
)
# Complaints and chatter that reach the music tool when the sentence merely contains a music-ish word.
_NOT_A_SONG_RE = re.compile(
    r"\b(?:stop\s+whispering|you(?:'re|\s+were|\s+are)\s+(?:whispering|mumbling|too\s+quiet)|speak(?:ing)?\s+up"
    r"|(?:couldn'?t|can'?t|cannot)\s+hear\s+you)\b",
    re.I,
)
_KIND_TAIL = re.compile(r"(?<!\s)\s+(movie|film|show|series|song|album)$", re.I)
_VIDEO_WORDS = {"movie", "film", "show", "series", "episode"}
_AUDIO_WORDS = {"song", "songs", "track", "album", "artist", "band", "music"}
# "play music", "play something", "play anything": no title to look up.
_GENERIC = {"", "music", "some music", "something", "anything", "songs", "some songs", "a song", "something good", "tunes", "some tunes"}


# "play something relaxing", "play anything upbeat": a mood or genre word after "something", not a title.
_VAGUE_RE = re.compile(r"^(?:some|any)thing\s+(?:(?:that(?:'s| is| sounds)?|which is|really|very|a bit|kind of|sort of|like)\s+)*(.+)$")
_ARTIST_WORD_LEAD = re.compile(r"^(?:the\s+)?(?:artist|band|singer|group)\s+", re.I)
MAX_REQUEST_CHARS = 200


@dataclass
class PlayRequest:
    title: str
    artist: str = ""
    prefer: str = ""  # "video" | "audio" | ""
    shuffle: bool = False
    vague: bool = False  # "something relaxing": no library item is named that, so a mix is the right answer
    junk: bool = False  # a title was expected but only filler was heard: look for an exact library match, else give up
    candidate: str = ""  # the filler text behind `junk`, for that exact-match lookup
    raw_title: str = ""  # full title before leading descriptor words ("good", "great", "random") were stripped

    @property
    def generic(self) -> bool:
        return not self.junk and self.title in _GENERIC


def _squash(text: str) -> str:
    """One space between words, curly apostrophes straightened, capped: keeps every regex below linear."""
    return " ".join((text or "").replace("\u2019", "'").split())[:MAX_REQUEST_CHARS]


def junk_request(text: str) -> bool:
    """True when a "play" sentence certainly names no song: a complaint that merely mentions music, or a title that
    is a known filler phrase ("that's the"). A single filler word may still be a real title, so that case is left to
    the library lookup in `resolve`."""
    s = _squash(text)
    if _NOT_A_SONG_RE.search(s):
        return True
    req = parse_request(s)
    return req.junk and len(req.candidate.split()) > 1


def parse_request(text: str) -> PlayRequest:
    """Strip filler ("play ... on Jellyfin", "the movie ...") and pull out kind and artist hints."""
    s = _squash(text)
    words = re.findall(r"[a-z']+", _ROOM_TAIL.sub("", s.lower()))
    shuffle = bool(_RANDOM_WORDS.intersection(words))
    # "From the Start" is a song title; its words are all filler, but it is not "play something".
    protected = bool(_TITLE_LIKE_FILLER.search(s))
    if not protected and words and all(w in _FILLER or w in {"play", "put", "watch", "start", "stream"} for w in words):
        return PlayRequest(title="", shuffle=True)  # "play random music on jellyfin", "shuffle my songs"
    s = _PREFIX.sub("", s)
    s = _SUFFIX.sub("", s).strip(" .,!?")
    s = _EXPLAIN_TAIL.sub("", s).strip(" .,!?")
    prefer = ""
    lead = _KIND_LEAD.match(s)
    if lead:
        word = lead.group(1).lower()
        prefer = "video" if word in _VIDEO_WORDS else "audio"
        s = s[lead.end():]
    tail = _KIND_TAIL.search(s)
    if tail and not prefer:
        word = tail.group(1).lower()
        prefer = "video" if word in _VIDEO_WORDS else "audio"
        s = s[: tail.start()]
    artist = ""
    if prefer != "video" and s.lower().startswith("by "):
        s, artist = "", s[3:]  # "songs by Laufey": the kind word was stripped, only the artist is left
        prefer = prefer or "audio"
    elif prefer != "video" and " by " in s.lower():
        idx = s.lower().rindex(" by ")
        s, artist = s[:idx], s[idx + 4:]
        prefer = prefer or "audio"
    artist = _ARTIST_WORD_LEAD.sub("", artist.strip(" .,!?"))
    title = s.strip(" .,!?").lower()
    m_from = re.match(r"^(?:some|any)thing\s+(?:from|by)\s+(?:the\s+)?(?:artist\s+|band\s+)?(.+)$", title)
    if m_from and not artist:
        title, artist, prefer = "", m_from.group(1).strip(), prefer or "audio"  # "something from Laufey"
    vague = False
    m_vague = _VAGUE_RE.match(title)
    if m_vague and not artist:
        title, vague = m_vague.group(1).strip(), True
    # Leading descriptors are not part of a name: "random jazz" -> "jazz", "some good rock" -> "rock".
    # Keep the unstripped form so resolve() can try real titles like "Random Access Memories" first.
    raw_title = title
    leading = title.split()
    while leading and leading[0] in _RANDOM_WORDS | {"some", "any", "good", "nice", "cool", "great", "decent"}:
        leading.pop(0)
    title = " ".join(leading)
    if raw_title == title or not title:
        raw_title = ""
    junk, candidate = False, ""
    if not title or (not protected and all(w in _FILLER for w in title.split())):
        title = ""  # "play songs" / "play music" name a kind, not a title
    elif not artist and not protected and (title in _JUNK_PHRASES or title in _JUNK_TITLE_WORDS):
        candidate, title, junk = title, "", True
    return PlayRequest(
        title=title, artist=artist.strip().lower(), prefer=prefer, shuffle=shuffle, vague=vague, junk=junk,
        candidate=candidate, raw_title=raw_title if not junk else "",
    )


def normalize(text: str) -> str:
    s = (text or "").lower().replace("&", " and ")
    s = re.sub(r"['\u2019`]", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return re.sub(r"^the\s+", "", s)


def _one_word_off(name: str, want: str) -> bool:
    """Three or more words and all but one the same, the odd one starting and sounding alike: "emperors new group"."""
    nts, qts = name.split(), want.split()
    if len(nts) != len(qts) or len(qts) < 3:
        return False
    odd = [(n, q) for n, q in zip(nts, qts) if n != q]
    if len(odd) != 1:
        return False
    n, q = odd[0]
    alike = SequenceMatcher(None, n, q).ratio()
    return (n[:2] == q[:2] and alike >= 0.7) or (len(q) >= 4 and n[:3] == q[:3] and alike >= 0.5)


def _name_score(name: str, want: str) -> float:
    """0-100: exact, whole-word containment, then per-word coverage (tolerates STT misspellings)."""
    if name == want:
        return 100.0
    if _one_word_off(name, want):
        return 85.0
    if len(want) >= 3 and re.search(rf"\b{re.escape(want)}\b", name):
        return 70.0 + 20.0 * len(want) / len(name)
    if len(name) >= 3 and re.search(rf"\b{re.escape(name)}\b", want):
        return 70.0 + 20.0 * len(name) / len(want)
    qts, nts = want.split(), name.split()
    matched = sum(1 for q in qts if any(q == n or SequenceMatcher(None, q, n).ratio() >= 0.82 for n in nts))
    coverage = matched / len(qts)
    if coverage >= 0.75:
        return 50.0 + 40.0 * coverage
    return SequenceMatcher(None, name, want).ratio() * 40.0


def _name_lead(item: dict[str, Any]) -> str:
    """The artist in a ripped track's title: "Laufey - From The Start (Official Audio)"."""
    lead, dash, _rest = str(item.get("Name") or "").partition(" - ")
    return lead if dash else ""


def _sounds_like(heard: str, name: str) -> bool:
    a, b = phonetic_key(heard), phonetic_key(name)
    return min(len(a), len(b)) >= 4 and SequenceMatcher(None, a, b).ratio() >= PHONETIC_MIN_RATIO


def score_item(item: dict[str, Any], req: PlayRequest) -> float:
    """How well a Jellyfin item matches the request, roughly 0-130."""
    name = normalize(item.get("Name") or "")
    want = normalize(req.title)
    if not name or not want:
        return 0.0
    score = _name_score(name, want)
    kind = item.get("Type")
    if req.prefer == "video" and kind in VIDEO_TYPES:
        score += 10
    elif req.prefer == "audio" and kind not in VIDEO_TYPES:
        score += 10
    if kind == "Episode":
        # A movie or show of that name beats an episode that merely contains the words, and "The Office" is not the
        # episode "Operation: Take Back the Government Office".
        score -= 6 if 2 * len(want) >= len(name) else 20
    if req.artist:
        artists = normalize(" ".join((item.get("Artists") or []) + [item.get("AlbumArtist") or ""]))
        if normalize(req.artist) and normalize(req.artist) in artists:
            score += 25
        elif any(_sounds_like(req.artist, a) for a in [*(item.get("Artists") or []), item.get("AlbumArtist") or "", _name_lead(item)]):
            score += 15  # "from the start by lalfi" is Laufey's, not another band's song of that name
    return score


def rank(items: list[dict[str, Any]], req: PlayRequest) -> list[tuple[float, dict[str, Any]]]:
    scored = [(score_item(i, req), i) for i in items if i.get("Id")]
    return sorted(scored, key=lambda p: p[0], reverse=True)


# -- playable descriptors -----------------------------------------------------------------------

def _hls_query(item_id: str) -> str:
    """Transcode profile for the Echo Show 5: H.264 baseline + AAC stereo, at most 960x480."""
    return (
        f"MediaSourceId={item_id}&DeviceId=torva-echo&PlaySessionId=torva{uuid.uuid4().hex[:12]}"
        "&VideoCodec=h264&AudioCodec=aac&MaxWidth=960&MaxHeight=480&VideoBitrate=1800000&AudioBitrate=128000"
        "&TranscodingMaxAudioChannels=2&MaxAudioChannels=2&SegmentContainer=ts&MinSegments=1"
        "&BreakOnNonKeyFrames=true&RequireAvc=true"
    )


_NOISE_GROUP = re.compile(
    r"(?<!\s)\s*[\(\[][^\)\]]{0,80}\b(?:official|lyrics?|video|audio|remaster(?:ed)?|visuali[sz]er|hd|4k|mv|music video|live)\b[^\)\]]{0,80}[\)\]]",
    re.I,
)
# "Hey Jude - Remastered 2015" is a title with a version note, not "Artist - Title".
_VERSION_NOTE = re.compile(r"^(?:remaster|live|mono|stereo|demo|acoustic|version|edit|mix|remix|instrumental|deluxe|bonus|\d{4}\b)", re.I)
_ARTIST_TITLE = re.compile(r"^(.{1,60}?)\s+[-\u2013\u2014]\s+(.+)$")


def clean_track_name(name: str, artists: list[str]) -> tuple[str, str]:
    """Split YouTube-style "Artist - Title (Official Video)" into ("Title", "Artist") for display and speech."""
    # Downloaders swap characters a file name cannot hold for full-width look-alikes.
    raw = (name or "").replace("\uff1a", " - ").replace("\uff5c", "|")
    title = _NOISE_GROUP.sub("", raw).strip()
    title = re.sub(r"\s*\|\s*(?:official|lyrics?|video|audio|hd|4k)\b.*$", "", title, flags=re.I)
    downloaded = title != raw.strip()  # carried a "(Official Video)" or "(Lyrics)": the artist tag may be the uploader
    title = re.sub(r"[\uff02\"]+[^\uff02\"]*[\uff02\"]+\s*$", "", title).strip()  # trailing quoted tagline
    artist = ", ".join(artists)
    m = _ARTIST_TITLE.match(title)
    if m and not _VERSION_NOTE.match(m.group(2).strip()):
        left, right = m.group(1).strip(), m.group(2).strip()
        tag = normalize(artist)
        if tag and normalize(right) == tag:
            title = left  # "Title - Artist"
        elif not tag or tag in normalize(left) or normalize(left) in tag or downloaded:
            title, artist = right, left if not tag or downloaded else artist
    title = title.strip(" '\u2018\u2019\uff02\"") if title[:1] in "'\u2018\uff02\"" else title
    return (title or name or "Unknown"), artist


def playable(item: dict[str, Any]) -> dict[str, Any]:
    """Describe one Audio/Movie/Episode item for the display's player."""
    item_id = str(item.get("Id"))
    kind = "video" if item.get("Type") in VIDEO_TYPES else "audio"
    tags = item.get("ImageTags") or {}
    art = f"/api/music/art/{quote(item_id)}"
    if tags.get("Primary"):
        art += f"?tag={quote(str(tags['Primary']))}"
    artists = item.get("Artists") or []
    if kind == "audio":
        title, artist = clean_track_name(str(item.get("Name") or ""), artists)
    else:
        title, artist = item.get("Name") or "Unknown", ""
    out: dict[str, Any] = {
        "id": item_id,
        "title": title,
        "artist": artist or item.get("AlbumArtist") or "",
        "album": item.get("Album") or item.get("SeriesName") or "",
        "kind": kind,
        "duration": round(float(item.get("RunTimeTicks") or 0) / 10_000_000.0, 1),
        "art_url": art,
    }
    if kind == "video":
        out["url"] = f"/api/jf/Videos/{item_id}/master.m3u8?{_hls_query(item_id)}"
    else:
        out["url"] = f"/api/music/cache/{quote(item_id)}"
    return out


_APIKEY = re.compile(r'([?&])ApiKey=[^&"\s]*(&?)', re.I)


def rewrite_playlist(text: str) -> str:
    """Make an HLS playlist safe to hand to the display: no API key, no trickplay image stream."""
    kept = [ln for ln in text.splitlines() if not ln.startswith("#EXT-X-IMAGE-STREAM-INF")]

    def _drop(m: re.Match[str]) -> str:
        lead, trail = m.group(1), m.group(2)
        return lead if lead == "?" and trail else (trail if lead == "&" else "")

    return _APIKEY.sub(_drop, "\n".join(kept)) + "\n"


# -- Jellyfin queries ---------------------------------------------------------------------------

_FIELDS = "Artists,AlbumArtist,Album,SeriesName,RunTimeTicks,ImageTags"


async def _items(client: httpx.AsyncClient, base: str, headers: dict[str, str], path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get(f"{base}{path}", headers=headers, params={"Fields": _FIELDS, **params})
    if resp.status_code != 200:
        return []
    data = resp.json()
    return list(data.get("Items") or []) if isinstance(data, dict) else []


async def default_mix(client: httpx.AsyncClient, base: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    """"Play music" with no title: a random mix across the whole music library."""
    return await _items(
        client, base, headers, "/Items",
        {"IncludeItemTypes": "Audio", "Recursive": "true", "SortBy": "Random", "Limit": DEFAULT_MIX_SIZE},
    )


async def similar_tracks(client: httpx.AsyncClient, base: str, headers: dict[str, str], item_id: str) -> list[dict[str, Any]]:
    """Songs to follow `item_id`, for an alarm that keeps playing; a random mix when Jellyfin suggests none."""
    mix = await _items(client, base, headers, f"/Items/{item_id}/InstantMix", {"Limit": DEFAULT_MIX_SIZE})
    mix = [i for i in mix if i.get("Type") == "Audio" and str(i.get("Id")) != item_id]
    return mix or await default_mix(client, base, headers)


async def random_video(client: httpx.AsyncClient, base: str, headers: dict[str, str], text: str) -> tuple[list[dict[str, Any]], str]:
    """"Play a movie": one the library has, not the music mix it used to start."""
    show = bool(re.search(r"\b(?:shows?|series|episodes?)\b", text, re.I))
    found = await _items(
        client, base, headers, "/Items",
        {"IncludeItemTypes": "Series" if show else "Movie", "Recursive": "true", "SortBy": "Random", "Limit": 1},
    )
    if not found:
        return [], "a show" if show else "a movie"
    return await expand(client, base, headers, found[0]), str(found[0].get("Name") or "")


# Spoken kinds of film and the genres the library files them under (films and shows use different names).
VIDEO_GENRES: dict[str, str] = {
    "funny": "Comedy", "comedy": "Comedy", "action": "Action|Action & Adventure", "adventure": "Adventure|Action & Adventure",
    "scary": "Horror", "horror": "Horror", "spooky": "Horror", "romantic": "Romance", "romance": "Romance",
    "family": "Family", "kids": "Family", "animated": "Animation", "animation": "Animation", "cartoon": "Animation",
    "sci fi": "Science Fiction|Sci-Fi & Fantasy", "sci-fi": "Science Fiction|Sci-Fi & Fantasy",
    "science fiction": "Science Fiction|Sci-Fi & Fantasy", "fantasy": "Fantasy|Sci-Fi & Fantasy",
    "thriller": "Thriller", "mystery": "Mystery", "crime": "Crime", "drama": "Drama", "sad": "Drama", "western": "Western",
    "anime": "Anime",
}
_CHRISTMAS = {"christmas", "xmas", "holiday"}
_ANY_VIDEO_RE = re.compile(
    r"^(?:(?:please|just|(?:can|could|would|will) you|let'?s|(?:i|we) (?:want (?:you )?to|wanna))\s+)*"
    r"(?:play|put on|turn on|watch|start|stream)\s+(?:(?:me|us)\s+)?"
    r"(?:(?:an?|any|some|another)|(?:any |some )?(?:one|any|some) of (?:my|our|the|those|these)|(?=random\b))\s*"
    rf"(?:(?:random|good|nice|great|really)\s+)*(?:(?P<kind>{'|'.join([*VIDEO_GENRES, *sorted(_CHRISTMAS)])})\s+)?"
    r"(?P<what>movies?|films?|(?:tv\s+)?shows?|series)(?:\s+(?:please|now|tonight|for (?:me|us)|to watch|(?:on|from) jellyfin))*$",
    re.I,
)


def any_video(text: str) -> tuple[str, bool] | None:
    """(kind, is a show) for "one of my movies" or "a funny movie"; None when a title is named instead."""
    m = _ANY_VIDEO_RE.match(_squash(text).strip(" .,!?"))
    if not m:
        return None
    return (m.group("kind") or "").lower(), bool(re.search(r"show|series", m.group("what"), re.I))


async def video_of_kind(client: httpx.AsyncClient, base: str, headers: dict[str, str], kind: str, show: bool) -> tuple[list[dict[str, Any]], str]:
    """A random film (or show) of a spoken kind. Nothing when the library has none, rather than something else."""
    query: dict[str, Any] = {"IncludeItemTypes": "Series" if show else "Movie", "Recursive": "true", "SortBy": "Random", "Limit": 1}
    if kind in _CHRISTMAS:
        # Plenty of films are tagged with it for one scene, so a film named for it comes first.
        found = await _items(client, base, headers, "/Items", {**query, "searchTerm": "christmas"})
        found = found or await _items(client, base, headers, "/Items", {**query, "Tags": "christmas"})
    else:
        found = await _items(client, base, headers, "/Items", {**query, "Genres": VIDEO_GENRES[kind]})
    if not found:
        return [], f"{'an' if kind[0] in 'aeiou' else 'a'} {kind} {'show' if show else 'movie'}"
    return await expand(client, base, headers, found[0]), str(found[0].get("Name") or "")


async def expand(client: httpx.AsyncClient, base: str, headers: dict[str, str], item: dict[str, Any]) -> list[dict[str, Any]]:
    """The items to queue for a search hit (an album becomes its tracks, a show its episodes)."""
    kind, item_id = item.get("Type"), str(item.get("Id"))
    if kind == "MusicAlbum":
        tracks = await _items(
            client, base, headers, "/Items",
            {"ParentId": item_id, "IncludeItemTypes": "Audio", "SortBy": "ParentIndexNumber,IndexNumber", "Limit": 100},
        )
        return tracks or [item]
    if kind == "MusicArtist":
        return await _items(
            client, base, headers, "/Items",
            {"ArtistIds": item_id, "IncludeItemTypes": "Audio", "Recursive": "true", "SortBy": "Random", "Limit": 50},
        )
    if kind == "Series":
        return await _items(client, base, headers, f"/Shows/{item_id}/Episodes", {"Limit": 60})
    return [item]


async def expand_id(client: httpx.AsyncClient, base: str, headers: dict[str, str], item_id: str) -> tuple[list[dict[str, Any]], str]:
    """(queue, label) for an item already chosen by id. A book has nothing to play."""
    hits = await _items(client, base, headers, "/Items", {"Ids": item_id})
    if not hits or hits[0].get("Type") == "Book":
        return [], ""
    return await expand(client, base, headers, hits[0]), str(hits[0].get("Name") or "")


# A mood is not a tag anyone files music under, so it stands for a few genres that usually fit.
MOOD_GENRES: dict[str, tuple[str, ...]] = {
    "upbeat": ("pop", "dance", "funk", "disco", "rock"),
    "happy": ("pop", "dance", "funk", "disco"),
    "energetic": ("dance", "rock", "electronic", "hip hop"),
    "chill": ("chill", "lofi", "ambient", "acoustic", "jazz"),
    "relaxing": ("ambient", "chill", "acoustic", "classical", "jazz"),
    "relaxed": ("ambient", "chill", "acoustic", "classical", "jazz"),
    "calm": ("ambient", "chill", "classical", "acoustic", "new age", "jazz"),
    "mellow": ("chill", "lofi", "acoustic", "jazz"),
    "soothing": ("ambient", "chill", "classical", "acoustic", "jazz"),
    "party": ("dance", "pop", "hip hop", "electronic", "disco"),
    "focus": ("classical", "ambient", "instrumental", "lofi", "electronic"),
    "sleep": ("ambient", "classical", "new age", "instrumental"),
}
GENRE_MATCH_LIMIT = 8
GENRE_FUZZY_RATIO = 0.84
GENRE_FUZZY_MIN_LEN = 4
_GENRE_CACHE: dict[str, tuple[float, list[str]]] = {}
_GENRE_CACHE_TTL_S = 600.0
_GENRE_TAIL = re.compile(r"(?<!\s)\s+(?:music|songs?|tunes|tracks?)$")


def _genre_key(text: str) -> str:
    """Letters only, singular-ish: "Hip-Hop", "hip hop" and "hiphops" all become "hiphop"."""
    return normalize(text).replace(" ", "").rstrip("s")


def match_genres(want: str, names: list[str]) -> list[str]:
    """Server genre names that fit a spoken genre: exact, then containing it, then a close misspelling."""
    key = _genre_key(want)
    if not key:
        return []
    keyed = [(name, _genre_key(name)) for name in names if name]
    exact = [name for name, k in keyed if k == key]
    # Tags are messy ("free jazz", "hard bop", no plain "jazz"), so any genre containing the word counts.
    contains = [name for name, k in keyed if key in k and name not in exact]
    fuzzy: list[str] = []
    if not exact and not contains and len(key) >= GENRE_FUZZY_MIN_LEN:
        fuzzy = [name for name, k in keyed if SequenceMatcher(None, key, k).ratio() >= GENRE_FUZZY_RATIO]
    return (exact + contains + fuzzy)[:GENRE_MATCH_LIMIT]


async def genre_names(client: httpx.AsyncClient, base: str, headers: dict[str, str]) -> list[str]:
    """Every music genre the server knows (cached; a failed fetch is not cached)."""
    cached = _GENRE_CACHE.get(base)
    if cached and time.time() - cached[0] < _GENRE_CACHE_TTL_S:
        return cached[1]
    resp = await client.get(f"{base}/MusicGenres", headers=headers, params={"Limit": 1000})
    if resp.status_code != 200:
        return []
    data = resp.json()
    names = [str(g.get("Name")) for g in (data.get("Items") or []) if isinstance(g, dict) and g.get("Name")] if isinstance(data, dict) else []
    if names:  # an empty list is more likely a library still scanning than a library with no genres
        _GENRE_CACHE[base] = (time.time(), names)
    return names


def genre_request(title: str) -> str:
    """The spoken genre or mood in a title: "classical music" -> "classical". Empty when it cannot be one."""
    return _GENRE_TAIL.sub("", normalize(title[:MAX_REQUEST_CHARS])).strip()


async def genre_mix(client: httpx.AsyncClient, base: str, headers: dict[str, str], title: str) -> tuple[list[dict[str, Any]], str]:
    """"play some jazz" / "something upbeat": if `title` names a genre or mood the library has, a shuffled mix of it."""
    spoken = genre_request(title)
    if not spoken:
        return [], ""
    available = await genre_names(client, base, headers)
    if not available:
        return [], ""
    names = match_genres(spoken, available)
    if not names and spoken in MOOD_GENRES:
        for term in MOOD_GENRES[spoken]:
            names += [n for n in match_genres(term, available) if n not in names]
        names = names[:GENRE_MATCH_LIMIT]
    if not names:
        return [], ""
    genres = "|".join(names)
    tracks = await _items(
        client, base, headers, "/Items",
        {"IncludeItemTypes": "Audio", "Recursive": "true", "Genres": genres, "SortBy": "Random", "Limit": DEFAULT_MIX_SIZE},
    )
    if not tracks:
        # Genre tags usually sit on the artist, and the tracks (often YouTube rips) carry no artist tag,
        # so go artist -> songs whose title names that artist.
        artists = await _items(
            client, base, headers, "/Items",
            {"IncludeItemTypes": "MusicArtist", "Recursive": "true", "Genres": genres, "Limit": 8},
        )
        for artist in artists:
            tracks += await tracks_named(client, base, headers, str(artist.get("Name") or ""), 15)
        random.shuffle(tracks)
        tracks = tracks[:DEFAULT_MIX_SIZE]
    return tracks, f"some {spoken}"


async def tracks_named(client: httpx.AsyncClient, base: str, headers: dict[str, str], artist: str, limit: int = 50) -> list[dict[str, Any]]:
    """Songs whose title or artist tag contains the artist's name."""
    want = normalize(artist)
    if len(want) < 2:
        return []
    found = await _items(
        client, base, headers, "/Items",
        {"searchTerm": artist, "IncludeItemTypes": "Audio", "Recursive": "true", "Limit": 100},
    )
    # "Queen - Bohemian Rhapsody" is by Queen; "ABBA - Dancing Queen" merely mentions her.
    leading = re.compile(rf"^{re.escape(want)}\b")
    tagged = re.compile(rf"\b{re.escape(want)}\b")
    out = [
        t for t in found
        if leading.search(normalize(str(t.get("Name") or ""))) or tagged.search(normalize(" ".join(t.get("Artists") or [])))
    ]
    random.shuffle(out)
    return out[:limit]


async def artist_mix(client: httpx.AsyncClient, base: str, headers: dict[str, str], artist: str) -> tuple[list[dict[str, Any]], str]:
    """"play something by Queen": a shuffled set of that artist's songs."""
    hits = await _items(client, base, headers, "/Items", {"searchTerm": artist, "IncludeItemTypes": "MusicArtist", "Recursive": "true", "Limit": 5})
    want = normalize(artist)
    display = artist
    for hit in hits:
        name = normalize(str(hit.get("Name") or ""))
        if name == want or re.search(rf"\b{re.escape(want)}\b", name):
            display = str(hit.get("Name"))
            tagged = await _items(
                client, base, headers, "/Items",
                {"IncludeItemTypes": "Audio", "Recursive": "true", "ArtistIds": str(hit["Id"]), "SortBy": "Random", "Limit": 50},
            )
            if tagged:
                return tagged, display
            break
    named = await tracks_named(client, base, headers, display)
    if not named and not hits and (singer := await _misheard_artist(client, base, headers, artist)) and normalize(singer) != want:
        return await artist_mix(client, base, headers, singer)
    return named, display


_VOWEL_RUN = re.compile(r"[aeiouyw]+")
_FOLD = str.maketrans({"c": "k", "q": "k", "g": "k", "z": "s", "v": "f", "d": "t", "b": "p"})
_NAME_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_NAME_CACHE_TTL_S = 600.0
PHONETIC_MIN_RATIO = 0.85
PHONETIC_MIN_SPELLING = 0.55
ARTIST_MIN_SPELLING = 0.5  # "by lufti" can only be an artist, so its spelling (0.545 against Laufey) may be further off


def phonetic_key(text: str) -> str:
    """A rough sound-alike key: vowels collapsed, voiced/unvoiced pairs merged ("lofey" and "Laufey" both give "lafa")."""
    s = normalize(text).replace(" ", "")
    for a, b in (("ph", "f"), ("ck", "k"), ("kn", "n"), ("wr", "r"), ("qu", "kw"), ("x", "ks"), ("th", "t")):
        s = s.replace(a, b)
    s = s.translate(_FOLD)
    s = _VOWEL_RUN.sub("a", s)
    return re.sub(r"(.)\1+", r"\1", s)


def phonetic_match(want: str, names: list[str], min_spelling: float = PHONETIC_MIN_SPELLING) -> str | None:
    """The library name that sounds most like `want` (a mis-heard artist or album), or None."""
    key, plain = phonetic_key(want), normalize(want)
    if len(key) < 4:
        return None  # too short to tell apart: "lf" would match life, love and leaf
    best, best_score = None, 0.0
    for name in names:
        cand = phonetic_key(name)
        if abs(len(cand) - len(key)) > 2:
            continue
        sound = SequenceMatcher(None, key, cand).ratio()
        spelling = SequenceMatcher(None, plain, normalize(name)).ratio()
        if sound >= PHONETIC_MIN_RATIO and spelling >= min_spelling and sound + spelling > best_score:
            best, best_score = name, sound + spelling
    return best


async def _misheard_artist(client: httpx.AsyncClient, base: str, headers: dict[str, str], heard: str) -> str | None:
    """The library artist that sounds like `heard`, for words already known to name an artist: "lufti" is Laufey."""
    library = await _artist_and_album_items(client, base, headers)
    return phonetic_match(heard, [str(i.get("Name") or "") for i in library if i.get("Type") == "MusicArtist"], ARTIST_MIN_SPELLING)


def _item_words(item: dict[str, Any]) -> set[str]:
    return set(normalize(" ".join([str(item.get("Name") or ""), str(item.get("AlbumArtist") or ""), *(item.get("Artists") or [])])).split())


async def _artist_and_album_items(client: httpx.AsyncClient, base: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    cached = _NAME_CACHE.get(base)
    if cached and time.time() - cached[0] < _NAME_CACHE_TTL_S:
        return cached[1]
    items = await _items(
        client, base, headers, "/Items",
        {"IncludeItemTypes": "MusicArtist,MusicAlbum", "Recursive": "true", "Limit": 3000, "Fields": "SortName"},
    )
    _NAME_CACHE[base] = (time.time(), items)
    return items


_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9",
}
# Words people leave out of, or put into, a film's name: "Back to the Future (Part) 3", "Guardians of the Galaxy (Vol.) 2".
_TITLE_EXTRAS = frozenset({"the", "part", "vol", "volume", "chapter", "number", "no", "movie", "film"})


def title_key(text: str) -> str:
    """A film title as it sounds: "Ant-Man", "ant man" and "antman" agree, and so do "Rocky II", "rocky two" and "rocky 2"."""
    words = [_NUMBER_WORDS.get(w, w) for w in normalize(re.sub(r"\(\d{4}\).*$|\[[^\]]*\]", " ", text)).split()]
    if len(words) > 1 and words[-1] == "v":
        words[-1] = "5"
    return "".join(w for w in words if w not in _TITLE_EXTRAS)


def film_titled(want: str, names: list[str]) -> str | None:
    """The film called exactly `want`, however its number or spacing was written down. "Rocky 2" is never Rocky."""
    key = title_key(want)
    if len(key) < 2:
        return None
    # "Spider-Man to" and "Kung Fu Panda for" are how a 2 and a 4 get heard; "Iron Man one" is just Iron Man.
    tries = [key] + [re.sub(rf"{heard}$", digit, key) for heard, digit in (("too?", "2"), ("for", "4"), ("(?<=[a-z])1", "")) if re.search(rf"{heard}$", key)]
    keyed: dict[str, str] = {}
    for name in names:
        keyed.setdefault(title_key(name), name)
    return next((keyed[k] for k in tries if k in keyed), None)


def closest_names(want: str, names: list[str], most: int = 3) -> list[str]:
    """Library names that sound or look something like `want`, best first: what to offer when nothing matches."""
    key, plain = phonetic_key(want), normalize(want)
    if len(plain) < 4:
        return []
    scored = [
        (SequenceMatcher(None, key, phonetic_key(n)).ratio() + SequenceMatcher(None, plain, normalize(n)).ratio(), n)
        for n in dict.fromkeys(names) if n
    ]
    return [n for score, n in sorted(scored, reverse=True)[:most] if score >= CLOSE_NAME_MIN]


CLOSE_NAME_MIN = 1.2  # sound plus spelling, out of 2: "in-person a group" scores 1.21 against The Emperor's New Groove
NEAR_TITLE_MIN_RATIO = 0.8
NEAR_SOUND_MIN = (0.85, 0.7)  # sound, spelling: "emperor snooker" is 0.86 and 0.71 against The Emperor's New Groove


def near_title(want: str, names: list[str]) -> str | None:
    """The film whose whole title is spelled almost like `want` ("edver's new groove"), or None.

    At least half the words have to be right, or the whole has to sound right ("emperor snooker"). Numbers have to
    agree: "iron men 3" is never Iron Man 2.
    """
    said = normalize(want)
    words = set(said.split())
    if len(words) < 2:
        return None
    best, best_ratio = None, NEAR_TITLE_MIN_RATIO
    for name in names:
        title = normalize(name)
        if re.findall(r"\d+", title_key(name)) != re.findall(r"\d+", title_key(want)):
            continue
        ratio = SequenceMatcher(None, said, title).ratio()
        if 2 * len(words & set(title.split())) < len(words):
            sound = SequenceMatcher(None, phonetic_key(want), phonetic_key(name)).ratio()
            if sound < NEAR_SOUND_MIN[0] or ratio < NEAR_SOUND_MIN[1]:
                continue
            ratio = max(ratio, NEAR_TITLE_MIN_RATIO)
        if ratio >= best_ratio:
            best, best_ratio = name, ratio
    return best


async def _video_items(client: httpx.AsyncClient, base: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    key = f"{base}#video"
    cached = _NAME_CACHE.get(key)
    if cached and time.time() - cached[0] < _NAME_CACHE_TTL_S:
        return cached[1]
    items = await _items(client, base, headers, "/Items", {"IncludeItemTypes": "Movie,Series", "Recursive": "true", "Limit": 3000})
    if items:
        _NAME_CACHE[key] = (time.time(), items)
    return items


async def suggestions(client: httpx.AsyncClient, base: str, headers: dict[str, str], text: str) -> list[str]:
    """Films, artists and albums whose names are nearest to a request that found nothing."""
    req = parse_request(text)
    names = [] if req.prefer == "audio" or req.artist else [str(i.get("Name") or "") for i in await _video_items(client, base, headers)]
    if req.prefer != "video":
        names += [str(i.get("Name") or "") for i in await _artist_and_album_items(client, base, headers)]
    want = req.artist or req.title
    return closest_names(want, [n for n in names if normalize(n) != normalize(want)])


async def exact_title(client: httpx.AsyncClient, base: str, headers: dict[str, str], name: str) -> tuple[list[dict[str, Any]], str]:
    """A song, album or artist named exactly `name` (case and punctuation aside), or nothing. No ranking, no guessing."""
    want = normalize(name)
    if not want:
        return [], ""
    hits = await _items(
        client, base, headers, "/Items",
        {"searchTerm": name, "IncludeItemTypes": "Audio,MusicAlbum,MusicArtist", "Recursive": "true", "Limit": 25},
    )
    exact = [h for h in hits if h.get("Id") and normalize(str(h.get("Name") or "")) == want]
    if not exact:
        return [], ""
    best = next((h for h in exact if h.get("Type") == "Audio"), exact[0])
    return await expand(client, base, headers, best), str(best.get("Name") or name)


async def _names_genre(client: httpx.AsyncClient, base: str, headers: dict[str, str], title: str) -> bool:
    """"rock" and "soul" ask for music, though films carry those names; "rocky" only resembles a genre."""
    return normalize(title) in {word for genre in await genre_names(client, base, headers) for word in [normalize(genre), *normalize(genre).split()]}


def _called(item: dict[str, Any], title: str, film: str) -> bool:
    """Whether `item` is named `title`, by its own name or, for a downloaded song, the title inside the file name."""
    want, name = normalize(title), str(item.get("Name") or "")
    return normalize(name) == want or (
        item.get("Type") == "Audio" and normalize(film) != want and normalize(clean_track_name(name, item.get("Artists") or [])[0]) == want
    )


async def resolve(
    client: httpx.AsyncClient, base: str, headers: dict[str, str], text: str, *, music_only: bool = False
) -> tuple[list[dict[str, Any]], str]:
    """Spoken request -> (queue of Jellyfin items, human label). Empty queue means nothing matched.

    `music_only` is for something that can only play sound, such as an alarm: "misery" is then never the film.
    """
    if not music_only and (wanted := any_video(text)) is not None:
        kind, show = wanted
        return await (video_of_kind(client, base, headers, kind, show) if kind else random_video(client, base, headers, text))
    req = parse_request(text)
    kinds = SEARCH_TYPES
    if music_only:
        req.prefer = "audio"
        kinds = "Audio,MusicAlbum,MusicArtist"
    if req.junk:
        return await exact_title(client, base, headers, req.candidate)
    if req.generic and req.artist:
        return await artist_mix(client, base, headers, req.artist)
    if req.generic and req.prefer == "video":
        return await random_video(client, base, headers, text)
    if req.generic:
        return await default_mix(client, base, headers), "a mix from your music library"
    if req.raw_title:
        full_req = PlayRequest(
            title=req.raw_title, artist=req.artist, prefer=req.prefer, shuffle=req.shuffle, vague=req.vague
        )
        full_hits = await _items(
            client, base, headers, "/Items",
            {"searchTerm": req.raw_title, "IncludeItemTypes": kinds, "Recursive": "true", "Limit": 25},
        )
        full_ranked = rank(full_hits, full_req)
        if full_ranked and full_ranked[0][0] >= MIN_SCORE:
            best = full_ranked[0][1]
            queue = await expand(client, base, headers, best)
            if req.shuffle:
                random.shuffle(queue)
            return queue, str(best.get("Name") or req.raw_title)
    films: dict[str, dict[str, Any]] = {}
    film = None
    if not req.artist and req.prefer != "audio" and not req.vague:
        films = {str(i.get("Name") or ""): i for i in await _video_items(client, base, headers)}
        film = film_titled(req.raw_title or req.title, list(films)) or film_titled(req.title, list(films))
    if film and req.prefer == "video":
        return await expand(client, base, headers, films[film]), film
    if (not film or await _names_genre(client, base, headers, req.title)) and len(req.title.split()) <= 2 and not req.artist and req.prefer != "video":
        tracks, label = await genre_mix(client, base, headers, req.title)
        if tracks:
            return tracks, label
    hits = await _items(
        client, base, headers, "/Items",
        {"searchTerm": req.title, "IncludeItemTypes": kinds, "Recursive": "true", "Limit": 25},
    )
    ranked = rank(hits, req)
    if film and not (ranked and _called(ranked[0][1], req.title, film)):
        # Only something with exactly this name beats the film: the search calls "Rocky" a good match for "rocky 2".
        return await expand(client, base, headers, films[film]), film
    if (not ranked or ranked[0][0] < MIN_SCORE) and len(req.title.split()) > 1:
        # Jellyfin's search is literal, so a misheard word ("rapsody") finds nothing. Search on the
        # longest words separately and let local ranking decide.
        seen = {str(h.get("Id")) for h in hits}
        for word in sorted(set(req.title.split()), key=len, reverse=True)[:2]:
            if len(word) < 4:
                continue
            for extra in await _items(
                client, base, headers, "/Items",
                {"searchTerm": word, "IncludeItemTypes": kinds, "Recursive": "true", "Limit": 40},
            ):
                if str(extra.get("Id")) not in seen:
                    hits.append(extra)
                    seen.add(str(extra.get("Id")))
        ranked = rank(hits, req)
    words = req.title.split()
    if len(words) > 1 and not req.artist and req.prefer != "video" and not (ranked and words[-1] in _item_words(ranked[0][1])):
        # "from the start lofey": the artist run on after the title, and misheard. Without this another band's song of
        # that name wins.
        singer = await _misheard_artist(client, base, headers, words[-1])
        if singer:
            queue, label = await resolve(client, base, headers, f"play the song {' '.join(words[:-1])} by {singer}", music_only=music_only)
            if queue:
                return queue, label
    if (not ranked or ranked[0][0] < MIN_SCORE) and not req.artist and req.prefer != "video" and len(req.title.split()) <= 4:
        # Nothing matched literally. Whisper turns "Laufey" into "lofey", so try the artists and albums by sound.
        library = await _artist_and_album_items(client, base, headers)
        by_name = {str(i.get("Name") or ""): i for i in library}
        heard = phonetic_match(req.title, list(by_name))
        if heard:
            queue = await expand(client, base, headers, by_name[heard])
            if queue:
                return queue, heard
    if (not ranked or ranked[0][0] < MIN_SCORE) and films:
        if near := near_title(req.title, list(films)):
            return await expand(client, base, headers, films[near]), near
    if (not ranked or ranked[0][0] < MIN_SCORE) and req.vague:
        return await default_mix(client, base, headers), "a mix from your music library"
    if not ranked or ranked[0][0] < MIN_SCORE:
        return [], req.title
    best = ranked[0][1]
    sequel = None if re.search(r"\b(?:season|series|episode)\b", req.title) else re.search(r"\d+$", title_key(req.title))
    if films and sequel and best.get("Type") in {"Movie", "Series"} and sequel[0] not in title_key(str(best.get("Name") or "")):
        return [], req.title  # "moana 3" when the library stops at 2: playing another one is not what was asked
    queue = await expand(client, base, headers, best)
    if req.shuffle:
        random.shuffle(queue)
    return queue, str(best.get("Name") or req.title)
