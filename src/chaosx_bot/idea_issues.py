"""An accepted community idea becomes a GitHub issue its author and voters follow (the loop of #10, for ideas).

Before this, an idea's life ended in the owner's buttons: nothing tied a ``planned`` idea to the work that builds it,
so ``In the mod`` was set by hand or never, and votes changed nothing. Now:

- When the owner moves an idea to ``planned`` (button, ``/admin ideas action:status`` or ``action:promote``), the bot
  files one issue in the mod's repository. Its text is the owner-reviewed title and draft, scrubbed of mentions,
  Discord ids, home folders, emails and tokens; the author's name and id are never in it. The owner's move is the
  yes: a member cannot make the bot file anything.
- The author and every member who voted for the idea follow the issue (``feedback_loop`` followers).
- When the issue is closed as completed, ``feedback_loop.run_issue_followup`` DMs them once, and the bot moves the
  idea to ``shipped`` (with its award). Closed as not planned tells nobody and changes nothing.
- One issue per idea ever (``idea_issues``); a second ``planned`` reuses it.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from . import auto_issues, feedback_loop
from .db import connect as _db_connect

PROJECT_KEY = "chaos-redux"
SOURCE = "idea"

SCHEMA = """
CREATE TABLE IF NOT EXISTS idea_issues (
    submission_id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _conn(db_path: str | Path):
    conn = _db_connect(Path(db_path))
    conn.executescript(SCHEMA)
    return conn


def issue_for(db_path: str | Path, submission_id: int) -> str:
    with contextlib.closing(_conn(db_path)) as conn:
        row = conn.execute("SELECT url FROM idea_issues WHERE submission_id = ?", (int(submission_id),)).fetchone()
    return str(row[0]) if row else ""


def idea_for(db_path: str | Path, repo: str, number: int) -> int:
    with contextlib.closing(_conn(db_path)) as conn:
        row = conn.execute("SELECT submission_id FROM idea_issues WHERE repo = ? AND number = ?", (repo, int(number))).fetchone()
    return int(row[0]) if row else 0


def remember(db_path: str | Path, *, submission_id: int, url_text: str, title: str, author_id: int,
        voter_ids: list[int]) -> str:
    """Record the filed issue for the idea and make the author and the voters its followers. Returns the URL."""
    parsed = feedback_loop.parse_issue_url(url_text)
    if not parsed:
        return ""
    repo, number, url = parsed
    with contextlib.closing(_conn(db_path)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO idea_issues (submission_id, repo, number, url, created_at) VALUES (?, ?, ?, ?, ?)",
            (int(submission_id), repo, number, url, feedback_loop._iso()),
        )
        conn.commit()
    feedback_loop.record_issue(db_path, url_text=url, title=title, project_key=PROJECT_KEY, reporter_id=author_id or "",
        channel_id=None, source=SOURCE)
    for voter in dict.fromkeys(int(v) for v in voter_ids if int(v) and int(v) != int(author_id or 0)):
        feedback_loop.follow_issue(db_path, url_text=url, title=title, project_key=PROJECT_KEY, reporter_id=voter,
            channel_id=None)
    return url


def issue_text(row: dict[str, Any], *, votes: int) -> tuple[str, str, list[str]]:
    """Title, body and what the privacy check still finds (empty when it may be filed)."""
    clean = auto_issues.scrub_evidence({"title": str(row.get("title") or "Community event idea"),
        "summary": str(row.get("draft") or row.get("raw_idea") or "")})
    title = f"Community idea: {clean['title']}"[:200]
    body = "\n".join([
        f"Community event idea #{int(row['id'])} from the Chaos Redux Discord, accepted into the plan by the maintainer.",
        "",
        clean.get("summary") or "(no description)",
        "",
        f"Votes from members: {int(votes)}.",
        "",
        "The members who filed and voted for it hear from ChaosX when this issue is closed as completed.",
    ])
    problems = auto_issues.privacy_left({"title": title, "summary": body})
    return title, body, problems

