"""Long pastes: keep them, elide only the middle, and warn on a deliberate irrelevant dump.

Hoops McCann, 2026-12-20: "fix in the server bot itself that it doesn't accept more than 600 characters. That is
absurd, when the server says itself that paste error logs, diagnostics etc." Member text is no longer refused for
its length: up to ``public_paste_max_chars`` reaches the model whole, and a longer paste keeps its beginning and
its end (where a log's context and its error live) with the middle left out.

The other half of the same request: "If a user deliberately feeds a large file that isn't relevant to the modding
or server, etc. then the user would get the first warning automatically by the bot." That judgement lives here and
is lenient on purpose: anything that looks like a log, a crash report, script, a config, diagnostics, localisation
or a bug report — or mentions the project at all — is relevant without asking the model; only a dump with none of
those signals is put to the model, and only an explicit IRRELEVANT verdict counts. A failed model call is
"relevant": a missed warning costs nothing, a wrong one punishes a member asking for help.

Pure helpers only (no Discord objects); the enforcement wiring is in bot.py (``guard_large_paste``).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

# Retrieval, the web search and the cheap request classifiers read at most this much of a long paste: they were
# built for a question, and a 12,000-character FTS or search query is slow and finds nothing better.
LOOKUP_MAX_CHARS = 600

# What the model judge reads of a long dump: enough to tell a log from a copypasta.
JUDGE_EXCERPT_CHARS = 6000

ELISION_TEMPLATE = "\n[… {count} characters from the middle of this paste left out …]\n"

LARGE_PASTE_REASON = "large paste unrelated to Chaos Redux, HOI4 modding, the HOI4 tools or the server"

# Log, crash, diagnostics, script and config shapes. One hit is enough: the check exists to stay out of the way.
_RELEVANCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "log/diagnostic wording",
        re.compile(
            r"(?i)\b(?:error|errors|exception|traceback|stack ?trace|warn(?:ing)?|fatal|crash(?:ed|es|log)?|"
            r"failed|failure|segfault|assert(?:ion)?|debug|diagnostics?|stderr|stdout|exit code|"
            r"not found|missing|invalid|unexpected|undefined|null(?:ptr)?|timed? ?out|denied)\b"
        ),
    ),
    ("timestamped log line", re.compile(r"\[\d{1,2}:\d{2}:\d{2}\]|\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")),
    (
        "file path or file name",
        re.compile(
            r"(?i)(?:[a-z]:\\|/home/|/usr/|/mnt/|~/|documents[\\/]paradox|steamapps|workshop[\\/]content|"
            r"\b[\w.-]+\.(?:txt|log|mod|yml|yaml|json|gfx|gui|dds|tga|png|py|js|ts|lua|csv|ini|cfg|toml|md|"
            r"exe|dll|zip|bat|ps1|sh)\b)"
        ),
    ),
    ("script or config shape", re.compile(r"(?m)^\s*[\w.:@-]+\s*(?:=|:)\s*(?:\{|\"|\[|-?\d|yes\b|no\b|true\b|false\b)")),
    ("braces/brackets block", re.compile(r"[{}]\s*$|^\s*[{}]", re.M)),
    ("hex address or code", re.compile(r"\b0x[0-9a-fA-F]{4,}\b")),
    ("localisation key", re.compile(r"(?i)\bl_(?:english|german|french|spanish|russian|polish|braz_por|simp_chinese)\b|:0\s+\"")),
    (
        "modding/tooling/server wording",
        re.compile(
            r"(?i)\b(?:hoi4|hearts of iron|paradox|chaos redux|chaosx|mod|mods|modding|modded|steam|launcher|"
            r"workshop|descriptor|focus|event|events|decision|ideology|country|tag|localisation|localization|"
            r"sprite|texture|portrait|script|scripted|trigger|effect|modifier|mcp|comfyui|lora|codex|claude|"
            r"cursor|agent|setup|install(?:er|ed|ing)?|update|version|python|node|npm|git|github|discord|"
            r"server|channel|role|bot|bug|issue|playtest|tester|patch|build|config|settings|save ?game|"
            r"how do i|how can i|help me|doesn'?t work|not working|broken)\b"
        ),
    ),
)

JUDGE_SYSTEM = (
    "You decide whether a long block of text a member posted to the Chaos Redux Discord server's bot is relevant. "
    "Chaos Redux is a Hearts of Iron IV mod; the server also covers HOI4 modding in general, the HOI4 modding "
    "tools (HOI4 Mod Setup, HOI4 Agent Tools / MCP servers, HOI4 Live Tools, ComfyUI portrait workflows, agentic "
    "modding), the ChaosX bot and the server itself. RELEVANT includes, generously: error or crash logs, "
    "diagnostics, tool output, stack traces, game or mod script, configs, localisation, save or setup details, "
    "bug reports, long questions, mod descriptions, event or lore ideas, feedback, and anything that could "
    "plausibly be about the game, modding, software the member is running, or the community. IRRELEVANT only "
    "means a deliberate unrelated dump: copypasta, song lyrics, a movie script, a recipe, an essay or homework "
    "on another subject, spam, or random filler. When in doubt answer RELEVANT. Reply with one word: RELEVANT "
    "or IRRELEVANT."
)


def fit_paste(text: str, limit: int) -> str:
    """The text whole when it fits, else its head and tail with the middle elided (cut on line breaks)."""
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    marker_room = len(ELISION_TEMPLATE.format(count=len(text)))
    keep = max(0, limit - marker_room)
    head_len = (keep * 3) // 5  # a log's context is at the top, its error at the bottom
    tail_len = keep - head_len
    head = text[:head_len]
    tail = text[len(text) - tail_len :] if tail_len else ""
    # Prefer whole lines when a break is close to the cut.
    newline = head.rfind("\n")
    if newline >= head_len - 200 and newline > 0:
        head = head[:newline]
    newline = tail.find("\n")
    if 0 <= newline <= 200:
        tail = tail[newline + 1 :]
    left_out = len(text) - len(head) - len(tail)
    return f"{head}{ELISION_TEMPLATE.format(count=left_out)}{tail}"


def lookup_text(text: str, limit: int = LOOKUP_MAX_CHARS) -> str:
    """The part of a long paste that retrieval and web search read: the opening words and the last lines."""
    text = text or ""
    if len(text) <= limit:
        return text
    head_len = (limit * 2) // 3
    tail_len = limit - head_len - 3
    return f"{text[:head_len].rstrip()} … {text[len(text) - tail_len:].lstrip()}"


def relevance_signals(text: str) -> list[str]:
    """Names of the relevance signals found; any one of them means the paste is relevant."""
    text = text or ""
    found = [name for name, pattern in _RELEVANCE_PATTERNS if pattern.search(text)]
    if not found:
        try:
            from .auto_scan import has_domain_signal

            if has_domain_signal(text):
                found.append("project term")
        except Exception:
            pass
    return found


def parse_judgement(reply: str) -> bool | None:
    """True = irrelevant, False = relevant, None = the reply said neither clearly."""
    words = re.findall(r"[A-Za-z]+", (reply or "").upper())
    if not words:
        return None
    if "IRRELEVANT" in words and "RELEVANT" not in words:
        return True
    if "RELEVANT" in words and "IRRELEVANT" not in words:
        return False
    return None


async def judge_irrelevant(text: str, *, settings: Any) -> bool:
    """Ask the public model whether a signal-free dump is off-topic. True only on an explicit IRRELEVANT."""
    from . import ask_api

    model = str(getattr(settings, "ask_model", "") or "")
    joined = f"{getattr(settings, 'ask_provider', '') or ''}{model}".lower()
    deepseek = "deepseek" in joined
    base = "https://api.deepseek.com/v1" if deepseek else "https://api.openai.com/v1"
    key_name = "DEEPSEEK_API_KEY" if deepseek else "OPENAI_API_KEY"
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": 20,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": JUDGE_SYSTEM},
            {"role": "user", "content": f"Posted text:\n<<<\n{fit_paste(text, JUDGE_EXCERPT_CHARS)}\n>>>"},
        ],
    }
    if deepseek:
        # With thinking on, the reasoning eats a small token budget and the verdict comes back empty.
        payload["thinking"] = {"type": "disabled"}
    try:
        body = await asyncio.to_thread(ask_api._post_chat_completion, base, key_name, payload, 25)
        reply = (body["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:
        print(f"[paste-guard] relevance judge failed: {type(exc).__name__}: {exc}", flush=True)
        return False
    verdict = parse_judgement(reply)
    print(f"[paste-guard] relevance judge said {reply[:40]!r} -> irrelevant={verdict}", flush=True)
    return verdict is True


def warning_text(*, minutes: int, timed_out: bool, first: bool) -> str:
    """What the member sees. Never quotes the paste, never prints chaos values."""
    label = "Automatic first warning" if first else "Automatic warning"
    consequence = (
        f"You're timed out for {minutes} minutes and your chaos ladder standing dropped."
        if timed_out
        else "Your chaos ladder standing dropped."
    )
    return (
        f"⚠️ {label}: that large paste has nothing to do with Chaos Redux, HOI4 modding, the tools or this server, "
        f"so I won't answer it. {consequence} Error logs, crash reports, diagnostics and mod files are always welcome."
    )
