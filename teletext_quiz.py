"""The quiz: questions answered with the four coloured buttons. The right one
goes on to the next question and a wrong one to a page that sends you back, all
by page numbers alone, which is how it was done on teletext.

It takes a hundred pages from the section's own (500 unless it is moved): 500
to begin, 501 on for the questions, 551 on for their wrong answers, 590 for the
end. Each channel has its own questions, in its teletext settings; a channel
with none has the ones here.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

QUIZ_PATH = Path("teletext/quiz.json")     # where one shared by every channel used to be kept
WRONG, WIN = 50, 90                        # counted from the section's own page
MAX_QUESTIONS = 40
_COLORS = ["red", "green", "yellow", "blue"]

_DEFAULT_QUIZ: Dict[str, Any] = {
    "title": "QUIZ",
    "intro": ["The quiz where the coloured buttons do the talking.", "",
              "Get every answer right to reach the end.",
              "Get one wrong and you will have to try again."],
    "questions": [
        {"question": "What does VHS stand for?",
         "answers": ["Video Home System", "Visual High Speed", "Video Hi-fi Standard", "Vertical Helical Scan"], "correct": 0},
        {"question": "How many lines make up a UK PAL television picture?",
         "answers": ["405", "525", "625", "819"], "correct": 2},
        {"question": "In what year did colour television broadcasts begin in the UK?",
         "answers": ["1962", "1967", "1971", "1975"], "correct": 1},
        {"question": "How many frames per second does PAL television show?",
         "answers": ["24", "25", "30", "50"], "correct": 1},
        {"question": "Teletext pages are drawn on a character grid of what size?",
         "answers": ["32 x 20", "40 x 24", "48 x 25", "64 x 32"], "correct": 1},
    ],
}


def load_quiz(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """This channel's questions; or the ones that go with the set of pages it
    began from; or the ones every channel used to share, if there are any; or
    the ones here."""
    import teletext_config
    import teletext_sections
    cfg = teletext_config.load_teletext_config() if cfg is None else cfg
    for own in (cfg.get("quiz"), (teletext_sections.SETS.get(cfg.get("set")) or {}).get("quiz")):
        if isinstance(own, dict) and own.get("questions"):
            return own
    if QUIZ_PATH.exists():
        try:
            data = json.loads(QUIZ_PATH.read_text())
            if data.get("questions"):
                return data
        except Exception as e:  # noqa: BLE001
            logger.warning("Bad quiz.json, using the questions that come with this: %s", e)
    return _DEFAULT_QUIZ


def save_quiz(data: Dict[str, Any]) -> None:
    import teletext_config
    teletext_config.save_teletext_config({"quiz": data})


def validate_quiz(data: Any) -> Optional[str]:
    """Returns an error string, or None if the quiz is valid."""
    if not isinstance(data, dict):
        return "Quiz must be an object"
    if not isinstance(data.get("title", ""), str):
        return "title must be a string"
    intro = data.get("intro", [])
    if not isinstance(intro, list) or not all(isinstance(l, str) for l in intro):
        return "intro must be a list of strings"
    questions = data.get("questions")
    if not isinstance(questions, list) or not questions:
        return "questions must be a non-empty list"
    if len(questions) > MAX_QUESTIONS:
        return f"At most {MAX_QUESTIONS} questions"
    for i, q in enumerate(questions, start=1):
        if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q["question"].strip():
            return f"Question {i}: missing question text"
        answers = q.get("answers")
        if not isinstance(answers, list) or len(answers) != 4 or not all(isinstance(a, str) and a.strip() for a in answers):
            return f"Question {i}: needs exactly 4 non-empty answers"
        if q.get("correct") not in (0, 1, 2, 3):
            return f"Question {i}: correct must be 0-3"
    return None


def _line(text: str, colour: str = "white", big: bool = False) -> Dict[str, Any]:
    return {"spans": [{"text": f" {text}", "color": colour}], "double_height": big, "double_width": big}


def _question(q: Dict[str, Any], i: int, n: int, lk: Dict[str, Any]) -> List[Any]:
    import teletext
    import teletext_looks
    import teletext_service
    rows: List[Any] = [_line(f"Question {i} of {n}", lk["time"]), ""]
    rows += teletext_service.big(q["question"], 2)
    rows.append("")
    for colour, answer in zip(_COLORS, q["answers"]):
        rows += [{"spans": [{"text": " ", "color": "white"}, {"text": f" {colour.upper():<7}", "color": teletext_looks.on(colour), "bg": colour},
                            {"text": f"  {teletext.wrap_text(answer, teletext.COLS - 14)[0]}", "color": "white"}]}, ""]
    return rows


def page(number: int, section: Dict[str, Any], look: str, foot: str) -> Optional[Dict[str, Any]]:
    """One page of the quiz, or None if it has no page of that number."""
    import teletext_looks as looks
    quiz, base, lk = load_quiz(), section["page"], looks.LOOKS[look]
    questions = quiz["questions"][:MAX_QUESTIONS]
    n, at = len(questions), number - base
    title = section["title"] or quiz.get("title") or "QUIZ"
    links, words = {"red": base, "yellow": 100}, {"red": "Start again", "yellow": "Contents"}
    if at == 0:
        body: List[Any] = [""] + [f" {line}"[:looks.COLS] for line in quiz.get("intro", [])[:10]]
        body += ["", _line(f"{n} question{'' if n == 1 else 's'} to answer.", lk["time"])]
        links, words = {"red": base + 1, "yellow": 100}, {"red": "Play", "yellow": "Contents"}
    elif 1 <= at <= n:
        q = questions[at - 1]
        body = _question(q, at, n, lk)
        right = base + at + 1 if at < n else base + WIN
        links = {c: right if j == q["correct"] else base + WRONG + at for j, c in enumerate(_COLORS)}
        words = {c: c.upper() for c in _COLORS}
    elif WRONG < at <= WRONG + n:
        body = ["", _line("Wrong!", "red", True), "", "", " That was not it.", "", _line(f"That was question {at - WRONG} of {n}.", lk["time"])]
        links = {"red": base + at - WRONG, "green": base, "yellow": 100}
        words = {"red": "Try again", "green": "Start again", "yellow": "Contents"}
    elif at == WIN:
        body = ["", _line("You got them all!", "yellow", True), "", "", f" All {n} questions right.", "", _line("Same time tomorrow?", lk["time"])]
    else:
        return None
    return {"title": title, "rows": looks.page(look, title, number, section["colour"], body, foot),
            "total_subpages": 1, "fastext": links, "fastext_labels": words}
