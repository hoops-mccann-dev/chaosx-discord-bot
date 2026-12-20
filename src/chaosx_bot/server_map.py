"""One source for the server's own text: the channel map, the #info posts and the help pointers.

Hoops, 2026-11-29: the #info guide, the community-help post, `/help` and the welcome DM each carried their own copy of
the channel list and the command names, and they drifted (renamed commands, a moved channel). Everything that names a
channel or a member command for members now renders from this module:

- `CHANNELS` / `GUIDE_SECTIONS` — every public channel: id, name, one-line purpose, and the category it sits under.
- `render_server_guide()` — the "Chaos Redux server guide" post in #info.
- `render_info_help()` — the "## ChaosX community help" post in #info (the short version of `/help`).
- `render_help_text()` — the full `/help` text.
- `ask_howto_text()` / `welcome_dm_pointers()` — the help pointers in the welcome DM and its "How to ask me" button.

`MANAGED_MESSAGES` lists the live posts the bot keeps in sync: on startup and once a day it compares each rendered
text with the live message and edits it only when they differ (`sync_managed_messages`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

logger = logging.getLogger("chaosx.server_map")

GUILD_ID = 1395459671598436533
DISCORD_MESSAGE_LIMIT = 2000


@dataclass(frozen=True)
class Channel:
    id: int
    name: str
    purpose: str
    kind: str = "text"  # text | forum | voice | announcement
    in_guide: bool = True  # listed in the #info guide (some opt-in channels are only reachable, not listed)


@dataclass(frozen=True)
class Section:
    """One block of the guide: a category heading (or none) and its channels in guide order."""

    category_id: int | None
    title: str
    channels: tuple[Channel, ...]
    note: str = ""  # shown after the category heading, e.g. how to opt in
    role_id: int | None = None  # role that unlocks an opt-in category


# --- Channels ------------------------------------------------------------------------------------------------
# Ids are Discord's; names are the live channel names; purposes are the one-liners members read in #info.

WELCOME = Channel(1395470053574574202, "👋┃welcome", "New member reception.")

RULES = Channel(1395464062367698974, "📕┃rules", "Server rules.")
ANNOUNCEMENTS = Channel(1395467364916662392, "🔔┃announcements", "Official announcements.", "announcement")
INFO = Channel(1396027815786188890, "ℹ️┃info", "Server and project info.")
COMMITS = Channel(
    1411735816975421640,
    "👾┃git-commits",
    "Repo commits; opt in via Channels & Roles.",
)
# #git-commits is opt-in (Hoops, 2026-12-07): @everyone cannot view it, this role can. Nobody is given it automatically;
# members tick "Git commits" in Channels & Roles (an onboarding prompt that is not part of the join flow).
COMMITS_ROLE_ID = 1579458318504558632
UPDATES = Channel(1516054706286235768, "⭐┃updates", "Mod and tool releases, devlogs, workflow changes.")
# Hoops' posts from everywhere else, pulled in by social_feed.py (2026-12-08). Visible to @everyone by default
# (Hoops: "make the channel visible for all users, they can later make it invisible"); the "No social posts" role
# denies View, so ticking it in Channels & Roles -> Optional channels hides the channel again.
SOCIAL_POSTS = Channel(
    1579787077665427506,
    "📡┃social-posts",
    "Hoops' posts elsewhere; hide it in Channels & Roles.",
)
SOCIAL_POSTS_ROLE_ID = 1579788037733355601

GENERAL = Channel(1395459672055480344, "💬┃jazz-and-conversation", "General Chaos Redux conversation.")
LORE = Channel(1395469248440045761, "📖┃mod-lore", "Mod lore and event connections.")
MEMES = Channel(1395467818761453649, "😂┃memes-images-links", "Chaos Redux/HOI4 memes, images and links.")
INTRODUCTIONS = Channel(1523951448063479930, "🙋🏻‍♂️┃introduce-yourself", "Introduce yourself.")

EVENT_IDEAS = Channel(
    1395464994639839356, "💡┃event-ideas", "One idea per post (`/event-idea`).", "forum"
)
SUGGESTIONS = Channel(
    1395465288698298479, "🤔┃general-suggestions", "Suggestions for the mod, tools or server (`/suggestion`)."
)
ISSUES = Channel(
    1490285093955309850,
    "⚠️┃issues",
    "Bugs and requests: **Report an issue** / `/issue`.",
)
TESTING = Channel(1515282653736079381, "🔎┃testers-hub", "Testing queue (`/playtest queue`) and reports.")

HELP_CENTER = Channel(
    1576569379028598914,
    "🆘┃help-center",
    "**Ask anything, no mention needed.** Tools, setup, workflow, the mod, the server.",
)
VIBE_CODING = Channel(1507115022537461861, "💻┃vibe-coding-general", "Vibe-coding and dev discussion.")
SKILLS_FORUM = Channel(1564173204858085480, "🧙‍♂️┃skills-tools-workflows", "Skills, tools and workflows forum.", "forum")
MODDING_IDEAS = Channel(1524417325988577352, "💩┃modding-ideas-challenges", "Modding ideas and challenges.", "forum")
# Modding jam: a role-gated category (Hoops, 2026-11-29). Everyone in the server on 2026-11-29 got the
# "Interest · Modding jams" role once; new members opt in (onboarding or Channels & Roles → "Modding jams").
JAM_ANNOUNCEMENTS = Channel(
    1576588369302126693, "📣┃jam-announcements", "Jam news: start dates, themes, deadlines and winners.",
    "announcement", in_guide=False,
)
JAM_INFO = Channel(1576583812031193298, "📜┃jam-info", "How jams work, prizes and the current status.")
JAM_DISCUSSION = Channel(1576588371902595283, "💬┃jam-discussion", "Talk about the jam.", in_guide=False)
JAM_IDEAS = Channel(1576588373093777408, "💡┃jam-ideas", "Jam theme and challenge ideas.", in_guide=False)
JAM_GITHUB = Channel(1576588374523773100, "🐙┃jam-github", "Repos and GitHub links for jam entries.", in_guide=False)
JAM_SUBMISSIONS = Channel(1576588376063348808, "📥┃jam-submissions", "One post per entry.", "forum")
MODDING_JAM = JAM_INFO  # the old #modding-jam channel became #jam-info
JAM_ROLE_ID = 1576588364658909274

VOICE_GENERAL = Channel(1395459672055480345, "🗣️┃general", "Multiplayer voice chat.", "voice")
VOICE_SECOND = Channel(1395466914246955069, "🏢┃custerdome", "Second voice channel.", "voice")
MULTIPLAYER = Channel(1396546837065765115, "👥┃multiplayer", "Multiplayer discussion.")

VOICE_CHAOSX = Channel(1553693069210165319, "🔴┃chaosx-live", "Talk to ChaosX by voice.", "voice")
BOT_SPAM = Channel(1396551514469699765, "🤖┃bot-spam", "Casual chat with ChaosX and other bots.")
OFF_TOPIC = Channel(1525485352742031400, "🗑️┃off-topic", "Off-topic discussion.")

CATEGORY_INFORMATION = 1523953849356914749
CATEGORY_COMMUNITY = 1395459672055480342
CATEGORY_SUGGESTIONS = 1395463433729741004
CATEGORY_VIBE_CODING = 1507114984629473433
CATEGORY_MODDING_JAM = 1576588368249233408
CATEGORY_MULTIPLAYER = 1395459672055480343
CATEGORY_MISC = 1395467543094886411

GUIDE_SECTIONS: tuple[Section, ...] = (
    Section(None, "Start", (WELCOME,)),
    Section(CATEGORY_INFORMATION, "Information", (RULES, ANNOUNCEMENTS, INFO, COMMITS, SOCIAL_POSTS, UPDATES)),
    # Help center sits under Community, right below introduce-yourself (Hoops 2026-12-05).
    Section(CATEGORY_COMMUNITY, "Community", (GENERAL, LORE, MEMES, INTRODUCTIONS, HELP_CENTER)),
    Section(CATEGORY_SUGGESTIONS, "Suggestions", (EVENT_IDEAS, SUGGESTIONS, ISSUES, TESTING)),
    Section(CATEGORY_VIBE_CODING, "Vibe-coding", (VIBE_CODING, SKILLS_FORUM, MODDING_IDEAS)),
    Section(
        CATEGORY_MODDING_JAM,
        "Modding jam",
        (JAM_ANNOUNCEMENTS, JAM_INFO, JAM_DISCUSSION, JAM_IDEAS, JAM_GITHUB, JAM_SUBMISSIONS),
        note="tick or untick **Modding jams** in Channels & Roles to show or hide it.",
        role_id=JAM_ROLE_ID,
    ),
    Section(CATEGORY_MULTIPLAYER, "Multiplayer", (VOICE_GENERAL, VOICE_SECOND, MULTIPLAYER)),
    Section(CATEGORY_MISC, "Miscellaneous", (VOICE_CHAOSX, BOT_SPAM, OFF_TOPIC)),
)

CHANNELS: tuple[Channel, ...] = tuple(channel for section in GUIDE_SECTIONS for channel in section.channels)
BY_ID: dict[int, Channel] = {channel.id: channel for channel in CHANNELS}


def mention(channel: Channel | int) -> str:
    return f"<#{channel.id if isinstance(channel, Channel) else int(channel)}>"


# --- Member commands -----------------------------------------------------------------------------------------
# Every public slash command, as members type it. A test checks this against the registered command tree, and that
# `/help` and the #info post both mention each one, so a renamed command cannot leave stale copy behind.

PREVIEW_TYPES: tuple[tuple[str, str], ...] = (
    ("Focus tree", "focus"),
    ("Event chain", "chain"),
    ("Tech tree", "tech"),
    ("Scripted GUI", "gui"),
    ("Interface window", "window"),
)

PUBLIC_COMMANDS: tuple[str, ...] = (
    "help",
    "ask",
    "memory",
    "usage-data",
    "link",
    "unlink",
    "modding",
    "event",
    "preview",
    "docs",
    "scenario",
    "cluster",
    "status",
    "tiers",
    "suggestion",
    "ideas",
    "event-idea",
    "issue",
    "report",
    "playtest",
)

PLAYTEST_MEMBER_SUBCOMMANDS: tuple[str, ...] = ("queue", "report", "summary")

# Old names, for tests and for anything that still quotes them: none of these may appear in member-facing text.
RETIRED_COMMANDS: tuple[str, ...] = (
    "/focus-tree",
    "/event-chain",
    "/tech-tree",
    "/scripted-gui",
    "/ui-preview",
    "/testing",
)


# --- #info: server guide -------------------------------------------------------------------------------------


def render_server_guide() -> str:
    """The "Chaos Redux server guide" post in #info: every public channel under its category."""
    blocks: list[str] = ["**Chaos Redux server guide**"]
    for section in GUIDE_SECTIONS:
        lines: list[str] = []
        if section.category_id is not None:
            note = f" — {section.note}" if section.note else ""
            lines.append(f"**{mention(section.category_id)}**{note}")
        lines.extend(f"• {mention(channel)} — {channel.purpose}" for channel in section.channels if channel.in_guide)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# --- #info: community help (short) and /help (full) ----------------------------------------------------------


def render_info_help() -> str:
    """The short "## ChaosX community help" post in #info. `/help` is the full version."""
    hc = mention(HELP_CENTER)
    return f"""## ChaosX community help

### Ask
- **{hc}** — the help center. Ask anything there without mentioning ChaosX: HOI4 Agentic Setup, the MCP tools, the agentic modding workflow, Chaos Redux, or this server. Post screenshots and error text.
- Anywhere else, mention `@ChaosX` with your question or use `/ask`. Reply to a ChaosX answer to keep the conversation going.
- `/modding` — quick overview of the agentic HOI4 modding tools and their latest releases.

### Look things up
- `/event`, `/scenario`, `/cluster` — catalog entries, with focus trees, event chains and scripted-GUI previews attached where they exist.
- `/preview` — focus trees, event chains, tech trees, scripted GUIs and interface windows, rendered from the mod files. `/docs` — HOI4 modding docs.
- `/status` — catalog totals and tool releases · `/playtest queue` — events that need testing · `/tiers` — chaos tiers and leaderboard.

### Report or suggest
- `/issue` — bug, crash or request for the mod or any tool, reviewed and sent to GitHub Issues (or press **Report an issue** in {mention(ISSUES)}).
- `/report` — a quick bug or idea for any tool, the website or the mod, written up for the maintainer's review.
- `/suggestion` — turn a rough suggestion into a clear review note.
- `/event-idea` — submit an event idea (form → private preview → post). `/ideas` — the idea pipeline.
- `/playtest report` / `/playtest summary` — testing notes.

### You
- `/memory` — see what ChaosX remembers about you, or wipe it. ⚙️ under any answer opens your settings.
- `/usage-data` — what ChaosX counts (anonymous daily question totals) to improve the modding tools, and how to opt out.
- `/link` — link your HOI4 Factory account so ChaosX can help with your setup privately; `/unlink` says how to undo it.

`/help` always shows the full, current list."""


def render_help_text(links_section: str = "") -> str:
    """The full `/help` text. `links_section` is the `### Links` body (resources.help_resources_section())."""
    hc = mention(HELP_CENTER)
    links = f"\n\n### Links\n{links_section}" if links_section else ""
    return f"""## ChaosX community help
Use ChaosX for Chaos Redux event info, scenario info, issue reports, testing notes, and cleaner idea/report drafts.

### Ask
- **{hc}** — the help center. Ask anything there without mentioning ChaosX: HOI4 Agentic Setup, the MCP tools, the agentic modding workflow, Chaos Redux, or this server. Post screenshots and error text; casual chat belongs in {mention(BOT_SPAM)}.
- Anywhere else, mention `@ChaosX` with your question or use `/ask`.
- `/modding` — quick overview of agentic HOI4 modding: the Agentic Setup app, both MCP servers, skills and portrait workflows, each tool's latest release, with buttons to ask further.
- ChaosX also answers **agentic HOI4 modding** questions: the HOI4 Agentic Setup app, the Agent Tools and Live Tools MCP servers, skills, and the ComfyUI portrait workflows. Installing them, which server does what, a setup that errors out, or an MCP server that will not start — ask the same way and it will walk you through it.
- Reply to a ChaosX answer to continue that conversation. ChaosX remembers what was discussed in that reply chain.

### Look things up
- `/event event:<id or name>` — event status, details, evolutions, and world-end scenario notes; related focus trees, event chains, and scripted-GUI previews are attached automatically.
- `/preview type:<type> query:<name>` — rendered views from the mod files. Types: **Focus tree** (event, country tag, country or tree name), **Event chain** (event id, name or internal event id), **Tech tree** (pick a `view`; `query` is the folder or technology), **Scripted GUI** (event, window or scripted-GUI name), **Interface window** (any window name or its .gui file).
- `/docs query:<script token or a few words>` — search the HOI4 modding documentation (game docs and the Paradox wiki) and quote the best section.
- `/scenario scenario:<SCN id or name>` — triggerable/manual scenario entry.
- `/cluster cluster:<id or name>` — event cluster summary with member event names.
- `/status` — project catalog totals and event breakdowns, plus each modding tool's latest release.
- `/tiers [scope:all|week]` — the server's chaos tiers and leaderboard: the chaos ladder, the most active members, and buttons for your own tier (private, only you see it) and to take yourself off the leaderboard.
  - Chat earns a little and is capped, so nobody levels up by spamming. Contributing earns far more, and work that gets accepted or reaches the mod earns most. Quality pays here, volume does not.
  - Each tier unlocks perks as you climb: your tier emoji on the leaderboard, priority review for ideas you post, a public credit when you contribute (Chaos Tier and up), and more. Ladder titles start above Chaos Tier - one to begin with, then more at every tier above. `My tier` lists your own perks and titles.
  - Reaching a tier also colours your name in the server with that tier's colour (the mod's own tier colours).

### Report or draft feedback
- `/issue` — report a bug, crash or request for **Chaos Redux or any of the modding tools** (pick the project: the mod, HOI4 Agentic Setup, Agent Tools, Live Tools, hoi4-imagegen, ComfyUI portraits, Agentic HOI4 Modding, or ChaosX). The **Report an issue** button in {mention(ISSUES)} opens the same form. ChaosX reviews the form and checks for duplicates, and the maintainer files it in that project's GitHub Issues. Bug/crash forms ask for the error text (`error.log` lines, or Copy diagnostics for Agentic Setup). Not sure it is a bug? Ask in {hc} first.
- `/report` — the quick way: pick Bug or Idea and describe it for any tool, the website or the mod in a sentence or two. ChaosX writes it up as an issue draft for the maintainer, and you get the GitHub link once it is filed.
- `/suggestion suggestion:<idea>` — uses AI to turn a rough suggestion into a clearer review note.
- `/event-idea` — opens a short form (the idea plus optional type, cluster, world-end link and evolution stages). The bot drafts it and shows you a private **preview**: `Post to forum` files it, `Edit` reopens the form with your text, `Discard` throws it away. Nothing is saved or posted until you press a button.
  - Filing earns a little chaos; if the idea is accepted into the plan or reaches the mod, the author earns more.
  - Near-duplicates are flagged in the preview, and there is a limit of 5 submissions a week so the queue stays reviewable.
- `/ideas` — the idea pipeline: how many ideas are waiting, what is planned, what is in the mod, and your own submissions. Buttons switch the view.

### Testing and playtest notes
- `/playtest queue` — events currently marked as needing testing, and the ballot for what gets tested next.
- `/playtest report observation:<text>` — record testing observations, quick notes, balance feel, weird behavior, or unclear feedback that is not ready to become a GitHub issue. Add `event_id` if the note is about one event.
- `/playtest summary` — show recent recorded playtest observations.

### You
- `/memory` — see what ChaosX remembers about you, or wipe it. ⚙️ under any answer opens your settings.
- `/usage-data` — what ChaosX counts (anonymous daily question totals) to improve the modding tools, and how to opt out.
- `/link` — link your HOI4 Factory account so ChaosX can help with your setup privately; `/unlink` says how to undo it.{links}

Tip: use `/ask` when you need a flexible explanation; use exact lookup commands for events, scenarios, clusters, status, and testing."""


# --- Welcome pointers ----------------------------------------------------------------------------------------


def ask_howto_text() -> str:
    """The welcome card's "How to ask me" answer."""
    return (
        "**How to ask me things.**\n\n"
        f"» Ask in {mention(HELP_CENTER)} — no mention needed there; I answer every question.\n"
        "» Anywhere else, mention me — `@ChaosX how do I test an event?` — or use `/ask` with your question.\n"
        "» Ask about events, scenarios, mechanics, testing, the mod, or agentic HOI4 modding and MCP tools.\n"
        "» I answer in the channel, and you can rate the answer with the thumbs if it helped or missed.\n"
        f"» `/help` lists every command; the server guide is in {mention(INFO)}.\n"
        "» `/memory` shows what I remember about you, and lets you wipe it."
    )


def welcome_dm_pointers(youtube_url: str) -> list[str]:
    """The tool bullets of the welcome DM's workflow section."""
    return [
        "- **HOI4 Agentic Setup** — prepares a mod for a coding agent and installs the rest: instructions, skills, "
        "subagents, an offline wiki of the game's rules, the MCP servers. Claude Code, Codex, Cursor and Copilot "
        "all work.",
        "- **Agent Tools** — builds and previews focus trees, events, decisions and maps, including a new world "
        "from a reference image. Finds the right rule in the docs, fixes broken script, tunes AI choices.",
        "- **Live Tools** — plays the real game so the agent can see what it built: loads a save, fires events, "
        "clicks through popups, runs time forward, reads the error log.",
        "- **HOI4 Imagegen** — makes focus icons, event pictures, portraits, flags and counters at the size, "
        "naming and format the game expects, then exports real DDS files.",
        f"- **Videos** — HOI4 modding from an empty folder to a mod that runs: {youtube_url}",
    ]


# --- #issues panel -------------------------------------------------------------------------------------------

ISSUE_PANEL_MARKER = "## 📝 Report an issue"


def render_issue_panel() -> str:
    """The sticky panel in #issues (the button is IssueOpenView, custom_id chaosx:issue:open)."""
    return (
        f"{ISSUE_PANEL_MARKER}\n\n"
        "For **Chaos Redux and every modding tool**: HOI4 Agentic Setup, HOI4 Agent Tools, HOI4 Live Tools, hoi4-imagegen, "
        "the ComfyUI portrait workflows, Agentic HOI4 Modding, and ChaosX itself.\n\n"
        "Press **Report an issue** below (or type `/issue`). One form opens: pick the project and the kind of report, "
        "write what happened, and paste the error text if you have it. ChaosX checks it, looks for duplicates, and "
        "files it in that project's GitHub.\n\n"
        f"Not sure it is a bug? Just describe it here or in {mention(HELP_CENTER)} — ChaosX answers without a mention, "
        "and files real bugs on GitHub for you."
    )


# --- Managed live messages -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ManagedMessage:
    key: str
    channel_id: int
    message_id: int
    render: Callable[[], str]


MANAGED_MESSAGES: tuple[ManagedMessage, ...] = (
    ManagedMessage("info_server_guide", INFO.id, 1526338776740139039, render_server_guide),
    ManagedMessage("info_community_help", INFO.id, 1526465816164438026, render_info_help),
)


@dataclass
class SyncResult:
    key: str
    action: str  # unchanged | edited | too_long | missing | failed
    detail: str = ""


async def sync_managed_messages(
    fetch: Callable[[int, int], Awaitable[Any]],
    *,
    messages: tuple[ManagedMessage, ...] = MANAGED_MESSAGES,
    dry_run: bool = False,
) -> list[SyncResult]:
    """Edit each managed post only when its live text differs from the rendered text.

    `fetch(channel_id, message_id)` returns a discord.py Message (anything with `.content` and `async edit(content=)`)
    or raises. Idempotent: a second run right after the first finds nothing to change.
    """
    results: list[SyncResult] = []
    for managed in messages:
        try:
            text = managed.render().strip()
        except Exception as exc:  # a broken renderer must never touch the live post
            results.append(SyncResult(managed.key, "failed", f"render {type(exc).__name__}: {exc}"))
            continue
        if len(text) > DISCORD_MESSAGE_LIMIT:
            results.append(SyncResult(managed.key, "too_long", f"{len(text)} chars"))
            continue
        try:
            message = await fetch(managed.channel_id, managed.message_id)
        except Exception as exc:
            results.append(SyncResult(managed.key, "missing", f"{type(exc).__name__}: {exc}"))
            continue
        live = str(getattr(message, "content", "") or "").strip()
        if live == text:
            results.append(SyncResult(managed.key, "unchanged"))
            continue
        if dry_run:
            results.append(SyncResult(managed.key, "would_edit", f"{len(live)} -> {len(text)} chars"))
            continue
        try:
            await message.edit(content=text)
        except Exception as exc:
            results.append(SyncResult(managed.key, "failed", f"edit {type(exc).__name__}: {exc}"))
            continue
        results.append(SyncResult(managed.key, "edited", f"{len(live)} -> {len(text)} chars"))
    for result in results:
        line = f"[server-map] {result.key}: {result.action}" + (f" ({result.detail})" if result.detail else "")
        print(line, flush=True)
    return results
