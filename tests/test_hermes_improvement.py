"""The curated improvement job: only owner-approved or multi-member feedback reaches the shared Hermes skills."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from chaosx_bot import feedback_loop, hermes_improvement

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _db(tmp_path: Path, rows: list[tuple[int, str, str, int]]) -> Path:
    """bot_feedback rows: (user id, kind, text, from_owner)."""
    db = tmp_path / "bot.db"
    conn = feedback_loop.connect(db)
    for index, (user, kind, text, owner) in enumerate(rows):
        conn.execute(
            "INSERT INTO bot_feedback (created_at, user_id, message_id, kind, text, bot_answer_excerpt, from_owner)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            ((NOW - timedelta(hours=index + 1)).isoformat(timespec="seconds"), str(user), str(1000 + index), kind,
             text, "The chaos meter resets daily.", owner),
        )
    conn.commit()
    conn.close()
    return db


def test_one_members_repeated_feedback_never_qualifies(tmp_path):
    db = _db(tmp_path, [(42, "correction", "the chaos meter does not reset daily, it decays slowly", 0)] * 8)
    assert hermes_improvement.collect_items(db, min_members=3, now=NOW) == []


def test_the_same_point_from_enough_different_members_qualifies_without_their_names(tmp_path):
    rows = [
        (41, "correction", "the chaos meter does not reset daily it decays slowly <@123456789012345678>", 0),
        (42, "correction", "chaos meter decays slowly, it does not reset daily", 0),
    ]
    db = _db(tmp_path, rows)
    assert hermes_improvement.collect_items(db, min_members=3, now=NOW) == []  # two members: below the threshold
    third = tmp_path / "third"
    third.mkdir()
    db = _db(third, rows + [(43, "correction", "the chaos meter decays slowly and does not reset daily", 0)])
    items = hermes_improvement.collect_items(db, min_members=3, now=NOW)
    assert len(items) == 1 and items[0].basis == "members:3" and len(items[0].feedback_ids) == 3
    prompt = hermes_improvement.build_prompt(items)
    assert "3 different members" in prompt
    assert "123456789012345678" not in prompt and "41" not in prompt.split("Curated items:")[1].split("(")[0]


def test_owner_feedback_qualifies_alone_and_is_handed_over_once(tmp_path):
    db = _db(tmp_path, [(789, "correction", "never promise a release date", 1), (42, "praise", "great bot", 0)])
    items = hermes_improvement.collect_items(db, min_members=3, now=NOW)
    assert [(i.basis, i.text) for i in items] == [("owner", "never promise a release date")]
    assert hermes_improvement.mark_handed(db, items, now=NOW) == 1
    assert hermes_improvement.collect_items(db, min_members=3, now=NOW) == []


def test_run_once_uses_an_owner_scoped_skills_and_memory_run(tmp_path, monkeypatch):
    from chaosx_bot import hermes_bridge

    db = _db(tmp_path, [(789, "correction", "never promise a release date", 1)])
    seen: dict = {}

    async def fake_run_hermes(**kwargs):
        seen.update(kwargs)
        return hermes_bridge.HermesResult(prompt_hash="x", returncode=0, stdout="UPDATED: 1", stderr="")

    monkeypatch.setattr(hermes_bridge, "run_hermes", fake_run_hermes)
    settings = SimpleNamespace(
        db_path=db, linked_fault_min_members=3, hermes_bin=Path("/bin/true"), hermes_profile="chaos_redux",
        chaos_redux_repo=tmp_path, operator_model="deepseek-flash", operator_provider="deepseek",
        operator_reasoning_effort="high",
    )
    report = asyncio.run(hermes_improvement.run_once(settings, now=NOW))
    assert report["ran"] and report["handed"] == 1
    assert seen["owner_run"] is True and seen["toolsets"] == "skills,memory"
    assert hermes_improvement.LESSONS_SKILL in seen["prompt"]


def test_curated_lessons_are_read_back_for_every_answer(tmp_path):
    skill = tmp_path / "profiles" / "p" / "skills" / "chaosx" / hermes_improvement.LESSONS_SKILL / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: chaosx-answer-lessons\n---\n- Never promise release dates - only the owner sets them.\n",
                     encoding="utf-8")
    block = hermes_improvement.curated_lessons_block(tmp_path, "p")
    assert block.startswith("Curated answer lessons")
    assert "Never promise release dates" in block and "name:" not in block
    assert hermes_improvement.curated_lessons_block(tmp_path, "missing") == ""
