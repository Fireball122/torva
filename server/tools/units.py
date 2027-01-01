"""Deterministic unit conversion and safe arithmetic (no eval, no network)."""

from __future__ import annotations

import math
import re
from typing import Any

from server.config import Settings
from server.spoken_numbers import words_to_digits

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "units",
        "description": (
            "Convert between units (length, mass, volume incl. cooking cups/tablespoons/teaspoons, "
            "temperature, speed, data size, time spans) and do exact arithmetic or percentages. "
            "Use for '5 miles in km', '350 fahrenheit to celsius', 'how many tablespoons in a cup', "
            "'what's 15 percent of 86', '12 * (3 + 4)'. Does not support currency."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The conversion or sum, in the user's words.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

MAX_QUERY_CHARS = 200
MAX_DEPTH = 40
MAX_EXPONENT = 1000
MAX_MAGNITUDE = 1e300


class UnitsError(ValueError):
    """An error whose message is safe to speak aloud."""


# ---------------------------------------------------------------- unit table

# category -> canonical key -> (factor to the category base, singular, plural)
_CATS: dict[str, dict[str, tuple[float, str, str]]] = {
    "length": {
        "mm": (0.001, "millimetre", "millimetres"),
        "cm": (0.01, "centimetre", "centimetres"),
        "m": (1.0, "metre", "metres"),
        "km": (1000.0, "kilometre", "kilometres"),
        "in": (0.0254, "inch", "inches"),
        "ft": (0.3048, "foot", "feet"),
        "yd": (0.9144, "yard", "yards"),
        "mi": (1609.344, "mile", "miles"),
        "nmi": (1852.0, "nautical mile", "nautical miles"),
    },
    "mass": {
        "mg": (0.001, "milligram", "milligrams"),
        "g": (1.0, "gram", "grams"),
        "kg": (1000.0, "kilogram", "kilograms"),
        "t": (1_000_000.0, "tonne", "tonnes"),
        "oz": (28.349523125, "ounce", "ounces"),
        "lb": (453.59237, "pound", "pounds"),
        "st": (6350.29318, "stone", "stone"),
        "ton": (907184.74, "ton", "tons"),
    },
    "volume": {
        "ml": (1.0, "millilitre", "millilitres"),
        "l": (1000.0, "litre", "litres"),
        "tsp": (4.92892159375, "teaspoon", "teaspoons"),
        "tbsp": (14.78676478125, "tablespoon", "tablespoons"),
        "floz": (29.5735295625, "fluid ounce", "fluid ounces"),
        "cup": (236.5882365, "cup", "cups"),
        "pt": (473.176473, "pint", "pints"),
        "qt": (946.352946, "quart", "quarts"),
        "gal": (3785.411784, "gallon", "gallons"),
    },
    "speed": {
        "mps": (1.0, "metre per second", "metres per second"),
        "kph": (1 / 3.6, "kilometre per hour", "kilometres per hour"),
        "mph": (0.44704, "mile per hour", "miles per hour"),
        "kn": (1852.0 / 3600.0, "knot", "knots"),
        "fps": (0.3048, "foot per second", "feet per second"),
    },
    "data": {
        "bit": (1.0, "bit", "bits"),
        "byte": (8.0, "byte", "bytes"),
        "kb": (8e3, "kilobyte", "kilobytes"),
        "mb": (8e6, "megabyte", "megabytes"),
        "gb": (8e9, "gigabyte", "gigabytes"),
        "tb": (8e12, "terabyte", "terabytes"),
        "kib": (8 * 1024.0, "kibibyte", "kibibytes"),
        "mib": (8 * 1024.0**2, "mebibyte", "mebibytes"),
        "gib": (8 * 1024.0**3, "gibibyte", "gibibytes"),
        "tib": (8 * 1024.0**4, "tebibyte", "tebibytes"),
        "kbit": (1e3, "kilobit", "kilobits"),
        "mbit": (1e6, "megabit", "megabits"),
        "gbit": (1e9, "gigabit", "gigabits"),
    },
    "time": {
        "ms": (0.001, "millisecond", "milliseconds"),
        "s": (1.0, "second", "seconds"),
        "min": (60.0, "minute", "minutes"),
        "h": (3600.0, "hour", "hours"),
        "day": (86400.0, "day", "days"),
        "week": (604800.0, "week", "weeks"),
        "month": (30 * 86400.0, "month", "months"),
        "year": (365 * 86400.0, "year", "years"),
    },
    # Temperature is handled by formula; the factor here is unused.
    "temperature": {
        "c": (1.0, "degree Celsius", "degrees Celsius"),
        "f": (1.0, "degree Fahrenheit", "degrees Fahrenheit"),
        "k": (1.0, "kelvin", "kelvin"),
    },
}

# spoken alias -> list of (category, key). Several entries means ambiguous (resolved by the other side).
_ALIASES: dict[str, list[tuple[str, str]]] = {}


def _alias(cat: str, key: str, *names: str) -> None:
    for name in names:
        entry = (cat, key)
        bucket = _ALIASES.setdefault(name, [])
        if entry not in bucket:
            bucket.append(entry)


def _build_aliases() -> None:
    for cat, units in _CATS.items():
        for key, (_f, sing, plur) in units.items():
            _alias(cat, key, key, sing, plur)
    _alias("length", "mm", "millimeter", "millimeters")
    _alias("length", "cm", "centimeter", "centimeters")
    _alias("length", "m", "meter", "meters", "metre", "metres")
    _alias("length", "km", "kilometer", "kilometers", "kms", "klick", "klicks")
    _alias("length", "in", "inches", "inch", '"')
    _alias("length", "ft", "foot", "feet", "'")
    _alias("length", "mi", "miles", "mile")
    _alias("length", "nmi", "nautical mile", "nautical miles")
    _alias("mass", "lb", "lbs", "pound", "pounds")
    _alias("mass", "oz", "ounce", "ounces")
    _alias("mass", "t", "metric ton", "metric tons", "tonnes", "tonne")
    _alias("mass", "ton", "short ton", "short tons", "us ton", "us tons")
    _alias("mass", "g", "gm", "gms")
    _alias("mass", "kg", "kgs", "kilo", "kilos")
    _alias("volume", "ml", "milliliter", "milliliters", "mls", "cc")
    _alias("volume", "l", "liter", "liters", "ltr")
    _alias("volume", "tsp", "tsps", "teaspoon", "teaspoons")
    _alias("volume", "tbsp", "tbsps", "tbs", "tablespoon", "tablespoons")
    _alias("volume", "floz", "fl oz", "fluid ounce", "fluid ounces", "fl. oz", "fl ounce", "fl ounces")
    _alias("volume", "floz", "oz")
    _alias("volume", "cup", "cups", "us cup", "us cups")
    _alias("volume", "pt", "pint", "pints")
    _alias("volume", "qt", "quart", "quarts")
    _alias("volume", "gal", "gallon", "gallons", "gals")
    _alias("speed", "mph", "miles per hour", "mile per hour", "miles an hour")
    _alias("speed", "kph", "kmh", "km/h", "kmph", "kilometers per hour", "kilometres per hour",
           "kilometer per hour", "kilometre per hour")
    _alias("speed", "mps", "m/s", "meters per second", "metres per second", "meter per second")
    _alias("speed", "kn", "kt", "kts", "knot", "knots")
    _alias("speed", "fps", "ft/s", "feet per second", "foot per second")
    _alias("data", "byte", "bytes", "b")
    _alias("data", "bit", "bits")
    _alias("data", "kb", "kilobyte", "kilobytes", "kbyte")
    _alias("data", "mb", "megabyte", "megabytes", "mbyte", "meg", "megs")
    _alias("data", "gb", "gigabyte", "gigabytes", "gbyte", "gig", "gigs")
    _alias("data", "tb", "terabyte", "terabytes", "tbyte")
    _alias("data", "kbit", "kilobit", "kilobits", "kbits")
    _alias("data", "mbit", "megabit", "megabits", "mbits")
    _alias("data", "gbit", "gigabit", "gigabits", "gbits")
    _alias("time", "ms", "millisecond", "milliseconds", "msec")
    _alias("time", "s", "sec", "secs", "second", "seconds")
    _alias("time", "min", "mins", "minute", "minutes")
    _alias("time", "h", "hr", "hrs", "hour", "hours")
    _alias("time", "day", "days")
    _alias("time", "week", "weeks", "wk", "wks")
    _alias("time", "month", "months")
    _alias("time", "year", "years", "yr", "yrs")
    _alias("temperature", "c", "celsius", "centigrade", "degc", "deg c")
    _alias("temperature", "f", "fahrenheit", "degf", "deg f")
    _alias("temperature", "k", "kelvin", "kelvins")


_build_aliases()

_CURRENCY_WORDS = {
    "usd", "eur", "gbp", "jpy", "cad", "aud", "chf", "cny", "inr", "mxn", "btc",
    "dollar", "dollars", "buck", "bucks", "euro", "euros", "yen", "peso", "pesos",
    "rupee", "rupees", "pound sterling", "pounds sterling", "quid", "bitcoin", "cents", "cent",
}

_CURRENCY_MSG = (
    "I can't do currency conversions, I'm afraid. Exchange rates move around and I don't have a live feed."
)


def _lookup(raw: str) -> list[tuple[str, str]]:
    name = raw.strip().lower()
    name = re.sub(r"^(?:degrees?|deg\.?|°)\s*", "", name)
    name = name.replace("°", "")
    name = re.sub(r"^(?:us|u\.s\.)\s+(?=cups?$)", "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = re.sub(r"^(?:a|an|the|some)\s+", "", name)
    if not name:
        return []
    candidates = [name]
    if name.endswith("es"):
        candidates.append(name[:-2])
    if name.endswith("s"):
        candidates.append(name[:-1])
    for cand in candidates:
        if cand in _ALIASES:
            return _ALIASES[cand]
    return []


def _is_currency(raw: str) -> bool:
    name = re.sub(r"\s+", " ", raw.strip().lower())
    return name in _CURRENCY_WORDS or name.rstrip("s") in _CURRENCY_WORDS or name.startswith("$")


def _to_kelvin(key: str, v: float) -> float:
    if key == "c":
        return v + 273.15
    if key == "f":
        return (v - 32.0) * 5.0 / 9.0 + 273.15
    return v


def _from_kelvin(key: str, v: float) -> float:
    if key == "c":
        return v - 273.15
    if key == "f":
        return (v - 273.15) * 9.0 / 5.0 + 32.0
    return v


def convert(value: float, src: str, dst: str) -> tuple[float, str, str, str, str]:
    """Convert `value` from unit phrase `src` to `dst`.

    Returns (result, src_label, dst_label, src_cat, dst_key). Raises UnitsError with a spoken message.
    """
    if _is_currency(src) or _is_currency(dst):
        raise UnitsError(_CURRENCY_MSG)
    a_opts, b_opts = _lookup(src), _lookup(dst)
    if not a_opts:
        raise UnitsError(f"I don't know the unit {src.strip()!r}.")
    if not b_opts:
        raise UnitsError(f"I don't know the unit {dst.strip()!r}.")
    pair = next(((a, b) for a in a_opts for b in b_opts if a[0] == b[0]), None)
    if pair is None:
        a_cat, b_cat = a_opts[0][0], b_opts[0][0]
        raise UnitsError(f"I can't convert {a_cat} to {b_cat}, those aren't the same sort of thing.")
    (cat, a_key), (_cat, b_key) = pair
    table = _CATS[cat]
    if cat == "temperature":
        kelvin = _to_kelvin(a_key, value)
        if kelvin < 0 and not math.isclose(kelvin, 0.0, abs_tol=1e-9):
            raise UnitsError("That's below absolute zero, so it can't be a real temperature.")
        result = _from_kelvin(b_key, kelvin)
    else:
        result = value * table[a_key][0] / table[b_key][0]
    return result, _label(cat, a_key, value), _label(cat, b_key, result), cat, b_key


def _label(cat: str, key: str, value: float) -> str:
    _f, sing, plur = _CATS[cat][key]
    return sing if _is_one(value) else plur


def _is_one(value: float) -> bool:
    return abs(abs(value) - 1.0) < 1e-9 and value > 0


# ---------------------------------------------------------------- formatting

def format_number(x: float) -> str:
    """Spoken-friendly number: sensible precision, thousands separators, no exponent notation."""
    if math.isnan(x) or math.isinf(x):
        raise UnitsError("That number is too big for me.")
    x = float(f"{x:.10g}")
    if x == int(x) and abs(x) < 1e15:
        return f"{int(x):,}"
    mag = abs(x)
    if mag >= 1000:
        decimals = 0
    elif mag >= 1:
        decimals = 2
    else:
        decimals = min(10, 2 - math.floor(math.log10(mag)))
    text = f"{x:,.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


# ---------------------------------------------------------------- safe math

_TOKEN_RE = re.compile(r"\s*(?:(\d+\.?\d*|\.\d+)|(\*\*|[-+*/^()%]))")


def _tokenize(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    expr = expr.strip()
    while pos < len(expr):
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            raise UnitsError("I can only do basic sums: plus, minus, times, divide, powers and percentages.")
        if m.group(1) is not None:
            tokens.append(("num", m.group(1)))
        else:
            op = m.group(2)
            tokens.append(("op", "^" if op == "**" else op))
        pos = m.end()
    return tokens


class _Parser:
    """Recursive descent: expr -> term -> unary -> power -> postfix -> primary. Values are (number, is_percent)."""

    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.t = tokens
        self.i = 0
        self.depth = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def _enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise UnitsError("That sum is too deeply nested for me.")

    def _leave(self) -> None:
        self.depth -= 1

    def parse(self) -> float:
        if not self.t:
            raise UnitsError("What would you like me to work out?")
        val, pct = self.expr()
        if self._peek() is not None:
            raise UnitsError("I couldn't make sense of that sum.")
        return _check(val / 100.0 if pct else val)

    def expr(self) -> tuple[float, bool]:
        self._enter()
        try:
            left, lp = self.term()
            while (tok := self._peek()) and tok[0] == "op" and tok[1] in "+-":
                self.i += 1
                right, rp = self.term()
                if rp and not lp:
                    right = left * right / 100.0  # "86 + 15%" means 15 percent of 86
                else:
                    if lp:
                        left /= 100.0
                    if rp:
                        right /= 100.0
                left = left + right if tok[1] == "+" else left - right
                lp = False
                _check(left)
            return left, lp
        finally:
            self._leave()

    def term(self) -> tuple[float, bool]:
        left, lp = self.unary()
        while (tok := self._peek()) and tok[0] == "op" and tok[1] in "*/":
            self.i += 1
            right, rp = self.unary()
            if lp:
                left /= 100.0
            if rp:
                right /= 100.0
            if tok[1] == "*":
                left = left * right
            else:
                if right == 0:
                    raise UnitsError("I can't divide by zero, I'm afraid.")
                left = left / right
            lp = False
            _check(left)
        return left, lp

    def unary(self) -> tuple[float, bool]:
        tok = self._peek()
        if tok and tok[0] == "op" and tok[1] in "+-":
            self.i += 1
            self._enter()
            try:
                val, pct = self.unary()
            finally:
                self._leave()
            return (-val if tok[1] == "-" else val), pct
        return self.power()

    def power(self) -> tuple[float, bool]:
        base, bp = self.postfix()
        tok = self._peek()
        if tok and tok[0] == "op" and tok[1] == "^":
            self.i += 1
            self._enter()
            try:
                exp, ep = self.unary()  # right associative, allows 2^-1
            finally:
                self._leave()
            if bp:
                base /= 100.0
            if ep:
                exp /= 100.0
            return _power(base, exp), False
        return base, bp

    def postfix(self) -> tuple[float, bool]:
        val, pct = self.primary()
        while (tok := self._peek()) and tok == ("op", "%"):
            self.i += 1
            if pct:
                raise UnitsError("I couldn't make sense of that sum.")
            pct = True
        return val, pct

    def primary(self) -> tuple[float, bool]:
        tok = self._peek()
        if tok is None:
            raise UnitsError("That sum seems to be missing a number.")
        if tok[0] == "num":
            self.i += 1
            return _check(float(tok[1])), False
        if tok == ("op", "("):
            self.i += 1
            val, pct = self.expr()
            if self._peek() != ("op", ")"):
                raise UnitsError("That sum has an unclosed bracket.")
            self.i += 1
            return val, pct
        raise UnitsError("I couldn't make sense of that sum.")


def _check(x: float) -> float:
    if math.isnan(x) or math.isinf(x) or abs(x) > MAX_MAGNITUDE:
        raise UnitsError("That number is too big for me.")
    return x


def _power(base: float, exp: float) -> float:
    if abs(exp) > MAX_EXPONENT:
        raise UnitsError("That power is far too big for me to work out.")
    if base == 0:
        if exp < 0:
            raise UnitsError("I can't divide by zero, I'm afraid.")
        return 0.0 if exp > 0 else 1.0
    if base < 0 and exp != int(exp):
        raise UnitsError("That would need an imaginary number, which is beyond me.")
    if abs(base) > 1 and abs(exp) * math.log10(abs(base)) > 300:
        raise UnitsError("That number is too big for me.")
    try:
        return _check(float(base**exp))
    except (OverflowError, ZeroDivisionError):
        raise UnitsError("That number is too big for me.") from None


def evaluate(expr: str) -> float:
    """Safely evaluate + - * / ^ ( ) and % arithmetic. Raises UnitsError with a spoken message."""
    if len(expr) > MAX_QUERY_CHARS:
        raise UnitsError("That's a bit long for me. Try a shorter sum.")
    return _Parser(_tokenize(expr)).parse()


# ---------------------------------------------------------------- natural language

_NUM = r"[-+]?(?:\d[\d,]*\.?\d*|\.\d+)(?:\s*/\s*\d+)?"
_WORD_NUMS = {"a": 1.0, "an": 1.0, "one": 1.0, "half": 0.5, "a half": 0.5, "quarter": 0.25}
_PREFIX_RE = re.compile(
    r"^(?:hey torva[, ]*|torva[, ]*|please\s+|can you\s+|could you\s+|tell me\s+|"
    r"what(?:'s| is| are)\s+|how much is\s+|convert\s+|calculate\s+|compute\s+|work out\s+|whats\s+)+",
)
_HOWMANY_RE = re.compile(
    rf"^how many (?P<to>.+?)\s+(?:are |is )?(?:there )?(?:in|per) (?:(?P<val>{_NUM}|an?|one|half)\s+)?(?:an? |the |one )?(?P<from>.+)$"
)
_CONV_RE = re.compile(
    rf"^(?P<val>{_NUM}|an?|one|half)?\s*(?P<from>[a-z°\"'][a-z°\"'/. ]*?)\s+(?:in|to|into|as|in to)\s+(?P<to>[a-z°\"'][a-z°\"'/. ]*)$"
)
_PCT_OF_RE = re.compile(rf"^(?P<p>{_NUM})\s*(?:%|percent|per cent)\s+of\s+(?P<n>{_NUM})$")
_WHAT_PCT_RE = re.compile(
    rf"^(?:what percent(?:age)? is (?P<a1>{_NUM}) of (?P<b1>{_NUM})|(?P<a2>{_NUM}) is what percent(?:age)? of (?P<b2>{_NUM}))$"
)
_WORD_OPS = [
    (r"\bto the power of\b", "^"),
    (r"\braised to\b", "^"),
    (r"\bdivided by\b", "/"),
    (r"\bover\b", "/"),
    (r"\bmultiplied by\b", "*"),
    (r"\btimes\b", "*"),
    (r"\bplus\b", "+"),
    (r"\bminus\b", "-"),
    (r"\bsquared\b", "^2"),
    (r"\bcubed\b", "^3"),
    (r"\bpercent of\b", "% *"),
    (r"\bper cent of\b", "% *"),
    (r"\b(?:percent|per cent)\b", "%"),
    (r"%\s*of\b", "% *"),
]


def _to_float(text: str) -> float:
    s = text.strip().replace(",", "").replace(" ", "")
    if "/" in s:
        top, _, bottom = s.partition("/")
        try:
            denom = float(bottom)
            if denom == 0:
                raise UnitsError("I can't divide by zero, I'm afraid.")
            return float(top) / denom
        except ValueError:
            raise UnitsError("I couldn't read that number.") from None
    try:
        return float(s)
    except ValueError:
        raise UnitsError("I couldn't read that number.") from None


def _val(text: str | None, default: float = 1.0) -> float:
    if text is None or not text.strip():
        return default
    t = text.strip().lower()
    return _WORD_NUMS[t] if t in _WORD_NUMS else _to_float(t)


def _normalise(query: str) -> str:
    q = query.strip().lower().replace("\u00b0", " ° ").replace("\u00d7", "*").replace("\u00f7", "/")
    q = re.sub(r"[?!]+$", "", q).strip()
    q = re.sub(r"(?<=\d)\.$", "", q).strip()
    prev = None
    while prev != q:
        prev = q
        q = _PREFIX_RE.sub("", q).strip()
    q = re.sub(r"\s*°\s*", " ", q).strip()
    # "5 feet 10 in centimeters", "5 foot 10 inches to cm": one length, in inches
    q = re.sub(
        r"^(\d{1,2}) (?:feet|foot|ft) (?:and )?(\d{1,2})(?: inch(?:es)?)?(?= (?:in|to|into) )", lambda m: f"{int(m[1]) * 12 + int(m[2])} inches", q
    )
    return re.sub(r"\s+", " ", q)


def _convert_reply(value: float, src: str, dst: str) -> tuple[str, str, str]:
    if src.strip() in {"degree", "degrees"}:  # "72 degrees in celsius": the other scale, or nobody would ask
        src = "fahrenheit" if ("temperature", "c") in _lookup(dst) else "celsius"
    result, a_label, b_label, _cat, _key = convert(value, src, dst)
    vtxt, rtxt = format_number(value), format_number(result)
    text = f"{vtxt} {a_label} is {rtxt} {b_label}."
    return text, rtxt, b_label


def answer(query: str) -> dict[str, Any]:
    """Resolve a natural-language query. Returns {summary, result, label} or raises UnitsError."""
    if not query or not query.strip():
        raise UnitsError("What would you like me to convert or work out?")
    if len(query) > MAX_QUERY_CHARS:
        raise UnitsError("That's a bit long for me. Try a shorter question.")
    q = _normalise(query)
    if not q:
        raise UnitsError("What would you like me to convert or work out?")
    if re.search(r"\b(?:exchange rate|currency)\b", q):
        raise UnitsError(_CURRENCY_MSG)

    m = _HOWMANY_RE.match(q)
    if m:
        text, rtxt, label = _convert_reply(_val(m.group("val")), m.group("from"), m.group("to"))
        return {"summary": text, "result": rtxt, "label": label}

    m = _PCT_OF_RE.match(q)
    if m:
        pct, base = _to_float(m.group("p")), _to_float(m.group("n"))
        res = format_number(_check(pct * base / 100.0))
        return {
            "summary": f"{format_number(pct)} percent of {format_number(base)} is {res}.",
            "result": res,
            "label": "",
        }

    m = _WHAT_PCT_RE.match(q)
    if m:
        a = _to_float(m.group("a1") or m.group("a2"))
        b = _to_float(m.group("b1") or m.group("b2"))
        if b == 0:
            raise UnitsError("I can't divide by zero, I'm afraid.")
        res = format_number(_check(a / b * 100.0))
        return {
            "summary": f"{format_number(a)} is {res} percent of {format_number(b)}.",
            "result": res,
            "label": "percent",
        }

    m = _CONV_RE.match(q)
    if m:
        text, rtxt, label = _convert_reply(_val(m.group("val")), m.group("from"), m.group("to"))
        return {"summary": text, "result": rtxt, "label": label}

    expr = q
    expr = re.sub(r"(?<=\d),(?=\d{3}\b)", "", expr)
    for pattern, repl in _WORD_OPS:
        expr = re.sub(pattern, f" {repl} ", expr)
    expr = re.sub(r"(?<=[\d)])\s*x\s*(?=[\d(])", " * ", expr)
    expr = re.sub(r"\s+", " ", expr).strip()
    if not re.search(r"\d", expr):
        raise UnitsError("I couldn't work out what to convert. Try something like 5 miles in kilometres.")
    res = format_number(evaluate(expr))
    return {"summary": f"That comes to {res}.", "result": res, "label": ""}


_FRACTION_WORDS = {"half": "1/2", "a half": "1/2", "a third": "1/3", "a quarter": "1/4", "1 third": "1/3", "2 thirds": "2/3",
                   "1 quarter": "1/4", "3 quarters": "3/4", "a fifth": "1/5", "a tenth": "1/10"}
_FRACTION_OF_RE = re.compile(r"^(?:(?P<n>\d+)/(?P<d>\d+)|(?P<w>" + "|".join(_FRACTION_WORDS) + r")) of (?P<of>\d+(?:\.\d+)?)$")
_SUM_LEAD_RE = re.compile(r"^(?:what(?:'s|s| is| does)?|how much is|calculate|compute|work out|solve)\b")
_SUM_WORD_RE = re.compile(r"\d.*(?:\b(?:plus|minus|times|over|divided|multiplied|squared|cubed|to the power|percent)\b|[-+*/x\u00d7\u00f7%]).*|\bsquare root of \d")


def quick(cleaned: str) -> str | None:
    """The answer to a sentence that is plainly a sum or a conversion; None for anything else, so nothing is hijacked."""
    q = words_to_digits(cleaned)
    body = _normalise(q)
    if m := _FRACTION_OF_RE.match(body):
        top, _, bottom = (_FRACTION_WORDS[m.group("w")] if m.group("w") else f"{m.group('n')}/{m.group('d')}").partition("/")
        return f"That comes to {format_number(int(top) * float(m.group('of')) / int(bottom))}." if int(bottom) else None
    known = _HOWMANY_RE.match(body) or _PCT_OF_RE.match(body) or _WHAT_PCT_RE.match(body) or _CONV_RE.match(body)
    if not known and not (_SUM_LEAD_RE.match(q) and _SUM_WORD_RE.search(q)):
        return None
    try:
        return str(answer(q)["summary"])
    except UnitsError:
        return None


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Tool entry point: convert units or evaluate arithmetic."""
    query = str(args.get("query") or args.get("expression") or "").strip()
    try:
        out = answer(query)
    except UnitsError as exc:
        return {
            "summary": str(exc),
            "telemetry": {
                "title": "Units",
                "subtitle": "Conversion",
                "status": "warn",
                "metrics": [{"label": "Result", "value": "Not available"}],
            },
        }
    value = f"{out['result']} {out['label']}".strip()
    return {
        "summary": out["summary"],
        "telemetry": {
            "title": "Units",
            "subtitle": query[:60],
            "status": "ok",
            "metrics": [{"label": "Result", "value": value}],
        },
    }
