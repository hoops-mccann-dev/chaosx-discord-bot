"""An accepted idea becomes one issue its author and voters follow; closed as completed ships the idea."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chaosx_bot import bot as bot_module, feedback_loop, idea_issues
from chaosx_bot.bot import ChaosXBot

AUTHOR = 234567890123456789
VOTERS = [345678901234567890, 456789012345678901, AUTHOR]  # the author's own vote is not a second follow
ROW = {
    "id": 12, "user_id": AUTHOR, "status": "planned", "title": "Moon base <@234567890123456789>",
    "draft": "Germany builds a moon base. Seen at C:\\Users\\holly\\Documents and mailed by holly@example.com.",
    "raw_idea": "", "forum_channel_id": None, "forum_message_id": None,
}


class FakeStore:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = dict(row)
        self.audits: list[str] = []
        self.statuses: list[tuple[int, str]] = []

    async def idea_submission(self, submission_id: int):
        return dict(self.row) if submission_id == self.row["id"] else None

    async def idea_voters(self, submission_id: int):
        return list(VOTERS)

    async def audit(self, **kwargs):
        self.audits.append(kwargs["summary"])

    async def set_idea_status(self, *, submission_id: int, status: str, note: str = "", reviewer_id=None):
        self.statuses.append((submission_id, status))
        self.row["status"] = status


def _bot(tmp_path: Path, *, enabled: bool = True, row: dict[str, Any] = ROW) -> Any:
    settings = SimpleNamespace(idea_issues_enabled=enabled, db_path=tmp_path / "bot.db", github_repo="hoops-mccann-dev/Chaos-Redux",
        owner_id=1, allowed_guild_id=2, community_event_ideas_channel_id=None)
    awards: list[str] = []

    async def award(**kwargs):
        awards.append(kwargs["ref"])
        return 20.0

    fake = SimpleNamespace(settings=settings, store=FakeStore(row), _award_contribution=award, awards=awards)
    fake._file_idea_issue = lambda sid: ChaosXBot._file_idea_issue(fake, sid)
    return fake


@pytest.fixture()
def gh(monkeypatch):
    calls: list[dict[str, str]] = []

    async def create(repo: str, *, title: str, body: str):
        calls.append({"repo": repo, "title": title, "body": body})
        return True, "https://github.com/hoops-mccann-dev/Chaos-Redux/issues/321"

    monkeypatch.setattr(bot_module, "create_github_issue", create)
    return calls


def test_issue_text_has_no_member_identity_and_counts_votes():
    title, body, problems = idea_issues.issue_text(ROW, votes=3)
    public = title + body
    assert problems == []
    for leaked in (str(AUTHOR), "<@", "holly", "@example.com"):
        assert leaked not in public
    assert "moon base" in public and "Votes from members: 3." in public


async def test_planned_idea_files_one_issue_followed_by_author_and_voters(tmp_path: Path, gh):
    fake = _bot(tmp_path)
    line = await ChaosXBot._file_idea_issue(fake, 12)
    assert line == "Issue filed: https://github.com/hoops-mccann-dev/Chaos-Redux/issues/321 (the author and 2 voter(s) follow it)."
    assert len(gh) == 1 and gh[0]["repo"] == "hoops-mccann-dev/Chaos-Redux"
    again = await ChaosXBot._file_idea_issue(fake, 12)
    assert again.startswith("Issue already tracked") and len(gh) == 1  # one issue per idea ever
    followers = {int(f) for _, f in feedback_loop.issue_followers(tmp_path / "bot.db", "hoops-mccann-dev/Chaos-Redux", 321)}
    assert followers == {345678901234567890, 456789012345678901}
    issue = feedback_loop.issues_to_check(tmp_path / "bot.db")[0]
    assert issue["source"] == "idea" and int(issue["reporter_id"]) == AUTHOR


async def test_off_failed_gh_and_privacy_problems_file_nothing(tmp_path: Path, gh, monkeypatch):
    assert await ChaosXBot._file_idea_issue(_bot(tmp_path, enabled=False), 12) == ""
    leaky = {**ROW, "draft": "token ghp_" + "a" * 36}
    title, body, problems = idea_issues.issue_text(leaky, votes=0)
    assert "ghp_" not in body and "<redacted>" in body and problems == []  # scrubbed before the backstop check
    assert gh == []

    async def broken(repo, *, title, body):
        return False, "HTTP 401"

    monkeypatch.setattr(bot_module, "create_github_issue", broken)
    line = await ChaosXBot._file_idea_issue(_bot(tmp_path), 12)
    assert "not filed" in line and idea_issues.issue_for(tmp_path / "bot.db", 12) == ""


async def test_closed_as_completed_ships_the_idea_and_tells_everyone_once(tmp_path: Path, gh):
    fake = _bot(tmp_path)
    await ChaosXBot._file_idea_issue(fake, 12)
    sent: list[tuple[int, str]] = []

    async def send_dm(user_id: int, text: str) -> str:
        sent.append((user_id, text))
        return "sent"

    async def closed(repo: str, number: int):
        return {"state": "CLOSED", "state_reason": "COMPLETED", "closed_at": "2026-12-20T10:00:00Z"}

    on_fixed = lambda issue: ChaosXBot._idea_issue_fixed(fake, issue)  # noqa: E731
    summary = await feedback_loop.run_issue_followup(tmp_path / "bot.db", fetch_state=closed, send_dm=send_dm, on_fixed=on_fixed)
    assert summary.fixed == 1
    assert sorted(uid for uid, _ in sent) == sorted([AUTHOR, 345678901234567890, 456789012345678901])
    assert all("event idea" in text and "issues/321" in text and "problem you reported" not in text for _, text in sent)
    assert fake.store.statuses == [(12, "shipped")] and fake.awards == ["idea:12:shipped"]
    sent.clear()
    await feedback_loop.run_issue_followup(tmp_path / "bot.db", fetch_state=closed, send_dm=send_dm, on_fixed=on_fixed)
    assert sent == []


async def test_closed_not_planned_or_declined_changes_nothing(tmp_path: Path, gh):
    fake = _bot(tmp_path, row={**ROW, "status": "declined"})
    await ChaosXBot._file_idea_issue(fake, 12)
    issue = feedback_loop.issues_to_check(tmp_path / "bot.db")[0]
    await ChaosXBot._idea_issue_fixed(fake, issue)  # declined by the owner meanwhile: stays declined
    assert fake.store.statuses == [] and fake.awards == []


def test_only_owner_paths_file_idea_issues():
    source = (Path(__file__).resolve().parents[1] / "src" / "chaosx_bot" / "bot.py").read_text(encoding="utf-8")
    callers = [line.strip() for line in source.splitlines() if "_file_idea_issue(" in line and "def _file_idea_issue" not in line
        and "lambda" not in line]
    assert len(callers) == 3  # the owner-checked status button, /admin ideas status, and promote (owner_gate)
