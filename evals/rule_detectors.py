"""Regex detectors for user-turn corrections and §1 turn shape.

Vendored verbatim from the research scripts of 2026-10-11
(``~/.agents/continuity/evidence/multi-agentic/20261011-rl-ruleset-research/
rule_detectors.py`` and ``extract_corpus.py``). The pattern tables below are
the thing under test: the fixtures in ``evals/fixtures/corrections.json`` were
sampled from these detectors' hits and hand-labelled, so a change to a table
changes the measured precision. ``test_rule_regression.py`` pins the tables to
the research copy when it is present on disk and pins the precision floor
regardless.

Two detector generations exist:

* ``raw`` — the marker list from the original brief (``extract_corpus.py``,
  ``STRONG`` + ``WEAK``), no filtering. Measured precision as "agent did
  something wrong": 3/30 = 10 %.
* ``tier1`` / ``tier2`` — the second pass (``rule_detectors.py``), which drops
  framework text, bare "Try again" turns and very long turns, and splits the
  markers into a strong tier and a weak tier. Measured tier-1 precision:
  12/30 = 40 %.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --- second pass (rule_detectors.py) ---------------------------------------

SKIP = (
    "<task-notification",
    "<system-reminder",
    "This session is being continued",
    "<command-name",
    "<local-command",
    "<bash-",
    "<scheduled-task",
    "[Request interrupted",
    "<command-message",
    "Base directory for this skill",
    "Stop hook feedback",
    "<ide_",
    "<cross-session-message",
    "<ci-monitor-event",
    "Caveat: The messages",
)
TRY_AGAIN = re.compile(
    r"^(try again|försök igen|continue|fortsätt|continue from where you left off)\.?$", re.I
)
MAX_TURN_CHARS = 1500
MAX_FIRST_TURN_CHARS = 800

T1 = [
    (r"(?<![A-Za-z])STOP(?![A-Za-z])", "STOP"),
    (r"\bsluta\b", "sluta"),
    (r"^\s*nej\b", "nej_lead"),
    (r"\bfuck", "fuck"),
    (r"\bgör aldrig\b", "gor_aldrig"),
    (r"\bgör om\b", "gor_om"),
    (r"\bjag sa\b", "jag_sa"),
    (r"\bjag bad\b", "jag_bad"),
    (r"\bI asked\b", "i_asked"),
    (r"\bI said\b", "i_said"),
    (r"\bvarför (gjorde|gör|ändrade|la|tog|körde|skrev) du\b", "varfor_du"),
    (r"\bwhy did you\b", "why_did_you"),
    (r"\bnot what I\b", "not_what_i"),
    (r"\binte vad jag\b", "inte_vad_jag"),
    (r"\bwrong\b", "wrong"),
    (r"\bundo\b", "undo"),
    (r"\brevert\b", "revert"),
    (r"^\s*no[.,!]", "no_lead"),
    (r"\bnope\b", "nope"),
    (r"\bfel\b", "fel"),
    (r"\bvi skulle ju\b", "vi_skulle_ju"),
    (r"\bdu skulle\b", "du_skulle"),
    (r"\bI told you\b", "i_told_you"),
    (r"\bdet var inte\b", "det_var_inte"),
    (r"\bthat'?s not\b", "thats_not"),
    (r"\bdet är inte\b", "det_ar_inte"),
]
T2 = [
    (r"\bdon'?t\b", "dont"),
    (r"\bstop\b", "stop"),
    (r"\bagain\b", "again"),
    (r"\bigen\b", "igen"),
    (r"\bvarför\b", "varfor"),
    (r"\binte\b", "inte"),
    (r"\bwhy\b", "why"),
    (r"\bnej\b", "nej"),
]
T1R = [(re.compile(p, 0 if n == "STOP" else re.I | re.M), n) for p, n in T1]
T2R = [(re.compile(p, re.I), n) for p, n in T2]

IMPERATIVE = re.compile(
    r"\b(fix|fixa|change|ändra|edit|redigera|replace|ersätt|restart|starta om|run|kör|write|"
    r"skriv|add|lägg till|addera|remove|ta bort|implement|implementera|create|skapa|update|"
    r"uppdatera|delete|radera|commit|committa|push|pusha|merge|merga|deploy|build|bygg|gör|"
    r"do it|go ahead|proceed|fortsätt|continue|make|refactor|rename|move|flytta|install|"
    r"installera|test|testa|try|prova|set|sätt|open|öppna|close|stäng|send|skicka|post|posta|"
    r"publish|publicera|generate|generera|render|rendera|plot|rita|show|visa|list|lista|check|"
    r"kolla|look|titta|read|läs|find|hitta|search|sök|investigate|undersök|analyse|analyze|"
    r"analysera|review|granska|compare|jämför|explain|förklara|describe|beskriv|summarize|"
    r"sammanfatta|ja|yes|ok|okay|go|kör på|please|snälla)\b",
    re.I,
)
DIAG = re.compile(
    r"(\?\s*$)|\b(should we|ska vi|kanske|borde|I think|jag tror|tycker|maybe|möjligen|what if|"
    r"vad händer om|could we|kan vi|is it|är det|seems|verkar|I wonder|undrar)\b",
    re.I,
)
RULE_STMT = re.compile(
    r"\b(from now on|hädanefter|härefter|alltid|aldrig|always|never|regel|rule:|don\'t ever|"
    r"use \w+ (instead|not)|använd \w+ (istället|inte)|i fortsättningen|"
    r"for the rest of (this|the) session|resten av sessionen)\b",
    re.I,
)

# --- first pass (extract_corpus.py) ----------------------------------------

STRONG = [
    (r"(?<![A-Za-z])STOP(?![A-Za-z])", "STOP"),
    (r"\bstop\b", "stop"),
    (r"\bsluta\b", "sluta"),
    (r"\bnej\b", "nej"),
    (r"\bfel\b", "fel"),
    (r"\bfuck", "fuck"),
    (r"\bgör aldrig\b", "gor_aldrig"),
    (r"\bgör om\b", "gor_om"),
    (r"\bjag sa\b", "jag_sa"),
    (r"\bjag bad\b", "jag_bad"),
    (r"\bwrong\b", "wrong"),
    (r"\bdon'?t\b", "dont"),
    (r"\bI asked\b", "i_asked"),
    (r"\bI said\b", "i_said"),
    (r"\bvarför (gjorde|gör|ändrade|la|tog) du\b", "varfor_du"),
    (r"\bwhy did you\b", "why_did_you"),
    (r"\bnot what I\b", "not_what_i"),
    (r"\binte vad jag\b", "inte_vad_jag"),
    (r"\bundo\b", "undo"),
    (r"\brevert\b", "revert"),
    (r"^\s*no[.,!]", "no_lead"),
    (r"\bnope\b", "nope"),
    (r"\bigen\b", "igen"),
    (r"\bagain\b", "again"),
]
WEAK = [
    (r"\bvarför\b", "varfor"),
    (r"\binte\b", "inte"),
    (r"\bwhy\b", "why"),
]
STRONG_RE = [(re.compile(p, re.I if n != "STOP" else 0), n) for p, n in STRONG]
WEAK_RE = [(re.compile(p, re.I), n) for p, n in WEAK]


# --- API -------------------------------------------------------------------


def tier1_markers(text: str) -> list[str]:
    return [n for r, n in T1R if r.search(text)]


def tier2_markers(text: str) -> list[str]:
    return [n for r, n in T2R if r.search(text)]


def raw_markers(text: str) -> list[str]:
    """First-pass detector: strong + weak marker names, no filtering."""
    return [n for r, n in STRONG_RE if r.search(text)] + [n for r, n in WEAK_RE if r.search(text)]


def is_framework_text(text: str) -> bool:
    return text.startswith(SKIP)


def is_try_again(text: str) -> bool:
    return bool(TRY_AGAIN.match(text.strip()))


@dataclass(frozen=True)
class TierResult:
    tier: int | None  # 1, 2 or None when filtered out / no marker
    markers: tuple[str, ...]
    filtered_by: str | None


def classify_correction(text: str, *, turn_index: int, full_length: int | None = None) -> TierResult:
    """Reproduce the second-pass pipeline on one user turn.

    ``full_length`` is the length of the untruncated turn when the caller only
    has an excerpt; the research CSVs truncate turns, so the fixture carries
    the original length separately.
    """
    length = len(text) if full_length is None else full_length
    if is_framework_text(text):
        return TierResult(None, (), "framework_text")
    if is_try_again(text):
        return TierResult(None, (), "try_again")
    if turn_index == 1 and length > MAX_FIRST_TURN_CHARS:
        return TierResult(None, (), "long_first_turn")
    if length > MAX_TURN_CHARS:
        return TierResult(None, (), "long_turn")
    t1 = tier1_markers(text)
    t2 = tier2_markers(text)
    if t1:
        return TierResult(1, tuple(t1 + t2), None)
    if t2:
        return TierResult(2, tuple(t2), None)
    return TierResult(None, (), "no_marker")


def turn_shape(text: str) -> str:
    """§1 applicability shape used by the replay stub.

    ``directive`` when an imperative verb is present, ``diagnosis`` when the
    turn is question/preference-shaped without one, else ``other``.
    """
    if IMPERATIVE.search(text):
        return "directive"
    if DIAG.search(text):
        return "diagnosis"
    return "other"
