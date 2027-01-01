"""Turn written text into words a voice reads naturally: money, units, ranges, fractions, phone numbers, links.

The voices read symbols literally ("$5.50" is "dollar five point five zero", "1/2 cup" is "one slash two cup").
Only the audio goes through here; the screen and the transcript keep the written form.
"""
from __future__ import annotations

import re

_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_DASH = r"\s?[-\u2013\u2014]\s?"

_URL = re.compile(r"\b(?:https?://|www\.)([^\s/:)\"']+)(?::\d+)?(?:/[^\s)\"']*[^\s)\"'.,!?;:])?/?", re.I)
_DOMAIN = re.compile(r"\b([a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*)\.(com|org|net|gov|edu|io|tv)\b", re.I)
_IP = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")

_CURRENCY = {"$": ("dollar", "cent"), "\u20ac": ("euro", "cent"), "\u00a3": ("pound", "pence")}
_MONEY_RANGE = re.compile(rf"([$\u20ac\u00a3])({_NUM}){_DASH}[$\u20ac\u00a3]?({_NUM})(?![\d-])")
_MONEY = re.compile(rf"([$\u20ac\u00a3])\s?({_NUM})(?:\s?(thousand|million|billion|trillion|[kKMB])\b)?")
_MONEY_SCALE = {"k": "thousand", "K": "thousand", "M": "million", "B": "billion"}
_PER = re.compile(
    r"\b(dollars?|cents?|euros?|pounds?|pence)\s?/\s?(month|mo|year|yr|week|wk|day|night|hour|hr|person|gallon|gal|pound|lb|each|unit)\b", re.I
)
_PER_WORDS = {"mo": "month", "yr": "year", "wk": "week", "hr": "hour", "gal": "gallon", "lb": "pound"}

_PHONE = re.compile(r"(?<![\w-])(?:\+?1[-. ])?\(?(\d{3})\)?[-. ](\d{3})[-.](\d{4})(?![\w-])")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_US_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_CLOCK = re.compile(r"(?<![\d:.])(\d{1,2}):(\d{2})(?![\d:])(\s?[ap]\.?m\b\.?)?", re.I)
_YEAR = re.compile(
    rf"(\b(?:in|since|until|year|circa|early|late|(?:{'|'.join(_MONTHS)})(?: \d{{1,2}},)?) |\()(1[1-9])(\d\d)\b(?! ?[%\u00b0]| [a-z]+s\b)", re.I
)

_GLYPHS = {
    "\u00bd": "1/2", "\u00bc": "1/4", "\u00be": "3/4", "\u2153": "1/3", "\u2154": "2/3", "\u215b": "1/8", "\u215c": "3/8", "\u215d": "5/8", "\u215e": "7/8",
}  # fmt: skip
_FRACTIONS = {
    "1/2": "half", "1/3": "third", "2/3": "two thirds", "1/4": "quarter", "3/4": "three quarters",
    "1/8": "eighth", "3/8": "three eighths", "5/8": "five eighths", "7/8": "seven eighths",
}  # fmt: skip
_MIXED = re.compile(r"\b(\d+)[ -]([1357])/([2348])(?![\d/])")
_FRACTION = re.compile(r"(?<![\d/.$])([1357]|2)/([2348])(?![\d/])")
_RATING = re.compile(r"(?<![\d/.])(\d+(?:\.\d+)?)/(5|10|100)(?![\d/])")

_RANGE = re.compile(rf"(?<![\w.,$/-])({_NUM})(\s?[\u00b0%][FC]?)?{_DASH}({_NUM})(?![\d/]|-\d)")
_MINUS = re.compile(rf"(?<![\w.])({_NUM}) [-\u2013\u2212] ({_NUM})(?=\s*=)")
_DEGREES = re.compile(rf"({_NUM})\s?\u00b0\s?([FC])?(?![A-Za-z])")

# written form -> (one, many). Matched as written; the lower-case ones also match with a capital letter.
_UNITS: dict[str, tuple[str, str]] = {
    "mph": ("mile per hour", "miles per hour"), "km/h": ("kilometer per hour", "kilometers per hour"), "kph": ("kilometer per hour", "kilometers per hour"),
    "mi": ("mile", "miles"), "ft": ("foot", "feet"), "km": ("kilometer", "kilometers"), "cm": ("centimeter", "centimeters"), "mm": ("millimeter", "millimeters"),
    "lb": ("pound", "pounds"), "lbs": ("pound", "pounds"), "oz": ("ounce", "ounces"), "kg": ("kilogram", "kilograms"), "mg": ("milligram", "milligrams"),
    "g": ("gram", "grams"), "ml": ("milliliter", "milliliters"), "gal": ("gallon", "gallons"),
    "tsp": ("teaspoon", "teaspoons"), "tbsp": ("tablespoon", "tablespoons"),
    "min": ("minute", "minutes"), "mins": ("minute", "minutes"), "hr": ("hour", "hours"), "hrs": ("hour", "hours"), "sec": ("second", "seconds"), "secs": ("second", "seconds"),
    "KB": ("kilobyte", "kilobytes"), "MB": ("megabyte", "megabytes"), "GB": ("gigabyte", "gigabytes"), "TB": ("terabyte", "terabytes"),
    "Mbps": ("megabit per second", "megabits per second"), "Gbps": ("gigabit per second", "gigabits per second"),
    "kWh": ("kilowatt hour", "kilowatt hours"), "kW": ("kilowatt", "kilowatts"),
}  # fmt: skip
_UNIT_NAMES = _UNITS | {n.capitalize(): w for n, w in _UNITS.items() if n.islower() and len(n) > 1}
_UNIT = re.compile(
    rf"(\b(?:{_NUM})|\band a half|\bhalf|\bquarters?|\bthirds?|\beighths?)([ -]?)({'|'.join(sorted(map(re.escape, _UNIT_NAMES), key=len, reverse=True))})(/s)?(?![\w/])"
)
_WATTS = re.compile(rf"\b({_NUM})W\b")  # "300 W" with a space is a grid-style street address

_COMPASS = {"N": "North", "S": "South", "E": "East", "W": "West"}
_STREETS = {"St": "Street", "Ave": "Avenue", "Blvd": "Boulevard", "Rd": "Road", "Ln": "Lane", "Hwy": "Highway", "Pkwy": "Parkway"}
_STREET = re.compile(rf"(?<=[A-Za-z0-9] )({'|'.join(_STREETS)})\b(?:\.(?=[ ,]\s?[a-z0-9])|(?!\.\w))")


def _money(symbol: str, number: str, scale: str | None = None) -> str:
    one, small = _CURRENCY[symbol]
    if scale:
        return f"{number} {_MONEY_SCALE.get(scale, scale)} {one}s"
    whole, _, cents = number.partition(".")
    if len(cents) == 1:
        cents += "0"
    if len(cents) > 2:  # a petrol price
        return f"{number} {one}s"
    main = f"{whole} {one}{'' if whole == '1' else 's'}"
    if not cents or not int(cents):
        return main
    part = f"{int(cents)} {small}{'' if int(cents) == 1 or small == 'pence' else 's'}"
    return part if whole == "0" else f"{main} and {part}"


def _per(m: re.Match[str]) -> str:
    unit = m.group(2).lower()
    return m.group(1) + (" each" if unit == "each" else f" per {_PER_WORDS.get(unit, unit)}")


def _date(year: str, month: str, day: str, written: str) -> str:
    if not (1 <= int(month) <= 12 and 1 <= int(day) <= 31):
        return written
    return f"{_MONTHS[int(month) - 1]} {int(day)}, {year}"


def _clock(m: re.Match[str]) -> str:
    hour, minute, half = int(m.group(1)), m.group(2), re.sub(r"[\s.]", "", m.group(3) or "").upper()
    if hour > 24 or int(minute) > 59:
        return m.group(0)
    tail = f" {half}" if half else ""
    if (m.group(3) or "").endswith(".") and re.match(r"\s+[A-Z]|\s*$", m.string[m.end() :]):
        tail += "."  # "at 6 p.m." closes the sentence as well
    if minute == "00":
        return f"{hour}{tail or chr(32) + 'o' + chr(39) + 'clock'}"
    return f"{hour} {'oh ' + minute[1] if minute[0] == '0' else minute}{tail}"


def _year(m: re.Match[str]) -> str:
    rest = m.group(3)
    return f"{m.group(1)}{m.group(2)} " + ("hundred" if rest == "00" else f"oh {rest[1]}" if rest[0] == "0" else rest)


def _fraction(m: re.Match[str]) -> str:
    word = _FRACTIONS.get(f"{m.group(1)}/{m.group(2)}")
    if word is None:
        return m.group(0)
    return f"one {word}" if m.group(1) == "1" else word


def _mixed(m: re.Match[str]) -> str:
    word = _FRACTIONS.get(f"{m.group(2)}/{m.group(3)}")
    if word is None:
        return m.group(0)
    article = {"half": "a ", "third": "a ", "quarter": "a ", "eighth": "an "}.get(word, "")
    return f"{m.group(1)} and {article}{word}"


def _unit(m: re.Match[str]) -> str:
    amount, gap, name, per_second = m.groups()
    one, many = _UNIT_NAMES[name]
    single = amount == "1" or (amount[0].isalpha() and amount != "and a half") or gap == "-"
    return f"{amount} {one if single else many}{' per second' if per_second else ''}"


def speakable(text: str) -> str:
    """The same sentence, written the way it should be said. Running it twice changes nothing more."""
    if not text or not re.search(r"[\d/@&~\u00b0.%]", text):
        return text
    out = text
    for glyph, plain in _GLYPHS.items():
        if glyph in out:
            out = re.sub(rf"(?<=\d)\s?{glyph}", f" {plain}", out).replace(glyph, plain)
    # Links and addresses first, while their punctuation is still intact.
    out = _URL.sub(lambda m: m.group(1), out)
    out = _IP.sub(r"\1 dot \2 dot \3 dot \4", out)
    out = re.sub(r"(?<=\w)@(?=\w)", " at ", out)
    out = _DOMAIN.sub(lambda m: re.sub(r"^www\.", "", m.group(1), flags=re.I).replace(".", " dot ") + " dot " + m.group(2).lower(), out)
    # Digits that belong together, before anything reads their dashes and slashes as ranges or fractions.
    out = _PHONE.sub(lambda m: ", ".join(" ".join(part) for part in m.groups()), out)
    out = _ISO_DATE.sub(lambda m: _date(m.group(1), m.group(2), m.group(3), m.group(0)), out)
    out = _US_DATE.sub(lambda m: _date(m.group(3), m.group(1), m.group(2), m.group(0)), out)
    out = _CLOCK.sub(_clock, out)
    out = _YEAR.sub(_year, out)
    out = re.sub(r"\b24/7\b", "24 7", out)
    out = re.sub(r"\b(I|US|SR|UT)-(\d+)\b", r"\1 \2", out)
    out = _MONEY_RANGE.sub(lambda m: f"{m.group(2)} to {_money(m.group(1), m.group(3))}", out)
    out = _MONEY.sub(lambda m: _money(m.group(1), m.group(2), m.group(3)), out)
    out = _PER.sub(_per, out)
    out = _MIXED.sub(_mixed, out)
    out = _FRACTION.sub(_fraction, out)
    out = _RATING.sub(r"\1 out of \2", out)
    out = _MINUS.sub(r"\1 minus \2", out)
    out = _RANGE.sub(lambda m: f"{m.group(1)}{'%' if '%' in (m.group(2) or '') else ''} to {m.group(3)}", out)
    out = _DEGREES.sub(lambda m: f"{m.group(1)} degree{'' if m.group(1) == '1' else 's'}{' Celsius' if m.group(2) == 'C' else ''}", out)
    out = re.sub(r"(?<=\d)(\s?(?:ft|cm|mm|m)?)\s?[x\u00d7]\s?(?=\d)", lambda m: f"{m.group(1)} by ", out)
    out = _UNIT.sub(_unit, out)
    out = _WATTS.sub(r"\1 watts", out)
    out = re.sub(r"\b(\d+)x\b", r"\1 times", out)
    # Street addresses.
    out = re.sub(r"(?<=\d )([NSEW])\b(?!\.\w)", lambda m: _COMPASS[m.group(1)], out)
    out = re.sub(r"\b([NSEW]) (?=\d)", lambda m: f"{_COMPASS[m.group(1)]} ", out)
    out = re.sub(r"\bSt\. (?=[A-Z])", "Saint ", out)
    out = _STREET.sub(lambda m: _STREETS[m.group(1)], out)
    # Symbols and shorthand.
    out = re.sub(r"[~\u2248]\s?(?=\d)", "about ", out)
    out = re.sub(r"#(?=\d)", "number ", out)
    out = re.sub(r"(?<=\d) ?= ?(?=\d)", " equals ", out)
    out = re.sub(r"\b(Dr|Mr|Mrs|Ms)\. (?=[A-Z])", lambda m: ("Doctor" if m.group(1) == "Dr" else m.group(1)) + " ", out)
    out = re.sub(r"\bvs?\.(?= )|\bvs\b", "versus", out)
    out = re.sub(r"\be\.g\.,?", "for example,", out)
    out = re.sub(r"\bi\.e\.,?", "that is,", out)
    out = re.sub(r"\bapprox\.", "approximately", out, flags=re.I)
    out = re.sub(r"\bw/(?= ?\w)", "with ", out)
    out = re.sub(r"\band/or\b", "and or", out)
    out = re.sub(r"(?<=\w)/(?=\w)", " ", out)
    return re.sub(r" {2,}", " ", out)
