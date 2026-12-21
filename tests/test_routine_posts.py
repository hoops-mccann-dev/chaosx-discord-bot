"""Tests for the autonomous routine-post layer (scheduling, facts, safety)."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from chaosx_bot.routine_posts import (
    DEV_DIGEST,
    RELEASE_POSTS,
    ROUTINE_POSTS,
    build_digest_prompt,
    build_release_prompt,
    descriptor_version,
    digest_fallback,
    git_commit_summary,
    git_commits_between,
    git_files_touched,
    git_head_sha,
    is_interval_due,
    is_weekly_due,
    DIGEST_MAX_CHARS,
    area_label,
    change_area_facts_line,
    community_facts_line,
    git_change_areas,
    size_band,
    issues_facts_line,
    plan_due_posts,
    playtest_facts_line,
    playtest_observation,
    release_fallback,
    release_signal_changed,
    release_state_detail,
    sanitize_post,
    server_facts_line,
    weekly_period_key,
    weekly_slot,
)

MONDAY = datetime(2026, 9, 21, tzinfo=timezone.utc)  # known Monday, 2026-W39
AFTER_SLOT = MONDAY + timedelta(days=2, hours=4)  # Thursday 04:00 UTC, slot long past


def _signals() -> dict:
    return {
        "window_days": 7,
        "version": "0.1",
        "head": "abc1234",
        "event_files": 30,
        "commits": {"count": 181, "notable": ["Add zombie outbreak event", "Rework cluster spine"]},
        "issues": {
            "available": True,
            "opened": ["#12 Crash on load"],
            "opened_count": 1,
            "closed": ["#7 Missing localisation"],
            "closed_count": 1,
            "open_total": 2,
        },
        "server": {"answers": 12, "qa_saved": 3, "warnings": 1, "playtests": 2, "members": 40},
        "playtests": [{"target": "event006", "observation": "convoy payments looked correct but the AI stalled"}],
        "change_areas": [
            {"area": "focus tree icons", "commits": 12, "band": "saw a few changes"},
            {"area": "flags", "commits": 9, "band": "saw a few changes"},
            {"area": "game scripting", "commits": 96, "band": "took a large share of the week"},
            {"area": "event content", "commits": 40, "band": "saw solid work"},
        ],
        "community_captures": [
            {
                "created_at": "2026-09-22T10:00:00+00:00",
                "command": "vault event-idea",
                "summary": "/srv/chaosx/chaos-redux-vault/Events/Event Specs/Community Idea - Void Rift.md",
            },
            {
                "created_at": "2026-09-22T11:00:00+00:00",
                "command": "vault suggestion",
                "summary": "/srv/chaosx/chaos-redux-vault/Planning/Community Suggestions/namibian content.md",
            },
        ],
        "repo_url": "https://github.com/hoops-mccann-dev/Chaos-Redux",
    }


# --- scheduling --------------------------------------------------------------


def test_post_specs_are_coherent():
    assert DEV_DIGEST.kind == "weekly" and RELEASE_POSTS.kind == "release"
    names = [spec.name for spec in ROUTINE_POSTS]
    assert len(names) == len(set(names))
    assert all(name.startswith("routine_") for name in names)


def test_weekly_slot_is_monday_and_period_key_is_stable_within_the_week():
    slot = weekly_slot(DEV_DIGEST, AFTER_SLOT)
    assert slot.weekday() == 0 and slot.hour == DEV_DIGEST.hour_utc
    assert slot <= AFTER_SLOT
    # Sunday 23:00 of the same ISO week keeps the key; the next Monday starts a new one.
    assert weekly_period_key(slot) == weekly_period_key(slot + timedelta(days=6, hours=11))
    assert weekly_period_key(slot) != weekly_period_key(slot + timedelta(days=7))


def test_weekly_due_catches_up_but_never_posts_twice_in_a_week():
    # Slot already passed this week and nothing recorded yet -> due (catch-up).
    assert is_weekly_due(DEV_DIGEST, now=AFTER_SLOT, last_period_key=None)
    # Same week already posted -> not due again, even if it fires minutes later.
    assert not is_weekly_due(
        DEV_DIGEST, now=AFTER_SLOT, last_period_key=weekly_period_key(AFTER_SLOT)
    )
    # Earlier in the week, before the slot -> not due yet.
    before_slot = MONDAY + timedelta(hours=6)
    assert not is_weekly_due(DEV_DIGEST, now=before_slot, last_period_key=None)
    # Previous week's key must not block this week.
    previous_week = weekly_period_key(MONDAY - timedelta(days=7))
    assert is_weekly_due(DEV_DIGEST, now=AFTER_SLOT, last_period_key=previous_week)


def test_interval_due_gates_release_checks():
    now = AFTER_SLOT
    assert is_interval_due(RELEASE_POSTS, now=now, checked_at=None)
    assert not is_interval_due(
        RELEASE_POSTS, now=now, checked_at=(now - timedelta(hours=1)).isoformat()
    )
    assert is_interval_due(
        RELEASE_POSTS,
        now=now,
        checked_at=(now - timedelta(hours=RELEASE_POSTS.interval_hours + 1)).isoformat(),
    )


def test_plan_due_posts_respects_kill_switch_and_stored_state():
    specs = (DEV_DIGEST, RELEASE_POSTS)
    posted_this_week = {
        DEV_DIGEST.name: {"period_key": weekly_period_key(AFTER_SLOT)},
        RELEASE_POSTS.name: {"checked_at": AFTER_SLOT.isoformat()},
    }
    enabled = {DEV_DIGEST.name: True, RELEASE_POSTS.name: True}
    assert plan_due_posts(specs, now=AFTER_SLOT, states=posted_this_week, enabled=enabled) == []

    # Disabled automations never run, even when due.
    disabled = {DEV_DIGEST.name: False, RELEASE_POSTS.name: False}
    assert plan_due_posts(specs, now=AFTER_SLOT, states={}, enabled=disabled) == []

    # Fresh state: weekly due, release check due.
    due = plan_due_posts(specs, now=AFTER_SLOT, states={}, enabled=enabled)
    assert [spec.name for spec in due] == [DEV_DIGEST.name, RELEASE_POSTS.name]


# --- safety -----------------------------------------------------------------


def test_sanitize_post_strips_pings_and_caps_length():
    dirty = "Hello @everyone <@&123456789012345678> <@987654321098765432> @here team"
    cleaned = sanitize_post(dirty)
    for banned in ("@everyone", "@here", "<@", "<@&"):
        assert banned not in cleaned
    assert "team" in cleaned

    capped = sanitize_post("x" * 5000, max_chars=200)
    assert len(capped) <= 201
    assert capped.endswith("…")


def test_builders_never_emit_mentions_from_facts():
    signals = _signals()
    signals["commits"]["notable"].append("@everyone look at this")
    text = digest_fallback(signals)
    assert "@everyone" not in text


# --- release signal ---------------------------------------------------------


def test_release_signal_needs_a_baseline_then_detects_version_and_tag_changes():
    assert not release_signal_changed(state={}, version="0.1", tag="")
    detail = release_state_detail(version="0.1", tag="v0.1", head="abc1234", commits=["a"])
    assert not release_signal_changed(state={"detail": detail}, version="0.1", tag="v0.1")
    assert release_signal_changed(state={"detail": detail}, version="0.2", tag="v0.1")
    assert release_signal_changed(state={"detail": detail}, version="0.1", tag="v0.2")
    # Unknown version/tag must never look like a change.
    assert not release_signal_changed(state={"detail": detail}, version="", tag="")
    # Corrupt state is treated as "no baseline", not as a change.
    assert not release_signal_changed(state={"detail": "{not json"}, version="0.2", tag="v1")


def test_release_state_detail_round_trips():
    detail = release_state_detail(version="0.2", tag="v0.2", head="deadbee", commits=["Add X"])
    state = {"detail": detail}
    assert not release_signal_changed(state=state, version="0.2", tag="v0.2")
    assert release_signal_changed(state=state, version="0.3", tag="v0.2")


# --- prompts / fallbacks ----------------------------------------------------


def test_prompts_carry_the_facts_and_forbid_invention():
    digest_prompt = build_digest_prompt(signals=_signals())
    assert "invent nothing" in digest_prompt
    assert "Add zombie outbreak event" in digest_prompt
    assert "#12 Crash on load" in digest_prompt
    assert "181" in digest_prompt


def test_digest_prompt_is_player_first_and_wider_scope():
    prompt = build_digest_prompt(signals=_signals())
    # audience + hard rules against repo/technical language
    assert "not programmers" in prompt
    assert "NEVER use file names, paths, repo hashes, branch names" in prompt
    assert "never quote it" in prompt
    assert "not a report" in prompt
    # wider scope: playtests, community ideas, server — and no repository statistics
    assert "convoy payments looked correct" in prompt
    assert "No statistics, no repository metrics" in prompt
    assert "162 event files" not in prompt
    assert "Community Idea - Void Rift" in prompt
    assert "namibian content" in prompt
    # the five sections, in order
    for section in ("Weekly Chaos Redux digest", "This week in the mod", "From the community", "What's next"):
        assert section in prompt


def test_digest_fallback_is_jargon_free_and_wider_scope():
    digest = digest_fallback(_signals())
    assert "Weekly Chaos Redux digest" in digest
    assert "This week in the mod" in digest
    assert "From the community" in digest
    assert "What's next" in digest
    assert "The mod right now" not in digest  # dropped as bloat; the areas carry the same news
    assert "162 event files" not in digest
    assert "decision files" not in digest
    assert "convoy payments looked correct" in digest
    assert "Community Idea - Void Rift" in digest
    assert "2 still open" in digest
    assert "https://github.com/hoops-mccann-dev/Chaos-Redux/commits" in digest
    # no technical leakage in the fallback path
    assert "abc1234" not in digest
    assert "Add zombie outbreak event" not in digest
    assert "Repo HEAD" not in digest
    assert "@everyone" not in digest and "@here" not in digest

    release_prompt = build_release_prompt(
        signals={
            "version": "0.2",
            "previous_version": "0.1",
            "commits": ["Add zombie outbreak event"],
            "commit_count": 1,
            "head": "abc1234",
            "release_tag": "",
        }
    )
    assert "Chaos Redux 0.2" in release_prompt
    assert "Add zombie outbreak event" in release_prompt


def test_fallbacks_render_only_supplied_facts():
    digest = digest_fallback(_signals())
    assert "work in the last 7 days went into" in digest.lower()
    assert "#12 Crash on load" in digest

    release = release_fallback(
        {"version": "0.2", "commits": ["Add zombie outbreak event"], "commit_count": 1}
    )
    assert "Chaos Redux 0.2" in release
    assert "Add zombie outbreak event" in release


def test_quiet_week_facts_do_not_render_as_a_wall_of_zeros():
    quiet_server = {"answers": 0, "qa_saved": 0, "warnings": 0, "playtests": 0, "members": 0}
    quiet_issues = {"available": True, "opened": [], "closed": [], "opened_count": 0, "closed_count": 0}
    assert server_facts_line(quiet_server) == "no tracked server activity in this window"
    assert issues_facts_line(quiet_issues) == "no GitHub issue activity"
    assert issues_facts_line({"available": False}) == "GitHub issue data unavailable for this window"

    signals = _signals() | {
        "commit": {"count": 0, "notable": []},
        "issues": quiet_issues,
        "server": quiet_server,
    }
    text = digest_fallback(signals)
    assert "no GitHub issue activity" in text
    assert "no tracked server activity" in text
    assert "0 questions auto-answered" not in text
    assert "0 members" not in text


def test_issue_facts_line_lists_real_titles():
    line = issues_facts_line(
        {"available": True, "opened": ["#12 Crash on load"], "closed": ["#7 Localisation"]}
    )
    assert "#12 Crash on load" in line and "#7 Localisation" in line


# --- real git signals -------------------------------------------------------


def _git(repo, *args):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def git_repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "tests@example.com")
    _git(tmp_path, "config", "user.name", "ChaosX tests")
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "zombie.txt").write_text("outbreak", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "Add zombie outbreak event")
    (tmp_path / "descriptor.mod").write_text(
        'name="Chaos Redux"\nversion="0.2"\nsupported_version="1.19.*"\n', encoding="utf-8"
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "Bump version")
    return tmp_path


async def test_git_signals_read_real_history(git_repo):
    summary = await git_commit_summary(git_repo, since_days=7)
    assert summary["available"] is True
    assert summary["count"] == 2
    assert "Add zombie outbreak event" in summary["subjects"]
    assert summary["latest"] == "Bump version"

    touched = await git_files_touched(git_repo, since_days=7, prefix="events")
    assert touched == 1

    version = await descriptor_version(git_repo)
    assert version == "0.2"

    head = await git_head_sha(git_repo)
    assert head and len(head) <= 12

    commits = await git_commits_between(git_repo, old_sha="HEAD~1")
    assert commits == ["Bump version"]


async def test_git_signals_degrade_when_repo_is_missing(tmp_path):
    missing = tmp_path / "nope"
    summary = await git_commit_summary(missing, since_days=7)
    assert summary["available"] is False
    assert summary["count"] == 0
    assert await descriptor_version(missing) == ""
    assert await git_head_sha(missing) == ""
    assert await git_commits_between(missing, old_sha="HEAD~1") == []

# --- wider scope signals ----------------------------------------------------


@pytest.mark.asyncio
async def test_community_captures_come_from_the_audit_log_not_file_times(tmp_path):
    """Vault mtimes are sync time, so the digest must count real submissions instead."""
    from chaosx_bot.storage import Store

    store = Store(tmp_path / "chaosx.db")
    await store.init()
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=1)).isoformat()
    old = (now - timedelta(days=30)).isoformat()
    for created, command, summary in (
        (recent, "vault event-idea", "/srv/chaosx/chaosx-redux-vault/Events/Event Specs/Community Idea - Void Rift.md"),
        (recent, "vault suggestion", "/v/Planning/Community Suggestions/namibian content.md"),
        (old, "vault event-idea", "/v/Events/Event Specs/Community Idea - Ancient.md"),
        (recent, "event-idea", "/event-idea idea='raw submission text'"),  # raw row is not a write-up
    ):
        await store.audit(actor_id=1, guild_id=9, channel_id=5, command=command, summary=summary)
        async with __import__("aiosqlite").connect(store.db_path) as db:
            await db.execute("UPDATE audit_log SET created_at = ? WHERE command = ? AND summary = ?", (created, command, summary))
            await db.commit()
    rows = await store.community_captures(since_iso=(now - timedelta(days=7)).isoformat(), limit=10)
    assert len(rows) == 2
    line = community_facts_line([{"command": r[1], "summary": r[2]} for r in rows])
    assert "1 event idea(s) written up: Community Idea - Void Rift" in line
    assert "1 suggestion(s) captured: namibian content" in line
    assert "Ancient" not in line


def test_playtest_observation_reads_only_real_observations():
    assert playtest_observation('{"observation": "AI stalled at the convoy"}' ) == "AI stalled at the convoy"
    assert playtest_observation("{not json") == ""
    assert playtest_observation("") == ""
    assert playtest_observation('{"event_id": "event006"}') == ""


def test_fact_lines_are_honest_about_quiet_weeks():
    assert "no playtest observations" in playtest_facts_line([])
    assert "no member event ideas or suggestions" in community_facts_line([])
    assert "1 event idea(s) written up: Community Idea - Void Rift" in community_facts_line(
        [{"command": "vault event-idea", "summary": "/v/Events/Event Specs/Community Idea - Void Rift.md"}]
    )
    mixed = community_facts_line(
        [
            {"command": "vault event-idea", "summary": "/v/Events/Event Specs/Community Idea - A.md"},
            {"command": "vault suggestion", "summary": "/v/Planning/Community Suggestions/namibian content.md"},
        ]
    )
    assert "1 event idea(s)" in mixed and "1 suggestion(s) captured: namibian content" in mixed
    assert "no GitHub issue activity" in issues_facts_line({"available": True, "opened": [], "closed": []})
    assert "unavailable" in issues_facts_line({"available": False})
    assert "no issue movement (3 open)" in issues_facts_line(
        {"available": True, "opened": [], "closed": [], "open_total": 3}
    )
    moved = issues_facts_line({"available": True, "opened": ["#9 crash"], "closed": [], "open_total": 3})
    assert "#9 crash" in moved and "3 still open" in moved
    assert "convoy" in playtest_facts_line([{"target": "event006", "observation": "convoy stalled"}])


def test_area_label_maps_paths_to_player_areas_and_hides_internal_work():
    assert area_label("gfx/interface/goals/chaos_1.dds") == "focus tree icons"
    assert area_label("gfx/flags/banat.tga") == "flags"
    assert area_label("common/scripted_effects/006_effects.txt") == "game scripting"
    assert area_label("localisation/english/chaos_l_english.yml") == "text and tooltips"
    assert area_label("gfx/models/zombie.mesh") == "3D models"
    # internal working material is never reported to players
    assert area_label("docs/plans/event006_audit.md") is None
    assert area_label(".agents/skills/thing.md") is None
    assert area_label("") is None


def test_size_band_orders_emphasis_without_numbers():
    # Thresholds are commits, not files: one bulk art export must not outrank a week of systems commits.
    assert size_band(200) == "took most of the week's work"
    assert size_band(80) == "took a large share of the week"
    assert size_band(30) == "saw solid work"
    assert size_band(10) == "saw a few changes"
    assert size_band(2) == "was touched lightly"


def test_change_area_facts_line_lists_areas_with_weights():
    line = change_area_facts_line(
        [
            {"area": "focus tree icons", "commits": 12, "band": "saw a few changes"},
            {"area": "flags", "commits": 9, "band": "saw a few changes"},
        ]
    )
    assert line == "focus tree icons (saw a few changes); flags (saw a few changes)"
    assert change_area_facts_line([]) == "change areas unavailable"


def test_digest_prompt_weights_work_by_areas_and_demands_brevity():
    prompt = build_digest_prompt(signals=_signals())
    # the fix for "all work on event 006 is not entirely correct"
    assert "Where that work landed, biggest share first" in prompt
    assert "focus tree icons (saw a few changes)" in prompt
    assert "NEVER describe the whole week as one event" in prompt
    assert "at most 3 bullets" in prompt
    assert f"under {DIGEST_MAX_CHARS} characters" in prompt
    assert "bloated" in prompt
    assert "Always include the server's member count exactly as the facts give it" in prompt


def test_digest_fallback_is_short_and_names_real_areas():
    digest = digest_fallback(_signals())
    assert "Work in the last 7 days went into focus tree icons, flags, game scripting." in digest
    assert len(digest) <= DIGEST_MAX_CHARS
    assert "162 event files" not in digest
    assert "abc1234" not in digest

def test_digest_fallback_states_change_count_when_areas_are_unavailable():
    signals = _signals()
    signals["change_areas"] = []
    digest = digest_fallback(signals)
    assert "181 changes landed in the last 7 days" in digest
    assert len(digest) <= DIGEST_MAX_CHARS
