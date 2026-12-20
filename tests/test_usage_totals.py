"""Daily usage totals (improvement loop contract, ChaosX paragraph; D-397).

The test feeds member names, Discord ids and message text through the whole path (counting, the daily records, the
outbox, a fake store) and proves none of it leaves: not in a record, not in the outbox, not in what is posted.
"""

from __future__ import annotations

import json
from pathlib import Path

from chaosx_bot import usage_totals
from chaosx_bot.vendor import usage_record

MEMBER_ID = 412345678901234567
OTHER_ID = 498765432109876543
NAME = "Hollyhock_the_Great"
SECRET = "my secret submod Hollyland with tag HLY and event hollyland.7"


def _totals(tmp_path: Path, enabled: bool = True) -> usage_totals.UsageTotals:
    return usage_totals.UsageTotals(tmp_path / "bot.db", home=tmp_path / "home", enabled=enabled,
        client_version="0.1.0", model="gpt-5.6-luna")


class FakeStore:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    def __call__(self, method: str, url: str, body: bytes):
        self.bodies.append(body)
        return 200, {"accepted": len(json.loads(body)), "refused": []}


def _everything_that_leaves(tmp_path: Path, store: FakeStore) -> str:
    home = tmp_path / "home" / "usage-data"
    files = "".join(p.read_text(encoding="utf-8") for p in home.glob("*.jsonl")) if home.is_dir() else ""
    return files + b"".join(store.bodies).decode("utf-8")


def test_member_text_names_and_ids_never_leave(tmp_path: Path):
    totals = _totals(tmp_path)
    totals.note_question(MEMBER_ID, f"{NAME} here (<@{MEMBER_ID}>): why does my focus tree crash? {SECRET}",
        answer=f"Hi {NAME}, the crash comes from {SECRET}.")
    totals.note_question(OTHER_ID, f"How do I install the tools? I am {NAME}", answer="Run the setup.")
    totals.note_question(OTHER_ID, "is there a tool that draws rivers from a picture?", answer="I'm not sure.")
    totals.note_question(MEMBER_ID, "tell me something rude", refused=True)
    totals.note_question(OTHER_ID, "what does event 42 do", ok=False, timed_out=True)

    db_text = (tmp_path / "bot.db").read_bytes().decode("latin-1") + "".join(
        p.read_bytes().decode("latin-1") for p in tmp_path.glob("bot.db-*"))
    for leaked in (NAME, "Hollyland", "hollyland", str(MEMBER_ID), str(OTHER_ID), "rivers", "rude"):
        assert leaked not in db_text  # not even stored locally

    store = FakeStore()
    result = totals.flush(today="2999-01-01", sender=lambda home: usage_record.send(home, endpoint="https://store.invalid/v1/records", http=store))
    assert result["days"] == 1 and result["invalid"] == 0 and result["emitted"] >= 4
    sent = [r for body in store.bodies for r in json.loads(body)]
    assert sent and all(not usage_record.validate(r) for r in sent)
    leaving = _everything_that_leaves(tmp_path, store)
    for leaked in (NAME, "Hollyland", "hollyland", "HLY", str(MEMBER_ID), str(OTHER_ID), "rivers", "rude", "secret"):
        assert leaked not in leaving
    assert all("note" not in r for r in sent)
    by_key = {(r["task_category"], r["outcome"]): r for r in sent}
    assert by_key[("crash_debug", "worked")]["counts"] == {"turns": 1}
    assert by_key[("install_setup", "worked")]["client"] == "chaosx"
    failed = [r for r in sent if r["outcome"] == "failed"]
    assert any(r.get("missing_capability") for r in failed)  # the rivers question: no tool does it
    assert any({"tool": "chaosx.ask", "code": "timeout"} in r.get("faults", []) for r in failed)
    assert by_key[("other", "refused")]["counts"] == {"turns": 1}
    assert {r["install_id"] for r in sent} == {usage_record.install_id(tmp_path / "home")}  # one id per bot
    assert {r["model_family"] for r in sent} == {"gpt"}
    assert totals.flush(today="2999-01-01", sender=lambda home: {})["days"] == 0  # a day is sent once


def test_opt_out_removes_unsent_questions_and_future_ones(tmp_path: Path):
    totals = _totals(tmp_path)
    totals.note_question(MEMBER_ID, "how do events work", answer="Like this.")
    totals.note_question(OTHER_ID, "how do events work", answer="Like this.")
    assert totals.opt_out(MEMBER_ID) == 1
    totals.note_question(MEMBER_ID, "and decisions?", answer="Like that.")
    records = totals.records_for(usage_totals._today())
    assert sum(r["counts"]["turns"] for r in records) == 1
    totals.opt_in(MEMBER_ID)
    totals.note_question(MEMBER_ID, "and decisions?", answer="Like that.")
    assert sum(r["counts"]["turns"] for r in totals.records_for(usage_totals._today())) == 2


def test_operator_switch_off_counts_nothing_and_empties_the_outbox(tmp_path: Path):
    on = _totals(tmp_path)
    on.note_question(MEMBER_ID, "how do focus trees work", answer="So.")
    on.flush(today="2999-01-01", sender=lambda home: {})
    assert (tmp_path / "home" / "usage-data" / "outbox.jsonl").is_file()
    off = _totals(tmp_path, enabled=False)
    assert usage_record.consent(tmp_path / "home") is False
    assert not (tmp_path / "home" / "usage-data" / "outbox.jsonl").exists()
    off.note_question(MEMBER_ID, "how do focus trees work", answer="So.")
    assert off.records_for(usage_totals._today()) == []
    assert off.flush(today="2999-01-01") == {"days": 0, "emitted": 0, "invalid": 0}


def test_categories_come_from_the_fixed_taxonomy():
    samples = {
        "my game crashes on load, error.log attached": "crash_debug",
        "how do I install HOI4 Agent Tools with npx": "install_setup",
        "what does the focus tree of ABC look like": "focus_tree",
        "which event fires after the meteor": "events",
        "can I translate the localisation": "localisation",
        "hello there": "other",
    }
    for question, category in samples.items():
        assert usage_totals.category_for(question) == category
        assert category in usage_record.TASK_CATEGORIES
    for name, _pattern in usage_totals.CATEGORY_PATTERNS:
        assert name in usage_record.TASK_CATEGORIES


def test_a_thumbs_down_turns_that_members_answer_into_a_failure(tmp_path: Path):
    totals = _totals(tmp_path)
    question = "how do I add a focus tree with positions?"
    totals.note_question(MEMBER_ID, question, answer="Use the focus render tool.")
    totals.note_question(OTHER_ID, question, answer="Use the focus render tool.")
    assert totals.note_dislike(MEMBER_ID, question) is True
    assert totals.note_dislike(MEMBER_ID, question) is False  # one answer, one failure
    outcomes = {r["outcome"]: r["counts"]["turns"] for r in totals.records_for(usage_totals._today())}
    assert outcomes == {"worked": 1, "failed": 1}
    totals.opt_out(OTHER_ID)
    assert totals.note_dislike(OTHER_ID, question) is False


def test_send_log_line_names_only_the_accepted_and_refused_counts():
    assert usage_totals.send_log_line({"days": 1, "send": {"sent": 4, "refused": 1, "kept": 0, "status": "ok"}}) == "[usage] accepted 4, refused 1"
    assert usage_totals.send_log_line({"days": 0, "send": {"sent": 0, "refused": 0, "kept": 2, "status": "down"}}) == ""
    assert usage_totals.send_log_line({"days": 0}) == ""


def _archive(db: Path, rows: list[tuple[int, int, str, str]]) -> None:
    """message_archive rows (message id, author id, text, created_at) in help channel 55; author 9 is the bot."""
    import sqlite3

    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',"
        " first_seen_at TEXT, last_seen_at TEXT NOT NULL DEFAULT '', is_bot INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT '');"
        "CREATE TABLE IF NOT EXISTS message_archive (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL,"
        " channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL, author_name TEXT NOT NULL, content TEXT NOT NULL,"
        " created_at TEXT NOT NULL);"
        "INSERT OR IGNORE INTO users (user_id, display_name, is_bot) VALUES (9, 'ChaosX', 1);"
    )
    conn.executemany("INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at)"
        " VALUES (?, 55, ?, ?, ?, ?)", [(m, a, NAME, t, c) for m, a, t, c in rows])
    conn.commit()
    conn.close()


def test_help_questions_nobody_answered_count_per_category_without_text(tmp_path: Path):
    from datetime import datetime, timezone

    totals = _totals(tmp_path)
    totals.help_channel_ids = (55,)
    totals.owner_id = 1
    _archive(tmp_path / "bot.db", [
        (1, MEMBER_ID, "how do I install the agentic setup on linux? " + SECRET, "2026-12-18T10:00:00+00:00"),  # nobody
        (2, OTHER_ID, "why does my focus tree render with overlapping focuses?", "2026-12-18T12:00:00+00:00"),
        (3, 777, "set the positions or let the tool place them automatically", "2026-12-18T12:20:00+00:00"),  # a human answer
        (4, OTHER_ID, "where is the event editor in the setup app?", "2026-12-18T15:00:00+00:00"),
        (5, 9, "It is under Tools, then Events.", "2026-12-18T15:01:00+00:00"),  # the bot answered
        (6, 1, "how do I test this one more time?", "2026-12-18T16:00:00+00:00"),  # the owner's own question
    ])
    assert totals.count_unanswered(datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc)) == 0  # window not over yet
    assert totals.count_unanswered(datetime(2026, 12, 19, 7, 0, tzinfo=timezone.utc)) == 1
    assert totals.count_unanswered(datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)) == 0  # a day is counted once
    records = totals.records_for("2026-12-18")
    assert [(r["outcome"], r["counts"]["turns"], r["tools_used"]) for r in records] == [("abandoned", 1, [])]
    leaving = json.dumps(records)
    for leaked in (NAME, str(MEMBER_ID), "Hollyland", "agentic setup"):  # "linux" is the record's own os field
        assert leaked not in leaving


def test_one_member_repeating_failures_counts_once_per_category(tmp_path: Path):
    """The shared improvement records must not read one member's repeated failures or 👎 as many members'."""
    totals = _totals(tmp_path)
    question = "why does my focus tree render with overlapping focuses?"
    for _ in range(6):
        totals.note_question(MEMBER_ID, question, answer="", ok=False)
        totals.note_question(MEMBER_ID, question, answer="Set the positions.")
        totals.note_dislike(MEMBER_ID, question)
    outcomes = {r["outcome"]: r["counts"]["turns"] for r in totals.records_for(usage_totals._today())}
    assert outcomes["failed"] == 1
    totals.note_question(OTHER_ID, question, answer="", ok=False)
    outcomes = {r["outcome"]: r["counts"]["turns"] for r in totals.records_for(usage_totals._today())}
    assert outcomes["failed"] == 2  # a second member is a second signal
