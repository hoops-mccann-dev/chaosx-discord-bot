"""Daily repository check: every public, non-archived repo under hoopsmc should be registered (Hoops, 2026-12-25)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from chaosx_bot import bot as bot_module
from chaosx_bot import commit_feed, issue_drafts, projects, repo_coverage, resources
from chaosx_bot.routine_posts import REPO_COVERAGE, RoutinePostResult

NEW_TOOLS = (
    "hoopsmc/hoi4-script-extender",
    "hoopsmc/hoi4-blender-tools",
    "hoopsmc/hoi4-engine-accelerator",
)


def _settings(**overrides):
    values = dict(github_repo="hoopsmc/Chaos-Redux", commit_feed_repos=commit_feed.DEFAULT_REPOS,
                  issue_drafts_routes=issue_drafts.DEFAULT_ROUTES, owner_id=1, allowed_guild_id=2,
                  automation_reminder_channel_id=3)
    values.update(overrides)
    return SimpleNamespace(**values)


def _repo(name, *, private=False, archived=False):
    return {"nameWithOwner": f"hoopsmc/{name}", "name": name, "isPrivate": private, "isArchived": archived,
            "url": f"https://github.com/hoopsmc/{name}"}


def _gh_runner(items, *, code=0, err=""):
    async def run(args):
        assert args[:3] == ["gh", "repo", "list"] and args[3] == "hoopsmc"
        return code, json.dumps(items), err

    return run


def test_the_registries_list_the_three_new_tools_everywhere():
    registered = repo_coverage.registered_repos(_settings())
    for repo in NEW_TOOLS:
        assert repo.lower() in registered, repo
    ext = registered["hoopsmc/hoi4-script-extender"]
    assert set(ext) == {"commit feed", "projects", "issue routes", "official links"}
    # engine-accelerator was already in the commit feed; it now has a project, a route and a link too
    assert "commit feed" in registered["hoopsmc/hoi4-engine-accelerator"]
    assert "projects" in registered["hoopsmc/hoi4-engine-accelerator"]
    assert "commit feed" in registered["hoopsmc/hoi4-blender-tools"]


def test_the_three_new_projects_announce_releases_with_their_log_hints():
    by_repo = {p.repo: p for p in projects.PROJECTS}
    for repo in NEW_TOOLS:
        assert by_repo[repo].announce_releases, repo
    assert "game version" in by_repo["hoopsmc/hoi4-script-extender"].log_label.lower()
    assert "blender version" in by_repo["hoopsmc/hoi4-blender-tools"].log_label.lower()
    assert "error" in by_repo["hoopsmc/hoi4-blender-tools"].log_label.lower()
    assert "game version" in by_repo["hoopsmc/hoi4-engine-accelerator"].log_label.lower()
    assert "engine-accelerator" in issue_drafts.COVERS and "blender-tools" in issue_drafts.COVERS
    assert "script-extender" in issue_drafts.COVERS
    routes = issue_drafts.parse_routes(issue_drafts.DEFAULT_ROUTES)
    assert routes["script-extender"] == "hoopsmc/hoi4-script-extender"
    assert routes["blender-tools"] == "hoopsmc/hoi4-blender-tools"
    assert routes["engine-accelerator"] == "hoopsmc/hoi4-engine-accelerator"
    urls = {r.url for r in resources.OFFICIAL_RESOURCES}
    for repo in NEW_TOOLS:
        assert f"https://github.com/{repo}" in urls


def test_new_tool_words_pass_the_report_gate():
    assert issue_drafts.looks_like_report("the script extender crashes when the battle fires")
    assert issue_drafts.looks_like_report("HOI4 Blender Tools export fails on my model")
    assert issue_drafts.looks_like_report("the engine accelerator is broken on Linux")


def test_missing_repos_are_the_public_non_archived_ones_no_registry_lists():
    registered = repo_coverage.registered_repos(_settings())
    owned = [_repo("appsea"), _repo("secret", private=True), _repo("old", archived=True),
             _repo("Chaos-Redux"), _repo("hoi4-script-extender")]
    missing = repo_coverage.missing_repos(owned, registered)
    assert [row["name"] for row in missing] == ["appsea"]
    assert missing[0]["url"] == "https://github.com/hoopsmc/appsea"


def test_a_custom_commit_feed_list_counts_too():
    settings = _settings(commit_feed_repos="hoopsmc/Chaos-Redux=Chaos Redux,hoopsmc/appsea=Appsea")
    assert repo_coverage.missing_repos([_repo("appsea")], repo_coverage.registered_repos(settings)) == []


def test_check_reads_the_owner_repositories_with_gh():
    items = [_repo("Chaos-Redux"), _repo("form-pilot"), _repo("mine", private=True)]
    report = asyncio.run(repo_coverage.check(_settings(), run=_gh_runner(items)))
    assert report["ok"] and report["owner"] == "hoopsmc" and report["public_total"] == 2
    assert [row["name"] for row in report["missing"]] == ["form-pilot"]


def test_check_reports_a_gh_failure_without_crashing():
    report = asyncio.run(repo_coverage.check(_settings(), run=_gh_runner([], code=1, err="HTTP 401")))
    assert report["ok"] is False and "HTTP 401" in report["error"] and report["missing"] == []


def test_the_private_message_names_each_repo_with_its_link_and_never_pings():
    text = repo_coverage.missing_message(
        [{"name": "form-pilot", "full_name": "hoopsmc/form-pilot", "url": "https://github.com/hoopsmc/form-pilot"}]
    )
    assert "`form-pilot` — https://github.com/hoopsmc/form-pilot" in text
    assert "@everyone" not in text and "@here" not in text and "<@" not in text


class _Store:
    def __init__(self):
        self.records: list[dict] = []
        self.audits: list[dict] = []

    async def record_routine_post(self, name, **kwargs):
        self.records.append({"name": name, **kwargs})

    async def audit(self, **kwargs):
        self.audits.append(kwargs)


def _coverage_stub(monkeypatch, report, delivered=None):
    delivered = delivered if delivered is not None else []
    store = _Store()

    async def deliver(spec, *, text, preview):
        delivered.append({"spec": spec, "text": text, "preview": preview})
        return RoutinePostResult(name=spec.name, action="posted", channel_id=None, message_id=9, text=text)

    async def check(settings, **kwargs):
        return report

    monkeypatch.setattr(bot_module.repo_coverage, "check", check)
    stub = SimpleNamespace(settings=_settings(), store=store, _deliver_routine_post=deliver)
    return stub, store, delivered


def test_the_daily_check_dms_only_newly_missing_repos(monkeypatch):
    report = {"ok": True, "owner": "hoopsmc", "error": "", "public_total": 20, "missing": [
        {"name": "appsea", "full_name": "hoopsmc/appsea", "url": "https://github.com/hoopsmc/appsea"}]}
    stub, store, delivered = _coverage_stub(monkeypatch, report)
    result = asyncio.run(bot_module.ChaosXBot._run_repo_coverage(
        stub, REPO_COVERAGE, state={}, preview=False))
    assert result.action == "posted" and len(delivered) == 1
    assert "appsea" in delivered[0]["text"] and "https://github.com/hoopsmc/appsea" in delivered[0]["text"]
    assert REPO_COVERAGE.delivery == "owner_dm"
    saved = json.loads(store.records[-1]["detail"])
    assert saved == {"notified": ["hoopsmc/appsea"]}
    # a second run the same day (or next day) does not repeat itself for the same repository
    result2 = asyncio.run(bot_module.ChaosXBot._run_repo_coverage(
        stub, REPO_COVERAGE, state={"detail": store.records[-1]["detail"]}, preview=False))
    assert result2.action == "unchanged" and len(delivered) == 1
    assert store.records[-1]["status"] == "unchanged"


def test_a_new_missing_repo_is_still_reported_after_earlier_ones(monkeypatch):
    report = {"ok": True, "owner": "hoopsmc", "error": "", "public_total": 20, "missing": [
        {"name": "appsea", "full_name": "hoopsmc/appsea", "url": "https://github.com/hoopsmc/appsea"},
        {"name": "new-tool", "full_name": "hoopsmc/new-tool", "url": "https://github.com/hoopsmc/new-tool"}]}
    stub, store, delivered = _coverage_stub(monkeypatch, report)
    state = {"detail": json.dumps({"notified": ["hoopsmc/appsea"]})}
    asyncio.run(bot_module.ChaosXBot._run_repo_coverage(stub, REPO_COVERAGE, state=state, preview=False))
    assert len(delivered) == 1
    assert "new-tool" in delivered[0]["text"] and "appsea" not in delivered[0]["text"]
    assert json.loads(store.records[-1]["detail"])["notified"] == ["hoopsmc/appsea", "hoopsmc/new-tool"]


def test_the_coverage_check_is_registered_enabled_with_a_description():
    from chaosx_bot.storage import AUTOMATION_DESCRIPTIONS, DEFAULT_AUTOMATIONS

    assert DEFAULT_AUTOMATIONS[REPO_COVERAGE.name] == 1
    assert AUTOMATION_DESCRIPTIONS[REPO_COVERAGE.name].startswith("Daily private check")


def test_the_coverage_check_is_due_again_only_after_24_hours():
    from datetime import datetime, timedelta, timezone

    from chaosx_bot.routine_posts import plan_due_posts

    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
    enabled = {REPO_COVERAGE.name: True}
    assert [s.name for s in plan_due_posts([REPO_COVERAGE], now=now, states={}, enabled=enabled)] == [
        REPO_COVERAGE.name]
    states = {REPO_COVERAGE.name: {"checked_at": now.isoformat()}}
    assert plan_due_posts([REPO_COVERAGE], now=now + timedelta(hours=23), states=states, enabled=enabled) == []
    assert [s.name for s in plan_due_posts(
        [REPO_COVERAGE], now=now + timedelta(hours=24), states=states, enabled=enabled)] == [REPO_COVERAGE.name]


def test_the_check_never_touches_a_public_channel():
    assert REPO_COVERAGE.delivery == "owner_dm"
    # the only fallback destination the bot gives this routine is the private automation/moderator channel
    stub = SimpleNamespace(settings=_settings(), automation_reminder_channel_id=3,
                           routine_posts_channel_id=999, automation_reminder_channel_id_=None)
    assert bot_module.ChaosXBot._routine_post_destination(stub, REPO_COVERAGE) == 3
