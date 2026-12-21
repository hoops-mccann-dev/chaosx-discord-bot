"""Server text and command consistency: server_map, sticky panels, /preview, /playtest queue, tool releases."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest

from chaosx_bot import bot as bot_module
from chaosx_bot import server_map, sticky, tool_releases, welcome
from chaosx_bot.bot import ChaosXBot, community_help_text, register_commands
from chaosx_bot.config import Settings


def _bot() -> ChaosXBot:
    bot = ChaosXBot(Settings(discord_token="dummy", command_guild_id=None, allowed_guild_id=None))
    register_commands(bot)
    return bot


def _member_texts() -> dict[str, str]:
    return {
        "guide": server_map.render_server_guide(),
        "info_help": server_map.render_info_help(),
        "help": community_help_text(),
        "ask_howto": welcome.HELP_EPHEMERAL,
        "dm_pointers": "\n".join(server_map.welcome_dm_pointers(welcome.YOUTUBE_URL)),
        "issue_panel": server_map.render_issue_panel(),
    }


# --- A: one source for server text --------------------------------------------------------------------------


def test_managed_posts_fit_discord_and_use_channel_mentions():
    for managed in server_map.MANAGED_MESSAGES:
        text = managed.render()
        assert len(text) <= server_map.DISCORD_MESSAGE_LIMIT, managed.key
    guide = server_map.render_server_guide()
    for channel in server_map.CHANNELS:
        listed = f"<#{channel.id}> — {channel.purpose}" in guide
        assert listed == channel.in_guide, channel.name
    for section in server_map.GUIDE_SECTIONS:
        if section.category_id:
            assert f"**<#{section.category_id}>**" in guide
    # Channels are always linked, never written as bare #names.
    assert "#help-center" not in guide and "#bot-spam" not in guide
    assert len(server_map.render_issue_panel()) <= server_map.DISCORD_MESSAGE_LIMIT


def test_guide_keeps_the_live_layout():
    guide = server_map.render_server_guide()
    assert guide.startswith("**Chaos Redux server guide**\n\n• <#1395470053574574202> — New member reception.\n\n")
    community = guide.index("**<#1395459672055480342>**")
    vibe = guide.index("**<#1507114984629473433>**")
    jam = guide.index("**<#1576588368249233408>**")
    # Help center is the last Community channel, right below introduce-yourself (Hoops 2026-12-05).
    intro, help_center = (guide.index(f"<#{c.id}>", community) for c in (server_map.INTRODUCTIONS, server_map.HELP_CENTER))
    assert community < intro < help_center < guide.index("**<#", community + 1)
    order = [guide.index(f"<#{c.id}>", vibe) for c in (server_map.VIBE_CODING, server_map.SKILLS_FORUM,
                                                         server_map.MODDING_IDEAS)]
    assert order == sorted(order) and order[-1] < jam
    assert server_map.HELP_CENTER not in next(s for s in server_map.GUIDE_SECTIONS if s.title == "Vibe-coding").channels


def test_modding_jam_is_its_own_section_after_vibe_coding():
    titles = [section.title for section in server_map.GUIDE_SECTIONS]
    assert titles.index("Modding jam") == titles.index("Vibe-coding") + 1
    jam = next(s for s in server_map.GUIDE_SECTIONS if s.title == "Modding jam")
    assert jam.category_id == 1576588368249233408 and jam.role_id == 1576588364658909274
    assert {c.id for c in jam.channels} == {
        1576588369302126693, 1576583812031193298, 1576588371902595283,
        1576588373093777408, 1576588374523773100, 1576588376063348808,
    }
    guide = server_map.render_server_guide()
    assert "**<#1576588368249233408>** — tick or untick **Modding jams** in Channels & Roles to show or hide it." in guide
    vibe = next(s for s in server_map.GUIDE_SECTIONS if s.title == "Vibe-coding")
    assert server_map.JAM_INFO not in vibe.channels


def test_every_public_command_is_documented_and_no_retired_name_remains():
    bot = _bot()
    names = {command.name for command in bot.tree.get_commands()}
    assert names == set(server_map.PUBLIC_COMMANDS) | {"admin"}
    texts = _member_texts()
    for command in server_map.PUBLIC_COMMANDS:
        if command == "help":
            assert "`/help`" in texts["info_help"]
            continue
        assert f"/{command}" in texts["help"], command
        assert f"/{command}" in texts["info_help"], command
    for key, text in texts.items():
        for retired in server_map.RETIRED_COMMANDS:
            assert not re.search(re.escape(retired) + r"(?![\w-])", text), (key, retired)


def test_help_text_lives_in_server_map():
    from chaosx_bot.resources import help_resources_section

    assert community_help_text() == server_map.render_help_text(help_resources_section())
    assert "### Links" in community_help_text()


def test_welcome_uses_server_map_pointers():
    assert welcome.HELP_EPHEMERAL == server_map.ask_howto_text()
    assert welcome.HELP_CENTER_CHANNEL_ID == server_map.HELP_CENTER.id
    member = SimpleNamespace(id=42, display_name="Tester", bot=False, roles=[])
    dm = welcome.build_welcome_dm(member)
    for line in server_map.welcome_dm_pointers(welcome.YOUTUBE_URL):
        assert line in dm
    assert len(dm) < 1800


class _FakeMessage:
    def __init__(self, content: str):
        self.content = content
        self.edits: list[str] = []

    async def edit(self, *, content: str) -> None:
        self.edits.append(content)
        self.content = content


async def test_sync_edits_only_when_the_live_text_differs():
    live = {
        m.message_id: _FakeMessage("old text") for m in server_map.MANAGED_MESSAGES
    }

    async def fetch(_channel_id: int, message_id: int):
        return live[message_id]

    first = await server_map.sync_managed_messages(fetch)
    assert [r.action for r in first] == ["edited"] * len(server_map.MANAGED_MESSAGES)
    for managed in server_map.MANAGED_MESSAGES:
        assert live[managed.message_id].content == managed.render()
    second = await server_map.sync_managed_messages(fetch)
    assert [r.action for r in second] == ["unchanged"] * len(server_map.MANAGED_MESSAGES)
    assert all(len(m.edits) == 1 for m in live.values())


async def test_sync_never_posts_an_overlong_or_missing_message():
    too_long = server_map.ManagedMessage("big", 1, 2, lambda: "x" * 2001)
    missing = server_map.ManagedMessage("gone", 1, 3, lambda: "fine")
    message = _FakeMessage("old")

    async def fetch(_channel_id: int, message_id: int):
        if message_id == 3:
            raise LookupError("Unknown Message")
        return message

    results = await server_map.sync_managed_messages(fetch, messages=(too_long, missing))
    assert [r.action for r in results] == ["too_long", "missing"]
    assert message.edits == []


async def test_sync_dry_run_does_not_edit():
    message = _FakeMessage("old")

    async def fetch(_c: int, _m: int):
        return message

    results = await server_map.sync_managed_messages(fetch, dry_run=True)
    assert {r.action for r in results} == {"would_edit"}
    assert message.edits == []


# --- B: sticky #issues panel --------------------------------------------------------------------------------

BOT_ID = 999


class _Msg:
    _next = 1

    def __init__(self, channel, author_id: int, content: str, pinned: bool = False):
        self.id = _Msg._next
        _Msg._next += 1
        self.channel = channel
        self.author = SimpleNamespace(id=author_id)
        self.content = content
        self.pinned = pinned

    async def delete(self) -> None:
        self.channel.messages.remove(self)
        self.channel.deleted.append(self.id)


class _Channel:
    def __init__(self, channel_id: int):
        self.id = channel_id
        self.messages: list[_Msg] = []  # oldest first
        self.deleted: list[int] = []
        self.sent: list[tuple[str, object]] = []

    def post(self, author_id: int, content: str, pinned: bool = False) -> _Msg:
        message = _Msg(self, author_id, content, pinned)
        self.messages.append(message)
        return message

    async def send(self, content: str, view=None, allowed_mentions=None) -> _Msg:
        self.sent.append((content, view))
        return self.post(BOT_ID, content)

    async def history(self, limit: int = 50):
        for message in list(reversed(self.messages))[:limit]:
            yield message


def _spec(channel_id: int, quiet: float = 90.0) -> sticky.StickySpec:
    return sticky.StickySpec(
        key="issues_panel",
        channel_id=channel_id,
        content=server_map.render_issue_panel(),
        view_factory=lambda: "VIEW",
        marker=server_map.ISSUE_PANEL_MARKER,
        quiet_seconds=quiet,
    )


async def test_sticky_reposts_at_the_bottom_and_removes_old_panels():
    channel = _Channel(1)
    old = channel.post(BOT_ID, server_map.render_issue_panel(), pinned=True)
    channel.post(5, "my setup fails at the MCP step")
    channel.post(BOT_ID, "Try Update → Repair.")  # a normal bot answer is not a panel
    panels = sticky.StickyPanels([_spec(1)], log=lambda _line: None)
    assert await panels.ensure_bottom(_spec(1), channel, bot_user_id=BOT_ID) == "reposted"
    assert old.id in channel.deleted
    assert channel.messages[-1].content.startswith(server_map.ISSUE_PANEL_MARKER)
    assert channel.sent[-1][1] == "VIEW"
    assert sum(1 for m in channel.messages if m.content.startswith(server_map.ISSUE_PANEL_MARKER)) == 1
    # Idempotent: already at the bottom, nothing to do.
    assert await panels.ensure_bottom(_spec(1), channel, bot_user_id=BOT_ID) == "unchanged"
    assert len(channel.sent) == 1


async def test_sticky_replaces_a_pinned_panel_and_dedupes():
    channel = _Channel(1)
    channel.post(BOT_ID, server_map.render_issue_panel())
    channel.post(BOT_ID, server_map.render_issue_panel())
    panels = sticky.StickyPanels([_spec(1)], log=lambda _line: None)
    assert await panels.ensure_bottom(_spec(1), channel, bot_user_id=BOT_ID) == "deduplicated"
    assert len(channel.messages) == 1 and not channel.sent

    pinned = _Channel(2)
    pinned.post(BOT_ID, server_map.render_issue_panel(), pinned=True)
    assert await panels.ensure_bottom(_spec(2), pinned, bot_user_id=BOT_ID) == "reposted"
    assert len(pinned.messages) == 1 and not pinned.messages[0].pinned


async def test_sticky_waits_for_quiet_and_ignores_its_own_panel():
    channel = _Channel(1)
    spec = _spec(1, quiet=0.05)
    panels = sticky.StickyPanels([spec], log=lambda _line: None)
    for text in ("one", "two", "three"):
        assert panels.note_message(channel.post(5, text), bot_user_id=BOT_ID)
        await asyncio.sleep(0.01)
    assert not channel.sent  # still inside the quiet window
    await asyncio.sleep(0.12)
    assert len(channel.sent) == 1  # one re-post for the whole burst
    panel = channel.messages[-1]
    assert not panels.note_message(panel, bot_user_id=BOT_ID)
    other = _Channel(77)
    assert not panels.note_message(other.post(5, "elsewhere"), bot_user_id=BOT_ID)


def test_bot_registers_the_issues_sticky_spec():
    bot = _bot()
    spec = bot.sticky.spec_for(bot.settings.issues_channel_id)
    assert spec is not None
    assert spec.content == server_map.render_issue_panel()
    view = spec.view_factory()
    assert any(getattr(item, "custom_id", "") == "chaosx:issue:open" for item in view.children)


async def test_issue_form_submit_does_not_announce_in_the_channel(monkeypatch):
    async def fake_submit(*_args, **_kwargs):
        return True, "https://github.com/hoops-mccann-dev/Chaos-Redux/issues/1", "title"

    monkeypatch.setattr(bot_module, "submit_validated_issue", fake_submit)
    bot = _bot()
    modal = bot_module.IssueFormModal(bot)
    channel_sends: list[str] = []
    followups: list[tuple[str, bool]] = []

    class _Response:
        async def defer(self, **_kwargs):
            return None

    class _Followup:
        async def send(self, content, ephemeral=False, **_kwargs):
            followups.append((content, ephemeral))

    class _ChannelSpy:
        async def send(self, content, **_kwargs):
            channel_sends.append(content)

    interaction = SimpleNamespace(
        response=_Response(),
        followup=_Followup(),
        channel=_ChannelSpy(),
        user=SimpleNamespace(id=5),
        guild_id=1,
        channel_id=server_map.ISSUES.id,
    )
    await modal.on_submit(interaction)
    assert channel_sends == []
    assert followups and followups[0][1] is True and "issues/1" in followups[0][0]


# --- C: fewer commands --------------------------------------------------------------------------------------


def test_preview_and_playtest_queue_shape():
    bot = _bot()
    commands = {command.name: command for command in bot.tree.get_commands()}
    preview = commands["preview"]
    params = {p.name: p for p in preview.parameters}
    assert [c.name for c in params["type"].choices] == [label for label, _ in server_map.PREVIEW_TYPES]
    assert params["type"].required and not params["query"].required and not params["view"].required
    assert [c.value for c in params["view"].choices] == [value for _, value in bot_module.TECH_VIEW_CHOICES]
    playtest = commands["playtest"]
    sub = {command.name for command in playtest.commands}
    assert set(server_map.PLAYTEST_MEMBER_SUBCOMMANDS) <= sub


@pytest.mark.parametrize(
    "kind,handler",
    [
        ("focus", "send_focus_tree_lookup"),
        ("chain", "send_event_chain_lookup"),
        ("gui", "send_scripted_gui_lookup"),
        ("window", "send_ui_preview_lookup"),
    ],
)
async def test_preview_dispatches_to_the_existing_handlers(monkeypatch, kind, handler):
    calls = []

    async def fake(_bot, _interaction, query):
        calls.append(query)

    monkeypatch.setattr(bot_module, handler, fake)
    await bot_module.dispatch_preview(object(), object(), kind, "  GER  ")
    assert calls == ["GER"]


async def test_preview_tech_maps_query_to_target(monkeypatch):
    calls = []

    async def fake(_bot, _interaction, view, target=""):
        calls.append((view, target))

    monkeypatch.setattr(bot_module, "send_tech_lookup", fake)
    await bot_module.dispatch_preview(object(), object(), "tech", "", "")
    await bot_module.dispatch_preview(object(), object(), "tech", "infantry_weapons", "")
    await bot_module.dispatch_preview(object(), object(), "tech", "land_doctrine", "folder")
    assert calls == [("summary", ""), ("technology", "infantry_weapons"), ("folder", "land_doctrine")]


async def test_preview_without_query_asks_for_one():
    sent = []

    class _Response:
        async def send_message(self, content, ephemeral=False):
            sent.append((content, ephemeral))

    await bot_module.dispatch_preview(object(), SimpleNamespace(response=_Response()), "focus", "")
    assert sent and sent[0][1] is True and "query" in sent[0][0]


# --- D: tool releases in /status and /modding ---------------------------------------------------------------


def test_tool_section_lists_every_tool_with_links():
    releases = {
        "mod-setup": {"tag": "v1.4.0", "url": "https://github.com/hoops-mccann-dev/HOI4-Mod-Setup/releases/tag/v1.4.0",
                      "published_at": "2026-11-20T10:00:00Z"},
        "imagegen": None,
    }
    text = tool_releases.render_section(releases)
    assert text.startswith("### Modding tools")
    assert "**HOI4 Agentic Setup** — [v1.4.0](<https://github.com/hoops-mccann-dev/HOI4-Mod-Setup/releases/tag/v1.4.0>) · 2026-11-20" in text
    assert "**hoi4-imagegen** — no release yet" in text
    for project in tool_releases.tool_projects():
        assert project.repo in text or project.key == "mod-setup"
    assert "Chaos Redux" not in text and "chaosx-discord-bot" not in text
    assert len(text.splitlines()) == 1 + len(tool_releases.tool_projects())


async def test_tool_release_cache_fetches_once_per_ttl_and_serves_stale():
    calls: list[str] = []
    now = [0.0]

    async def fetch(repo: str):
        calls.append(repo)
        return {"tag": f"v{len(calls)}", "url": "", "published_at": ""}

    cache = tool_releases.ToolReleaseCache(fetch, ttl=3600, clock=lambda: now[0])
    first = await cache.get()
    n = len(tool_releases.tool_projects())
    assert len(calls) == n and first
    await cache.get()
    assert len(calls) == n  # cached
    now[0] = 4000
    stale = await cache.get()
    assert stale == first  # served immediately
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(calls) == 2 * n  # background refresh ran


async def test_tool_release_cache_cold_timeout_returns_none():
    async def slow(_repo: str):
        await asyncio.sleep(1)
        return None

    cache = tool_releases.ToolReleaseCache(slow)
    assert await cache.get(timeout=0.01) is None
    assert "releases" in tool_releases.render_section(None)
