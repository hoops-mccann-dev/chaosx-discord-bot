"""The feedback/learning loop: written feedback, weekly gaps, issue follow-up."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from chaosx_bot import engagement, feedback_loop, help_center
from chaosx_bot.routine_posts import FEEDBACK_GAPS, ISSUE_FOLLOWUP, ROUTINE_POSTS, plan_due_posts
from chaosx_bot.storage import AUTOMATION_DESCRIPTIONS, DEFAULT_AUTOMATIONS

OWNER = 789502982122373150
BOT = 1526134739122262077
HELP = 1576569379028598914


def _iso(delta_minutes: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=delta_minutes)).isoformat(timespec="seconds")


# --- (A) detection -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, kind",
    [
        ("that's wrong, the Mod Setup installs the MCP servers for you", "correction"),
        ("no, it's actually under Update → Repair", "correction"),
        ("You are absolutely wrong here.", "correction"),
        ("this answer is outdated, Live Tools 2.0 changed that", "correction"),
        ("that didn't help at all", "complaint"),
        ("way too long, I asked a yes/no question", "complaint"),
        ("ChaosX you should link the README when people ask about setup", "request"),
        ("don't do that again", "request"),
        ("from now on keep answers short", "request"),
        ("good bot, that worked", "praise"),
    ],
)
def test_detects_written_feedback(text, kind):
    found = feedback_loop.detect_feedback(text, addressed=True)
    assert found is not None and found.kind == kind and not found.ambiguous


@pytest.mark.parametrize(
    "text",
    ["thanks", "ok", "lol", "how do I install the agent tools?", "which provider should I pick for Codex?", ""],
)
def test_ordinary_messages_are_not_feedback(text):
    assert feedback_loop.detect_feedback(text, addressed=True) is None


def test_unaddressed_messages_are_never_feedback():
    assert feedback_loop.detect_feedback("that's wrong", addressed=False) is None


def test_questions_and_weak_signals_are_ambiguous():
    assert feedback_loop.detect_feedback("is that wrong?", addressed=True).ambiguous
    weak = feedback_loop.detect_feedback("no, the other one", addressed=True)
    assert weak is not None and weak.ambiguous
    owner_task = "post this in #updates and don't mention anyone " + "with the release notes " * 20
    assert feedback_loop.detect_feedback(owner_task, addressed=True, is_owner=True).ambiguous


def test_model_check_parsing():
    assert feedback_loop.parse_model_check('{"feedback": true, "kind": "correction"}') == (True, "correction")
    assert feedback_loop.parse_model_check('{"feedback": false, "kind": "correction"}') == (False, "")
    assert feedback_loop.parse_model_check("garbage") == (False, "")
    assert feedback_loop.parse_model_check('{"feedback": true, "kind": "banana"}') == (False, "")


def test_record_written_feedback_stores_once(tmp_path):
    db = tmp_path / "x.db"
    first = feedback_loop.record_written_feedback(db, user_id=1, kind="correction", text="that's wrong", message_id=55)
    again = feedback_loop.record_written_feedback(db, user_id=1, kind="correction", text="that's wrong", message_id=55)
    assert first and again == 0
    with pytest.raises(ValueError):
        feedback_loop.record_written_feedback(db, user_id=1, kind="nonsense", text="x")


# --- backfill ------------------------------------------------------------------------------------------------------


def _history_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '', first_seen_at TEXT,
            last_seen_at TEXT NOT NULL, is_bot INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
        CREATE TABLE message_archive (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL, author_name TEXT NOT NULL, content TEXT NOT NULL,
            created_at TEXT NOT NULL, visibility TEXT NOT NULL DEFAULT 'public');
        CREATE TABLE message_ask_memory (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            mode TEXT NOT NULL, actor_id INTEGER NOT NULL, guild_id INTEGER, channel_id INTEGER,
            source_message_id INTEGER, bot_message_id INTEGER NOT NULL UNIQUE, parent_bot_message_id INTEGER,
            prompt_hash TEXT NOT NULL, status TEXT NOT NULL, request TEXT NOT NULL, output_excerpt TEXT NOT NULL);
        """
    )
    conn.execute("INSERT INTO users VALUES (?, 'ChaosX', '', '', 1, '')", (BOT,))
    conn.execute("INSERT INTO users VALUES (7, 'Holly', '', '', 0, '')")
    rows = [
        # message_id, channel, author, content, minutes
        (100, HELP, 7, "how do I switch providers in Mod Setup?", -60),
        (101, HELP, BOT, "Open Update and pick Repair.", -59),
        (102, HELP, 7, "that's wrong, Repair does not exist in 2.1", -58),  # follows the bot: correction
        (103, 5, 8, f"<@{BOT}> you should answer shorter", -50),  # mention: request
        (104, 5, 8, "random chat about tanks", -49),
        (105, 5, BOT, "Tanks are fun.", -48),
        (106, 5, 9, "you should try the new tank designer", -47),  # follows bot but a request: ignored
        (107, 5, 9, "<@42> that's wrong mate", -46),  # aimed at another member: ignored
    ]
    for mid, channel, author, content, minutes in rows:
        conn.execute(
            "INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (mid, channel, author, f"u{author}", content, _iso(minutes)),
        )
    conn.execute(
        "INSERT INTO message_ask_memory (created_at, mode, actor_id, channel_id, source_message_id, bot_message_id, "
        "parent_bot_message_id, prompt_hash, status, request, output_excerpt) VALUES (?, 'public', 7, ?, 100, 101, NULL, "
        "'h', 'ok', 'how do I switch providers in Mod Setup?', 'Open Update and pick Repair.')",
        (_iso(-59), HELP),
    )
    conn.execute(
        "INSERT INTO message_ask_memory (created_at, mode, actor_id, channel_id, source_message_id, bot_message_id, "
        "parent_bot_message_id, prompt_hash, status, request, output_excerpt) VALUES (?, 'public', 7, ?, 110, 111, 101, "
        "'h', 'ok', 'useless answer, read the question', 'Sorry.')",
        (_iso(-40), HELP),
    )
    conn.commit()
    conn.close()


def test_backfill_finds_addressed_feedback_and_writes_through_storage(tmp_path):
    db = tmp_path / "hist.db"
    _history_db(db)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    candidates = feedback_loop.backfill_candidates(conn, owner_id=OWNER)
    conn.close()
    found = {c.message_id: c.detection.kind for c in candidates if c.detection and not c.detection.ambiguous}
    assert found == {102: "correction", 103: "request", 110: "complaint"}
    counts = feedback_loop.backfill_counts(candidates, owner_id=OWNER)
    assert counts["feedback"] == 3 and counts["by_kind"]["correction"] == 1
    reply = next(c for c in candidates if c.message_id == 110)
    assert reply.parent_bot_message_id == 101 and reply.bot_answer_excerpt.startswith("Open Update")
    assert feedback_loop.write_backfill(db, candidates, owner_id=OWNER) == 3
    assert feedback_loop.write_backfill(db, candidates, owner_id=OWNER) == 0  # idempotent
    rows = sqlite3.connect(db).execute("SELECT source, kind FROM bot_feedback ORDER BY message_id").fetchall()
    assert rows == [("backfill", "correction"), ("backfill", "request"), ("backfill", "complaint")]


# --- (E) issues -----------------------------------------------------------------------------------------------------


def test_record_issue_parses_gh_output(tmp_path):
    db = tmp_path / "i.db"
    assert feedback_loop.record_issue(
        db, url_text="https://github.com/klimPaskov/HOI4-Mod-Setup/issues/12\n", title="[Bug] Repair hangs",
        project_key="mod-setup", reporter_id=7, channel_id=HELP, source="manual",
    )
    assert feedback_loop.record_issue(db, url_text="gh failed", title="x", project_key="x", reporter_id=7,
                                      channel_id=None, source="auto") == 0
    rows = feedback_loop.issues_to_check(db)
    assert len(rows) == 1 and rows[0]["repo"] == "klimPaskov/HOI4-Mod-Setup" and rows[0]["number"] == 12
    assert feedback_loop.fixed_dm_text(title="[Bug] Repair hangs", project_name="HOI4 Agentic Setup", url="U") == (
        'The problem you reported, "Repair hangs" for HOI4 Agentic Setup, was closed as fixed: U. If it still happens with the newest version, say so in #help-center.'
    )


def test_issue_followup_dms_once_and_never_posts(tmp_path):
    db = tmp_path / "i.db"
    for number, reporter in ((1, 7), (2, 8), (3, 9), (4, 10), (5, 11)):
        feedback_loop.record_issue(
            db, url_text=f"https://github.com/klimPaskov/HOI4-Live-Tools/issues/{number}", title=f"[Bug] Issue {number}",
            project_key="live-tools", reporter_id=reporter, channel_id=HELP, source="auto",
        )
    states = {
        1: {"state": "CLOSED", "state_reason": "COMPLETED", "closed_at": "2026-11-29T00:00:00Z"},
        2: {"state": "CLOSED", "state_reason": "NOT_PLANNED", "closed_at": ""},
        3: {"state": "OPEN", "state_reason": "", "closed_at": ""},
        4: {"state": "CLOSED", "state_reason": "COMPLETED", "closed_at": ""},
        5: None,
    }
    sent: list[tuple[int, str]] = []

    async def fetch(repo, number):
        return states[number]

    async def send(user_id, text):
        sent.append((user_id, text))
        return "closed" if user_id == 10 else "sent"

    summary = asyncio.run(feedback_loop.run_issue_followup(db, fetch_state=fetch, send_dm=send))
    assert summary.fixed == 2 and summary.dm_sent == 1 and summary.dm_closed == 1
    assert summary.closed_other == 1 and summary.errors == 1
    assert sent[0] == (7, 'The problem you reported, "Issue 1" for HOI4 Live Tools (MCP), was closed as fixed: https://github.com/klimPaskov/HOI4-Live-Tools/issues/1. If it still happens with the newest version, say so in #help-center.')
    sent.clear()
    summary = asyncio.run(feedback_loop.run_issue_followup(db, fetch_state=fetch, send_dm=send))
    assert sent == [] and summary.checked == 2  # only the still-open issue and the failed lookup are re-checked


# --- (D) weekly gaps + (B) report -----------------------------------------------------------------------------------


def _gaps_db(path):
    _history_db(path)
    engagement.record_feedback(path, user_id=7, rating="down", message_id=101,
                               question="how do I switch providers in Mod Setup?", answer="Repair", comment="no Repair button")
    engagement.record_feedback(path, user_id=8, rating="up", message_id=999, question="what is chaos?", answer="x")
    feedback_loop.record_written_feedback(path, user_id=7, kind="correction", text="that's wrong, it's in Settings",
                                          message_id=102, bot_answer_excerpt="Open Update and pick Repair.")
    feedback_loop.record_written_feedback(path, user_id=OWNER, kind="request", text="don't answer jokes in help center",
                                          message_id=500, from_owner=True)


def test_gaps_post_is_silent_without_news(tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    conn = sqlite3.connect(db)
    facts = feedback_loop.collect_gaps(conn, since_iso=_iso(-7 * 24 * 60), owner_id=OWNER)
    assert feedback_loop.gaps_post_text(facts) == ""


def test_gaps_post_lists_dislikes_corrections_and_docs(tmp_path):
    db = tmp_path / "g.db"
    _gaps_db(db)
    conn = sqlite3.connect(db)
    facts = feedback_loop.collect_gaps(conn, since_iso=_iso(-7 * 24 * 60), owner_id=OWNER, help_channel_ids=[HELP])
    text = feedback_loop.gaps_post_text(facts)
    assert "👎 answers (1)" in text and "switch providers" in text and "no Repair button" in text
    assert "Written corrections (1)" in text and "Holly" in text
    assert "HOI4 Agentic Setup README" in text
    assert "<@" not in text and len(text) < 1800


def test_unanswered_questions_skip_answered_and_link_only(tmp_path):
    db = tmp_path / "u.db"
    _history_db(db)
    conn = sqlite3.connect(db)
    for mid, author, content, minutes in (
        (200, 12, "why does Live Tools fail to launch hoi4 in debug mode?", -30),
        (201, 13, "https://cdn.discordapp.com/attachments/1/2/x.gif", -29),
        (202, 14, "where do I put my portrait LoRA files?", -20),
        (203, OWNER, "In ComfyUI/models/loras, then restart ComfyUI", -18),
    ):
        conn.execute(
            "INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at) "
            "VALUES (?, ?, ?, 'x', ?, ?)",
            (mid, HELP, author, content, _iso(minutes)),
        )
    conn.commit()
    rows = feedback_loop.unanswered_questions(conn, since_iso=_iso(-45), channel_ids=[HELP], owner_id=OWNER)
    assert [r["message_id"] for r in rows] == [200]


def test_report_lists_everything_and_marks_reviewed(tmp_path):
    db = tmp_path / "r.db"
    _gaps_db(db)
    conn = sqlite3.connect(db)
    report, covered = feedback_loop.build_report(conn, since_iso=_iso(-24 * 60), owner_id=OWNER, help_channel_ids=[HELP])
    assert report.startswith("# ChaosX feedback report")
    owner_part = report.split("## Owner instructions")[1].split("##")[0]
    assert "don't answer jokes in help center" in owner_part
    assert "no Repair button" in report and "that's wrong, it's in Settings" in report
    assert len(covered["answer_feedback"]) == 2 and len(covered["bot_feedback"]) == 2
    done = feedback_loop.mark_reviewed(conn, covered)
    assert done == {"answer_feedback": 2, "bot_feedback": 2}
    report2, covered2 = feedback_loop.build_report(conn, since_iso=_iso(-24 * 60), owner_id=OWNER, help_channel_ids=[HELP])
    assert covered2 == {"answer_feedback": [], "bot_feedback": []}
    assert "_None unreviewed._" in report2


def test_cluster_questions_needs_two_members():
    items = [
        {"text": "how do I install the agent tools mcp server", "user_id": 1},
        {"text": "install agent tools mcp server how?", "user_id": 2},
        {"text": "how do I install the agent tools mcp server", "user_id": 1},
        {"text": "what is the chaos meter", "user_id": 3},
    ]
    groups = feedback_loop.cluster_questions(items)
    assert len(groups) == 1 and groups[0]["count"] == 3 and groups[0]["users"] == 2


# --- registration -----------------------------------------------------------------------------------------------


def test_routines_are_registered_and_enabled_by_default():
    names = [spec.name for spec in ROUTINE_POSTS]
    assert FEEDBACK_GAPS.name in names and ISSUE_FOLLOWUP.name in names
    for name in (FEEDBACK_GAPS.name, ISSUE_FOLLOWUP.name):
        assert DEFAULT_AUTOMATIONS[name] == 1 and AUTOMATION_DESCRIPTIONS[name]
    now = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)  # Sunday after the 17:00 slot
    due = plan_due_posts([FEEDBACK_GAPS, ISSUE_FOLLOWUP], now=now, states={}, enabled={FEEDBACK_GAPS.name: True, ISSUE_FOLLOWUP.name: True})
    assert [spec.name for spec in due] == [FEEDBACK_GAPS.name, ISSUE_FOLLOWUP.name]
    recent = {ISSUE_FOLLOWUP.name: {"checked_at": (now - timedelta(hours=1)).isoformat()},
              FEEDBACK_GAPS.name: {"period_key": "2026-W48"}}
    assert plan_due_posts([FEEDBACK_GAPS, ISSUE_FOLLOWUP], now=now, states=recent,
                          enabled={FEEDBACK_GAPS.name: True, ISSUE_FOLLOWUP.name: True}) == []
