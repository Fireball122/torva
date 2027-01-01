"""Domain vocabulary for speech recognition: a Whisper prompt and a conservative post-ASR corrector.

Whisper (distil-small.en) has never seen most dish names, the artists in your library or the wake word, so it
writes the nearest ordinary English: "pet dye recipe" for "pad thai recipe", "lowfey" for "Laufey".
Two cheap helps, both pure python:

* `current_prompt()` feeds the likely names into Whisper's `initial_prompt` so it spells them right.
* `correct()` rewrites a span of the transcript that SOUNDS like a vocabulary entry. It is deliberately
  timid: an entry only competes when the sentence has context for its category (recipe words for dishes,
  music words for artists), the phonetic similarity must be high, one-word spans need a lead-in word such as
  "by" or "play", ordinary common words are never touched, and at most three spans change per sentence.

Static terms live below; callers register dynamic names (Jellyfin artists and albums, rooms, timer labels)
with `VOCAB.register(category, names)`.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("torva.vocab")

WAKE_WORD = "Torva"

# ---------------------------------------------------------------------------------------------------------------
# Static vocabulary
# ---------------------------------------------------------------------------------------------------------------

_DISHES = """
pad thai, pad see ew, pad kra pao, green curry, red curry, yellow curry, massaman curry, panang curry, tom yum,
tom kha gai, som tam, larb, khao soi, mango sticky rice, thai basil chicken, pho, banh mi, bun cha, bun bo hue,
spring rolls, kung pao chicken, mapo tofu, general tso's chicken, orange chicken, sweet and sour pork, chow mein,
lo mein, fried rice, egg fried rice, dim sum, wonton soup, hot and sour soup, char siu, peking duck, congee,
bao buns, xiaolongbao, dan dan noodles, sesame chicken, beef and broccoli, egg drop soup, scallion pancakes,
ramen, tonkotsu ramen, miso ramen, sushi, sashimi, tempura, udon, soba, teriyaki chicken, chicken katsu,
tonkatsu, okonomiyaki, takoyaki, yakitori, gyoza, miso soup, onigiri, katsu curry, tamagoyaki, chawanmushi,
bibimbap, bulgogi, kimchi, kimchi fried rice, kimchi jjigae, japchae, tteokbokki, korean fried chicken, galbi,
sundubu jjigae, kimbap, chicken tikka masala, tikka masala, butter chicken, palak paneer, saag paneer,
paneer tikka, biryani, chana masala, dal makhani, tarka dal, aloo gobi, vindaloo, korma, rogan josh, samosa,
garlic naan, tandoori chicken, masala dosa, idli, sambar, pakora, raita, jalfrezi, bhuna, poha, upma,
shakshuka, hummus, falafel, shawarma, baba ganoush, tabbouleh, fattoush, shish kebab, labneh, manakish,
mujadara, kibbeh, stuffed grape leaves, baklava, halloumi, gyro, carbonara, spaghetti carbonara, bolognese,
spaghetti bolognese, lasagna, risotto, mushroom risotto, gnocchi, cacio e pepe, aglio e olio, arrabbiata,
puttanesca, pesto, fettuccine alfredo, penne alla vodka, margherita pizza, focaccia, bruschetta, caprese salad,
osso buco, chicken parmesan, eggplant parmesan, tiramisu, panna cotta, minestrone, ravioli, tortellini,
amatriciana, carpaccio, arancini, calzone, panzanella, ribollita, ratatouille, coq au vin, beef bourguignon,
quiche lorraine, croque monsieur, crepes, french onion soup, bouillabaisse, cassoulet, tarte tatin,
creme brulee, souffle, croissant, madeleines, gratin dauphinois, nicoise salad, paella, tortilla espanola,
gazpacho, patatas bravas, churros, tacos al pastor, carnitas, enchiladas, quesadillas, burritos, fajitas,
guacamole, pozole, mole poblano, chilaquiles, tamales, huevos rancheros, ceviche, empanadas, arepas, pupusas,
birria, elote, nachos, chili con carne, mac and cheese, meatloaf, pot roast, pulled pork, brisket, fried chicken,
buffalo wings, clam chowder, gumbo, jambalaya, cornbread, biscuits and gravy, french toast, eggs benedict,
banana bread, apple pie, pumpkin pie, brownies, chocolate chip cookies, cheesecake, shepherd's pie, cottage pie,
fish and chips, bangers and mash, toad in the hole, yorkshire pudding, sunday roast, full english breakfast,
beef wellington, sticky toffee pudding, scones, victoria sponge, cornish pasty, bubble and squeak,
lancashire hotpot, kedgeree, goulash, pierogi, borscht, beef stroganoff, schnitzel, spaetzle, moussaka,
souvlaki, spanakopita, tzatziki, jollof rice, injera, tagine, couscous, bobotie, poutine, pavlova, lamingtons,
roast chicken, roast potatoes, mashed potatoes, tomato soup, chicken noodle soup, lentil soup, beef stew,
stir fry, omelette, scrambled eggs, grilled cheese, caesar salad, greek salad, coleslaw, cheeseburger,
garlic bread, sourdough bread, pizza dough, pasta salad, potato salad, baked potato, flapjacks
"""

_CUISINES = """
thai, vietnamese, chinese, japanese, korean, indian, italian, french, mexican, greek, turkish, lebanese,
moroccan, ethiopian, spanish, british, american, cajun, vegan, vegetarian, gluten free, keto
"""

_COOKING = """
recipe, ingredients, simmer, saute, braise, blanch, marinate, whisk, knead, preheat, tablespoon, teaspoon,
ounces, grams, milliliters, fahrenheit, celsius, cilantro, coriander, scallions, zucchini, aubergine, eggplant,
courgette, arugula, paprika, cumin, turmeric, cardamom, saffron, tahini, miso, gochujang, sriracha, fish sauce,
soy sauce, coconut milk, ghee, basil, oregano, thyme, rosemary, parsley, garlic, shallots, ginger, lemongrass,
oven, air fryer, slow cooker, instant pot, skillet, wok, dutch oven
"""

_HOUSEHOLD = """
kitchen, living room, bedroom, bathroom, hallway, garage, office, basement, porch, patio, garden, lights,
lamp, thermostat, heating, blinds, curtains, fan, plug, socket, switch, sensor, camera, doorbell, front door,
garage door, alarm, timer, reminder, volume, brightness, dim, Home Assistant, Jellyfin, Immich, Tailscale
"""

_MUSIC = """
play, pause, resume, skip, shuffle, repeat, album, artist, playlist, song, track, lyrics, from the start
"""

_PROMPT_STATIC_PRIORITY = (
    "pad thai", "pho", "tikka masala", "carbonara", "shakshuka", "bibimbap", "ramen", "banh mi", "gnocchi",
    "tiramisu", "kimchi", "falafel",
)


def _split(blob: str) -> list[str]:
    return [t.strip() for t in blob.replace("\n", " ").split(",") if t.strip()]


# Words that say "this sentence is about <category>"; an entry only competes when one is present.
_CONTEXT: dict[str, frozenset[str]] = {
    "dish": frozenset(
        "recipe recipes cook cooking cooked make making dinner lunch breakfast supper eat eating food ingredient "
        "ingredients bake baking dish meal order menu prepare fry grill roast homemade tonight".split()
    ),
    "music": frozenset(
        "play played playing song songs music album albums artist artists band listen listening queue shuffle "
        "track tracks playlist by sing sings hear who".split()
    ),
}
# Categories that are corrected, and the context group each one needs. Rooms and devices are only used in the
# prompt: "bedroom" and "bathroom" sound alike, so a guess between two real rooms would be worse than none.
_CORRECTED: dict[str, str] = {"dish": "dish", "artist": "music", "album": "music", "track": "music"}
# Words that may directly precede a single-word span that is a name ("by lowfey", "play lowfey").
_LEAD_IN = frozenset(
    "by play plays played playing artist band some of from to hear on queue shuffle album song songs music "
    "listen listening put is about".split()
)
# The same for dishes ("recipe for bibimbab", "make ramin"). A name-like single word after one of these is a dish.
_DISH_LEAD_IN = frozenset("for make cook of some a the with try".split())
# Never rewrite a single word from this set: ordinary English that merely sounds like a name.
_COMMON = frozenset(
    """
    a about above across after again against all almost alone along also always am an and another any anyone
    anything are around as ask at away back bad be because been before behind being best better between big bit
    black blue body book both boy bring brother but buy by call came can car care case cat change child city
    close cold come could country cut day did die do does dog done door down draw drive during each early earth
    easy eat end enough even ever every eye face fact fall family far fast father feel few find fine fire first
    five food foot for form four free friend from front full game gave get girl give go going gold gone good got
    great green ground group grow had hair half hand happy hard has have he head hear heart heat held help her here
    high hill him his hold home hope horse hot hour house how however hundred idea if in into is it its job just
    keep kid kind king knew know lady land large last late law lead learn least leave left less let letter life
    light like line list little live long look lord lost lot love low made make man many may me mean men might mind
    mine miss moon more morning most mother move much must my name near need never new next nice night no none
    nor north not note nothing now number of off often oh old on once one only open or other our out over own page
    paper part past people person place plan play point power press pretty problem put quite rain ran reach read
    ready real red rest right river road rock room round run said same sat saw say school sea second see seem seen
    sent set seven several she ship short should show side sign simple since sit six sleep slow small snow so some
    something soon sound south speak stand star start state stay step still stone stop story street strong such
    summer sun sure table take talk tell ten than thank that the their them then there these they thing think
    third this those though thought three through time to today together told too took top tree true try turn two
    under until up upon us use very voice wait walk want war warm was watch water way we week well went were west
    what when where which while white who whole why wide will wind window winter wish with within without woman
    women word work world would write year yes yet you young your
    lofi lo-fi jazz rock pop rap soul blues metal punk indie folk country classical techno house disco reggae
    """.split()
)
# A short dish that Whisper hears as a one-syllable word ("foe recipe", "make fuh"): corrected only when the
# neighbours make it a dish, since entries under four letters are too short to match by sound alone.
_ALIASES: dict[str, str] = {"fuh": "pho", "foe": "pho", "fo": "pho", "fah": "pho"}
_ALIAS_BEFORE = frozenset("make cook".split())
_ALIAS_AFTER = frozenset("recipe recipes soup noodles noodle broth".split())
_MAX_CORRECTIONS = 3
DEFAULT_THRESHOLD = 0.86

# ---------------------------------------------------------------------------------------------------------------
# Phonetic keys
# ---------------------------------------------------------------------------------------------------------------

_VOWELS = set("aeiou")
_MERGE = str.maketrans({"b": "p", "d": "t", "g": "k", "v": "f", "z": "s", "j": "C", "c": "k", "q": "k"})
_WORD_RE = re.compile(r"[A-Za-z0-9']+")


@functools.lru_cache(maxsize=8192)
def _word_key(word: str) -> str:
    """Rough English sound key: voicing merged, vowel runs collapsed to one of a, i, o."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return ""
    for pat, rep in (
        ("tch", "C"), ("sch", "sk"), ("ch", "C"), ("sh", "S"), ("ph", "f"), ("th", "t"), ("wh", "w"),
        ("ck", "k"), ("qu", "kw"), ("x", "ks"), ("ght", "t"), ("gh", ""),
    ):
        w = w.replace(pat, rep)
    if w.startswith(("kn", "gn", "wr")):
        w = w[1:]
    # c and g before e, i, y are soft: "cinema", "ginger".
    w = re.sub(r"c(?=[eiy])", "s", w)
    w = re.sub(r"g(?=[eiy])", "j", w)
    # Silent final e after a consonant ("dane", "lorde") when the word has an earlier vowel.
    if len(w) > 3 and w.endswith("e") and w[-2] not in _VOWELS and any(ch in _VOWELS for ch in w[:-2]):
        w = w[:-1]
    out: list[str] = []
    run = ""

    def flush() -> None:
        nonlocal run
        if run:
            # The last letter decides the vowel class: ay, ai, ey, ye -> i; au, ow, ou -> o; a -> a.
            out.append("o" if run[-1] in "ouw" else "a" if run[-1] == "a" else "i")
            run = ""

    for i, ch in enumerate(w):
        if ch in _VOWELS:
            run += ch
        elif ch in "wy" and run:
            run += ch  # glues onto the vowel before it (lowfey: o+w, e+y)
        elif ch == "y" and out:
            run = ch  # y after a consonant is a vowel ("dye")
        elif ch == "h" and i > 0:
            # h is pronounced only between vowels (radiohead); otherwise it is silent or part of a digraph.
            if not (w[i - 1] in _VOWELS and i + 1 < len(w) and w[i + 1] in _VOWELS):
                continue
            flush()
            out.append("h")
        else:
            flush()
            c = ch.translate(_MERGE)
            if not out or out[-1] != c:
                out.append(c)
    flush()
    return "".join(out)


def phonetic_key(text: str) -> str:
    """Key for a phrase: per-word keys concatenated (spaces vanish, "tick a" and "tika" meet)."""
    return "".join(_word_key(w) for w in _WORD_RE.findall(text))


_VOWEL_KEYS = set("aio")


def _sim(a: str, b: str, floor: float = 0.0) -> float:
    """Weighted edit similarity in [0, 1]; vowel substitutions are cheap, consonant ones expensive.

    With `floor`, gives up early (returns 0.0) once the similarity cannot reach it.
    """
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    longest = max(len(a), len(b))
    budget = (1.0 - floor) * longest
    prev = [float(j) for j in range(len(b) + 1)]
    for i, ca in enumerate(a, 1):
        cur = [float(i)]
        for j, cb in enumerate(b, 1):
            if ca == cb:
                sub = 0.0
            elif ca in _VOWEL_KEYS and cb in _VOWEL_KEYS:
                sub = 0.4
            elif ca in _VOWEL_KEYS or cb in _VOWEL_KEYS:
                sub = 1.4
            else:
                sub = 1.0
            # An r after a vowel colors it ("lorfi" for "laufey"), so it is as cheap to drop as a vowel.
            ins = 0.5 if cb in _VOWEL_KEYS or (cb == "r" and j >= 2 and b[j - 2] in _VOWEL_KEYS) else 1.0
            dele = 0.5 if ca in _VOWEL_KEYS or (ca == "r" and i >= 2 and a[i - 2] in _VOWEL_KEYS) else 1.0
            cur.append(min(prev[j - 1] + sub, prev[j] + dele, cur[j - 1] + ins))
        if min(cur) > budget:
            return 0.0
        prev = cur
    return max(0.0, 1.0 - prev[-1] / longest)


def _skeleton(key: str) -> str:
    return "".join(c for c in key if c not in _VOWEL_KEYS)


@dataclass(frozen=True)
class Correction:
    original: str
    replacement: str
    category: str
    score: float


@dataclass(frozen=True)
class _Entry:
    name: str
    category: str
    words: int
    key: str
    skeleton: str


def _make_entry(name: str, category: str) -> _Entry | None:
    clean = " ".join(name.split())
    key = phonetic_key(clean)
    if len(clean) < 4 or not key:
        return None
    return _Entry(clean, category, len(_WORD_RE.findall(clean)), key, _skeleton(key))


def _mimic_case(span: str, entry: str) -> str:
    if span[:1].isupper():
        return entry[:1].upper() + entry[1:]
    # An all-lowercase transcript stays lowercase unless the name has its own capitals (ABBA, AJR).
    if span.islower() and not any(c.isupper() for c in entry[1:]):
        return entry.lower()
    return entry


# ---------------------------------------------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------------------------------------------


class Vocabulary:
    """Static terms plus dynamic names, with a prompt builder and the conservative corrector."""

    def __init__(self, *, load_static: bool = True, threshold: float = DEFAULT_THRESHOLD) -> None:
        self._lock = threading.Lock()
        self.threshold = threshold
        self._terms: dict[str, tuple[str, ...]] = {}
        self._entries: dict[str, tuple[_Entry, ...]] = {}
        if load_static:
            self.register("dish", _split(_DISHES))
            self.register("cuisine", _split(_CUISINES))
            self.register("cooking", _split(_COOKING))
            self.register("household", _split(_HOUSEHOLD))
            self.register("musicword", _split(_MUSIC))

    # -- registration ----------------------------------------------------------------------------------------

    def register(self, category: str, names: Iterable[str]) -> int:
        """Replace everything registered under `category`; returns how many names were kept."""
        seen: dict[str, None] = {}
        for raw in names:
            name = " ".join(str(raw or "").split())
            if 2 <= len(name) <= 80:
                seen.setdefault(name, None)
        kept = tuple(seen)
        entries: tuple[_Entry, ...] = ()
        if category in _CORRECTED:
            entries = tuple(e for e in (_make_entry(n, category) for n in kept) if e is not None)
        with self._lock:
            self._terms[category] = kept
            self._entries[category] = entries
        return len(kept)

    def clear(self, category: str) -> None:
        with self._lock:
            self._terms.pop(category, None)
            self._entries.pop(category, None)

    def names(self, category: str) -> tuple[str, ...]:
        with self._lock:
            return self._terms.get(category, ())

    # -- prompt ----------------------------------------------------------------------------------------------

    def current_prompt(self, max_chars: int = 300) -> str:
        """A short glossary for Whisper's `initial_prompt`: wake word, household names, then dishes."""
        with self._lock:
            terms = dict(self._terms)
        groups: list[Iterable[str]] = [
            [WAKE_WORD, "Jellyfin"],
            terms.get("room", ()),
            [a for a in terms.get("artist", ()) if a.lower() not in _NOT_IN_PROMPT],
            terms.get("timer", ()),
            terms.get("album", ()),
            _PROMPT_STATIC_PRIORITY,
        ]
        out: list[str] = []
        used = len("Glossary: ")
        seen: set[str] = set()
        # Round-robin so one big category cannot crowd out the rest.
        iters = [iter(g) for g in groups]
        while iters and used < max_chars:
            progressed = False
            for it in list(iters):
                term = next(it, None)
                if term is None:
                    iters.remove(it)
                    continue
                progressed = True
                low = term.lower()
                if low in seen:
                    continue
                if used + len(term) + 2 > max_chars:
                    iters.remove(it)
                    continue
                seen.add(low)
                out.append(term)
                used += len(term) + 2
            if not progressed:
                break
        return "Glossary: " + ", ".join(out) + "." if out else ""

    def hotwords(self, max_chars: int = 120) -> str:
        """Space-joined names for Whisper's `hotwords` (the most distinctive dynamic names first)."""
        with self._lock:
            pool = [WAKE_WORD, *self._terms.get("room", ()), *self._terms.get("artist", ())]
        out: list[str] = []
        used = 0
        for term in pool:
            if used + len(term) + 1 > max_chars:
                break
            out.append(term)
            used += len(term) + 1
        return " ".join(out)

    # -- correction ------------------------------------------------------------------------------------------

    def correct(self, text: str) -> str:
        return self.correct_detailed(text)[0]

    def correct_detailed(self, text: str) -> tuple[str, list[Correction]]:
        """Return (text, corrections). Text is returned byte-identical when nothing qualifies."""
        if not text or len(text) > 600:
            return text, []
        heard: list[Correction] = []
        for pattern, name, needs in _HEARD_AS:
            if needs is None or needs.search(text):
                text, count = pattern.subn(name, text)
                if count:
                    heard.append(Correction(pattern.pattern, name, "heard_as", 1.0))
        text, found = self._correct_fuzzy(text)
        return text, heard + found

    def _correct_fuzzy(self, text: str) -> tuple[str, list[Correction]]:
        tokens = list(_WORD_RE.finditer(text))
        if not tokens:
            return text, []
        lowered = [m.group(0).lower() for m in tokens]
        present = set(lowered)
        with self._lock:
            entries = dict(self._entries)
        active: list[_Entry] = []
        for category, group in _CORRECTED.items():
            if present & _CONTEXT[group]:
                active.extend(entries.get(category, ()))
        if not active:
            return text, []
        exact = {e.name.lower() for e in active}

        candidates: list[tuple[float, int, int, _Entry]] = []
        n_tokens = len(tokens)
        if "dish" in entries and present & _CONTEXT["dish"]:
            for i, word in enumerate(lowered):
                alias = _ALIASES.get(word)
                follows = lowered[i + 1] if i + 1 < n_tokens else ""
                if alias and ((i > 0 and lowered[i - 1] in _ALIAS_BEFORE) or follows in _ALIAS_AFTER):
                    candidates.append((1.0, i, i + 1, _Entry(alias, "dish", 1, "", "")))
        by_first: dict[str, list[_Entry]] = {}
        for entry in active:
            by_first.setdefault(entry.key[0], []).append(entry)
        sims: dict[tuple[str, str], float] = {}
        max_width = max(e.words for e in active) + 2
        for width in range(1, min(max_width, n_tokens) + 1):
            for start in range(0, n_tokens - width + 1):
                span_words = lowered[start : start + width]
                if " ".join(span_words) in exact or any(w.isdigit() for w in span_words):
                    continue
                key = "".join(_word_key(w) for w in span_words)
                if not key:
                    continue
                skeleton_len = len(_skeleton(key))
                for entry in by_first.get(key[0], ()):
                    if not entry.words - 1 <= width <= entry.words + 2 or abs(len(key) - len(entry.key)) > 3:
                        continue
                    if abs(skeleton_len - len(entry.skeleton)) > 1:
                        continue
                    memo_key = (key, entry.key)
                    score = sims.get(memo_key)
                    if score is None:
                        score = sims[memo_key] = _sim(key, entry.key, self.threshold)
                    if score >= self.threshold and self._span_allowed(span_words, entry, lowered, start):
                        candidates.append((score, start, start + width, entry))
        if not candidates:
            return text, []
        candidates.sort(key=lambda c: (-c[0], c[1]))
        taken: list[tuple[int, int]] = []
        chosen: list[tuple[int, int, _Entry, float]] = []
        for score, a, b, entry in candidates:
            if len(chosen) >= _MAX_CORRECTIONS:
                break
            if any(a < tb and ta < b for ta, tb in taken):
                continue
            taken.append((a, b))
            chosen.append((a, b, entry, score))
        out = text
        applied: list[Correction] = []
        for a, b, entry, score in sorted(chosen, key=lambda c: -c[0]):
            lo, hi = tokens[a].start(), tokens[b - 1].end()
            original = text[lo:hi]
            replacement = _mimic_case(original, entry.name)
            out = out[:lo] + replacement + out[hi:]
            applied.append(Correction(original, replacement, entry.category, round(score, 3)))
        applied.reverse()
        return out, applied

    @staticmethod
    def _span_allowed(span_words: list[str], entry: _Entry, lowered: list[str], start: int) -> bool:
        if len(span_words) == 1:
            word = span_words[0]
            if word in _COMMON or len(word) < 4:
                return False
            # Single words need a lead-in directly before them ("by lowfey", "play lowfey", "recipe for ramin").
            lead_in = _DISH_LEAD_IN if entry.category == "dish" else _LEAD_IN
            return start > 0 and lowered[start - 1] in lead_in
        # Multi-word span: a function-word-only span is ordinary grammar, never a name, and a span that
        # differs from the entry only by function words ("roast a chicken") is not a mishearing.
        if all(w in _FUNCTION_WORDS or w in _REQUEST_WORDS for w in span_words):
            return False
        core = [w for w in span_words if w not in _FUNCTION_WORDS]
        return core != [w for w in entry.name.lower().split() if w not in _FUNCTION_WORDS]


# Names that sound like the start of an everyday command. Priming Whisper with them does more harm than good.
_NOT_IN_PROMPT = frozenset({"gotye"})
_FUNCTION_WORDS = frozenset("a an the to of in on at is it its and or for with from by as be are was i you we".split())
# Words of an everyday request. A span made only of these is the request itself, however much a library name sounds
# like it: "play music" became the artist "\u00dcPlayMusic", "go to" became "gotye" and "to do" became "toto".
_REQUEST_WORDS = frozenset("play music song some my me go do rain stop pause turn skip next".split())

# What Whisper tends to write for these names. Sound-alike scoring cannot reach them.
# The third field, when set, is what else the sentence must mention for the swap to be safe.
_HEARD_AS: tuple[tuple[re.Pattern[str], str, re.Pattern[str] | None], ...] = (
    (re.compile(r"\bjelly ?(?:fan|fit|fin)\b", re.I), "Jellyfin", None),
    (re.compile(r"\ballow fees?\b", re.I), "Laufey", re.compile(r"\b(?:play|song|music|alarm|from the start)\b", re.I)),
    # The artist's name in the glossary makes Whisper hear him in "go to": it played his song and left the page up.
    (re.compile(r"\bgotye (?:to )?(?:my|by|the) home ?(?:page|screen)\b", re.I), "go to my home page", None),
    (re.compile(r"\b(?<=home )age\b(?=\W*$)", re.I), "page", re.compile(r"\bgo (?:back )?to (?:my|your|the) home age\b", re.I)),
)

# Process-wide instance the server shares.
VOCAB = Vocabulary()


def correct(text: str) -> str:
    return VOCAB.correct(text)


def current_prompt(max_chars: int = 300) -> str:
    return VOCAB.current_prompt(max_chars)


# ---------------------------------------------------------------------------------------------------------------
# Jellyfin
# ---------------------------------------------------------------------------------------------------------------

JELLYFIN_CACHE_SECONDS = 24 * 3600
JELLYFIN_LIMIT = 300


async def _jf_names(client: httpx.AsyncClient, base: str, headers: Mapping[str, str], kind: str, limit: int) -> list[str]:
    resp = await client.get(
        f"{base.rstrip('/')}/Items",
        headers=dict(headers),
        params={
            "IncludeItemTypes": kind,
            "Recursive": "true",
            # Not PlayCount: Jellyfin answers 500 when it is asked to sort by it without a user.
            "SortBy": "SortName",
            "Limit": str(limit),
        },
    )
    resp.raise_for_status()
    items = resp.json().get("Items") or []
    return [str(i.get("Name")) for i in items if isinstance(i, dict) and i.get("Name")]


async def refresh_from_jellyfin(
    base: str,
    headers: Mapping[str, str],
    *,
    vocab: Vocabulary | None = None,
    cache_path: Path | str | None = None,
    client: httpx.AsyncClient | None = None,
    now: float | None = None,
    limit: int = JELLYFIN_LIMIT,
) -> dict[str, Any]:
    """Register the library's top artists and albums. Uses a day-old disk cache instead of the network.

    Returns {"source": "cache"|"network", "artists": n, "albums": n}. Network trouble with no usable cache
    raises; with a stale cache the stale names are registered and the error is logged.
    """
    target = vocab or VOCAB
    clock = time.time() if now is None else now
    path = Path(cache_path) if cache_path else None
    cached: dict[str, Any] | None = None
    if path and path.is_file():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("vocab cache unreadable (%s); ignoring", exc)
    if cached and clock - float(cached.get("fetched", 0)) < JELLYFIN_CACHE_SECONDS:
        return _apply_jellyfin(target, cached, "cache")

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=10)
    try:
        artists, albums, tracks = await asyncio.gather(
            _jf_names(http, base, headers, "MusicArtist", limit),
            _jf_names(http, base, headers, "MusicAlbum", limit),
            _jf_names(http, base, headers, "Audio", limit),
        )
    except (httpx.HTTPError, ValueError) as exc:
        if cached:
            logger.warning("Jellyfin vocab refresh failed (%s); using stale cache", exc)
            return _apply_jellyfin(target, cached, "stale-cache")
        raise
    finally:
        if owns_client:
            await http.aclose()
    data = {"fetched": clock, "artists": artists, "albums": albums, "tracks": tracks}
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    return _apply_jellyfin(target, data, "network")


def _apply_jellyfin(vocab: Vocabulary, data: Mapping[str, Any], source: str) -> dict[str, Any]:
    artists = vocab.register("artist", data.get("artists") or [])
    albums = vocab.register("album", data.get("albums") or [])
    tracks = vocab.register("track", data.get("tracks") or [])
    return {"source": source, "artists": artists, "albums": albums, "tracks": tracks}
