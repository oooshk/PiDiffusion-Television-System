"""Figures as a newsreader says them: what a voice is given in place of the text. Piper reads
"1 January 2009" as "one January two thousand and nine", "1966" as "nineteen hundred and
sixty six", "his 40s" as "forty zee" and "7ft" as "seven eff tee" (1 January 2027). The
writer's words stay as they are for the page and the subtitles; only the voice hears this.

These are rules and not another question for the writer: a small model gets a figure wrong
now and then, and nothing after this would notice."""
from __future__ import annotations

import re

VERSION = 1                                 # of the rules: recordings with figures in them are made again

_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "x x twenty thirty forty fifty sixty seventy eighty ninety".split()
_NTH = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth", "twelve": "twelfth"}
_MONTH = "January|February|March|April|May|June|July|August|September|October|November|December"
_UNIT = (r"pounds|dollars|euros|pence|percent|per cent|people|metres|miles|kilometres|centimetres|millimetres|kilograms|tonnes|tons|feet|inches|degrees|"
         r"hours|minutes|seconds|days|weeks|months|years|year old|times|points|runs|staff|men|women|children|million|billion|trillion|thousand|hundred")
_LITTLE = r"and|or|to|until|as|but|when|where|which|who|with|for|by|after|before|because|while|were|was|is|are|has|have|had|will|would|in|on|at|of|from|that|than|following|according|saw|between"

# What a sum of money can be the size of: "a hundred pound fine".
_THINGS = frozenset("payout payment payments pay package deal fine fines prize bill bills dividend grant grants scheme loan loans fund budget bonus contract investment cut gap energy move transfer fee jackpot donation project refund voucher note notes reward settlement takeover bid".split())


def number(n: int) -> str:
    """Any whole number, as it is said in Britain."""
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + (f" {_ONES[n % 10]}" if n % 10 else "")
    if n < 1000:
        return f"{_ONES[n // 100]} hundred" + (f" and {number(n % 100)}" if n % 100 else "")
    for size, word in ((10 ** 12, "trillion"), (10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand")):
        if n >= size:
            rest = n % size
            return f"{number(n // size)} {word}" + (f" {'and ' if rest < 100 else ''}{number(rest)}" if rest else "")
    return str(n)


def nth(n: int) -> str:
    *most, last = number(n).split()
    last = _NTH.get(last) or (last[:-1] + "ieth" if last.endswith("y") else last + "th")
    return " ".join([*most, last])


def year(n: int) -> str:
    if 2000 <= n < 2010:
        return number(n)
    a, b = n // 100, n % 100
    return f"{number(a)} {'hundred' if not b else 'o ' + _ONES[b] if b < 10 else number(b)}"


def _many(words: str) -> str:
    """forty: forties. sixteen: sixteens."""
    return words[:-1] + "ies" if words.endswith("y") else words + ("es" if words.endswith("x") else "s")


def _digits(s: str) -> str:
    return " ".join("o" if d == "0" else _ONES[int(d)] for d in s)


def _figure(s: str) -> str:
    """A figure with no more known about it: 46000, 15.4, 0161..."""
    s = s.replace(",", "")
    if "." in s:
        a, b = s.split(".", 1)
        return f"{'nought' if int(a or 0) == 0 else number(int(a))} point {' '.join('nought' if d == '0' else _ONES[int(d)] for d in b)}"
    if len(s) > 1 and s[0] == "0" or len(s) > 15:
        return _digits(s)
    return number(int(s))


def _time(h: int, m: int, half: str, after: str) -> str:
    """`half` is am, pm or nothing; `after` is what comes next, which may say what part of the day it is."""
    if h > 12 or h == 0:
        half, h = "pm" if h else "am", h % 12 or 12
    if not m and h == 12 and half:
        return "midnight" if half == "am" else "midday"
    said = number(h) + (f" {'o ' + _ONES[m] if m < 10 else number(m)}" if m else "")
    if not half:
        return said if m else f"{said} o'clock"
    if re.match(r"[^.!?]{0,40}\b(?:morning|afternoon|evening|night|tonight)\b", after):
        return said
    part = "in the morning" if half == "am" else "in the afternoon" if h == 12 or h < 6 else "in the evening" if h < 10 else "at night"
    return f"{said} {part}"




def _times(t: str) -> str:
    def one(m: "re.Match") -> str:
        h, mins, half = int(m["h"]), int(m.groupdict().get("m") or 0), (m.groupdict().get("half") or "").lower()
        if h > 24 or half and h > 12 and h < 13:
            return m[0]
        stop = "." if m[0].endswith(".") and re.match(r"\s*$|\s+[A-Z]", m.string[m.end():]) else ""
        return _time(h % 24 if h != 12 else 12, mins, f"{half}m" if half else "", m.string[m.end():]) + stop
    half, mins = r"\s?(?P<half>[ap])(?:\.\s?m\.?|m\b)(?:\s(?:GMT|BST|UTC)\b)?", r"(?P<m>[0-5]\d)"
    for p in (rf"(?<![\d.£$€])(?P<h>\d{{1,2}})[:. ]{mins}{half}", rf"(?<![\d.£$€])(?P<h>\d{{1,2}}){half}",
              rf"(?<![\d.])(?P<h>[01]?\d|2[0-3]):{mins}\b(?![:.]\d)(?:\s(?:GMT|BST|UTC)\b)?",
              rf"(?<![\d.])(?P<h>[01]?\d|2[0-3])[. ]?{mins}\s(?:GMT|BST|UTC)\b",
              rf"(?<=\b[Aa]t )(?P<h>1[0-2]|[1-9])\.{mins}(?!\d|\.\d|%| (?:{_UNIT})\b)",
              rf"(?<![\d.])(?P<h>1[0-2]|[1-9]) o'clock(?:\s(?:GMT|BST|UTC)\b)?"):
        t = re.sub(p, one, t, flags=0 if "half" not in p else re.I)
    return t


def _dates(t: str) -> str:
    def the(m: "re.Match") -> str:
        return "" if re.search(r"\bthe $", m.string[:m.start()]) else "the "

    def when(y) -> str:
        return f", {year(int(y))}" if y else ""
    day, yr = r"([12]?\d|3[01])(?:st|nd|rd|th)?", r"(?:,? ((?:1[1-9]|20)\d\d)\b(?! (?:" + _UNIT + r")\b))?"
    t = re.sub(rf"(?<![\d.,£$€]){day} (to|and|or|until) {day} ({_MONTH})\b{yr}", lambda m: f"{the(m)}{nth(int(m[1]))} {m[2]} the {nth(int(m[3]))} of {m[4]}{when(m[5])}" if int(m[1]) and int(m[3]) else m[0], t)
    t = re.sub(rf"(?<![\d.,£$€]){day} ({_MONTH})\b{yr}", lambda m: f"{the(m)}{nth(int(m[1]))} of {m[2]}{when(m[3])}" if int(m[1]) else m[0], t)

    def american(m: "re.Match") -> str:
        # "In May 10 people were hurt" is not about the tenth of May.
        if not int(m[2]) or re.search(r"(?i)\b(?:in|since|last|next|this|early|late|mid|every) $", m.string[:m.start()]) or re.match(rf" (?:{_UNIT})\b", m.string[m.end():]):
            return m[0]
        return f"{the(m)}{nth(int(m[2]))} of {m[1]}{when(m[3])}"
    return re.sub(rf"\b({_MONTH}) {day}\b(?![.,]\d|:){yr}", american, t)


def _years(t: str) -> str:
    def one(m: "re.Match") -> str:
        n, before, after = int(m[0]), m.string[:m.start()], m.string[m.end():]
        if re.match(rf" (?:{_UNIT})\b", after) or re.search(r"[£$€]$", before):
            return m[0]
        if 2010 <= n < 2040:
            return year(n)
        ends = bool(re.match(rf"\s*$|[.,!?;:)]|'s\b| (?:{_LITTLE})\b", after))
        led = bool(re.search(rf"(?i)\b(?:in|since|by|from|to|until|till|of|before|after|during|between|and|summer|winter|spring|autumn|early|late|mid|around|about|circa|year|{_MONTH}),? $", before))
        if n >= 1900:
            return year(n) if ends or led and not re.match(r" [a-z]+s\b", after) or re.search(r"(?i)\b(?:the|a|his|her|their|its) $", before) and re.match(r" (?!\w+s\b)\w", after) else m[0]
        return year(n) if ends and led else m[0]
    return re.sub(r"(?<![\w.,£$€])(?:1[1-9]|20)\d\d\b(?![.,]\d|%)", one, t)


def aloud(text: str) -> str:
    """`text` with everything in figures said in words."""
    if not re.search(r"\d", text):
        return text
    t = re.sub(r"(\d),(?=\d{3}(?!\d))", r"\1", text)
    t = _dates(_times(t))
    # 1990s, 1600s, his 40s, under 16s
    t = re.sub(r"(?<![\w.])((?:1[1-9]|20)\d)0'?s\b", lambda m: (_many(f"{number(int(m[1][:2]))} {number(int(m[1][2]) * 10)}") if m[1][2] != "0" and m[1] != "201" else _many(f"{number(int(m[1][:2]))} {'ten' if m[1][2] == '1' else 'hundred'}") if m[1] != "200" else "two thousands"), t)
    t = re.sub(r"(?<![\w.])(\d{1,2})'?s\b", lambda m: _many(number(int(m[1]))), t)
    t = re.sub(r"(?<![\w.])(\d+)ers\b", lambda m: re.sub(r"eers$", "ers", number(int(m[1])) + "ers"), t)
    t = re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)\s?C\b", r"\1 degrees", t)
    t = re.sub(r"(?<![\w.])(\d+)(?:st|nd|rd|th)\b", lambda m: nth(int(m[1])), t)
    t = _years(t)
    # measures the writer left short
    t = re.sub(r"(?<![\w.])(\d+)\s?ft (\d+)\s?in\b", r"\1 foot \2", t)
    t = re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)\s?ft\b", lambda m: f"{m[1]} {'foot' if m[1] == '1' else 'feet'}", t)
    t = re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)in\b", lambda m: f"{m[1]} {'inch' if m[1] == '1' else 'inches'}", t)
    t = re.sub(r"(?<![\w.])(\d+(?:\.\d+)?)\s?(?:lb|lbs)\b", r"\1 pounds", t)
    t = re.sub(r"\bNo\.? (?=\d)", "Number ", t)
    # a hundred pound payment
    t = re.sub(rf"(?<![\w.])((?P<a>(?:an?|the|this|that|its|his|her|their|our) (?:[a-z]+ )?)?\d+(?:\.\d+)?(?: (?:thousand|million|billion|trillion))?) (pound|dollar)s(?= (?P<b>[a-z]+)\b)",
               lambda m: f"{m[1]} {m[3]}" if m["b"] in _THINGS or m["a"] and not re.fullmatch(_LITTLE + r"|more|less|each|every|per|extra|annually|today|now|so|if|it|he|she|they|we|a|an|the", m["b"]) else m[0], t)
    # £2.50, and one pound
    t = re.sub(r"(?<![\w.])(\d+)\.(\d\d) (pound|euro|dollar)s\b", lambda m: f"{int(m[2])} {'pence' if m[3] == 'pound' else 'cents'}" if not int(m[1]) else f"{m[1]} {m[3]}{'' if m[1] == '1' else 's'} {int(m[2])}" if int(m[2]) else f"{m[1]} {m[3]}s", t)
    t = re.sub(r"(?<![\w.])1 (pound|dollar|euro|metre|mile|kilometre|degree)s\b", r"one \1", t)
    # a number that is rung, and a road or a name with one on the end: A303, Bet365
    t = re.sub(r"(?i)\b(call(?:ing|ed)?|dial(?:ling|led)?|ring(?:ing)?|rang|phon(?:e|ing|ed)|NHS) (\d{3})\b(?! [a-z]+s\b)", lambda m: f"{m[1]} {_digits(m[2])}", t)
    t = re.sub(r"(?<![\w.])0\d{2,4}(?: \d{3,4}){1,2}\b", lambda m: ", ".join(_digits(x) for x in m[0].split()), t)
    t = re.sub(r"\b(Boeing|Airbus) (\d{3})\b", lambda m: f"{m[1]} {_digits(m[2])}", t)
    t = re.sub(r"\b([A-Za-z]+)(\d{3,4})\b", lambda m: f"{m[1]} {_digits(m[2])}", t)
    # a score: what is left of 2-0
    love = bool(re.search(r"(?i)\b(?:sets?|tie ?break(?:er)?|wimbledon|tennis)\b", t))

    def score(m: "re.Match") -> str:
        if re.fullmatch(r"\d{1,2} 0[1-9]", m[0]):           # 9:05, and not nine five
            return f"{number(int(m[0].split()[0]))} o {_ONES[int(m[0][-1])]}"
        return " ".join(("love" if love else "nil") if x == "0" else number(int(x)) for x in re.split(r"[ -]", m[0]))
    t = re.sub(r"(?<![\w.,-])\d{1,2}(?:[ -]\d{1,2})+(?![\w]|[.,-]\d)", score, t)
    t = re.sub(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)", lambda m: _figure(m[0]), t)
    return re.sub(r"\s+([,.!?])", r"\1", re.sub(r"[ \t]+", " ", t))
