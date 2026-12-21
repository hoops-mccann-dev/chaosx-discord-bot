"""An owner-reviewed correction becomes a doc issue in the source repository, in the owner's words, linked back."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from chaosx_bot import bot as bot_module, correction_fixes, feedback_loop
from chaosx_bot.bot import admin_corrections_text

MEMBER = 567890123456789012
MEMBER_TEXT = "that's wrong, Holly here: the focus_render flag is --layout auto, see C:\\Users\\holly\\notes"
FIX = "hoi4.focus_render places focuses itself when positions are omitted; there is no --layout flag."


@pytest.fixture()
def gh(monkeypatch):
    calls: list[dict[str, str]] = []

    async def create(repo: str, *, title: str, body: str):
        calls.append({"repo": repo, "title": title, "body": body})
        return True, f"https://github.com/{repo}/issues/77"

    monkeypatch.setattr(bot_module, "create_github_issue", create)
    return calls


def _bot(tmp_path: Path):
    db = tmp_path / "bot.db"
    feedback_loop.record_written_feedback(db, user_id=MEMBER, kind="correction", text=MEMBER_TEXT, message_id=1,
        bot_answer_excerpt="Use the --layout flag of the agent tools MCP focus render.")
    feedback_loop.record_written_feedback(db, user_id=MEMBER, kind="praise", text="thanks chaosx", message_id=2)
    return SimpleNamespace(settings=SimpleNamespace(db_path=db))


def test_parse_job():
    assert correction_fixes.parse_job("12 agent-tools The flag is X") == (12, "agent-tools", "The flag is X")
    assert correction_fixes.parse_job("12 The flag is X") == (12, "", "The flag is X")
    assert correction_fixes.parse_job("twelve") == (0, "", "")


async def test_list_shows_only_unreviewed_corrections(tmp_path: Path):
    text, _ = await admin_corrections_text(_bot(tmp_path), "list", "")
    assert "#1" in text and "agent-tools" in text and "thanks chaosx" not in text


async def test_fix_files_owner_words_only_and_the_member_hears_back(tmp_path: Path, gh):
    bot = _bot(tmp_path)
    text, _ = await admin_corrections_text(bot, "fix", "1 short")
    assert "own words" in text and gh == []
    text, audit = await admin_corrections_text(bot, "fix", f"1 agent-tools {FIX}")
    assert "hoops-mccann-dev/hoi4-agent-tools" in text and audit.startswith("fix 1")
    public = gh[0]["title"] + gh[0]["body"]
    assert gh[0]["repo"] == "hoops-mccann-dev/hoi4-agent-tools" and FIX in gh[0]["body"]
    for leaked in ("Holly", "holly", str(MEMBER), "that's wrong"):
        assert leaked not in public
    text, _ = await admin_corrections_text(bot, "fix", f"1 {FIX}")
    assert "already has a doc issue" in text and len(gh) == 1  # one fix per correction
    assert (await admin_corrections_text(bot, "list", ""))[0] == "No unreviewed corrections."

    sent: list[tuple[int, str]] = []

    async def send_dm(user_id: int, message: str) -> str:
        sent.append((user_id, message))
        return "sent"

    async def closed(repo: str, number: int):
        return {"state": "CLOSED", "state_reason": "COMPLETED", "closed_at": ""}

    await feedback_loop.run_issue_followup(bot.settings.db_path, fetch_state=closed, send_dm=send_dm)
    assert sent == [(MEMBER, "Thanks for correcting ChaosX. Your correction is now in the HOI4 Agent Tools (MCP) docs: "
        "https://github.com/hoops-mccann-dev/hoi4-agent-tools/issues/77. The bot answers from them after its next sync.")]


async def test_dismiss_and_unknown(tmp_path: Path, gh):
    bot = _bot(tmp_path)
    assert "No such correction" in (await admin_corrections_text(bot, "fix", f"2 {FIX}"))[0]  # praise, not a correction
    assert "dismissed" in (await admin_corrections_text(bot, "dismiss", "1"))[0]
    assert (await admin_corrections_text(bot, "list", ""))[0] == "No unreviewed corrections."
    assert gh == []


def test_corrections_path_is_owner_only():
    source = (Path(__file__).resolve().parents[1] / "src" / "chaosx_bot" / "bot.py").read_text(encoding="utf-8")
    callers = [line for line in source.splitlines() if "admin_corrections_text(" in line and "def admin_corrections_text" not in line]
    assert len(callers) == 1  # inside /admin jobs, whose work runs through run_owner_op
