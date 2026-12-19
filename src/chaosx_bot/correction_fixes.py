"""An owner-reviewed correction becomes a doc fix in the source repository, linked back to the member (system 4).

Before this, a written correction ("that's wrong, X is actually Y") sat in ``bot_feedback`` until someone ran
``scripts/feedback_report.py``; nothing reached the docs the bot answers from, and the member never heard back.

- ``/admin jobs action:corrections`` lists the unreviewed corrections (owner-only, ephemeral), with the project
  whose docs most likely carry the wrong answer.
- ``action:correction-fix job:"<n> [project-key] <the fix in your words>"`` files one documentation issue in that
  project's repository. The issue text is the owner's own wording only; the member's message, name and id are never
  in it (scrubbed anyway). The member who corrected the bot follows the issue.
- When the issue is closed as completed, ``feedback_loop.run_issue_followup`` tells the member once, and the bot's
  tooling sync pulls the fixed docs, so the next answer uses them.
- ``action:correction-dismiss job:<n>`` marks it reviewed without a fix. One fix per correction ever.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from . import auto_issues, feedback_loop, projects

SOURCE = "correction"

SCHEMA = """
CREATE TABLE IF NOT EXISTS correction_fixes (
    feedback_id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _conn(db_path: str | Path):
    conn = feedback_loop.connect(db_path)
    conn.executescript(SCHEMA)
    return conn


def pending(db_path: str | Path, *, limit: int = 15) -> list[dict[str, Any]]:
    """Unreviewed corrections, newest first, each with the project its docs most likely live in."""
    with contextlib.closing(_conn(db_path)) as conn:
        rows = [row for row in feedback_loop.written_feedback(conn, unreviewed_only=True, limit=200)
            if row["kind"] == "correction"][:limit]
    for row in rows:
        row["project"] = feedback_loop.doc_project_for(f"{row['text']} {row['bot_answer_excerpt']}")
    return rows


def get(db_path: str | Path, feedback_id: int) -> dict[str, Any] | None:
    with contextlib.closing(_conn(db_path)) as conn:
        row = conn.execute(
            "SELECT id, user_id, kind, text, bot_answer_excerpt, reviewed FROM bot_feedback WHERE id = ?", (int(feedback_id),)
        ).fetchone()
    if not row:
        return None
    return dict(zip(("id", "user_id", "kind", "text", "bot_answer_excerpt", "reviewed"), row))


def fix_for(db_path: str | Path, feedback_id: int) -> str:
    with contextlib.closing(_conn(db_path)) as conn:
        row = conn.execute("SELECT url FROM correction_fixes WHERE feedback_id = ?", (int(feedback_id),)).fetchone()
    return str(row[0]) if row else ""


def mark_reviewed(db_path: str | Path, feedback_id: int) -> None:
    with contextlib.closing(_conn(db_path)) as conn:
        feedback_loop.mark_reviewed(conn, {"bot_feedback": [int(feedback_id)]})


def parse_job(job: str) -> tuple[int, str, str]:
    """``"12 agent-tools The flag is X, not Y"`` -> (12, "agent-tools", "The flag is X, not Y"); key may be omitted."""
    head, _, rest = (job or "").strip().partition(" ")
    if not head.isdigit():
        return 0, "", ""
    key, _, text = rest.strip().partition(" ")
    if key in projects.BY_KEY:
        return int(head), key, text.strip()
    return int(head), "", rest.strip()


def issue_text(fix: str, project: projects.Project) -> tuple[str, str, list[str]]:
    """Title, body and what the privacy check still finds. Only the owner's words, scrubbed."""
    clean = auto_issues.scrub_text(" ".join(fix.split()))
    title = f"Docs: {clean[:90]}"
    body = "\n".join([
        f"ChaosX, the Discord bot that answers from the {project.name} docs, gave a wrong answer and a member corrected it.",
        "The maintainer checked the correction. What the docs should say:",
        "",
        clean,
        "",
        "When this issue is closed as completed, the member who corrected the bot hears back, and the bot answers from "
        "the fixed docs after its next sync.",
    ])
    return title, body, auto_issues.privacy_left({"title": title, "summary": body})


def remember(db_path: str | Path, *, feedback_id: int, url_text: str, title: str, project: projects.Project,
        member_id: int | str) -> str:
    parsed = feedback_loop.parse_issue_url(url_text)
    if not parsed:
        return ""
    repo, number, url = parsed
    with contextlib.closing(_conn(db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO correction_fixes (feedback_id, repo, number, url, created_at) VALUES (?, ?, ?, ?, ?)",
            (int(feedback_id), repo, number, url, feedback_loop._iso()),
        )
        conn.commit()
    feedback_loop.record_issue(db_path, url_text=url, title=title, project_key=project.key, reporter_id=member_id,
        channel_id=None, source=SOURCE)
    mark_reviewed(db_path, feedback_id)
    return url


def format_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No unreviewed corrections."
    lines = ["Corrections members gave ChaosX (owner-only view). `action:correction-fix job:\"<n> [project-key] <the fix in "
        "your words>\"` files a doc issue (your words only); `action:correction-dismiss job:<n>` drops one."]
    for row in rows:
        said = " ".join(str(row["text"]).split())[:160]
        answer = " ".join(str(row["bot_answer_excerpt"] or "").split())[:100]
        lines.append(f"`#{row['id']}` {row['project'].key} · {str(row['created_at'])[:10]} · \"{said}\""
            + (f" (bot had said: \"{answer}\")" if answer else ""))
    return "\n".join(lines)
