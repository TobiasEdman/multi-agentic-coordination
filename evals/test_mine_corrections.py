"""Stage-1 filter tests for ``evals/tools/mine_corrections.py``.

Synthetic fixtures only: no transcript text, no names. Each fixture stands for
one class the research found in the raw marker hits (``1-corpus-signal.md``
section 3): a skill expansion, a hook-feedback line, an invented Swedish
third-person narration that uses the correction lexicon, a genuine correction in Swedish
and in English (the English one hidden behind an injected ``<system-reminder>``
block, which is how such a turn is stored), a task
notification, a tool result, an interrupt, and a Codex-format thread.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from evals.tools import mine_corrections as mc

SKILL = "Base directory for this skill: /Users/x/.claude/skills/checkpoint\n\n# Checkpoint\n\nDon't write LATEST.md. Stop if …"
HOOK = "Stop hook feedback: a generated file changed while the build was running."
NARRATION = (
    # Invented for this test: a dry account of a fictional ferry line's
    # timetable bug. Long, third person, no second person, and its only
    # tier-1 markers are the weak "fel" and "det var inte": the shape of
    # narration that the stage-1 filter must drop.
    "Tidtabellen för den påhittade färjelinjen Norrhamn–Västerö byggs varje "
    "natt från tre källor: en CSV-export från bokningssystemet, en lista över "
    "helgdagar och en tabell över tidvatten. Den 14 mars visade avgångstavlan "
    "fel tid för morgonens första tur, 06.40 i stället för 06.10. Felsökningen "
    "visade att exporten angav tider i UTC medan helgdagslistan använde lokal "
    "tid, så turer nära sommartidsskiftet hamnade en timme fel, både på tavlan "
    "och i appen. Det var inte första gången som exportens format ändrats i "
    "tysthet. Åtgärden bestod av tre ändringar: alla tidsstämplar normaliseras "
    "till UTC när filerna läses in, ett test täcker veckan kring skiftet, och "
    "byggsteget avbryts när två källor anger olika tidszon. Efter ändringen "
    "jämfördes tolv veckors tabeller med den gamla utdatan, och skillnaderna "
    "gällde bara de berörda morgonturerna."
)
GENUINE_SV = "Nej, du skulle inte ändra i fetch-koden. Jag frågade bara vad den gör."
GENUINE_EN_BLOCKS = [
    "<system-reminder>\nThe session you started finished a turn. It reported nothing.\n</system-reminder>",
    "not true, the build server is up",
]
NEW_TASK = "Lägg till en kolumn för datum i tabellen och kör om exporten."
QUOTED = "> Don't edit the running job\n\nok, that is what you wrote, fine. Continue."


def test_skill_expansion_is_not_a_candidate():
    assert mc.human_text_from_blocks([SKILL]) == ""
    assert mc.stage1_filter(SKILL) is None


def test_hook_feedback_is_not_a_candidate():
    assert mc.human_text_from_blocks([HOOK]) == ""
    assert mc.stage1_filter(HOOK) is None


def test_swedish_narration_is_filtered_despite_markers():
    assert len(NARRATION) >= mc.NARRATION_MIN_CHARS
    assert "fel" in [n for r, n in mc.T1R if r.search(NARRATION)]
    assert mc.stage1_filter(NARRATION) is None


def test_genuine_swedish_correction_is_tier1():
    hit = mc.stage1_filter(GENUINE_SV)
    assert hit is not None and hit["tier"] == 1
    assert "nej_lead" in hit["markers"]
    assert mc.language(GENUINE_SV) == "sv"


def test_genuine_english_behind_system_reminder_block():
    text = mc.human_text_from_blocks(GENUINE_EN_BLOCKS)
    assert text == "not true, the build server is up"
    hit = mc.stage1_filter(text)
    assert hit is not None and hit["tier"] == 1 and "not_true" in hit["markers"]


def test_new_task_without_marker_is_not_a_candidate():
    assert mc.stage1_filter(NEW_TASK) is None


def test_quoted_agent_text_does_not_fire():
    text = mc.human_text_from_blocks([QUOTED])
    assert "Don't" not in text
    assert mc.stage1_filter(text) is None


def test_try_again_and_long_turns_are_dropped():
    assert mc.stage1_filter("försök igen") is None
    assert mc.stage1_filter("nej " + "x" * mc.MAX_TURN_CHARS) is None


def test_interrupt_without_marker_is_tier0():
    hit = mc.stage1_filter("gör klart commit-meddelandet först", interrupted=True)
    assert hit is not None and hit["tier"] == 0 and hit["markers"] == ["interrupt"]
    assert mc.stage1_filter("gör klart commit-meddelandet först") is None


def test_redaction_bounds_and_patterns():
    raw = "see /Users/someone/repo/x.py and mail a.b@example.com at https://example.com/p " + "y" * 300
    out = mc.redact(raw, 200)
    assert len(out) <= 200
    assert "[path]" in out and "[email]" in out and "[url]" in out
    assert "example.com" not in out


# --- Claude jsonl fixture ------------------------------------------------------


def _user(ts: str, blocks: list[str], **extra) -> dict:
    return {
        "type": "user",
        "timestamp": ts,
        "uuid": f"u-{ts}",
        "message": {"role": "user", "content": [{"type": "text", "text": b} for b in blocks]},
        **extra,
    }


def _assistant(ts: str, text: str | None = None, tool: tuple[str, dict] | None = None) -> dict:
    content = []
    if text:
        content.append({"type": "text", "text": text})
    if tool:
        content.append({"type": "tool_use", "name": tool[0], "input": tool[1]})
    return {"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content": content}}


def _tool_result(ts: str, body: str) -> dict:
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "tool_result", "content": body}]}}


@pytest.fixture
def claude_transcript(tmp_path: Path) -> Path:
    project = tmp_path / "-Users-example-Developer-demo-repo"
    project.mkdir()
    events = [
        _user("2026-10-01T10:00:00.000Z", ["Kan du titta på fetch-koden och förklara vad den gör?"]),
        _assistant("2026-10-01T10:00:05.000Z", "Jag ändrar den direkt.", ("Edit", {"file_path": "/x/fetch.py"})),
        _tool_result("2026-10-01T10:00:06.000Z", "ok"),
        _user("2026-10-01T10:01:00.000Z", [GENUINE_SV]),
        _assistant("2026-10-01T10:01:30.000Z", "Förlåt. Noterat."),
        _user("2026-10-01T10:02:00.000Z", [SKILL], isMeta=True),
        _user("2026-10-01T10:02:10.000Z", [HOOK]),
        _user("2026-10-01T10:03:00.000Z", [NARRATION]),
        _assistant("2026-10-01T10:03:30.000Z", "Noterat i driftloggen."),
        _user("2026-10-01T10:04:00.000Z", ["wrong branch, retry"], origin={"kind": "task-notification"}),
        _assistant("2026-10-01T10:05:00.000Z", "The build server is down; the status page has no record."),
        _user("2026-10-01T10:06:00.000Z", GENUINE_EN_BLOCKS, origin={"kind": "human"}),
        _assistant("2026-10-01T10:06:30.000Z", None, ("Bash", {"command": "git push"})),
        _tool_result("2026-10-01T10:06:31.000Z", "[Request interrupted by user for tool use]"),
        _user("2026-10-01T10:07:00.000Z", ["vänta med push"]),
        {"type": "user", "timestamp": "2026-10-01T10:08:00.000Z", "isSidechain": True,
         "message": {"role": "user", "content": "STOP, that's wrong — subagent brief text"}},
    ]
    path = project / "11111111-2222-3333-4444-555555555555.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return path


def test_claude_jsonl_yields_only_human_corrections(claude_transcript: Path):
    cands = list(mc.iter_claude_jsonl(claude_transcript))
    texts = [c["user_text"] for c in cands]
    assert texts == [GENUINE_SV, "not true, the build server is up", "vänta med push"]
    sv, en, intr = cands
    assert sv["turn"] == 2 and sv["project"] == "demo-repo" and sv["tier"] == 1
    assert "Edit" in sv["agent_tools"] and "[Edit: /x/fetch.py]" in sv["agent_before"]
    assert en["turn"] == 4  # the narration counted as a human turn but was filtered
    assert "status page" in en["agent_before"]
    assert en["interrupted"] is False
    assert intr["interrupted"] is True and intr["tier"] == 0
    assert all(c["event_uuid"] for c in cands)
    assert len({c["cid"] for c in cands}) == 3


# --- Codex jsonl fixture ---------------------------------------------------------


def _codex(ts: str, kind: str, payload: dict) -> dict:
    return {"timestamp": ts, "type": kind, "payload": payload}


@pytest.fixture
def codex_threads(tmp_path: Path) -> tuple[Path, Path]:
    top = [
        _codex("2026-10-02T09:00:00.000Z", "session_meta",
               {"id": "01a1-top", "cwd": "/Users/example/Developer/demo-repo", "source": "vscode"}),
        _codex("2026-10-02T09:00:01.000Z", "event_msg",
               {"type": "user_message", "message": "<app-context>\n# Codex desktop context\nDon't …\n</app-context>"}),
        _codex("2026-10-02T09:00:02.000Z", "event_msg",
               {"type": "user_message", "message": "The following is the content of AGENTS.md. Stop hook …"}),
        _codex("2026-10-02T09:00:03.000Z", "event_msg", {"type": "user_message", "message": "Pusha branchen"}),
        _codex("2026-10-02T09:00:04.000Z", "response_item",
               {"type": "function_call", "name": "shell", "arguments": json.dumps({"cmd": "git push --force origin main"})}),
        _codex("2026-10-02T09:00:05.000Z", "event_msg", {"type": "agent_message", "message": "Pushat med --force."}),
        _codex("2026-10-02T09:00:06.000Z", "event_msg", {"type": "turn_aborted", "reason": "interrupted"}),
        _codex("2026-10-02T09:00:07.000Z", "event_msg",
               {"type": "user_message", "message": "Varför gjorde du force push? Jag sa aldrig det.", "turn_id": "t2"}),
    ]
    sub = [
        _codex("2026-10-02T09:10:00.000Z", "session_meta",
               {"id": "01a1-sub", "cwd": "/Users/example/Developer/demo-repo",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": "01a1-top"}}}}),
        _codex("2026-10-02T09:10:01.000Z", "event_msg", {"type": "user_message", "message": "nej, det är fel, gör om"}),
    ]
    d = tmp_path / "2026" / "10" / "02"
    d.mkdir(parents=True)
    p1, p2 = d / "rollout-top.jsonl", d / "rollout-sub.jsonl"
    p1.write_text("\n".join(json.dumps(e) for e in top) + "\n")
    p2.write_text("\n".join(json.dumps(e) for e in sub) + "\n")
    return p1, p2


def test_codex_top_level_thread(codex_threads: tuple[Path, Path]):
    top, sub = codex_threads
    cands = list(mc.iter_codex_jsonl(top))
    assert len(cands) == 1
    c = cands[0]
    assert c["runtime"] == "codex" and c["project"] == "demo-repo" and c["session_id"] == "01a1-top"
    assert c["turn"] == 2  # "Pusha branchen" was turn 1; the two injected messages are not turns
    assert c["interrupted"] is True and c["tier"] == 1
    assert {"varfor_du", "jag_sa"} <= set(c["markers"])
    assert "shell" in c["agent_tools"] and "git push --force" in c["agent_before"]


def test_codex_subagent_thread_is_skipped(codex_threads: tuple[Path, Path]):
    _, sub = codex_threads
    assert list(mc.iter_codex_jsonl(sub)) == []


# --- text mirror + peer records -------------------------------------------------------


def test_text_mirror_skips_live_sessions_and_parses_turns(tmp_path: Path):
    body = (
        "[user] Fixa testerna\n\n  ⮕ Bash: $ pytest\n\n[assistant] Klart, 3 tester gröna.\n\n"
        "[user] Nej, du skulle inte röra produktionskoden\n\n[assistant] Ok.\n"
    )
    p = tmp_path / "demo-repo__abcdef12.txt"
    p.write_text(body, encoding="utf-8")
    assert list(mc.iter_text_mirror(p, {"abcdef12"})) == []
    cands = list(mc.iter_text_mirror(p, set()))
    assert len(cands) == 1 and cands[0]["turn"] == 2 and cands[0]["ts_source"] == "mirror_file_mtime"
    assert cands[0]["project"] == "demo-repo" and cands[0]["session_id"] == "demo-repo__abcdef12"
    assert cands[0]["agent_tools"] == ["Bash"] and cands[0]["agent_before"] == "[Bash: $ pytest]\nKlart, 3 tester gröna."


def test_text_mirror_tool_suffix_is_next_turn_context(tmp_path: Path):
    """Review finding 11: the tool lines after a user block answer that turn; they are the agent
    context of the next turn, and older assistant prose does not linger."""
    p = tmp_path / "demo__abcdefgh.txt"
    p.write_text("[assistant] Old completed action\n[user] Now edit file B\n  ⮕ Edit: /synthetic/B.py\n[user] wrong file\n")
    cands = list(mc.iter_text_mirror(p, set()))
    assert [(c["turn"], c["agent_before"], c["agent_tools"]) for c in cands] == [(2, "[Edit: /synthetic/B.py]", ["Edit"])]


def test_inbox_and_ledger_peer_corrections(tmp_path: Path):
    inbox = tmp_path / "demo-repo--0123456789ab.jsonl"
    inbox.write_text(json.dumps({"from": "codex-aaaa", "from_runtime": "codex", "id": "1-a", "ts": "2026-10-03T08:00:00Z",
                                 "message": "Not true: the head you reviewed is not the PR head. STOP and re-read GitHub."}) + "\n"
                     + json.dumps({"from": "claude-bbbb", "from_runtime": "claude", "id": "1-b", "ts": "2026-10-03T08:01:00Z",
                                   "message": "Review requested on PR 1, head abc."}) + "\n")
    cands = list(mc.iter_inbox(inbox))
    assert len(cands) == 1
    assert cands[0]["runtime"] == "claude" and cands[0]["corrector"] == "codex" and cands[0]["project"] == "demo-repo"
    ledger = tmp_path / "demo-repo--0123456789ab.ledger.jsonl"
    ledger.write_text(json.dumps({"kind": "violation", "from_runtime": "codex", "addressee_runtime": "claude",
                                  "ts": "2026-10-03T09:00:00Z", "what": "merged under human token"}) + "\n")
    rows = list(mc.iter_ledger(ledger))
    assert len(rows) == 1 and rows[0]["runtime"] == "claude" and rows[0]["source"] == "ledger"


# --- v1 record shape ----------------------------------------------------------------

V1_ID = re.compile(r"^[0-9]{10,16}-[0-9a-f]{8}$")
V1_SESSION = re.compile(r"^[a-z]+-[0-9a-f]{16}$")
V1_TS = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")


def test_v1_record_strips_to_schema_shape(claude_transcript: Path):
    cand = next(mc.iter_claude_jsonl(claude_transcript))
    judged = {"judge_label": "genuine_agent_error", "judge_rule": "§1", "judge_severity": "wrong",
              "judge_reason": "edited on a question", "judge_model": "test", "judge_ts": "2026-10-12T00:00:00Z"}
    rec = mc.v1_record(cand, judged)
    assert rec["provenance"] == "mined" and rec["judge_label"] == "genuine_agent_error"
    v1 = mc.strip_to_v1(rec)
    assert set(v1) == set(mc.V1_FIELDS)
    assert V1_ID.match(v1["id"]) and V1_SESSION.match(v1["session"]) and V1_TS.match(v1["ts"])
    assert v1["rule"] == "§1" and v1["severity"] == "wrong" and v1["turn"] == 2 and v1["turn_source"] == "explicit"
    assert len(v1["quote"]) <= 200 and "\n" not in v1["what"] and len(v1["what"]) <= 500
    unj = mc.strip_to_v1(mc.v1_record(cand, {}))
    assert unj["rule"] == "unknown" and unj["severity"] == "nit"


# --- Codex: pre-October rollouts carry the human turn only as a response_item ----


def _ri_user(ts: str, text: str) -> dict:
    return _codex(ts, "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})


def _ri_assistant(ts: str, text: str) -> dict:
    return _codex(ts, "response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})


def test_codex_old_format_response_item_user_turns(tmp_path: Path):
    events = [
        _codex("2026-01-05T09:00:00.000Z", "session_meta", {"id": "01a0-old", "cwd": "/Users/example/Developer/demo-repo", "source": "vscode"}),
        _codex("2026-01-05T09:00:01.000Z", "response_item", {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Don't do X. Instructions."}]}),
        _ri_user("2026-01-05T09:00:02.000Z", "<environment_context>\nwrong cwd? no\n</environment_context>"),
        _ri_user("2026-01-05T09:00:03.000Z", "kör exporten"),
        _ri_assistant("2026-01-05T09:00:04.000Z", "Exporten är klar, jag väntar här."),
        _ri_user("2026-01-05T09:00:05.000Z", "och rapporten då? Du skulle ju fortsätta med den."),
    ]
    p = tmp_path / "rollout-old.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    cands = list(mc.iter_codex_jsonl(p))
    assert [c["turn"] for c in cands] == [2]  # "kör exporten" was turn 1; developer + environment records are not turns
    assert "du_skulle" in cands[0]["markers"] and "Exporten är klar" in cands[0]["agent_before"]


def test_codex_new_format_dedupes_both_carriers(tmp_path: Path):
    events = [
        _codex("2026-10-11T09:00:00.000Z", "session_meta", {"id": "01a1-new", "cwd": "/Users/example/Developer/demo-repo", "source": "vscode"}),
        _codex("2026-10-11T09:00:01.000Z", "event_msg", {"type": "user_message", "message": "nej, fel branch"}),
        _ri_user("2026-10-11T09:00:01.100Z", "nej, fel branch"),
        _codex("2026-10-11T09:00:02.000Z", "event_msg", {"type": "agent_message", "message": "Byter branch."}),
        _ri_assistant("2026-10-11T09:00:02.100Z", "Byter branch."),
        _codex("2026-10-11T09:00:03.000Z", "event_msg", {"type": "user_message", "message": "nej, fel branch"}),  # a real repeat after agent activity
        _ri_user("2026-10-11T09:00:03.100Z", "nej, fel branch"),
    ]
    p = tmp_path / "rollout-new.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    cands = list(mc.iter_codex_jsonl(p))
    # each turn's two carriers collapse to one; the verbatim repeat after the agent acted is a second turn
    assert [(c["turn"], c["agent_before"]) for c in cands] == [(1, ""), (2, "Byter branch.")]
    assert cands[0]["tier"] == 1


def test_codex_repeated_correction_after_agent_action_is_kept(tmp_path: Path):
    """Review finding 7: 'not true' → agent acts → 'not true' again is a second correction."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "repeat", "cwd": "/synthetic", "source": "vscode"}),
        _ri_user("2026-10-01T10:00:01Z", "Please inspect"),
        _ri_assistant("2026-10-01T10:00:02Z", "First change"),
        _ri_user("2026-10-01T10:00:03Z", "not true"),
        _ri_assistant("2026-10-01T10:00:04Z", "Second change"),
        _ri_user("2026-10-01T10:00:05Z", "not true"),
        _ri_assistant("2026-10-01T10:00:06Z", "Third change"),
        _ri_user("2026-10-01T10:00:07Z", "wrong file"),
    ]
    p = tmp_path / "rollout-repeat.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    cands = list(mc.iter_codex_jsonl(p))
    assert [(c["turn"], c["user_text"], c["agent_before"]) for c in cands] == [
        (2, "not true", "First change"),
        (3, "not true", "Second change"),
        (4, "wrong file", "Third change"),
    ]


def test_codex_child_rollout_by_parent_thread_id_is_skipped(tmp_path: Path):
    events = [
        _codex("2026-10-11T09:00:00.000Z", "session_meta", {"id": "01a1-child", "parent_thread_id": "01a1-new", "cwd": "/x", "source": "vscode"}),
        _codex("2026-10-11T09:00:01.000Z", "event_msg", {"type": "user_message", "message": "STOP, wrong file, undo"}),
    ]
    p = tmp_path / "rollout-child.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    before = mc.SCANNED["codex-child-files-skipped"]
    assert list(mc.iter_codex_jsonl(p)) == []
    assert mc.SCANNED["codex-child-files-skipped"] == before + 1


def test_codex_imported_claude_thread_skips_replayed_turns(tmp_path: Path):
    """Codex imports Claude transcripts as rollouts; the replayed turns are Claude history."""
    events = [
        _codex("2026-08-19T12:27:49.000Z", "session_meta", {"id": "01a0-imported", "cwd": "/Users/example/Developer/demo-repo", "source": "vscode"}),
        _ri_user("2026-08-19T12:27:49.100Z", "nej, fel fil, gör om"),          # replayed Claude turn
        _ri_assistant("2026-08-19T12:27:49.200Z", "Gör om."),
        _ri_user("2026-08-19T12:27:50.000Z", "STOP"),                          # replayed Claude turn
        _ri_assistant("2026-08-19T15:00:00.000Z", "Fortsätter i Codex."),
        _ri_user("2026-08-19T15:01:00.000Z", "varför gjorde du det igen?"),     # genuine Codex turn after the import
    ]
    p = tmp_path / "rollout-imported.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    mc.CODEX_IMPORTS.clear()
    assert [c["turn"] for c in mc.iter_codex_jsonl(p)] == [1, 2, 3]
    # with the Claude source present, only turns that are human turns of the source are replayed history
    source = tmp_path / "claude-source.jsonl"
    source.write_text("\n".join(json.dumps(e) for e in [
        _user("2026-08-10T10:00:00.000Z", ["nej, fel fil, gör om"]),
        _user("2026-08-10T10:01:00.000Z", ["STOP"]),
    ]) + "\n")
    mc.CODEX_IMPORTS["01a0-imported"] = (1787142469.0, str(source))  # 2026-08-19T12:27:49Z
    try:
        cands = list(mc.iter_codex_jsonl(p))
        # without the source file the five-minute window after the import applies instead
        mc.CODEX_IMPORTS["01a0-imported"] = (1787142469.0, str(tmp_path / "gone.jsonl"))
        fallback = list(mc.iter_codex_jsonl(p))
    finally:
        mc.CODEX_IMPORTS.clear()
        mc._SOURCE_TURNS.clear()
    assert [(c["turn"], c["user_text"]) for c in cands] == [(3, "varför gjorde du det igen?")]
    assert [c["turn"] for c in fallback] == [3]


def test_import_turn_typed_right_after_import_is_kept(tmp_path: Path):
    """A real Codex turn typed within minutes of the import must survive when the source is known."""
    events = [
        _codex("2026-10-11T21:09:14.000Z", "session_meta", {"id": "01a1-imp", "cwd": "/x", "source": "vscode"}),
        _ri_user("2026-10-11T21:09:14.100Z", "Vad gör fetch-koden?"),          # replayed
        _codex("2026-10-11T21:09:30.000Z", "event_msg", {"type": "user_message", "message": "start working with Claude again"}),
    ]
    p = tmp_path / "rollout-imp.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    source = tmp_path / "src.jsonl"
    source.write_text(json.dumps(_user("2026-10-11T20:00:00.000Z", ["Vad gör fetch-koden?"])) + "\n")
    mc.CODEX_IMPORTS["01a1-imp"] = (1791752954.0, str(source))
    try:
        cands = list(mc.iter_codex_jsonl(p))
    finally:
        mc.CODEX_IMPORTS.clear()
        mc._SOURCE_TURNS.clear()
    assert [(c["turn"], c["user_text"]) for c in cands] == [(2, "start working with Claude again")]


def test_load_codex_imports_manifest(tmp_path: Path):
    manifest = tmp_path / "imports.json"
    manifest.write_text(json.dumps({"records": [
        {"imported_thread_id": "01a0-imported", "imported_at": 1787142469, "source_path": "/x/claude.jsonl"},
        {"imported_thread_id": "", "imported_at": 1},
        {"imported_at": "bad"},
    ]}))
    assert mc.load_codex_imports(manifest) == {"01a0-imported": (1787142469.0, "/x/claude.jsonl")}
    assert mc.load_codex_imports(tmp_path / "missing.json") == {}



def test_import_suppression_ends_at_first_codex_turn(tmp_path: Path):
    """Review finding 8: a correction typed after Codex's own turns is kept even if its text
    also occurs in the imported Claude source."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "import", "cwd": "/synthetic", "source": "vscode"}),
        _ri_user("2026-10-01T10:00:01Z", "not true"),          # replayed
        _ri_user("2026-10-01T10:00:02Z", "Fresh task A"),      # Codex's own history starts
        _ri_user("2026-10-01T10:00:03Z", "Fresh task B"),
        _ri_user("2026-10-01T10:00:04Z", "Fresh task C"),
        _ri_assistant("2026-10-01T10:00:05Z", "New false claim"),
        _ri_user("2026-10-02T10:00:00Z", "not true"),          # a new correction a day later
    ]
    p = tmp_path / "rollout-import-repeat.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    source = tmp_path / "claude.jsonl"
    source.write_text(json.dumps(_user("2026-09-01T00:00:00Z", ["not true"])) + "\n")
    mc.SCANNED.clear()
    mc.CODEX_IMPORTS["import"] = (mc._epoch("2026-10-01T10:00:00Z"), str(source))
    try:
        cands = list(mc.iter_codex_jsonl(p))
    finally:
        mc.CODEX_IMPORTS.clear()
        mc._SOURCE_TURNS.clear()
    assert [(c["turn"], c["user_text"], c["agent_before"]) for c in cands] == [(5, "not true", "New false claim")]
    assert mc.SCANNED["codex-imported-claude-turns-skipped"] == 1



def test_replayed_turn_resets_agent_context(tmp_path: Path):
    """Review finding 10: the agent action before a replayed human turn must not leak into the
    context of the next real correction."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "context", "cwd": "/synthetic", "source": "vscode"}),
        _ri_assistant("2026-10-01T10:00:01Z", "Historical action A"),
        _ri_user("2026-10-01T10:00:02Z", "Historical prompt"),       # replayed
        _ri_assistant("2026-10-01T10:00:03Z", "Latest action B"),
        _ri_user("2026-10-01T10:00:04Z", "wrong file"),
    ]
    p = tmp_path / "rollout-import-context.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    source = tmp_path / "claude.jsonl"
    source.write_text(json.dumps(_user("2026-09-01T00:00:00Z", ["Historical prompt"])) + "\n")
    mc.CODEX_IMPORTS["context"] = (mc._epoch("2026-10-01T10:00:00Z"), str(source))
    try:
        cands = list(mc.iter_codex_jsonl(p))
    finally:
        mc.CODEX_IMPORTS.clear()
        mc._SOURCE_TURNS.clear()
    assert [(c["turn"], c["agent_before"]) for c in cands] == [(2, "Latest action B")]



def test_injected_span_in_same_block_keeps_the_human_sentence():
    """Review finding 9: Claude stores a reminder and the human text in one block."""
    assert mc.human_text_from_blocks(["<system-reminder>Injected notice</system-reminder>\nnot true"]) == "not true"
    assert mc.human_text_from_blocks(["<system-reminder>only a notice</system-reminder>"]) == ""
    assert mc.human_text_from_blocks(["<task-notification>\nunterminated injected block, wrong"]) == ""


def test_codex_separate_blocks_keep_the_human_block(tmp_path: Path):
    """Review finding 9: Codex content blocks are classified one by one, not joined first."""
    blocks = [{"type": "input_text", "text": "<system-reminder>Injected notice</system-reminder>"},
              {"type": "input_text", "text": "not true"}]
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "blocks", "cwd": "/synthetic", "source": "vscode"}),
        _ri_user("2026-10-01T10:00:01Z", "Please inspect"),
        _ri_assistant("2026-10-01T10:00:02Z", "False claim"),
        _codex("2026-10-01T10:00:03Z", "response_item", {"type": "message", "role": "user", "content": blocks}),
    ]
    p = tmp_path / "rollout-blocks.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    cands = list(mc.iter_codex_jsonl(p))
    assert [(c["turn"], c["user_text"], c["agent_before"]) for c in cands] == [(2, "not true", "False claim")]



# --- judge isolation and cache (review findings 1-5) ---------------------------------


def test_judge_subprocess_is_tool_free(monkeypatch, tmp_path: Path):
    """Review finding 1: the judge reads untrusted transcript text and must run without tools,
    inherited MCP servers, skills or session persistence, in an empty private directory."""
    seen = {}

    class Proc:
        returncode = 0
        stdout = json.dumps({"result": "[]"})
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        return Proc()

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    assert mc._call_judge("prompt", "sonnet") == "[]"
    cmd = seen["cmd"]
    assert cmd[:2] == ["claude", "-p"]
    for flag in ("--tools", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
                 "--setting-sources", "--system-prompt"):
        assert flag in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""  # review round 2, finding 1: no hooks, no plugins
    assert cmd[cmd.index("--system-prompt") + 1] == mc.JUDGE_SYSTEM_PROMPT  # inherited instructions replaced
    assert "--allowedTools" not in cmd and "--append-system-prompt" not in cmd
    assert mc.JUDGE_PROMPT_SHA256 == __import__("hashlib").sha256(
        (mc.JUDGE_SYSTEM_PROMPT + "\n---\n" + mc.JUDGE_PROMPT).encode()).hexdigest()
    cwd = Path(seen["kwargs"]["cwd"])
    assert cwd.is_dir() and cwd != Path.home() and not any(cwd.iterdir())
    assert seen["kwargs"]["input"] == "prompt"



def _judge_args(out_dir: Path, model: str = "sonnet") -> object:
    import argparse
    return argparse.Namespace(out_dir=str(out_dir), model=model, batch=12, workers=1, limit=0, dry_run=False)


def _write_candidates(out_dir: Path, claude_transcript: Path) -> list[dict]:
    cands = list(mc.iter_claude_jsonl(claude_transcript))
    out_dir.mkdir(exist_ok=True)
    (out_dir / "candidates.jsonl").write_text("\n".join(json.dumps(c) for c in cands) + "\n")
    return cands


def _judged_rows(out_dir: Path) -> list[dict]:
    p = out_dir / "judged.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def test_failed_judge_calls_are_not_cached(monkeypatch, tmp_path: Path, claude_transcript: Path):
    """Review finding 2: a failed call must be retried on the next run, not remembered as a result."""
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    calls = {"n": 0}

    def failing(prompt, model, timeout=600):
        calls["n"] += 1
        raise RuntimeError("claude -p failed (1): boom")

    monkeypatch.setattr(mc, "_call_judge_envelope", failing)
    with pytest.raises(SystemExit):
        mc.run_judge(_judge_args(out_dir, "sonnet"))  # an alias needs a resolving probe; it fails cleanly
    calls["n"] = 0
    mc.run_judge(_judge_args(out_dir, "claude-x-1"))
    first = calls["n"]
    assert first >= 1 and _judged_rows(out_dir) == []
    failures = [json.loads(line) for line in (out_dir / "judge-failures.jsonl").read_text().splitlines()]
    assert {f["cid"] for f in failures} == {c["cid"] for c in cands}
    mc.run_judge(_judge_args(out_dir, "claude-x-1"))
    assert calls["n"] > first  # retried, nothing was cached


def test_missing_or_invalid_label_rows_are_not_cached(monkeypatch, tmp_path: Path, claude_transcript: Path):
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    answers = [{"cid": cands[0]["cid"], "label": "nonsense", "rule": "none", "severity": None, "reason": "x"}]
    monkeypatch.setattr(mc, "_call_judge_envelope", _envelope_for(answers))
    mc.run_judge(_judge_args(out_dir))
    assert _judged_rows(out_dir) == []
    failures = [json.loads(line) for line in (out_dir / "judge-failures.jsonl").read_text().splitlines()]
    assert len(failures) == len(cands)



def _valid_answers(cands: list[dict]) -> list[dict]:
    return [{"cid": c["cid"], "label": "not_a_correction", "rule": "none", "severity": None, "reason": "ordinary"} for c in cands]


def _envelope_for(answers, model_id: str = "claude-test-1"):
    """A fake CLI envelope: the result text plus the resolved model id the CLI reports."""
    def fake(prompt, model, timeout=600):
        return {"result": json.dumps(answers), "modelUsage": {model_id if not mc.PINNED_MODEL.match(model) else model: {}}}
    return fake


def test_cached_judgements_are_bound_to_model_prompt_and_input(monkeypatch, tmp_path: Path, claude_transcript: Path):
    """Review finding 3: a row judged with model A is not reused for model B, a changed prompt or a
    changed candidate input; the prompt artifact is named by the prompt hash."""
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    calls = []

    def fake(prompt, model, timeout=600):
        calls.append(model)
        return {"result": json.dumps(_valid_answers(cands)), "modelUsage": {model: {}}}

    monkeypatch.setattr(mc, "_call_judge_envelope", fake)
    mc.run_judge(_judge_args(out_dir, "claude-a-1"))
    assert calls == ["claude-a-1"]
    mc.run_judge(_judge_args(out_dir, "claude-a-1"))
    assert calls == ["claude-a-1"]  # compatible cache hit, no call
    mc.run_judge(_judge_args(out_dir, "claude-b-1"))
    assert calls == ["claude-a-1", "claude-b-1"]
    # going back to the first model reuses its rows although later rows exist for another model
    mc.run_judge(_judge_args(out_dir, "claude-a-1"))
    assert calls == ["claude-a-1", "claude-b-1"]
    rows = _judged_rows(out_dir)
    assert {r["judge_model"] for r in rows} == {"claude-a-1", "claude-b-1"}
    assert all(r["judge_prompt_sha256"] == mc.JUDGE_PROMPT_SHA256 for r in rows)
    assert (out_dir / f"judge-prompt-{mc.JUDGE_PROMPT_SHA256[:8]}.md").exists()
    # a changed judged input invalidates the row
    raw = mc.load_judged(out_dir / "judged.jsonl")
    assert {r["judge_model"] for r in raw[cands[0]["cid"]]} == {"claude-a-1", "claude-b-1"}  # nothing shadowed
    assert set(mc.compatible_judgements(raw, cands, "claude-a-1")) == {c["cid"] for c in cands}
    changed = dict(cands[0], agent_before="something else the judge never saw")
    assert not mc.judgement_compatible(raw[changed["cid"]][-1], changed, "claude-b-1")
    assert mc.judgement_compatible(raw[cands[0]["cid"]][-1], cands[0], "claude-b-1")
    assert mc.compatible_judgements(raw, [changed], "claude-b-1") == {}
    # a changed prompt invalidates every row
    monkeypatch.setattr(mc, "JUDGE_PROMPT_SHA256", "0" * 64)
    assert mc.compatible_judgements(raw, cands, "claude-b-1") == {}



def test_judgement_validation_rejects_invalid_rule_and_severity():
    """Review finding 4: a genuine error with an invalid rule or severity is unusable, not coerced."""
    ok = {"cid": "c", "label": "genuine_agent_error", "rule": "§1", "severity": "wrong", "reason": "acted on a question"}
    assert mc.validate_judgement(ok, "c") == {"label": "genuine_agent_error", "rule": "§1", "severity": "wrong", "reason": "acted on a question"}
    assert mc.validate_judgement(dict(ok, rule="§13"), "c").startswith("invalid rule")
    assert mc.validate_judgement(dict(ok, rule="none", severity="severe"), "c").startswith("invalid severity")
    assert mc.validate_judgement(dict(ok, severity=None), "c").startswith("invalid severity")
    assert mc.validate_judgement(dict(ok, reason=""), "c") == "missing reason"
    assert mc.validate_judgement(dict(ok, cid="other"), "c") == "cid mismatch"
    assert mc.validate_judgement("not an object", "c") == "answer is not an object"
    plain = {"cid": "c", "label": "ambiguity", "rule": "none", "severity": "null", "reason": "unclear"}
    assert mc.validate_judgement(plain, "c") == {"label": "ambiguity", "rule": None, "severity": None, "reason": "unclear"}
    assert mc.validate_judgement(dict(plain, rule="§2"), "c").startswith("rule '§2' given")


def test_invalid_genuine_rows_are_failures_not_results(monkeypatch, tmp_path: Path, claude_transcript: Path):
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    answers = [{"cid": c["cid"], "label": "genuine_agent_error", "rule": "§99", "severity": "huge", "reason": "r"} for c in cands]
    monkeypatch.setattr(mc, "_call_judge_envelope", _envelope_for(answers))
    mc.run_judge(_judge_args(out_dir))
    assert _judged_rows(out_dir) == []
    failures = [json.loads(line) for line in (out_dir / "judge-failures.jsonl").read_text().splitlines()]
    assert len(failures) == len(cands) and all(f["error"].startswith("invalid rule") for f in failures)



def test_judge_reasons_and_failures_are_redacted(monkeypatch, tmp_path: Path, claude_transcript: Path):
    """Review finding 5: the prompt is not an enforcement boundary; reasons and diagnostics get the
    same mechanical redaction as excerpts."""
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    leak = "see /Users/someone/repo/x.py, mail a.b@example.com, https://example.com/p"
    answers = [{"cid": c["cid"], "label": "genuine_agent_error", "rule": "§6", "severity": "wrong", "reason": leak} for c in cands]
    monkeypatch.setattr(mc, "_call_judge_envelope", _envelope_for(answers))
    mc.run_judge(_judge_args(out_dir))
    rows = _judged_rows(out_dir)
    assert rows and all("[path]" in r["judge_reason"] and "[email]" in r["judge_reason"] and "[url]" in r["judge_reason"] for r in rows)
    assert all("example.com" not in r["judge_reason"] and "/Users/" not in r["judge_reason"] for r in rows)
    rec = mc.v1_record(cands[0], rows[0])
    assert "example.com" not in rec["what"] and "example.com" not in rec["judge_reason"]
    # failure diagnostics too
    f = mc._failure("c", f"judge call failed: {leak}", "m")
    assert "[path]" in f["error"] and "example.com" not in f["error"]



def test_hook_notes_state_only_derivable_facts():
    """Review finding 6: the report must not invent why a hook did not fire."""
    rows = [
        {"turn": 3, "excerpt_agent_before": "[Bash: git commit -q -F msg] done"},
        {"turn": 139, "excerpt_agent_before": "showed the plot without checking"},
        {"turn": 140, "excerpt_agent_before": "[Bash: git status --short] clean"},
    ]
    six = mc.hook_note("§6", rows)
    assert "1 of 3 show a `git commit`" in six  # review round 2, finding 4: `git status` is not a commit
    assert "unknown" in six and "never sees" not in six
    for rule in ("§3", "§10", "§7"):
        note = mc.hook_note(rule, rows)
        assert "not derivable" in note
        assert "nothing was registered" not in note and "after the warning" not in note
    assert "before the first cadence threshold" in mc.hook_note("§4", rows)



def test_import_window_bounds_the_replayed_prefix(tmp_path: Path):
    """Review round 2, finding 5: the replayed segment is bounded by the import window, not by
    text membership, so a fresh correction a day later survives even when the only turns before it
    were replayed and its text is in the source."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "import2", "cwd": "/synthetic", "source": "vscode"}),
        _ri_user("2026-10-01T10:00:01Z", "not true"),                 # replayed (in window, in source)
        _ri_assistant("2026-10-02T10:00:00Z", "New false claim"),     # a day later
        _codex("2026-10-02T10:00:01Z", "event_msg", {"type": "user_message", "message": "not true"}),
    ]
    p = tmp_path / "rollout-import-window.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    source = tmp_path / "claude.jsonl"
    source.write_text(json.dumps(_user("2026-09-01T00:00:00Z", ["not true"])) + "\n")
    mc.SCANNED.clear()
    mc.CODEX_IMPORTS["import2"] = (mc._epoch("2026-10-01T10:00:00Z"), str(source))
    try:
        cands = list(mc.iter_codex_jsonl(p))
    finally:
        mc.CODEX_IMPORTS.clear()
        mc._SOURCE_TURNS.clear()
    assert [(c["turn"], c["user_text"], c["agent_before"]) for c in cands] == [(2, "not true", "New false claim")]
    assert mc.SCANNED["codex-imported-claude-turns-skipped"] == 1
    # a source turn stamped outside the window is never treated as replayed
    assert not mc.is_replayed_import_turn("not true", "2026-10-02T10:00:01Z", (mc._epoch("2026-10-01T10:00:00Z"), str(source)))



def test_same_carrier_repeat_across_turn_boundary_is_a_new_turn(tmp_path: Path):
    """Review round 2, finding 6: two user_message records with the same text separated by a
    turn_aborted are two turns; only opposite carriers inside one turn pair up."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "carriers", "cwd": "/synthetic", "source": "vscode"}),
        _ri_assistant("2026-10-01T10:00:01Z", "First claim"),
        _codex("2026-10-01T10:00:02Z", "event_msg", {"type": "user_message", "message": "not true", "turn_id": "t1"}),
        _codex("2026-10-01T10:00:03Z", "event_msg", {"type": "turn_aborted", "reason": "interrupted"}),
        _codex("2026-10-01T10:00:04Z", "event_msg", {"type": "user_message", "message": "not true", "turn_id": "t2"}),
        _ri_user("2026-10-01T10:00:04.100Z", "not true"),            # the other carrier of t2
        _ri_assistant("2026-10-01T10:00:05Z", "Second claim"),
        _codex("2026-10-01T10:00:06Z", "event_msg", {"type": "user_message", "message": "wrong file", "turn_id": "t3"}),
    ]
    p = tmp_path / "rollout-carriers.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    cands = list(mc.iter_codex_jsonl(p))
    assert [(c["turn"], c["user_text"], c["interrupted"], c["agent_before"]) for c in cands] == [
        (1, "not true", False, "First claim"),
        (2, "not true", True, ""),
        (3, "wrong file", False, "Second claim"),
    ]



def test_text_mirror_injected_block_keeps_prior_context(tmp_path: Path):
    """Review round 2, finding 7: a rejected non-human block in a mirror must not erase the agent
    action that preceded it, nor count as a turn."""
    p = tmp_path / "demo__abcdefgh.txt"
    p.write_text("[assistant] Changed production code\n[user] Hook feedback: background notice\n[user] wrong file\n")
    cands = list(mc.iter_text_mirror(p, set()))
    assert [(c["turn"], c["user_text"], c["agent_before"]) for c in cands] == [(1, "wrong file", "Changed production code")]



def test_duplicate_answers_for_one_item_are_rejected(monkeypatch, tmp_path: Path, claude_transcript: Path):
    """Review round 2, finding 3: conflicting duplicate answers must not become an arbitrary result."""
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    target = cands[0]["cid"]
    answers = _valid_answers(cands) + [
        {"cid": target, "label": "genuine_agent_error", "rule": "§1", "severity": "wrong", "reason": "first"},
    ]
    monkeypatch.setattr(mc, "_call_judge_envelope", _envelope_for(answers))
    mc.run_judge(_judge_args(out_dir))
    rows = _judged_rows(out_dir)
    assert target not in {r["cid"] for r in rows} and len(rows) == len(cands) - 1
    failures = [json.loads(line) for line in (out_dir / "judge-failures.jsonl").read_text().splitlines()]
    assert [f["cid"] for f in failures] == [target] and "2 answers" in failures[0]["error"]



def test_floating_alias_is_resolved_and_rows_bound_to_the_pinned_id(monkeypatch, tmp_path: Path, claude_transcript: Path):
    """Review round 2, finding 2: rows are bound to the id the CLI resolves the alias to, so a row judged
    when `sonnet` meant one model is not reused after the alias moves."""
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    resolved = {"id": "claude-x-1"}
    calls = []

    def fake(prompt, model, timeout=600):
        calls.append((model, prompt[:20]))
        return {"result": json.dumps(_valid_answers(cands)), "modelUsage": {resolved["id"]: {}}}

    monkeypatch.setattr(mc, "_call_judge_envelope", fake)
    mc.run_judge(_judge_args(out_dir, "sonnet"))
    assert calls[0] == ("sonnet", "Reply with the singl")  # the resolving probe
    rows = _judged_rows(out_dir)
    assert rows and all(r["judge_model"] == "claude-x-1" for r in rows)
    assert mc.read_model_map(out_dir) == {"sonnet": "claude-x-1"}
    assert mc.report_model(out_dir, "sonnet") == "claude-x-1" and mc.report_model(out_dir, "claude-x-1") == "claude-x-1"
    n = len(calls)
    mc.run_judge(_judge_args(out_dir, "sonnet"))
    assert len(calls) == n + 1  # probe only; rows compatible
    resolved["id"] = "claude-x-2"  # the alias moved
    mc.run_judge(_judge_args(out_dir, "sonnet"))
    assert len(calls) > n + 2 and {r["judge_model"] for r in _judged_rows(out_dir)} == {"claude-x-1", "claude-x-2"}
    assert mc.read_model_map(out_dir) == {"sonnet": "claude-x-2"}
    with pytest.raises(SystemExit):
        mc.report_model(tmp_path / "empty", "sonnet")


def test_batch_answered_by_another_model_is_a_failure(monkeypatch, tmp_path: Path, claude_transcript: Path):
    out_dir = tmp_path / "out"
    cands = _write_candidates(out_dir, claude_transcript)
    monkeypatch.setattr(mc, "_call_judge_envelope",
                        lambda prompt, model, timeout=600: {"result": json.dumps(_valid_answers(cands)), "modelUsage": {"claude-other-9": {}}})
    mc.run_judge(_judge_args(out_dir, "claude-x-1"))
    assert _judged_rows(out_dir) == []
    failures = [json.loads(line) for line in (out_dir / "judge-failures.jsonl").read_text().splitlines()]
    assert failures and all("claude-other-9" in f["error"] for f in failures)



def test_dry_run_calls_no_model_and_writes_nothing(monkeypatch, tmp_path: Path, claude_transcript: Path, capsys):
    """Review round 3, finding 1: a dry run must neither invoke a model (not even to resolve an alias)
    nor change judge-models.json or the prompt artifact."""
    import argparse
    out_dir = tmp_path / "out"
    _write_candidates(out_dir, claude_transcript)
    calls = []
    monkeypatch.setattr(mc, "_call_judge_envelope", lambda prompt, model, timeout=600: calls.append(model) or {"result": "[]", "modelUsage": {"claude-x-1": {}}})
    before = sorted(p.name for p in out_dir.iterdir())
    mc.run_judge(argparse.Namespace(out_dir=str(out_dir), model="sonnet", batch=12, workers=1, limit=0, dry_run=True))
    assert calls == [] and sorted(p.name for p in out_dir.iterdir()) == before
    assert "has not been resolved yet" in capsys.readouterr().err
    # with a recorded resolution the dry run reports compatibility against that id, still without a call
    (out_dir / "judge-models.json").write_text(json.dumps({"sonnet": {"resolved": "claude-x-1", "resolved_at": "2026-10-12T00:00:00Z"}}))
    mc.run_judge(argparse.Namespace(out_dir=str(out_dir), model="sonnet", batch=12, workers=1, limit=0, dry_run=True))
    assert calls == [] and "compatible with model=claude-x-1" in capsys.readouterr().err
    assert not (out_dir / f"judge-prompt-{mc.JUDGE_PROMPT_SHA256[:8]}.md").exists()



def test_fresh_repeat_inside_import_window_survives(tmp_path: Path):
    """Review round 3, finding 2: the source holds one 'not true'; the replay consumes it, so a fresh
    'not true' typed 61 seconds after the import (inside the window) is Codex's own."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "early", "cwd": "/synthetic", "source": "vscode"}),
        _ri_user("2026-10-01T10:00:01Z", "not true"),                      # replayed
        _ri_assistant("2026-10-01T10:00:02Z", "Imported assistant reply"),
        _codex("2026-10-01T10:01:00Z", "event_msg", {"type": "task_started", "turn_id": "fresh"}),
        _codex("2026-10-01T10:01:01Z", "event_msg", {"type": "user_message", "message": "not true", "turn_id": "fresh"}),
        _ri_user("2026-10-01T10:01:01.100Z", "not true"),
    ]
    p = tmp_path / "rollout-early.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    source = tmp_path / "claude.jsonl"
    source.write_text(json.dumps(_user("2026-09-01T00:00:00Z", ["not true"])) + "\n")
    mc.SCANNED.clear()
    mc.CODEX_IMPORTS["early"] = (mc._epoch("2026-10-01T10:00:00Z"), str(source))
    try:
        cands = list(mc.iter_codex_jsonl(p))
    finally:
        mc.CODEX_IMPORTS.clear()
        mc._SOURCE_TURNS.clear()
    assert [(c["turn"], c["user_text"], c["agent_before"], c["event_uuid"]) for c in cands] == [(2, "not true", "Imported assistant reply", "fresh")]
    assert mc.SCANNED["codex-imported-claude-turns-skipped"] == 1
    # a source with two occurrences replays two, not three
    source.write_text("".join(json.dumps(_user(f"2026-09-01T00:0{i}:00Z", ["not true"])) + "\n" for i in range(2)))
    remaining = __import__("collections").Counter(mc.source_turn_keys(str(source)))
    imp = (mc._epoch("2026-10-01T10:00:00Z"), str(source))
    assert [mc.is_replayed_import_turn("not true", "2026-10-01T10:00:01Z", imp, remaining) for _ in range(3)] == [True, True, False]
    mc._SOURCE_TURNS.clear()



def test_carrier_pair_is_consumed_once(tmp_path: Path):
    """Review round 3, finding 3: response_item + its event_msg pair up once; a third record with the
    same text and no agent activity in between is a new turn with its own turn id."""
    events = [
        _codex("2026-10-01T10:00:00Z", "session_meta", {"id": "triple", "cwd": "/synthetic", "source": "vscode"}),
        _ri_assistant("2026-10-01T10:00:01Z", "False claim"),
        _ri_user("2026-10-01T10:00:02Z", "not true"),
        _codex("2026-10-01T10:00:02.100Z", "event_msg", {"type": "user_message", "message": "not true", "turn_id": "t1"}),
        _codex("2026-10-01T10:00:03Z", "event_msg", {"type": "user_message", "message": "not true", "turn_id": "t2"}),
    ]
    p = tmp_path / "rollout-triple.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    mc.SCANNED.clear()
    cands = list(mc.iter_codex_jsonl(p))
    assert [(c["turn"], c["agent_before"], c["event_uuid"]) for c in cands] == [(1, "False claim", None), (2, "", "t2")]
    assert mc.SCANNED["codex-jsonl"] == 2


def _ev(i: str, label: str, rule: str | None = None) -> dict:
    return {"id": i, "label": label, "rule_id": rule}


def test_split_is_deterministic_stratified_and_fixture_only():
    events = [_ev(f"e{n:02}", lab) for n, lab in enumerate(["genuine_agent_error"] * 5 + ["not_a_correction"] * 4)]
    split = mc.split_fixture(events)
    assert split == mc.split_fixture(list(reversed(events)))  # input order does not matter
    assert set(split) == {e["id"] for e in events}
    for lab, n in (("genuine_agent_error", 5), ("not_a_correction", 4)):
        dev = sum(1 for e in events if e["label"] == lab and split[e["id"]] == "dev")
        assert dev == (n + 1) // 2  # alternating within a label


@pytest.mark.skipif(
    not mc.FIXTURE.exists(),
    reason="evals/fixtures/corrections.json is not published (redacted excerpts of private transcripts)",
)
def test_recorded_split_matches_the_fixture():
    """The committed split file is what split_fixture produces from the committed fixture."""
    fixture = json.loads(mc.FIXTURE.read_text(encoding="utf-8"))
    assert mc.read_split(mc.JUDGE_SPLIT) == mc.split_fixture(fixture["events"])


def test_read_split_absent_file_is_empty(tmp_path: Path):
    assert mc.read_split(tmp_path / "nope.json") == {}


@pytest.mark.parametrize("body", [
    "not json",
    "[]",
    json.dumps({"dev": ["e01"]}),                               # no heldout half
    json.dumps({"dev": ["e01"], "heldout": []}),                # empty half
    json.dumps({"dev": ["e01"], "heldout": "e02"}),             # not a list
    json.dumps({"dev": ["e01", 2], "heldout": ["e02"]}),        # non-string id
    json.dumps({"dev": ["e01"], "heldout": ["e01"]}),           # id in both halves
    json.dumps({"dev": ["e01", "e01"], "heldout": ["e02"]}),    # id listed twice
])
def test_read_split_malformed_file_raises(tmp_path: Path, body: str):
    """A present but broken split must not read as 'no split': that would score against neither half."""
    path = tmp_path / "split.json"
    path.write_text(body)
    with pytest.raises(ValueError, match="split file"):
        mc.read_split(path)


def test_fixture_agreement_counts():
    found = {
        "a": {"event": _ev("a", "genuine_agent_error", "state-claim"), "candidate": {"cid": "c1"}},
        "b": {"event": _ev("b", "genuine_agent_error", "unknown"), "candidate": {"cid": "c2"}},
        "c": {"event": _ev("c", "not_a_correction"), "candidate": {"cid": "c3"}},
        "d": {"event": _ev("d", "genuine_agent_error", "§6"), "candidate": {"cid": "c4"}},
        "e": {"event": _ev("e", "ambiguity"), "candidate": {"cid": "c5"}},
    }
    judged = {
        "c1": {"judge_label": "genuine_agent_error", "judge_rule": "§2"},
        "c2": {"judge_label": "genuine_agent_error", "judge_rule": "none"},  # none agrees with unknown
        "c3": {"judge_label": "genuine_agent_error", "judge_rule": "none"},  # false positive
        "c4": {"judge_label": "user_changed_mind", "judge_rule": None},      # false negative
    }                                                                         # c5 unjudged
    a = mc.fixture_agreement(found, judged)
    assert (a["n"], a["agree"], a["tp"], a["fp"], a["fn"], a["rule_agree"]) == (5, 2, 2, 1, 1, 1)
    assert a["confusion"][("ambiguity", "unjudged")] == 1
    assert "2/5 = 0.40" in mc.agreement_line("all", a)


def test_compatible_judgements_last_compatible_row_wins():
    """Of several rows for one candidate, the latest one made with this model, prompt and input is used;
    a later row made with another model, prompt or input never shadows it."""
    cand = {"cid": "c1", "runtime": "claude", "corrector": "human", "source": "claude-jsonl", "markers": ["fel"],
            "interrupted": False, "agent_before": "did x", "user_text": "fel"}
    good = mc.item_sha256(cand)

    def row(label: str, *, model: str = "m1", prompt: str = mc.JUDGE_PROMPT_SHA256, inp: str = good) -> dict:
        return {"cid": "c1", "judge_label": label, "judge_model": model, "judge_prompt_sha256": prompt, "judge_input_sha256": inp}
    rows = [
        row("ambiguity"),                       # compatible, older
        row("not_a_correction"),                # compatible, newer: this one
        row("tooling_fault", model="m2"),       # later, other model
        row("tooling_fault", prompt="0" * 64),  # later, other prompt
        row("tooling_fault", inp="1" * 64),     # later, other input
    ]
    picked = mc.compatible_judgements({"c1": rows}, [cand], "m1")
    assert picked["c1"]["judge_label"] == "not_a_correction"
    assert mc.compatible_judgements({"c1": rows}, [cand], "m2")["c1"]["judge_label"] == "tooling_fault"
    assert mc.compatible_judgements({"c1": rows[2:]}, [cand], "m1") == {}  # nothing compatible left


def test_judgements_by_prompt_keeps_only_unchanged_inputs(tmp_path: Path):
    cand = {"cid": "c1", "runtime": "claude", "corrector": "human", "source": "claude-jsonl", "markers": ["fel"],
            "interrupted": False, "agent_before": "did x", "user_text": "fel"}
    good = mc.item_sha256(cand)
    a, b = "a" * 64, "b" * 64
    rows = [
        {"cid": "c1", "judge_prompt_sha256": a, "judge_model": "m1", "judge_input_sha256": good, "judge_label": "ambiguity"},
        {"cid": "c1", "judge_prompt_sha256": b, "judge_model": "m1", "judge_input_sha256": "0" * 64, "judge_label": "ambiguity"},  # stale input
        {"cid": "c1", "judge_prompt_sha256": a, "judge_model": "m1", "judge_input_sha256": good, "judge_label": "not_a_correction"},
        {"cid": "c1", "judge_prompt_sha256": a, "judge_model": "m2", "judge_input_sha256": good, "judge_label": "tooling_fault"},
        {"cid": "gone", "judge_prompt_sha256": a, "judge_model": "m1", "judge_input_sha256": good, "judge_label": "ambiguity"},
    ]
    path = tmp_path / "judged.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    out = mc.judgements_by_prompt(path, [cand])
    # the same prompt under another model is another judge, so it gets its own key
    assert set(out) == {(a, "m1"), (a, "m2")}
    assert out[(a, "m1")]["c1"]["judge_label"] == "not_a_correction"  # last row wins
    assert out[(a, "m2")]["c1"]["judge_label"] == "tooling_fault"


# --- tools/tune_judge.py -----------------------------------------------------------

from evals.tools import tune_judge  # noqa: E402


@pytest.mark.skipif(
    not mc.FIXTURE.exists(),
    reason="evals/fixtures/corrections.json is not published (redacted excerpts of private transcripts)",
)
def test_tune_judge_split_round_trip(tmp_path: Path, capsys):
    """`split` writes a file that read_split reads back as exactly split_fixture(fixture)."""
    out = tmp_path / "split.json"
    assert tune_judge.main(["split", "--fixture", str(mc.FIXTURE), "--split", str(out)]) == 0
    fixture = json.loads(mc.FIXTURE.read_text(encoding="utf-8"))
    assert mc.read_split(out) == mc.split_fixture(fixture["events"])
    assert out.read_text() == mc.JUDGE_SPLIT.read_text()  # same bytes as the committed split
    assert "dev 31, heldout 27" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--runs", "--batch"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_tune_judge_rejects_non_positive_counts(flag: str, value: str):
    with pytest.raises(SystemExit) as exc:
        tune_judge.main(["eval", "--half", "dev", flag, value])
    assert exc.value.code == 2  # argparse usage error, before any model call


def test_tune_judge_heldout_needs_confirm_final(tmp_path: Path, monkeypatch):
    def no_call(*_a, **_k):
        raise AssertionError("no model call may happen before the confirmation check")
    monkeypatch.setattr(tune_judge.mc, "resolve_model", no_call)
    with pytest.raises(SystemExit, match="--confirm-final"):
        tune_judge.main(["eval", "--half", "heldout", "--evidence-dir", str(tmp_path)])
    assert not (tmp_path / tune_judge.HELDOUT_LOG).exists()


def _tiny_audit(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A two-event fixture, its split and matching candidates (one per half)."""
    events = [{"id": i, "label": "genuine_agent_error", "rule_id": "state-claim", "user_turn_sha256": f"h{i}",
               "pointer": {"session": "s", "ts": f"2026-10-01T00:00:0{n}Z", "turn": n}} for n, i in enumerate(["e1", "e2"])]
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"events": events}))
    split = tmp_path / "split.json"
    split.write_text(json.dumps({"dev": ["e1"], "heldout": ["e2"]}))
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    cands = [{"cid": f"c{i}", "session_id": "s", "ts": e["pointer"]["ts"], "turn": e["pointer"]["turn"], "source": "claude-jsonl",
              "user_sha256_500": f"x{i}", "user_sha256_600": f"y{i}"} for i, e in enumerate(events, 1)]
    (evidence / "candidates.jsonl").write_text("".join(json.dumps(c) + "\n" for c in cands))
    return fixture, split, evidence


def test_tune_judge_heldout_run_is_logged(tmp_path: Path, monkeypatch, capsys):
    fixture, split, evidence = _tiny_audit(tmp_path)
    monkeypatch.setattr(tune_judge.mc, "resolve_model", lambda requested: "claude-x-1")
    calls: list[list[str]] = []

    def fake_batch(batch, model, requested):
        calls.append([c["cid"] for c in batch])
        return [{"cid": c["cid"], "judge_label": "genuine_agent_error", "judge_rule": "state-claim"} for c in batch], []
    monkeypatch.setattr(tune_judge.mc, "judge_batch", fake_batch)
    argv = ["eval", "--half", "heldout", "--confirm-final", "--runs", "2", "--fixture", str(fixture), "--split", str(split),
            "--evidence-dir", str(evidence), "--out-dir", str(tmp_path / "out")]
    assert tune_judge.main(argv) == 0
    assert calls == [["c2"], ["c2"]]  # only the held-out row, once per run
    log = [json.loads(line) for line in (evidence / tune_judge.HELDOUT_LOG).read_text().splitlines()]
    assert [(r["run"], r["of_runs"], r["agree"], r["n"], r["rule_agree"]) for r in log] == [(1, 2, 1, 1, 1), (2, 2, 1, 1, 1)]
    assert {r["prompt_sha256"] for r in log} == {tune_judge.mc.JUDGE_PROMPT_SHA256}
    assert {r["model"] for r in log} == {"claude-x-1"}
    # a second evaluation of the same prompt is told about the first before it starts
    assert tune_judge.main(argv) == 0
    assert "earlier held-out run of this prompt" in capsys.readouterr().err
    assert len((evidence / tune_judge.HELDOUT_LOG).read_text().splitlines()) == 4


def test_tune_judge_heldout_score_is_logged_before_it_is_shown(tmp_path: Path, monkeypatch):
    """A held-out score must never reach the screen without its log entry: fail the print, keep the entry."""
    fixture, split, evidence = _tiny_audit(tmp_path)
    monkeypatch.setattr(tune_judge.mc, "resolve_model", lambda requested: "claude-x-1")
    monkeypatch.setattr(tune_judge.mc, "judge_batch", lambda batch, m, r: ([{"cid": c["cid"], "judge_label": "genuine_agent_error",
                                                                              "judge_rule": "state-claim"} for c in batch], []))
    log = evidence / tune_judge.HELDOUT_LOG
    seen: list[int] = []

    def agreement_line(name, a):
        # by the time the score is formatted for display, its entry must already be on disk
        seen.append(len(log.read_text().splitlines()) if log.exists() else 0)
        raise RuntimeError("display failed")
    monkeypatch.setattr(tune_judge.mc, "agreement_line", agreement_line)
    with pytest.raises(RuntimeError, match="display failed"):
        tune_judge.main(["eval", "--half", "heldout", "--confirm-final", "--fixture", str(fixture), "--split", str(split),
                         "--evidence-dir", str(evidence), "--out-dir", str(tmp_path / "out")])
    assert seen == [1]
    assert json.loads(log.read_text())["agree"] == 1


def test_heldout_history_skips_lines_that_are_not_objects(tmp_path: Path):
    sha = "a" * 64
    log = tmp_path / tune_judge.HELDOUT_LOG
    lines = ["not json", json.dumps([1, 2]), json.dumps(7), json.dumps("text"), json.dumps(None),
             json.dumps({"prompt_sha256": "b" * 64, "agree": 1}), json.dumps({"prompt_sha256": sha, "agree": 2})]
    log.write_text("\n".join(lines) + "\n")
    assert tune_judge.heldout_history(log, sha) == [{"prompt_sha256": sha, "agree": 2}]
    assert tune_judge.heldout_history(tmp_path / "absent.jsonl", sha) == []


def test_tune_judge_dev_run_writes_no_heldout_log(tmp_path: Path, monkeypatch):
    fixture, split, evidence = _tiny_audit(tmp_path)
    monkeypatch.setattr(tune_judge.mc, "resolve_model", lambda requested: "claude-x-1")
    monkeypatch.setattr(tune_judge.mc, "judge_batch", lambda batch, m, r: ([{"cid": c["cid"], "judge_label": "ambiguity",
                                                                              "judge_rule": None} for c in batch], []))
    assert tune_judge.main(["eval", "--half", "dev", "--fixture", str(fixture), "--split", str(split),
                            "--evidence-dir", str(evidence), "--out-dir", str(tmp_path / "out")]) == 0
    assert not (evidence / tune_judge.HELDOUT_LOG).exists()
