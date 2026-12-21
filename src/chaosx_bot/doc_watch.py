"""The 3D workflow forum post and the watcher that keeps it current (Hoops McCann, 2026-11-29).

* One post in #skills-tools-workflows, made once by the bot and found again by its stored id (or its title).
* Every hour the watcher compares the kit's 3D pages (in the hourly-pulled tooling clone), the kit's motion-library
  releases and HOI4 Agentic Setup's latest release with what it saw last time. When something changed, the model
  decides whether users need to know and writes one plain dated line from the change itself; the post is edited
  (never re-posted) with that "Update" line. The first run only records a baseline.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import asyncio

from .topic_guides import THREE_D_LINKS, TRIPO_SIGNUP_URL

FORUM_CHANNEL_ID = 1564173204858085480  # 🧙‍♂️┃skills-tools-workflows
POST_TITLE = "3D units for HOI4: Tripo + Blender workflow (Agentic HOI4 Modding)"
POST_KEY = "3d-workflow"
TAG_NAMES = ("3D", "art")
WATCH_NAME = "3d-workflow"
TOOLING_ROOT = "agentic-modding"
WATCHED_FILES = (
    "docs/3d-quick-start.md",
    "docs/3d-setup.md",
    "docs/3d-units.md",
    "docs/3d-canvas.md",
    "docs/3d-effects.md",
    ".tools/3d_pipeline/README.md",
)
KIT_RELEASES_API = "https://api.github.com/repos/hoops-mccann-dev/Agentic-HOI4-Modding/releases?per_page=20"
SETUP_LATEST_API = "https://api.github.com/repos/hoops-mccann-dev/HOI4-Mod-Setup/releases/latest"
DISCORD_LIMIT = 2000
EMBED_TITLE = "Docs (kit main branch)"
MAX_DIFF_CHARS = 9000

SCHEMA = """
CREATE TABLE IF NOT EXISTS doc_watch_state (
    watch TEXT NOT NULL,
    item TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (watch, item)
);
CREATE TABLE IF NOT EXISTS doc_watch_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch TEXT NOT NULL,
    day TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS managed_forum_posts (
    key TEXT PRIMARY KEY,
    thread_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def post_body() -> str:
    return (
        "Turn a picture into an animated HOI4 unit. Tripo makes the model (for most types also the rig and clips); "
        "the kit picks the clips, fits the skin and Blender writes the game's `.mesh` and `.anim` files. Tanks, "
        "planes, ships and buildings go the same way.\n\n"
        "**Install**\n"
        "- Tick **3D models workflow** in HOI4 Agentic Setup. Tripo needs no key; add a Meshy key only if you want to use Meshy.\n"
        "- macOS (Apple Silicon) and Linux: Setup doesn't offer 3D there yet, so run the three commands on the setup page for now.\n"
        "- Blender, uv and the HOI4 mesh add-on install for your user only: pinned, checksum-verified, no admin.\n"
        "- Stuck? Run `doctor.py` first. Each FAIL line says the fix.\n\n"
        f"**Reaching Tripo** (recommended). New to Tripo? [Sign up with this link](<{TRIPO_SIGNUP_URL}>) to get "
        "the invite benefits. Your agent finds the route you have, or explains how to set one up:\n"
        "1. It drives Tripo in your Chrome (Claude in Chrome).\n"
        "2. You click through Tripo and it gives you each step.\n"
        "3. Tripo API with your own key: coming. Supported, but not recommended (cost).\n"
        "Meshy is supported too (with your own Meshy key), but Tripo is recommended for the best results. Each preset "
        "also has a Tripo Agentic Canvas "
        "workflow (a few more credits; Tripo is rolling Canvas out by plan).\n\n"
        "**Approval:** you get a still sheet and short videos of the animations before a unit goes in.\n"
        "**Status:** in active development. Attacks and weapon handling are still being improved, so results "
        "aren't perfect yet."
    )


def links_text() -> str:
    """The docs links, shown in the post's embed (the message text has no room for seven long URLs)."""
    return "\n".join(f"- [{label}]({url})" for label, url in THREE_D_LINKS)


def render_post(updates: list[tuple[str, str]]) -> str:
    """Body plus as many dated Update lines (newest first) as fit in one Discord message."""
    body = post_body()
    if not updates:
        return body
    lines: list[str] = []
    for day, text in updates:
        candidate = "\n".join([*lines, f"- **Update {day}:** {text}"])
        if len(body) + len("\n\n") + len(candidate) > DISCORD_LIMIT:
            break
        lines.append(f"- **Update {day}:** {text}")
    if not lines:
        return body
    return body + "\n\n" + "\n".join(lines)


# --------------------------------------------------------------------------- what changed
@dataclass(frozen=True)
class Change:
    item: str
    fingerprint: str
    content: str
    diff: str  # "" on first sight


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def file_items(root: Path) -> dict[str, str]:
    items: dict[str, str] = {}
    for rel in WATCHED_FILES:
        path = root / rel
        try:
            items[f"file:{rel}"] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return items


def _get_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "chaosx-bot"})
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - fixed GitHub API URLs
        return json.loads(response.read().decode("utf-8"))


def release_items() -> dict[str, str]:
    """Motion-library releases of the kit and the latest HOI4 Agentic Setup release (its notes), as text items."""
    items: dict[str, str] = {}
    try:
        releases = _get_json(KIT_RELEASES_API)
        motion = sorted(str(r.get("tag_name") or "") for r in releases if str(r.get("tag_name") or "").startswith("motion-"))
        items["releases:motion"] = "\n".join(motion)
    except Exception:  # noqa: BLE001 - GitHub down or rate limited: just skip this round
        pass
    try:
        latest = _get_json(SETUP_LATEST_API)
        items["release:mod-setup"] = f"{latest.get('tag_name')}\n{latest.get('body') or ''}"[:20000]
    except Exception:  # noqa: BLE001
        pass
    return items


def diff_text(old: str, new: str, item: str) -> str:
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), fromfile=f"{item} (before)", tofile=f"{item} (now)", n=1, lineterm="")
    return "\n".join(lines)


async def changes(store: Any, current: dict[str, str]) -> tuple[list[Change], bool]:
    """(changed items, first_run). Never raises for a missing item."""
    async with store._connect() as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("SELECT item, fingerprint, content FROM doc_watch_state WHERE watch = ?", (WATCH_NAME,))
        seen = {row[0]: (row[1], row[2]) for row in await cur.fetchall()}
    first_run = not seen
    out: list[Change] = []
    for item, content in current.items():
        fingerprint = _sha(content)
        before = seen.get(item)
        if before is not None and before[0] == fingerprint:
            continue
        out.append(Change(item, fingerprint, content, diff_text(before[1], content, item) if before else ""))
    return out, first_run


async def record(store: Any, items: list[Change]) -> None:
    async with store._connect() as db:
        for change in items:
            await db.execute(
                "INSERT INTO doc_watch_state(watch, item, fingerprint, content, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(watch, item) DO UPDATE SET fingerprint = excluded.fingerprint, content = excluded.content, "
                "updated_at = excluded.updated_at",
                (WATCH_NAME, change.item, change.fingerprint, change.content, _now()),
            )
        await db.commit()


async def add_update(store: Any, text: str) -> None:
    async with store._connect() as db:
        await db.executescript(SCHEMA)
        await db.execute(
            "INSERT INTO doc_watch_updates(watch, day, text, created_at) VALUES (?, ?, ?, ?)",
            (WATCH_NAME, datetime.now(timezone.utc).strftime("%Y-%m-%d"), text, _now()),
        )
        await db.commit()


async def updates(store: Any) -> list[tuple[str, str]]:
    async with store._connect() as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("SELECT day, text FROM doc_watch_updates WHERE watch = ? ORDER BY id DESC", (WATCH_NAME,))
        return [(str(day), str(text)) for day, text in await cur.fetchall()]


async def post_thread_id(store: Any) -> int:
    async with store._connect() as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("SELECT thread_id FROM managed_forum_posts WHERE key = ?", (POST_KEY,))
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def remember_thread(store: Any, thread_id: int) -> None:
    async with store._connect() as db:
        await db.execute(
            "INSERT INTO managed_forum_posts(key, thread_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET thread_id = excluded.thread_id, updated_at = excluded.updated_at",
            (POST_KEY, int(thread_id), _now()),
        )
        await db.commit()


# --------------------------------------------------------------------------- the model's verdict
UPDATE_SYSTEM = (
    "You keep one Discord forum post about the Agentic HOI4 Modding kit's 3D unit workflow current. You get the "
    "changes to the kit's 3D pages and releases. Decide whether a user of the workflow needs to know about them: for "
    "example shared Tripo Canvas links published, the Tripo API route added, a new humanoid motion library release, "
    "HOI4 Agentic Setup changing its 3D steps, a type newly proven, install steps or supported versions changing. Wording, "
    "typo, internal test-log or calibration changes do not count. Reply with JSON only: "
    '{"user_facing": true|false, "update": "one plain sentence, at most 220 characters"}. The sentence states only '
    "what the change itself says, in plain words, no hype, no promises; include a link only if the change adds one. "
    "Never mention people by name."
)


def update_prompt(items: list[Change]) -> str:
    parts: list[str] = []
    budget = MAX_DIFF_CHARS
    for change in items:
        text = change.diff or change.content
        chunk = f"### {change.item}\n{text[: max(0, budget)]}"
        budget -= len(chunk)
        parts.append(chunk)
        if budget <= 0:
            break
    return "Changes since the last check:\n\n" + "\n\n".join(parts)


def parse_update(text: str) -> str | None:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not data.get("user_facing"):
        return None
    line = re.sub(r"\s+", " ", str(data.get("update") or "")).strip()
    line = line.replace("@", "")
    if not line or len(line) > 260:
        return None
    return line


ModelFn = Callable[[str, str], Awaitable[str]]


async def check(store: Any, root: Path | None, model: ModelFn, *, include_releases: bool = True) -> dict[str, Any]:
    """One watcher round. Returns what happened (for the log); edits nothing in Discord itself."""
    current: dict[str, str] = {}
    if root is not None:
        current.update(file_items(root))
    if include_releases:
        current.update(await asyncio.to_thread(release_items))  # urllib must not block the event loop
    changed, first_run = await changes(store, current)
    result: dict[str, Any] = {"changed": [c.item for c in changed], "first_run": first_run, "update": None}
    if not changed:
        return result
    if not first_run:
        relevant = [c for c in changed if c.diff]  # a brand-new item (first sight) is a baseline, not news
        if relevant:
            verdict = await model(UPDATE_SYSTEM, update_prompt(relevant))
            line = parse_update(verdict)
            if line:
                await add_update(store, line)
                result["update"] = line
    await record(store, changed)
    return result
