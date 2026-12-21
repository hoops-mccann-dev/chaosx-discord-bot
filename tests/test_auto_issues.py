"""Autonomous issue filing guard rails and the project registry (Hoops, 2026-11-29)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from chaosx_bot import auto_issues, projects  # noqa: E402

GOOD = {
    "file": True, "confidence": 0.9, "project": "mod-setup", "type": "bug",
    "title": "Setup stops at the MCP step on Windows", "summary": "Installing on Windows 11 stops at the MCP package step with exit code 1 and offers Undo.",
    "steps": "1. Import mod 2. Install", "expected": "Setup completes", "actual": "Transaction error", "error": "exit code 2316632080",
    "environment": "Windows 11, 0.9.7", "reason": "reproducible failure on the latest version",
}


def test_good_triage_files():
    assert auto_issues.should_file(GOOD) == (True, "ok")


def test_guard_rails_refuse_weak_or_wrong_triage():
    assert not auto_issues.should_file(None)[0]
    assert not auto_issues.should_file({**GOOD, "file": False})[0]
    assert not auto_issues.should_file({**GOOD, "confidence": 0.6})[0]
    assert not auto_issues.should_file({**GOOD, "type": "enhancement"})[0]
    assert not auto_issues.should_file({**GOOD, "project": "somewhere"})[0]
    assert not auto_issues.should_file({**GOOD, "summary": "broken"})[0]


def test_parse_triage_tolerates_prose_around_json():
    data = auto_issues.parse_triage('Sure: {"file": false, "reason": "question"} done')
    assert data == {"file": False, "reason": "question"}
    assert auto_issues.parse_triage("no json") is None


def test_members_are_not_rate_limited():
    lim = auto_issues.AutoIssueLimiter()
    for i in range(10):
        assert lim.allow(1, now=i)[0]
        lim.note(1, now=i)


def test_safety_ceiling_only_stops_runaway_loops():
    lim = auto_issues.AutoIssueLimiter()
    for i in range(auto_issues.SAFETY_CEILING):
        lim.note(i, now=i)
    assert lim.allow(999, now=100) == (False, "safety ceiling reached")
    assert lim.allow(999, now=100000)[0]

def test_issue_body_carries_source_and_error():
    body = auto_issues.issue_body(GOOD, reporter="Darthbias", channel_name="help-center", jump_url="https://discord.com/x")
    assert "## Error output" in body and "2316632080" in body
    assert "Filed automatically by ChaosX" in body and "Darthbias" in body


def test_projects_route_to_their_repos():
    assert projects.get("mod-setup").repo == "hoops-mccann-dev/HOI4-Mod-Setup"
    assert projects.get(None).key == "chaos-redux"
    assert {p.key for p in projects.release_projects()} >= {"mod-setup", "agent-tools", "live-tools", "imagegen"}
    assert "chaos-redux" not in {p.key for p in projects.release_projects()}
