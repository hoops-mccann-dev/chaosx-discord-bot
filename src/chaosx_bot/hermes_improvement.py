"""The curated improvement job: the only way member feedback reaches the shared Hermes skill library.

Hoops (2026-12-20): Hermes' skills and self-improvement are part of ChaosX, but one user's chat must never write
memory or skills that change the bot for everyone. So learning is scoped by which tools a run gets
(``hermes_bridge.scoped_toolsets``): member runs have no memory or skill tools at all, owner runs do, and this job
is the curated bridge in between. It hands Hermes ONLY:

* **owner-approved items** - corrections and instructions the owner wrote himself (``bot_feedback.from_owner``), and
* **aggregated member signals** - written corrections/complaints/requests that several *different* members made
  about the same thing (at least ``linked_fault_min_members`` distinct members, the same threshold the linked-account
  fault reports use).

A single member's feedback, however often repeated, never qualifies on its own. The prompt carries no member names
or ids. Each item is handed over once (``hermes_improvement_items``), and Hermes writes the lessons into one shared
skill, :data:`LESSONS_SKILL`, which every answer path then reads back through :func:`curated_lessons_block`.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import feedback_loop

LESSONS_SKILL = "chaosx-answer-lessons"
LESSONS_MAX_CHARS = 1500
DEFAULT_WINDOW_DAYS = 30
MAX_ITEMS_PER_RUN = 20
AUTOMATION_NAME = "hermes_curated_improvement"

SCHEMA = """
CREATE TABLE IF NOT EXISTS hermes_improvement_items (
    feedback_id INTEGER PRIMARY KEY,
    basis TEXT NOT NULL,
    handed_at TEXT NOT NULL
);
"""

_MENTION_RE = re.compile(r"<[@#][!&]?\d+>|@\w+")


@dataclass(frozen=True)
class CuratedItem:
    basis: str  # "owner" or "members:<n>"
    kind: str
    text: str
    bot_answer: str
    feedback_ids: tuple[int, ...]


def _clean(text: str, limit: int) -> str:
    flat = " ".join(_MENTION_RE.sub("someone", str(text or "")).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _handed(conn: sqlite3.Connection) -> set[int]:
    conn.executescript(SCHEMA)
    return {int(row[0]) for row in conn.execute("SELECT feedback_id FROM hermes_improvement_items")}


def collect_items(
    db_path: str | Path,
    *,
    min_members: int,
    window_days: int = DEFAULT_WINDOW_DAYS,
    now: datetime | None = None,
    limit: int = MAX_ITEMS_PER_RUN,
) -> list[CuratedItem]:
    """The feedback that may change shared behaviour: owner-approved, or the same point from several members."""
    min_members = max(2, int(min_members))
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=window_days)).isoformat(timespec="seconds")
    with contextlib.closing(feedback_loop.connect(db_path)) as conn:
        handed = _handed(conn)
        rows = [
            row for row in feedback_loop.written_feedback(conn, since_iso=since, unreviewed_only=False, limit=500)
            if int(row["id"]) not in handed and row["kind"] in {"correction", "complaint", "request"}
        ]
    items: list[CuratedItem] = []
    for row in rows:
        if int(row.get("from_owner") or 0):
            items.append(CuratedItem(
                basis="owner", kind=str(row["kind"]), text=_clean(row["text"], 400),
                bot_answer=_clean(row.get("bot_answer_excerpt") or "", 300), feedback_ids=(int(row["id"]),),
            ))
    members = [row for row in rows if not int(row.get("from_owner") or 0)]
    for group in feedback_loop.cluster_questions(members, min_size=min_members, min_users=min_members):
        first = group["items"][0]
        items.append(CuratedItem(
            basis=f"members:{group['users']}", kind=str(first["kind"]), text=_clean(group["text"], 400),
            bot_answer=_clean(first.get("bot_answer_excerpt") or "", 300),
            feedback_ids=tuple(int(item["id"]) for item in group["items"]),
        ))
    return items[: max(0, limit)]


def mark_handed(db_path: str | Path, items: list[CuratedItem], *, now: datetime | None = None) -> int:
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    with contextlib.closing(feedback_loop.connect(db_path)) as conn:
        conn.executescript(SCHEMA)
        count = 0
        for item in items:
            for feedback_id in item.feedback_ids:
                count += conn.execute(
                    "INSERT OR IGNORE INTO hermes_improvement_items (feedback_id, basis, handed_at) VALUES (?, ?, ?)",
                    (feedback_id, item.basis, stamp),
                ).rowcount
        conn.commit()
    return count


def build_prompt(items: list[CuratedItem]) -> str:
    lines = []
    for index, item in enumerate(items, 1):
        who = "the server owner" if item.basis == "owner" else f"{item.basis.split(':', 1)[1]} different members"
        line = f"{index}. [{item.kind}, from {who}] {item.text}"
        if item.bot_answer:
            line += f"\n   (ChaosX had answered: {item.bot_answer})"
        lines.append(line)
    return (
        "You maintain ChaosX's shared answer lessons for the Chaos Redux Discord community. These lessons are read "
        "by every ChaosX answer, for every member, so they may only change from the curated items below: each one "
        "either comes from the server owner or was raised independently by several different members.\n\n"
        f"Use skill_manage to create or patch the skill `{LESSONS_SKILL}` (category `chaosx`). Its SKILL.md body "
        "is a short list of lessons, one imperative rule per line with the reason after a dash, under "
        f"{LESSONS_MAX_CHARS} characters in total. Merge with the lessons already there, drop ones an item "
        "contradicts, and keep it general: no member names, ids, quotes or one-off details. Skip any item that is "
        "not a lesson about how ChaosX should answer (an item can be a plain bug report or a wish for the mod). "
        "Do not invent facts about the mod; a lesson may say what to avoid or how to phrase, not new content. Do "
        "not touch any other skill and do not use the memory tool for these items.\n\n"
        "Curated items:\n" + "\n".join(lines) + "\n\n"
        "When finished, reply with one line: UPDATED: <n lessons now> or NOTHING: <why>."
    )


def lessons_path(hermes_home: Path, profile: str) -> Path | None:
    """Where Hermes keeps the lessons skill for ``profile`` (any category folder)."""
    root = Path(hermes_home).expanduser() / "profiles" / profile / "skills"
    if not root.is_dir():
        return None
    for candidate in (root / LESSONS_SKILL / "SKILL.md", *root.glob(f"*/{LESSONS_SKILL}/SKILL.md")):
        if candidate.is_file():
            return candidate
    return None


def curated_lessons_block(hermes_home: Path, profile: str, *, max_chars: int = LESSONS_MAX_CHARS) -> str:
    """The curated lessons as a prompt block, or ``""``. Never raises: lessons are a nicety, not a dependency."""
    try:
        path = lessons_path(hermes_home, profile)
        if path is None:
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        text = text[end + 4:] if end != -1 else text
    body = "\n".join(line.rstrip() for line in text.strip().splitlines() if line.strip())
    if not body:
        return ""
    if len(body) > max_chars:
        body = body[:max_chars].rsplit("\n", 1)[0]
    return (
        "Curated answer lessons (approved by the owner or raised by several members; follow them unless the "
        "current request says otherwise):\n" + body
    )


async def run_once(settings: Any, *, dry_run: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """Collect the curated items and, unless ``dry_run``, hand them to an owner-scoped Hermes run."""
    from .hermes_bridge import IMPROVEMENT_HERMES_TOOLSETS, run_hermes

    items = collect_items(
        settings.db_path, min_members=int(getattr(settings, "linked_fault_min_members", 3) or 3), now=now
    )
    report: dict[str, Any] = {"items": len(items), "owner": sum(i.basis == "owner" for i in items), "ran": False}
    if not items or dry_run:
        report["prompt"] = build_prompt(items) if items else ""
        return report
    result = await run_hermes(
        hermes_bin=settings.hermes_bin,
        profile=settings.hermes_profile,
        repo=settings.chaos_redux_repo,
        prompt=build_prompt(items),
        timeout_seconds=600,
        model=settings.operator_model,
        provider=settings.operator_provider,
        reasoning_effort=settings.operator_reasoning_effort,
        toolsets=IMPROVEMENT_HERMES_TOOLSETS,
        ignore_rules=True,
        activity_label="curated improvement",
        owner_run=True,
    )
    report.update(ran=True, returncode=result.returncode, verdict=(result.stdout or "").strip().splitlines()[-1:] )
    if result.ok:
        report["handed"] = mark_handed(settings.db_path, items, now=now)
    return report
