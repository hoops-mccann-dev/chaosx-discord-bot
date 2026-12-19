"""Auto-filed member issues, raised to the ecosystem's standard (D-396, 2026-12-19).

Fake `gh` processes stand in for GitHub; nothing leaves the test.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from chaosx_bot import auto_issues, feedback_loop, issue_duplicates

MEMBER_ID = 412345678901234567

EVIDENCE = {
    "file": True, "confidence": 0.9, "project": "agent-tools", "type": "bug",
    "title": "focus_render refuses a valid tree",
    "summary": r"Rendering fails for C:\Users\hollyhock\Documents\Paradox\mod\tree.txt, reported by <@412345678901234567>.",
    "steps": "1. Ask for the tree 2. Wait", "expected": "A PNG", "actual": "FOCUS_LAYOUT_BLOCKED after 3 s",
    "error": "token ghp_ABCDEFGHIJKLMNOPQRSTUVWX1234 failed; mail holly@example.com; /home/holly/.cache/x",
    "environment": "Linux, 4.22.3", "reason": "real",
}


def test_scrub_removes_home_folders_ids_emails_and_tokens():
    clean = auto_issues.scrub_evidence(EVIDENCE)
    text = json.dumps(clean)
    for leaked in ("hollyhock", "holly@", "ghp_ABCDEF", str(MEMBER_ID), "/home/holly/"):
        assert leaked not in text
    assert r"C:\\Users\\<user>\\Documents" in text and "/home/<user>/.cache" in text
    assert auto_issues.privacy_left(clean) == []
    assert "FOCUS_LAYOUT_BLOCKED" in clean["actual"]  # the evidence a developer needs stays


def test_search_asks_for_error_codes_first():
    queries = auto_issues.search_queries(auto_issues.scrub_evidence(EVIDENCE))
    assert queries[0] == '"FOCUS_LAYOUT_BLOCKED"'
    assert len(queries) == 2 and "focus_render" in queries[1]


def test_duplicate_action_by_state():
    def issue(state, reason=""):
        return issue_duplicates.SimilarGitHubIssue(1, "t", "", "u", state, 0.9, reason)
    assert auto_issues.duplicate_action(issue("OPEN")) == "comment"
    assert auto_issues.duplicate_action(issue("CLOSED", "COMPLETED")) == "regression"
    assert auto_issues.duplicate_action(issue("CLOSED", "NOT_PLANNED")) == "declined"


class _Proc:
    def __init__(self, payload):
        self.returncode = 0
        self.payload = payload

    async def communicate(self):
        return json.dumps(self.payload).encode(), b""


def test_github_search_finds_an_old_issue_by_its_error_code(monkeypatch):
    seen: list[list[str]] = []
    old = {"number": 12, "title": "Tree preview stops", "body": "FOCUS_LAYOUT_BLOCKED on big trees", "url": "https://github.com/o/r/issues/12",
        "state": "CLOSED", "stateReason": "COMPLETED"}

    async def fake_exec(*args, **kwargs):
        seen.append(list(args))
        query = args[args.index("--search") + 1]
        return _Proc([old] if "FOCUS_LAYOUT_BLOCKED" in query else [])

    monkeypatch.setattr(issue_duplicates.asyncio, "create_subprocess_exec", fake_exec)
    ok, found = asyncio.run(issue_duplicates.search_github_issues(
        "o/r", ['"FOCUS_LAYOUT_BLOCKED"', "focus_render"], title="[Bug] focus_render refuses a valid tree", description="x"))
    assert ok and found[0].number == 12 and found[0].score >= auto_issues.DUPLICATE_SKIP_SCORE
    assert found[0].state_reason == "COMPLETED"
    assert all("--state" in a and a[a.index("--state") + 1] == "all" for a in seen)


def test_follower_hears_when_the_issue_is_fixed(tmp_path: Path):
    db = tmp_path / "bot.db"
    feedback_loop.ensure_schema(db) if hasattr(feedback_loop, "ensure_schema") else None
    url = "https://github.com/klimPaskov/hoi4-agent-tools/issues/40"
    feedback_loop.record_issue(db, url_text=url, title="[Bug] Tree", project_key="agent-tools", reporter_id=7,
        channel_id=1, source="auto")
    assert feedback_loop.follow_issue(db, url_text=url, title="[Bug] Tree", project_key="agent-tools", reporter_id=8, channel_id=1)
    assert not feedback_loop.follow_issue(db, url_text=url, title="[Bug] Tree", project_key="agent-tools", reporter_id=8, channel_id=1)
    sent: list[int] = []

    async def fetch(repo, number):
        return {"state": "CLOSED", "state_reason": "COMPLETED", "closed_at": ""}

    async def send(user_id, text):
        sent.append(user_id)
        return "sent"

    asyncio.run(feedback_loop.run_issue_followup(db, fetch_state=fetch, send_dm=send))
    assert sorted(sent) == [7, 8]
    sent.clear()
    asyncio.run(feedback_loop.run_issue_followup(db, fetch_state=fetch, send_dm=send))
    assert sent == []  # once each


def test_bot_comments_on_an_open_duplicate_and_the_member_follows(monkeypatch, tmp_path: Path):
    from chaosx_bot import bot as bot_module

    calls: dict[str, list] = {"comment": [], "create": [], "channel": []}
    open_issue = issue_duplicates.SimilarGitHubIssue(5, "focus_render refuses", "", "https://github.com/klimPaskov/hoi4-agent-tools/issues/5", "OPEN", 0.95)

    async def completion(**kwargs):
        return SimpleNamespace(stdout=json.dumps(EVIDENCE))

    async def search(repo, queries, **kwargs):
        return True, [open_issue]

    async def similar(repo, **kwargs):
        return True, [], ""

    async def comment(repo, number, body):
        calls["comment"].append(body)
        return True, ""

    async def create(repo, **kwargs):
        calls["create"].append(kwargs)
        return True, "https://github.com/x/y/issues/99"

    monkeypatch.setattr(bot_module, "_public_model_completion", completion)
    monkeypatch.setattr(bot_module, "search_github_issues", search)
    monkeypatch.setattr(bot_module, "find_similar_github_issues", similar)
    monkeypatch.setattr(bot_module, "comment_github_issue", comment)
    monkeypatch.setattr(bot_module, "create_github_issue", create)
    monkeypatch.setattr(bot_module.help_center, "load_playbook", lambda: "")

    class Channel:
        id = 1
        name = "help-center"

        async def send(self, text, **kwargs):
            calls["channel"].append(text)

    async def audit(**kwargs):
        return None

    fake_bot = SimpleNamespace(
        auto_issue_limiter=auto_issues.AutoIssueLimiter(),
        settings=SimpleNamespace(ask_model="m", hermes_timeout_seconds=60, github_repo="klimPaskov/Chaos-Redux", db_path=tmp_path / "bot.db"),
        store=SimpleNamespace(audit=audit),
    )
    message = SimpleNamespace(author=SimpleNamespace(id=MEMBER_ID, display_name="Holly"), guild=None, channel=Channel(), jump_url="")
    asyncio.run(bot_module.maybe_file_auto_issue(fake_bot, message, conversation="it fails", answer="known"))
    assert calls["create"] == []
    assert len(calls["comment"]) == 1
    body = calls["comment"][0]
    assert "FOCUS_LAYOUT_BLOCKED" in body
    for leaked in ("hollyhock", "holly@", "ghp_ABCDEF", str(MEMBER_ID)):
        assert leaked not in body
    assert "DM you when it is fixed" in calls["channel"][0]
    assert feedback_loop.issue_followers(tmp_path / "bot.db", "klimPaskov/hoi4-agent-tools", 5)
