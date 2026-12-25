"""Member reports become drafts the owner files with one click (Hoops, 2026-12-20).

A mocked model, a fake GitHub search and a fake `gh` stand in for the outside world; nothing leaves the test.
All names, ids and paths are invented.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from chaosx_bot import feedback_loop, issue_drafts, projects
from chaosx_bot.issue_duplicates import SimilarGitHubIssue

OWNER_ID = 111111111111111111
MEMBER_ID = 422222222222222222
REVIEW_CHANNEL = 533333333333333333
MEMBER_CHANNEL = 644444444444444444

BUG = {
    "report": True, "kind": "bug", "project": "agent-tools", "clear": True, "question": "",
    "title": "Focus render stops on a large tree",
    "what": r"Rendering a tree fails for C:\Users\marigold\mods\tree.txt with FOCUS_LAYOUT_BLOCKED, mail marigold@example.org.",
    "steps": "1. Open the mod 2. Ask for the tree render", "expected": "A picture of the tree",
    "actual": "FOCUS_LAYOUT_BLOCKED after a few seconds", "versions": "Agent Tools 9.9.9 on Linux",
}
IDEA = {
    "report": True, "kind": "enhancement", "project": "mod-setup", "clear": True, "question": "",
    "title": "Let the setup app pick a custom mod folder",
    "what": "The member would like to choose the mod folder in the setup app instead of the default one.",
    "steps": "", "expected": "", "actual": "", "versions": "",
}


class Channel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.sent: list[dict] = []

    async def send(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})
        return SimpleNamespace(id=900 + len(self.sent))

    async def fetch_message(self, message_id):
        channel = self

        class Message:
            async def reply(self, text, **kwargs):
                channel.sent.append({"content": text, "reply_to": message_id})

        return Message()


def make_bot(tmp_path: Path, **overrides):
    # issue_drafts_auto_file defaults to False here so the review-channel flow keeps its own tests; the
    # auto-file tests turn it on explicitly (it is the production default, Hoops 2026-12-24).
    settings = dict(
        owner_id=OWNER_ID, issue_drafts_enabled=True, issue_drafts_channel_id=REVIEW_CHANNEL,
        issue_drafts_auto_file=False,
        issue_drafts_member_daily_cap=3, issue_drafts_daily_cap=20, issue_drafts_routes=issue_drafts.DEFAULT_ROUTES,
        db_path=tmp_path / "bot.db", github_repo="hoopsmc/Chaos-Redux",
    )
    settings.update(overrides)
    channels = {REVIEW_CHANNEL: Channel(REVIEW_CHANNEL), MEMBER_CHANNEL: Channel(MEMBER_CHANNEL)}
    dms: list[tuple[int, str]] = []

    async def fetch_user(user_id):
        async def send(text, **kwargs):
            dms.append((user_id, text))
        return SimpleNamespace(send=send)

    async def fetch_channel(channel_id):
        return channels[channel_id]

    return SimpleNamespace(
        settings=SimpleNamespace(**settings),
        issue_draft_store=issue_drafts.DraftStore(settings["db_path"]),
        issue_draft_questions=issue_drafts.Questions(),
        get_channel=channels.get,
        fetch_channel=fetch_channel,
        get_user=lambda _id: None,
        fetch_user=fetch_user,
        channels=channels,
        dms=dms,
    )


def model(*replies: dict):
    """A mocked model that answers each call with the next reply, and records the prompts it saw."""
    seen: list[str] = []
    queue = list(replies)

    async def complete(system, prompt, actor):
        seen.append(prompt)
        return json.dumps(queue.pop(0))

    complete.seen = seen  # type: ignore[attr-defined]
    return complete


def github(found: list[SimilarGitHubIssue] | None = None, *, ok: bool = True):
    async def search(repo, queries, **kwargs):
        return ok, list(found or [])

    async def similar(repo, **kwargs):
        return ok, [], ""

    return search, similar


def recognise(bot, complete, *, text="The render is broken for my tree", found=None, source="message",
        member_id=MEMBER_ID, guild_id=7, **kwargs):
    search, similar = github(found)
    return asyncio.run(issue_drafts.recognise(
        bot, text=text, member_id=member_id, guild_id=guild_id, channel_id=MEMBER_CHANNEL,
        message_id=55 if source == "message" else None,
        jump_url="https://discord.com/channels/7/8/55" if source == "message" else "", source=source,
        complete=complete, search=search, similar=similar, gh_path="/usr/bin/gh", **kwargs,
    ))


# --- classification and routing ---------------------------------------------------------------------------------

def test_a_bug_is_drafted_for_its_tool_and_posted_for_review(tmp_path):
    bot = make_bot(tmp_path)
    outcome = recognise(bot, model(BUG))
    assert outcome.status == "drafted" and outcome.kind == "bug" and outcome.project_key == "agent-tools"
    draft = bot.issue_draft_store.get(outcome.draft_id)
    assert draft["repo"] == "hoopsmc/hoi4-agent-tools" and draft["action"] == "issue" and draft["state"] == "pending"
    assert "## Steps to reproduce" in draft["body"] and "Agent Tools 9.9.9" in draft["body"]
    posted = bot.channels[REVIEW_CHANNEL].sent
    assert len(posted) == 1 and posted[0]["embed"].fields[0].value == "`hoopsmc/hoi4-agent-tools`"
    assert draft["review_message_id"] == 901
    assert bot.channels[MEMBER_CHANNEL].sent == []  # the member hears nothing until the owner files it


def test_an_idea_is_drafted_as_an_enhancement(tmp_path):
    bot = make_bot(tmp_path)
    outcome = recognise(bot, model(IDEA), text="It would be great if setup let me pick the mod folder")
    draft = bot.issue_draft_store.get(outcome.draft_id)
    assert outcome.kind == "enhancement" and draft["kind"] == "enhancement"
    assert draft["repo"] == "hoopsmc/HOI4-Mod-Setup"
    assert "## What is wanted" in draft["body"] and "## Expected" not in draft["body"]
    embed = bot.channels[REVIEW_CHANNEL].sent[0]["embed"]
    assert any(f.name == "Kind and label" and "`enhancement`" in f.value for f in embed.fields)


def test_chat_that_is_not_a_report_makes_no_draft(tmp_path):
    bot = make_bot(tmp_path)
    outcome = recognise(bot, model({"report": False}), text="how do i install the setup app?")
    assert outcome.status == "none"
    assert bot.channels[REVIEW_CHANNEL].sent == []


def test_report_kind_choice_wins_over_the_model_and_tool_choice_routes():
    routes = issue_drafts.parse_routes(issue_drafts.DEFAULT_ROUTES)
    decision = issue_drafts.decide({**BUG, "report": False}, routes=routes, kind_hint="idea", tool_hint="imagegen")
    assert decision.action == "draft" and decision.kind == "enhancement" and decision.project_key == "imagegen"


def test_routing_table_covers_every_tool_and_drops_bad_entries():
    routes = issue_drafts.parse_routes(issue_drafts.DEFAULT_ROUTES)
    assert routes == {
        "mod-setup": "hoopsmc/HOI4-Mod-Setup",
        "agent-tools": "hoopsmc/hoi4-agent-tools",
        "imagegen": "hoopsmc/hoi4-imagegen-mcp",
        "agentic-modding": "hoopsmc/Agentic-HOI4-Modding",
        "live-tools": "hoopsmc/HOI4-Live-Tools",
        "script-extender": "hoopsmc/hoi4-script-extender",
        "blender-tools": "hoopsmc/hoi4-blender-tools",
        "engine-accelerator": "hoopsmc/hoi4-engine-accelerator",
        "hoi4-factory": "hoopsmc/hoi4-factory",
        "chaosx": "hoopsmc/chaosx-discord-bot",
        "chaos-redux": "hoopsmc/Chaos-Redux",
        "comfyui-portraits": "hoopsmc/comfyui-hoi4-portraits",
    }
    assert set(routes) <= set(projects.BY_KEY)
    assert issue_drafts.parse_routes("imagegen=example/fork, unknown=a/b, live-tools=not a repo") == {
        "imagegen": "example/fork"}


def test_a_custom_route_sends_the_draft_there(tmp_path):
    bot = make_bot(tmp_path, issue_drafts_routes="agent-tools=example/tools-fork")
    outcome = recognise(bot, model(BUG))
    assert bot.issue_draft_store.get(outcome.draft_id)["repo"] == "example/tools-fork"


# --- one follow-up question -------------------------------------------------------------------------------------

def test_an_unclear_report_gets_one_question_then_the_answer_is_merged(tmp_path):
    bot = make_bot(tmp_path)
    unclear = {"report": True, "clear": False, "question": "Which tool shows the error?"}
    complete = model(unclear, BUG)
    first = recognise(bot, complete, text="it is broken again")
    assert first.status == "question" and first.question == "Which tool shows the error?"
    assert bot.issue_draft_questions.has(MEMBER_ID, channel_id=MEMBER_CHANNEL)
    second = recognise(bot, complete, text="the agent tools render")
    assert second.status == "drafted"
    assert "it is broken again" in complete.seen[1] and "the agent tools render" in complete.seen[1]
    assert "Do not ask another" in complete.seen[1]


def test_no_second_question(tmp_path):
    bot = make_bot(tmp_path)
    unclear = {"report": True, "clear": False, "question": "Which tool?"}
    recognise(bot, model(unclear), text="it is broken again")
    outcome = recognise(bot, model(unclear), text="no idea")
    assert outcome.status == "none" and not bot.issue_draft_questions.open


# --- duplicates -------------------------------------------------------------------------------------------------

def test_an_open_duplicate_becomes_a_draft_comment(tmp_path):
    bot = make_bot(tmp_path)
    open_issue = SimilarGitHubIssue(12, "Focus render stops", "", "https://github.com/hoopsmc/hoi4-agent-tools/issues/12",
        "OPEN", 0.9)
    outcome = recognise(bot, model(BUG), found=[open_issue])
    draft = bot.issue_draft_store.get(outcome.draft_id)
    assert outcome.reason == "comment" and draft["action"] == "comment" and draft["target_number"] == 12
    assert draft["body"].startswith("Another member reported this")
    embed = bot.channels[REVIEW_CHANNEL].sent[0]["embed"]
    assert embed.title == "Comment on #12"


def test_a_closed_or_weak_match_is_not_a_duplicate(tmp_path):
    bot = make_bot(tmp_path)
    closed = SimilarGitHubIssue(3, "Focus render stops", "", "https://github.com/o/r/issues/3", "CLOSED", 0.95)
    weak = SimilarGitHubIssue(4, "Other", "", "https://github.com/o/r/issues/4", "OPEN", 0.3)
    outcome = recognise(bot, model(BUG), found=[closed, weak])
    assert bot.issue_draft_store.get(outcome.draft_id)["action"] == "issue"


def test_a_failed_duplicate_search_is_flagged_to_the_owner(tmp_path):
    bot = make_bot(tmp_path)
    search, similar = github(ok=False)
    outcome = asyncio.run(issue_drafts.recognise(bot, text="broken render", member_id=MEMBER_ID, guild_id=7,
        channel_id=MEMBER_CHANNEL, message_id=55, jump_url="", source="message", complete=model(BUG), search=search,
        similar=similar, gh_path="/usr/bin/gh"))
    assert "duplicate search failed" in bot.issue_draft_store.get(outcome.draft_id)["note"]


# --- private data -----------------------------------------------------------------------------------------------

def test_drafts_carry_no_private_data(tmp_path):
    bot = make_bot(tmp_path)
    leaky = {**BUG, "versions": "token ghp_ABCDEFGHIJKLMNOPQRSTUVWX1234 from /home/marigold/.config and <@422222222222222222>",
        "steps": r"1. Open \\wsl.localhost\Ubuntu\home\marigold\mod"}
    outcome = recognise(bot, model(leaky))
    draft = bot.issue_draft_store.get(outcome.draft_id)
    text = draft["title"] + draft["body"]
    for leaked in ("marigold", "example.org", "ghp_ABCDEF", str(MEMBER_ID), "discord.com"):
        assert leaked not in text
    assert "FOCUS_LAYOUT_BLOCKED" in text  # the evidence a developer needs stays
    assert issue_drafts.privacy_problems(draft["title"], draft["body"]) == []


def test_the_filter_names_what_is_still_private():
    problems = issue_drafts.privacy_problems("write to someone@example.org", r"/home/marigold/x", "<@123456789012345678>")
    assert {"an email address", "a home folder with a user name", "a Discord mention or id"} <= set(problems)


def test_direct_messages_are_never_drafted(tmp_path):
    bot = make_bot(tmp_path)
    complete = model(BUG)
    outcome = recognise(bot, complete, guild_id=None)
    assert outcome.status == "off" and complete.seen == []


def test_the_model_sees_only_the_public_message_and_answer(tmp_path):
    bot = make_bot(tmp_path)
    complete = model(BUG)
    recognise(bot, complete, text="render broken", answer="Try updating Agent Tools.")
    prompt = complete.seen[0]
    assert "render broken" in prompt and "Try updating Agent Tools." in prompt
    assert str(MEMBER_ID) not in prompt


def test_an_owner_edit_is_checked_like_a_draft():
    values, problem = issue_drafts.edit_values(title="Render fails on big trees", kind="enhancement",
        body="Seen in /home/marigold/mod, ask marigold@example.org")
    assert problem == "" and "marigold" not in values["body"] and values["kind"] == "enhancement"
    assert issue_drafts.edit_values(title="Render fails", kind="question", body="x" * 30)[1].startswith("The kind")


# --- the owner's buttons ----------------------------------------------------------------------------------------

class Interaction:
    def __init__(self, user_id: int) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.messages: list[str] = []
        self.edits: list[dict] = []
        self.modals: list = []
        outer = self

        class Response:
            async def send_message(self, text, **kwargs):
                outer.messages.append(text)

            async def edit_message(self, **kwargs):
                outer.edits.append(kwargs)

            async def defer(self, **kwargs):
                return None

            async def send_modal(self, modal):
                outer.modals.append(modal)

        class Followup:
            async def send(self, text, **kwargs):
                outer.messages.append(text)

        self.response = Response()
        self.followup = Followup()

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


def drafted(tmp_path, reply=BUG, **kwargs):
    bot = make_bot(tmp_path)
    outcome = recognise(bot, model(reply), **kwargs)
    return bot, outcome.draft_id


def fake_gh(monkeypatch, *responses):
    calls: list[list[str]] = []
    queue = list(responses)

    async def run(args, **kwargs):
        calls.append(args)
        return queue.pop(0)

    monkeypatch.setattr(issue_drafts, "run_gh", run)
    return calls


@pytest.mark.parametrize("act", ["file", "edit", "discard"])
def test_only_the_owner_can_press_the_buttons(tmp_path, monkeypatch, act):
    bot, draft_id = drafted(tmp_path)
    calls = fake_gh(monkeypatch)
    interaction = Interaction(MEMBER_ID)
    asyncio.run(issue_drafts.handle_button(bot, interaction, act=act, draft_id=draft_id))
    assert interaction.messages == ["Only the owner can review issue drafts."]
    assert calls == [] and interaction.modals == [] and interaction.edits == []
    assert bot.issue_draft_store.get(draft_id)["state"] == "pending"


def test_file_creates_the_issue_with_its_label_and_answers_the_member(tmp_path, monkeypatch):
    bot, draft_id = drafted(tmp_path)
    calls = fake_gh(monkeypatch, (0, "https://github.com/hoopsmc/hoi4-agent-tools/issues/77\n", ""))
    interaction = Interaction(OWNER_ID)
    asyncio.run(issue_drafts.handle_button(bot, interaction, act="file", draft_id=draft_id))
    assert calls[0][:4] == ["issue", "create", "--repo", "hoopsmc/hoi4-agent-tools"]
    assert calls[0][-2:] == ["--label", "bug"]
    draft = bot.issue_draft_store.get(draft_id)
    assert draft["state"] == "filed" and draft["result_url"].endswith("/issues/77")
    reply = bot.channels[MEMBER_CHANNEL].sent[-1]
    assert reply["reply_to"] == 55 and "issues/77" in reply["content"]
    assert interaction.edits[-1]["view"] is None
    rows = feedback_loop.connect(tmp_path / "bot.db").execute(
        "SELECT reporter_id FROM discord_issues WHERE number = 77").fetchall()
    assert rows == [(str(MEMBER_ID),)]  # the member hears again when it is fixed
    # a second press files nothing
    asyncio.run(issue_drafts.handle_button(bot, Interaction(OWNER_ID), act="file", draft_id=draft_id))
    assert len(calls) == 1


def test_file_on_a_duplicate_posts_the_comment(tmp_path, monkeypatch):
    open_issue = SimilarGitHubIssue(12, "Focus render stops", "", "https://github.com/hoopsmc/hoi4-agent-tools/issues/12",
        "OPEN", 0.9)
    bot, draft_id = drafted(tmp_path, found=[open_issue])
    calls = fake_gh(monkeypatch, (0, "https://github.com/hoopsmc/hoi4-agent-tools/issues/12#issuecomment-1", ""))
    ok, url = asyncio.run(issue_drafts.file_draft(bot, draft_id))
    assert ok and calls[0][:3] == ["issue", "comment", "12"]
    assert "already tracked" in bot.channels[MEMBER_CHANNEL].sent[-1]["content"]


def test_a_missing_label_files_without_it(tmp_path, monkeypatch):
    bot, draft_id = drafted(tmp_path, reply=IDEA)
    calls = fake_gh(monkeypatch, (1, "", "could not add label: 'enhancement' not found"),
        (0, "https://github.com/hoopsmc/HOI4-Mod-Setup/issues/5", ""))
    ok, _url = asyncio.run(issue_drafts.file_draft(bot, draft_id))
    assert ok and "--label" not in calls[1]
    assert "label" in bot.issue_draft_store.get(draft_id)["note"]


def test_a_failed_filing_keeps_the_draft_waiting(tmp_path, monkeypatch):
    bot, draft_id = drafted(tmp_path)
    fake_gh(monkeypatch, (1, "", "HTTP 401"))
    ok, text = asyncio.run(issue_drafts.file_draft(bot, draft_id))
    assert not ok and "still waiting" in text
    assert bot.issue_draft_store.get(draft_id)["state"] == "pending"
    assert bot.channels[MEMBER_CHANNEL].sent == []


def test_discard_tells_nobody(tmp_path, monkeypatch):
    bot, draft_id = drafted(tmp_path)
    calls = fake_gh(monkeypatch)
    interaction = Interaction(OWNER_ID)
    asyncio.run(issue_drafts.handle_button(bot, interaction, act="discard", draft_id=draft_id))
    assert bot.issue_draft_store.get(draft_id)["state"] == "discarded"
    assert calls == [] and bot.channels[MEMBER_CHANNEL].sent == [] and bot.dms == []
    assert interaction.edits[-1]["view"] is None


def test_a_report_author_gets_the_link_by_dm(tmp_path, monkeypatch):
    bot, draft_id = drafted(tmp_path, source="report", kind_hint="bug")
    fake_gh(monkeypatch, (0, "https://github.com/hoopsmc/hoi4-agent-tools/issues/8", ""))
    asyncio.run(issue_drafts.file_draft(bot, draft_id))
    assert bot.dms == [(MEMBER_ID, issue_drafts.member_text(bot.issue_draft_store.get(draft_id),
        "https://github.com/hoopsmc/hoi4-agent-tools/issues/8"))]


# --- caps and switches ------------------------------------------------------------------------------------------

def test_the_member_cap_stops_drafts_before_the_model(tmp_path):
    bot = make_bot(tmp_path, issue_drafts_member_daily_cap=2)
    recognise(bot, model(BUG))
    recognise(bot, model(IDEA))
    complete = model(BUG)
    outcome = recognise(bot, complete)
    assert outcome.status == "capped" and "member" in outcome.reason and complete.seen == []
    other = recognise(bot, model(BUG), member_id=MEMBER_ID + 1)
    assert other.status == "drafted"


def test_the_daily_cap_counts_every_member(tmp_path):
    bot = make_bot(tmp_path, issue_drafts_daily_cap=2)
    recognise(bot, model(BUG), member_id=1001)
    recognise(bot, model(BUG), member_id=1002)
    outcome = recognise(bot, model(BUG), member_id=1003)
    assert outcome.status == "capped" and outcome.reason == "daily cap reached"


@pytest.mark.parametrize("overrides", [
    {"issue_drafts_channel_id": 0},
    {"issue_drafts_enabled": False},
    {"issue_drafts_routes": ""},
])
def test_the_feature_is_off_without_its_channel_or_switch(tmp_path, overrides):
    bot = make_bot(tmp_path, **overrides)
    complete = model(BUG)
    outcome = recognise(bot, complete)
    assert outcome.status == "off" and complete.seen == []
    assert bot.channels[REVIEW_CHANNEL].sent == []


def test_the_feature_is_off_without_github_credentials(tmp_path):
    bot = make_bot(tmp_path)
    assert issue_drafts.readiness(bot.settings, gh_path=False) == (
        False, "the GitHub CLI (gh) is not on this host, so nothing could be filed")
    assert issue_drafts.readiness(bot.settings, gh_path="/usr/bin/gh") == (True, "ok")


def test_the_owner_is_never_drafted(tmp_path):
    bot = make_bot(tmp_path)
    complete = model(BUG)
    assert recognise(bot, complete, member_id=OWNER_ID).status == "none" and complete.seen == []


def test_the_word_gate_before_any_model_call():
    assert issue_drafts.looks_like_report("The agent tools render keeps failing with an error on my tree")
    assert issue_drafts.looks_like_report("It would be great if imagegen could make flags too, please add it")
    assert not issue_drafts.looks_like_report("good morning everyone, how was the weekend?")
    assert not issue_drafts.looks_like_report("my car is broken and I cannot drive to work today")
    assert issue_drafts.looks_like_report("this is broken and I cannot get past it at all", support_channel=True)


def test_report_replies():
    assert issue_drafts.report_reply(issue_drafts.Outcome("drafted")) == issue_drafts.REVIEW_TEXT
    assert "Which tool?" in issue_drafts.report_reply(issue_drafts.Outcome("question", question="Which tool?"))
    assert "limit" in issue_drafts.report_reply(issue_drafts.Outcome("capped"))
    assert "in the server" in issue_drafts.report_reply(issue_drafts.Outcome("off", "direct messages are never drafted"))


# --- the support path and the /issue form -----------------------------------------------------------------------

def test_a_support_answer_makes_a_draft_and_files_nothing(tmp_path, monkeypatch):
    from chaosx_bot import bot as bot_module

    bot = make_bot(tmp_path)
    github_calls: list[str] = []

    async def forbidden(*args, **kwargs):
        github_calls.append("write")
        return True, ""

    async def completion(**kwargs):
        return SimpleNamespace(stdout=json.dumps(BUG))

    search, similar = github()
    monkeypatch.setattr(bot_module, "_public_model_completion", completion)
    monkeypatch.setattr(bot_module, "search_github_issues", search)
    monkeypatch.setattr(bot_module, "find_similar_github_issues", similar)
    monkeypatch.setattr(bot_module, "create_github_issue", forbidden)
    monkeypatch.setattr(issue_drafts.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(bot_module.help_center, "load_playbook", lambda: "")

    async def audit(**kwargs):
        return None

    bot.store = SimpleNamespace(audit=audit)
    bot.settings.ask_model = "m"
    bot.settings.hermes_timeout_seconds = 60
    message = SimpleNamespace(id=55, author=SimpleNamespace(id=MEMBER_ID), guild=SimpleNamespace(id=7),
        channel=bot.channels[MEMBER_CHANNEL], jump_url="https://discord.com/channels/7/8/55")
    asyncio.run(bot_module.maybe_file_auto_issue(bot, message, conversation="render broken", answer="Try again"))
    assert github_calls == []
    assert len(bot.channels[REVIEW_CHANNEL].sent) == 1


def test_the_issue_form_becomes_a_draft_when_auto_file_is_off(tmp_path, monkeypatch):
    from chaosx_bot import bot as bot_module

    bot = make_bot(tmp_path)
    monkeypatch.setattr(issue_drafts.shutil, "which", lambda name: "/usr/bin/gh")

    async def lookup(*args, **kwargs):
        return True, [], ""

    async def review(*args, **kwargs):
        return True, "APPROVED: clear", None

    async def forbidden(*args, **kwargs):
        raise AssertionError("the form must not file directly while auto-file is off")

    audits: list[dict] = []

    async def audit(**kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(bot_module, "find_similar_github_issues", lookup)
    monkeypatch.setattr(bot_module, "ai_review_issue_report", review)
    monkeypatch.setattr(bot_module, "create_github_issue", forbidden)
    bot.store = SimpleNamespace(audit=audit)
    ok, result, _title = asyncio.run(bot_module.submit_validated_issue(
        bot, actor_id=MEMBER_ID, guild_id=7, channel_id=MEMBER_CHANNEL, reporter="marigold#0001", issue_type="crash",
        title="Game closes on the new event", description="The game closes when the event fires in 1950.",
        error_log_lines=r"crash in C:\Users\marigold\Documents\Paradox", project_key="chaos-redux", relaxed=True,
    ))
    assert ok and result == issue_drafts.REVIEW_TEXT
    draft = bot.issue_draft_store.get(1)
    assert draft["repo"] == "hoopsmc/Chaos-Redux" and draft["kind"] == "bug" and draft["source"] == "form"
    assert "marigold" not in draft["body"] and "## Error output" in draft["body"]


def test_a_stale_issue_drafts_table_from_storage_is_replaced(tmp_path):
    """storage.py used to create its own issue_drafts table; the draft store must not trip over it."""
    import sqlite3

    db_path = tmp_path / "stale.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        "CREATE TABLE issue_drafts (draft_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, actor_id INTEGER NOT NULL,"
        " guild_id INTEGER, channel_id INTEGER, summary TEXT NOT NULL, body TEXT NOT NULL,"
        " status TEXT NOT NULL DEFAULT 'draft');"
    )
    conn.commit()
    conn.close()

    store = issue_drafts.DraftStore(db_path)
    draft_id = store.add(member_id=MEMBER_ID, source="message", kind="bug", project_key="agent-tools",
                         repo="hoopsmc/hoi4-agent-tools", action="create", title="Render fails", body="x" * 60)
    assert draft_id == 1
    assert store.count_day(member_id=MEMBER_ID) == 1


# --- auto-file (Hoops, 2026-12-24: the bot files the reports it finds itself) -----------------------------------


def test_a_recognised_report_is_filed_without_any_click(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, issue_drafts_auto_file=True)
    calls = fake_gh(monkeypatch, (0, "https://github.com/hoopsmc/hoi4-agent-tools/issues/77\n", ""))
    outcome = recognise(bot, model(BUG))
    assert outcome.status == "filed" and outcome.reason == "issue"
    assert outcome.url == "https://github.com/hoopsmc/hoi4-agent-tools/issues/77"
    assert calls[0][:4] == ["issue", "create", "--repo", "hoopsmc/hoi4-agent-tools"]
    draft = bot.issue_draft_store.get(outcome.draft_id)
    assert draft["state"] == "filed" and draft["result_url"].endswith("/issues/77")
    reply = bot.channels[MEMBER_CHANNEL].sent[-1]
    assert reply["reply_to"] == 55 and "issues/77" in reply["content"]
    record = bot.channels[REVIEW_CHANNEL].sent[-1]
    assert record.get("view") is None and "issues/77" in record["embed"].fields[-1].value


def test_a_failed_auto_filing_falls_back_to_the_review_channel(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, issue_drafts_auto_file=True)
    fake_gh(monkeypatch, (1, "", "HTTP 401"))
    outcome = recognise(bot, model(BUG))
    assert outcome.status == "drafted" and outcome.url == ""
    draft = bot.issue_draft_store.get(outcome.draft_id)
    assert draft["state"] == "pending" and "HTTP 401" in draft["note"]
    assert bot.channels[REVIEW_CHANNEL].sent[-1].get("view") is not None  # File / Edit / Discard stay
    assert bot.channels[MEMBER_CHANNEL].sent == []


def test_a_duplicate_report_files_a_comment_automatically(tmp_path, monkeypatch):
    open_issue = SimilarGitHubIssue(12, "Focus render stops", "", "https://github.com/hoopsmc/hoi4-agent-tools/issues/12",
        "OPEN", 0.9)
    bot = make_bot(tmp_path, issue_drafts_auto_file=True)
    calls = fake_gh(monkeypatch, (0, "https://github.com/hoopsmc/hoi4-agent-tools/issues/12#issuecomment-1", ""))
    outcome = recognise(bot, model(BUG), found=[open_issue])
    assert outcome.status == "filed" and outcome.reason == "comment"
    assert calls[0][:3] == ["issue", "comment", "12"]
    assert "already tracked" in bot.channels[MEMBER_CHANNEL].sent[-1]["content"]


def test_the_report_command_reply_carries_the_filed_link():
    outcome = issue_drafts.Outcome("filed", "issue", project_key="agent-tools", kind="bug",
        url="https://github.com/hoopsmc/hoi4-agent-tools/issues/77")
    reply = issue_drafts.report_reply(outcome)
    assert "now an issue" in reply and "issues/77" in reply


def test_the_issue_form_files_right_away_by_default(tmp_path, monkeypatch):
    from chaosx_bot import bot as bot_module

    bot = make_bot(tmp_path, issue_drafts_auto_file=True)
    monkeypatch.setattr(issue_drafts.shutil, "which", lambda name: "/usr/bin/gh")
    fake_gh(monkeypatch, (0, "https://github.com/hoopsmc/Chaos-Redux/issues/400\n", ""))

    async def lookup(*args, **kwargs):
        return True, [], ""

    async def review(*args, **kwargs):
        return True, "APPROVED: clear", None

    audits: list[dict] = []

    async def audit(**kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(bot_module, "find_similar_github_issues", lookup)
    monkeypatch.setattr(bot_module, "ai_review_issue_report", review)
    bot.store = SimpleNamespace(audit=audit)
    ok, result, _title = asyncio.run(bot_module.submit_validated_issue(
        bot, actor_id=MEMBER_ID, guild_id=7, channel_id=MEMBER_CHANNEL, reporter="marigold#0001", issue_type="crash",
        title="Game closes on the new event", description="The game closes when the event fires in 1950.",
        error_log_lines=r"crash in C:\Users\marigold\Documents\Paradox", project_key="chaos-redux",
        relaxed=True,
    ))
    assert ok and result == "https://github.com/hoopsmc/Chaos-Redux/issues/400"
    draft = bot.issue_draft_store.get(1)
    assert draft["state"] == "filed"
    # the ephemeral confirmation carries the link; no DM and no channel post
    assert bot.dms == [] and bot.channels[MEMBER_CHANNEL].sent == []
