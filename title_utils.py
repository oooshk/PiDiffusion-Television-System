"""Tidy programme titles for display and voiceover.

Titles scraped by yt-dlp carry filename-safe glyph substitutes for characters
that can't appear in a filename — U+29F8 ⧸ for "/", U+29F9 ⧹ for "\\", and the
full-width forms of : ? " * | < > — plus a trailing "[videoID]". Left raw they
read wrong on the coming-up cards and get mispronounced by the announcer. This
turns them back into ordinary punctuation and drops the id tag.
"""

from __future__ import annotations

import re

# Full-width / look-alike substitutes yt-dlp uses for reserved filename chars.
_GLYPHS = {
    "⧸": "/",   # ⧸ big solidus
    "⧹": "\\",  # ⧹ big reverse solidus
    "：": ":",   # ： full-width colon
    "？": "?",   # ？
    "＂": '"',   # ＂
    "＊": "*",   # ＊
    "｜": "|",   # ｜
    "＜": "<", "＞": ">",
}
_TRANS = str.maketrans(_GLYPHS)

_ID_TAG = re.compile(r"\s*[\[(][A-Za-z0-9_-]{8,}[\])]\s*$")   # trailing [dQw4w9WgXcQ]


def _looks_like_id(tok: str) -> bool:
    """A YouTube-style id rather than a word: has a digit, or a - / _, or a
    capital after the first letter ("V0LRMArU44I", "4dWwBKC9kvY")."""
    return bool(re.search(r"\d|[-_]", tok) or re.search(r".[A-Z]", tok))


# "V0LRMArU44I - Coronation Street": yt-dlp's "%(id)s - %(title)s" naming.
_LEAD_ID = re.compile(r"^\s*([A-Za-z0-9_-]{11})\s+-\s+")
_LEAD_ID_SPLIT = re.compile(r"^\s*([A-Za-z0-9-]{5,9}) ([A-Za-z0-9-]{1,5})\s+-\s+")
# "[_drn6vDh3zc]" / "(HTWC2vNeorQ)" anywhere, not just at the end.
_ANY_ID = re.compile(r"\s*[\[(]([A-Za-z0-9_-]{8,})[\])]")
# Copy / edit markers left on the end of a filename.
_TAIL_MARKS = re.compile(r"(\s*\((?:\d{1,2}|trimmed|copy|edit(?:ed)?)\))+\s*$", re.I)

# Scene-release noise. Matched only once a title already looks like a release
# name (below), so a real title that happens to contain one of these words is
# left alone.
_RELEASE_TAG = re.compile(
    r"(?<![A-Za-z])(\d{3,4}p|4k|uhd|hdr|brrip|bdrip|bluray|blu-ray|web-?dl|webrip|web|hdrip|"
    r"hdtv|dvdrip|dvdscr|dvd ?scr|dvd|xvid|divx|x26[45]|h ?26[45]|hevc|aac\d?(?: \d\.\d)?|"
    r"ac3|ddp?\d?(?: \d\.\d)?|dts|mp3|5\.1|repack|proper|extended|remastered|unrated|hc|"
    r"amzn|nf|yify|yts(?:\.\w+)?|rarbg|etrg|galaxyrg|galaxytv|kontrast|bone|juggs|evo|lol|"
    r"rip|scr)(?![A-Za-z])", re.I)
_EPISODE = re.compile(r"\b[Ss](\d{1,2})[Ee](\d{1,3})\b")


# Tags that never appear in a real programme title — one is enough.
_STRONG_TAG = re.compile(
    r"(?<![A-Za-z])(\d{3,4}p|brrip|bdrip|bluray|blu-ray|web-?dl|webrip|hdrip|hdtv|dvdrip|"
    r"dvdscr|xvid|divx|x26[45]|h26[45]|hevc|yify|rarbg|etrg)(?![A-Za-z])", re.I)


def _looks_like_release(s: str) -> bool:
    # Words joined by dots ("Murder.She.Wrote") — but not an acronym written
    # with full stops ("U.N.C.L.E.", "Dr. Who"), which has single letters.
    dotted = bool(re.search(r"[A-Za-z]{2,}\.[A-Za-z0-9]{2,}\.[A-Za-z0-9]", s)) and len(s.split()) <= 2
    underscored = "_" in s and " " not in s
    return dotted or underscored or bool(_STRONG_TAG.search(s)) or len(_RELEASE_TAG.findall(s)) >= 2


def _tidy_release(s: str) -> str:
    s = re.sub(r"\.(mkv|mp4|avi|m4v|mov|webm|wmv|flv|3gp|ts)$", "", s, flags=re.I)
    if s.count(".") >= 2 and len(s.split()) <= 2:
        s = re.sub(r"\.(?!\d\b)", " ", s)     # dots between words -> spaces
    s = s.replace("_", " ")
    ep = _EPISODE.search(s)
    cut = len(s)
    m = _RELEASE_TAG.search(s)
    if m:
        cut = min(cut, m.start())
    y = re.search(r"[\s(\[]((?:19|20)\d{2})[\s)\]]", s + " ")
    if y and y.start() < cut and (not ep or y.start() > ep.end()):
        cut = y.start()                       # a release year ends the title
    if ep and ep.end() <= len(s):
        head = s[:ep.start()]
        tail = s[ep.end():cut] if ep.end() < cut else ""
        epi = f"S{int(ep.group(1))} E{int(ep.group(2))}"
        s = f"{head.strip()} {epi} {tail.strip()}"
    else:
        s = s[:cut]
    s = re.sub(r"[\[(][^\])]*$", "", s)        # an unclosed [ / ( left by the cut
    s = re.sub(r"\s+-\s*[A-Za-z0-9]+$", "", s) if m else s   # "-GROUP" left at the end
    s = re.sub(r"\s+(?:hi|lo|sd|hd)?\s*[0-9a-f]{6,}$", "", s, flags=re.I) \
        if re.search(r"\d", s[-8:]) else s          # trailing hash ("hi 6495a7")
    s = " ".join(s.split()).strip(" -._")
    if s and (s.islower() or s.isupper()):
        # all one case is how the file was named, not how the title is written
        s = " ".join(w if (w.isupper() and len(w) <= 3 and not s.isupper()) else w.capitalize()
                     for w in s.split())
    return s


def clean_title(title: str) -> str:
    """Return a display/spoken-friendly version of `title` (idempotent).

    Also (2026-12-03): leading "videoid - " from yt-dlp's naming, an id in
    brackets anywhere, "(trimmed)"/"(1)" copy marks, and — only when the title
    really is a scene-release filename — dots for spaces and the codec /
    resolution / group noise, so "Foxcatcher.2014.HC.HDRip.XviD.AC3-EVO" reads
    "Foxcatcher" on screen and to the announcer."""
    if not title:
        return title or ""
    s = title.translate(_TRANS)
    m = _LEAD_ID.match(s)
    if m and _looks_like_id(m.group(1)):
        s = s[m.end():]
    else:
        # The same id after an older tidy turned its "_" into a space:
        # "aJfzv08U8 0 - Wish You Were Here".
        m = _LEAD_ID_SPLIT.match(s)
        if m and len(m.group(1)) + len(m.group(2)) == 10 and _looks_like_id(m.group(1) + m.group(2)):
            s = s[m.end():]
    s = _ANY_ID.sub(lambda m: "" if _looks_like_id(m.group(1)) else m.group(0), s)
    s = _TAIL_MARKS.sub("", s)
    if _looks_like_release(s):
        s = _tidy_release(s) or s
    s = _ID_TAG.sub("", s)                    # drop a trailing [videoid]
    s = re.sub(r"\s*/{2,}\s*", " / ", s)      # "Symphony// Cafe" -> "Symphony / Cafe"
    s = re.sub(r"\s*\\+\s*", " ", s)          # stray back-slashes -> space
    s = re.sub(r"\s{2,}", " ", s)             # collapse runs of spaces
    return s.strip(" -/\\")
