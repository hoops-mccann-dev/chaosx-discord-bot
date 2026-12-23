"""#help-center: answer every real question there without a mention, and keep casual chat out.

Hoops, 2026-11-29: "create a help-center channel ... the ultimate place where the bot can answer any question about all
the tools, workflow, etc." and "you can ask questions without directly mentioning the bot, like in bot-spam, but the
questions will always be answered accurately, and not for banter ... stricter rules about casual banter there, so
people can't flood it with messages that would be more relevant in the bot spam channel."

Three outcomes for a member message in the channel:

* ``help``   — a question, a problem, an error, a screenshot, or a follow-up inside a live help conversation. Answered
               through the grounded ask path in support mode (no banter, no web noise, a playbook of known fixes).
* ``ack``    — "ok", "thanks", "got it". Silence: closing a conversation is not banter and never counts against anyone.
* ``casual`` — greetings-only, jokes, chat. Never answered by the model. The first time in an hour the member gets one
               line pointing at #bot-spam; repeated casual lines inside the window are removed with a notice that
               deletes itself. No warning, no XP cost — this is housekeeping, not moderation.

Bursts are coalesced: people post "so", a screenshot, then "should I click this?" in ten seconds. The handler waits a
few seconds after a member's last line and answers the batch once, with every screenshot in it.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

PLAYBOOK_PATH = Path(__file__).with_name("help_center_playbook.md")

DEBOUNCE_SECONDS = 4.0
FOLLOWUP_WINDOW_SECONDS = 20 * 60  # a short reply inside a live help conversation is a follow-up, not chat
CASUAL_WINDOW_SECONDS = 15 * 60
CASUAL_REMOVE_AFTER = 3  # the third casual line inside the window is removed
REDIRECT_COOLDOWN_SECONDS = 60 * 60
NOTICE_TTL_SECONDS = 20

_ACK_RE = re.compile(
    r"^\s*(?:ok(?:ay)?|k|kk|alright|aight|thanks?|thank you|thx|ty|tysm|cheers|got it|gotcha|understood|"
    r"perfect|great|nice|cool|awesome|ah ok|ah okay|oh ok|i see|makes sense|will do|on it|fixed it|it works|"
    r"works now|that worked|yep|yup|yes thanks|no worries|np)(?:[\s!.,]*(?:man|bro|dude|mate|chaosx|bot))?"
    r"[\s!.,:)\]👍🙏❤️😄😀😁🙂]*$",
    re.I,
)
_LAUGH_RE = re.compile(r"^\s*(?:l+o+l+|lmao+|lmfao|rofl|ha(?:ha)+h?|he(?:he)+|xd+|kek|[😂🤣😆😅💀🙃😭👀🔥]+)[\s!.?]*$", re.I)
_GREETING_RE = re.compile(r"^\s*(?:hi|hey|hello|yo|sup|hiya|howdy|good (?:morning|evening|afternoon)|gm|o7)\b[\s!.,]*\w{0,12}[\s!.,]*$", re.I)
_HELP_WORD_RE = re.compile(
    r"(?i)\b(?:how|why|where|which|can i|could|should i|help|stuck|error|errors|"
    r"fail(?:s|ed|ing)?|crash(?:es|ed|ing)?|broken|bug|issue|problem|cannot|can't|cant|won't|wont|doesn't|doesnt|"
    r"didn't|didnt|not working|install(?:ed|ing|er)?|setup|set up|update|upgrade|repair|undo|diagnostics|log|"
    r"mcp|agent|codex|claude|sonnet|opus|gpt|model|provider|ollama|comfyui|portrait|lora|workflow|skill|mod|"
    r"modding|focus|event|decision|map|tech|gui|localisation|localization|script|file|folder|path|launcher|steam|"
    r"workshop|version|windows|mac|macos|linux|server|channel|role|rule|tier|command)\b"
)


@dataclass
class MemberState:
    casual_times: list[float] = field(default_factory=list)
    last_redirect: float = float("-inf")
    last_help_answer: float = float("-inf")


@dataclass
class PendingBatch:
    messages: list[Any] = field(default_factory=list)
    task: asyncio.Task | None = None


def parse_id(value: Any) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0


def is_help_center(channel: Any, help_center_id: int) -> bool:
    """The channel itself, or a thread opened inside it."""
    if not help_center_id or channel is None:
        return False
    if parse_id(getattr(channel, "id", 0)) == help_center_id:
        return True
    return parse_id(getattr(channel, "parent_id", 0)) == help_center_id


def classify(
    content: str,
    *,
    has_attachments: bool,
    in_followup: bool,
    domain_signal: bool = False,
) -> str:
    """``help`` | ``ack`` | ``casual`` for one member line in #help-center."""
    text = (content or "").strip()
    if has_attachments:
        return "help"  # screenshots and logs are the most common way people ask here
    if not text:
        return "ack"
    if _ACK_RE.match(text):
        return "ack"
    if _LAUGH_RE.match(text):
        # A laugh inside a live help conversation is a reaction, not a request; outside one it is chat.
        return "ack" if in_followup else "casual"
    if "?" in text or domain_signal or _HELP_WORD_RE.search(text):
        return "help"
    if in_followup:
        return "help"  # "the second one", "yes it says that" — part of the conversation
    words = len(text.split())
    if words >= 9:
        return "help"  # a real description of a situation, even without question words
    if _GREETING_RE.match(text):
        return "casual"
    return "casual"


class HelpCenter:
    """Per-member state and the burst coalescer."""

    def __init__(self) -> None:
        self.members: dict[int, MemberState] = {}
        self.pending: dict[tuple[int, int], PendingBatch] = {}

    def state(self, user_id: int) -> MemberState:
        return self.members.setdefault(int(user_id), MemberState())

    def in_followup(self, user_id: int, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return now - self.state(user_id).last_help_answer <= FOLLOWUP_WINDOW_SECONDS

    def note_answered(self, user_id: int, now: float | None = None) -> None:
        self.state(user_id).last_help_answer = time.time() if now is None else now

    def casual_action(self, user_id: int, now: float | None = None) -> str:
        """``redirect`` (say once), ``remove`` (delete + notice) or ``ignore`` for one casual line."""
        now = time.time() if now is None else now
        st = self.state(user_id)
        st.casual_times = [t for t in st.casual_times if now - t <= CASUAL_WINDOW_SECONDS] + [now]
        if len(st.casual_times) >= CASUAL_REMOVE_AFTER:
            return "remove"
        if now - st.last_redirect >= REDIRECT_COOLDOWN_SECONDS:
            st.last_redirect = now
            return "redirect"
        return "ignore"

    def queue(
        self,
        message: Any,
        fire: Callable[[list[Any]], Awaitable[None]],
        *,
        delay: float = DEBOUNCE_SECONDS,
    ) -> None:
        """Add a line to the member's batch and (re)start the quiet timer; ``fire`` gets the whole batch."""
        key = (parse_id(getattr(message.channel, "id", 0)), parse_id(message.author.id))
        batch = self.pending.setdefault(key, PendingBatch())
        batch.messages.append(message)
        if batch.task is not None and not batch.task.done():
            batch.task.cancel()

        async def _wait_then_fire() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            current = self.pending.pop(key, None)
            if current is None or not current.messages:
                return
            try:
                await fire(current.messages)
            except Exception as exc:  # pragma: no cover - logged, never raised into the event loop
                print(f"[help-center] answer failed: {type(exc).__name__}: {exc}", flush=True)

        batch.task = asyncio.create_task(_wait_then_fire())


def batch_request(messages: list[Any]) -> str:
    """One request from a burst: the lines in order, attachments acknowledged by name."""
    lines: list[str] = []
    for message in messages:
        text = (getattr(message, "content", "") or "").strip()
        names = [getattr(a, "filename", "attachment") for a in (getattr(message, "attachments", None) or [])]
        if text:
            lines.append(text)
        if names:
            lines.append(f"[attached: {', '.join(names)}]")
    return "\n".join(lines).strip()


def load_playbook() -> str:
    """Hand-written known fixes shipped with the repo (help_center_playbook.md)."""
    try:
        return PLAYBOOK_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def support_guide(*, bot_spam_channel_id: int) -> str:
    """Appended to the addressed-message context for every #help-center answer."""
    playbook = load_playbook()
    guide = (
        "You are answering in #help-center, the server's support desk. Every message here is a request for help, "
        "and nobody has to mention you. Answer like an expert support engineer for Hoops McCann's tools and the "
        "Chaos Redux mod:\n"
        "- Answer the actual question in the first sentence. If they ask whether to click something, say yes or no "
        "and which option, then why.\n"
        "- Then give the concrete steps in order, naming the exact screen, button, setting or file. Two to five steps; "
        "no generic advice.\n"
        "- Read every screenshot and pasted error closely and refer to what it shows.\n"
        "- If one detail would change the answer (OS, app version, provider, which step failed), give the most likely "
        "answer first and then ask for that one detail — never reply with only a question.\n"
        "- If it fits, suggest once (one sentence, not repeated in every reply) that they log in to their HOI4 "
        "Factory account and link Discord in the app — then you can see where they are in Setup (last step, "
        "version, OS, recent errors) and they don't have to keep sending screenshots.\n"
        "- No banter, jokes, emoji, or comments about yourself, your speed, or the channel. Plain and helpful.\n"
        "- Scope here is wide: HOI4 Agentic Setup (formerly HOI4 Mod Setup), HOI4 Agent Tools, HOI4 Live Tools, hoi4-imagegen, the ComfyUI portrait "
        "workflows, Agentic HOI4 Modding (skills, workflow, providers and models), Chaos Redux itself (events, "
        "mechanics, installing, playing, testing), HOI4 modding in general, and this Discord server (channels, "
        "roles, rules, tiers, commands).\n"
        f"- Casual chat belongs in <#{bot_spam_channel_id}>; you do not need to say so unless they ask.\n"
        "- Never claim a known bug is fixed or a feature exists unless the material says so. If the material does not "
        "cover it, say you are not sure and ask for the one detail that would let you answer, or suggest Copy "
        "diagnostics / the error text."
    )
    if playbook:
        guide += "\n\nKnown answers from Hoops McCann (authoritative; prefer these over older docs):\n" + playbook
    return guide


def redirect_text(bot_spam_channel_id: int) -> str:
    return (
        f"This channel is for questions and problems — I answer those here, no mention needed. "
        f"For casual chat, head to <#{bot_spam_channel_id}>."
    )


def removed_text(user_id: int, bot_spam_channel_id: int) -> str:
    return (
        f"<@{user_id}> casual chat was removed from the help center to keep it readable. "
        f"Chat in <#{bot_spam_channel_id}>; ask questions here anytime."
    )


GUIDELINES_TEXT = """## 🆘 Help center

Ask anything here — **no need to mention ChaosX**. It answers every question:
» **The tools** — HOI4 Agentic Setup, HOI4 Agent Tools, HOI4 Live Tools, hoi4-imagegen, the ComfyUI portrait workflows
» **The workflow** — Agentic HOI4 Modding: skills, providers, which model to use, how the pieces fit together
» **Chaos Redux** — events, mechanics, installing, playing, testing
» **HOI4 modding** in general, and **this server** — channels, roles, rules, tiers, commands

**Get a good answer fast**
» Say what you were doing, what you expected, and what happened.
» Post screenshots and the exact error text. For Agentic Setup, **Copy diagnostics** and paste it.
» Mention your OS, app version and provider (Codex, Claude, …) when it is a setup question.
» Post a few messages in a row if you need to — ChaosX waits a moment and answers them together.
» Reply to ChaosX's answer to keep going.

**Keep it on topic** — this channel is for questions and problems only. Casual chat goes in <#{bot_spam}>; repeated chat here is removed.
Confirmed bugs go to GitHub with `/issue`."""


def guidelines_text(bot_spam_channel_id: int) -> str:
    return GUIDELINES_TEXT.replace("{bot_spam}", str(bot_spam_channel_id))
