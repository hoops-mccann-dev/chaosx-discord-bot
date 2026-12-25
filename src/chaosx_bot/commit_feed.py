"""The 👾┃git-commits feed: default-branch commits from every public ecosystem repo (Hoops McCann, 2026-12-07).

"make git commits general in the server, like from any repo". Before this, one GitHub webhook on Chaos-Redux posted
every push on every branch. Now the bot polls each repo in ``commit_feed_repos`` (config-driven) through ``gh api``:

* default branch only, merge commits skipped, every sha recorded so nothing is posted twice (restarts included);
* the first poll of a repo only records a baseline, so adding a repo never dumps its history;
* commits are held until the repo has been quiet for ``quiet_minutes`` (or the oldest has waited ``max_wait_minutes``),
  then go out as one GitHub-style embed per repo — at most ``max_lines`` commit lines, the rest as "…and N more"
  with a compare link — and all ready repos share one message per poll, so a busy day reads as a few posts.

The channel itself is hidden by default; members opt in with the "Git commits" role in Channels & Roles
(server_map.COMMITS_ROLE_ID).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

GhRunner = Callable[..., Awaitable[str]]

EMBED_COLOR = 7506394  # the colour of the GitHub webhook embeds the channel already shows
DESCRIPTION_LIMIT = 4096
MESSAGE_EMBED_LIMIT = 10
MESSAGE_CHAR_BUDGET = 5500  # Discord caps the embeds of one message at 6000 characters in total
FETCH_PER_PAGE = 50
BRANCH_REFRESH = timedelta(hours=24)
MESSAGE_PREVIEW = 50

# Public repos that belong to the Chaos Redux ecosystem: the mods, the agentic modding tools and the bot itself.
# Personal/unrelated repos (tennis-ref-app, form-pilot, appsea, ai-video-editor, the OpenSwarm fork) and the
# hoi4-live-log diagnostics dump are left out on purpose. Override with CHAOSX_COMMIT_FEED_REPOS.
DEFAULT_REPOS = ",".join(
    (
        "hoopsmc/Chaos-Redux=Chaos Redux",
        "hoopsmc/zin=ZIN",
        "hoopsmc/ChaosX-Music=ChaosX Music",
        "hoopsmc/ireland_total_overhaul=Ireland Total Overhaul",
        "hoopsmc/HOI4-Mod-Setup=HOI4 Agentic Setup",
        "hoopsmc/Agentic-HOI4-Modding=Agentic HOI4 Modding",
        "hoopsmc/hoi4-agent-tools=HOI4 Agent Tools",
        "hoopsmc/HOI4-Live-Tools=HOI4 Live Tools",
        "hoopsmc/hoi4-engine-accelerator=HOI4 Engine Accelerator",
        "hoopsmc/hoi4-script-extender=HOI4 Script Extender",
        "hoopsmc/hoi4-blender-tools=HOI4 Blender Tools",
        "hoopsmc/hoi4-imagegen-mcp=hoi4-imagegen",
        "hoopsmc/comfyui-hoi4-portraits=ComfyUI HOI4 portraits",
        "hoopsmc/hoi4-factory=HOI4 Factory",
        "hoopsmc/chaosx-discord-bot=ChaosX bot",
    )
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS commit_feed_repos (
    repo TEXT PRIMARY KEY,
    default_branch TEXT NOT NULL DEFAULT '',
    branch_checked_at TEXT NOT NULL DEFAULT '',
    last_posted_sha TEXT NOT NULL DEFAULT '',
    seeded_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS commit_feed_commits (
    repo TEXT NOT NULL,
    sha TEXT NOT NULL,
    status TEXT NOT NULL,          -- baseline | pending | posted | merge
    first_seen TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    posted_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo, sha)
);
"""


@dataclass(frozen=True)
class FeedRepo:
    full_name: str
    label: str


@dataclass(frozen=True)
class Commit:
    sha: str
    title: str
    author: str
    url: str
    avatar: str = ""
    is_merge: bool = False

    def to_json(self) -> str:
        return json.dumps(
            {"sha": self.sha, "title": self.title, "author": self.author, "url": self.url, "avatar": self.avatar}
        )

    @classmethod
    def from_json(cls, sha: str, raw: str) -> "Commit":
        data = json.loads(raw or "{}")
        return cls(sha=sha, title=data.get("title", ""), author=data.get("author", ""), url=data.get("url", ""),
                   avatar=data.get("avatar", ""))


@dataclass
class RepoBatch:
    repo: FeedRepo
    branch: str
    commits: list[Commit]  # oldest first
    previous_sha: str = ""


def parse_repos(spec: str) -> list[FeedRepo]:
    """``owner/name=Label,owner/name`` -> repos; the label defaults to the repo name, duplicates are dropped."""
    out: list[FeedRepo] = []
    seen: set[str] = set()
    for part in (spec or "").replace("\n", ",").split(","):
        part = part.strip()
        if not part:
            continue
        name, _, label = part.partition("=")
        name = name.strip().strip("/")
        if name.count("/") != 1 or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(FeedRepo(full_name=name, label=label.strip() or name.split("/", 1)[1]))
    return out


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def commit_from_api(item: dict[str, Any]) -> Commit:
    detail = item.get("commit") or {}
    message = str(detail.get("message") or "").strip()
    title = message.splitlines()[0].strip() if message else "(no message)"
    login = (item.get("author") or {}).get("login") or ""
    name = (detail.get("author") or {}).get("name") or ""
    return Commit(
        sha=str(item.get("sha") or ""),
        title=title,
        author=login or name or "unknown",
        url=str(item.get("html_url") or ""),
        avatar=str((item.get("author") or {}).get("avatar_url") or ""),
        is_merge=len(item.get("parents") or []) > 1,
    )


async def gh_api(path: str, *, timeout: float = 30.0) -> str:  # pragma: no cover - needs the gh CLI
    """`gh api <path>` -> stdout, or "" on any failure (the bot host's gh is logged in)."""
    proc = await asyncio.create_subprocess_exec(
        "gh", "api", path, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, _err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return ""
    return out.decode("utf-8", "replace") if proc.returncode == 0 else ""


async def _default_branch(db: Any, repo: FeedRepo, gh: GhRunner, now: datetime) -> str:
    cur = await db.execute(
        "SELECT default_branch, branch_checked_at FROM commit_feed_repos WHERE repo = ?", (repo.full_name,)
    )
    row = await cur.fetchone()
    checked = _parse(row[1]) if row and row[1] else None
    if row and row[0] and checked and now - checked < BRANCH_REFRESH:
        return str(row[0])
    raw = await gh(f"repos/{repo.full_name}")
    try:
        meta = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        meta = {}
    if meta.get("private") or meta.get("archived"):
        return ""  # the feed only ever shows public, live repos
    branch = str(meta.get("default_branch") or (row[0] if row else "") or "")
    if branch:
        await db.execute(
            "INSERT INTO commit_feed_repos(repo, default_branch, branch_checked_at) VALUES (?, ?, ?) "
            "ON CONFLICT(repo) DO UPDATE SET default_branch = excluded.default_branch, "
            "branch_checked_at = excluded.branch_checked_at",
            (repo.full_name, branch, _iso(now)),
        )
    return branch


async def poll(
    store: Any,
    repos: list[FeedRepo],
    gh: GhRunner,
    *,
    now: datetime | None = None,
    quiet_minutes: float = 10,
    max_wait_minutes: float = 60,
) -> tuple[list[RepoBatch], list[str]]:
    """Fetch every repo, record new commits, and return the batches that are ready to post (not yet marked)."""
    now = now or _now()
    ready: list[RepoBatch] = []
    notes: list[str] = []
    async with store._connect() as db:
        await db.executescript(SCHEMA)
        for repo in repos:
            branch = await _default_branch(db, repo, gh, now)
            if not branch:
                notes.append(f"{repo.full_name}: no default branch (private, archived or unreachable)")
                continue
            raw = await gh(f"repos/{repo.full_name}/commits?sha={branch}&per_page={FETCH_PER_PAGE}")
            try:
                items = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                items = None
            if not isinstance(items, list):
                notes.append(f"{repo.full_name}: commit list unavailable")
                continue
            commits = [commit_from_api(item) for item in items if item.get("sha")]
            cur = await db.execute("SELECT seeded_at, last_posted_sha FROM commit_feed_repos WHERE repo = ?",
                                   (repo.full_name,))
            row = await cur.fetchone()
            seeded = bool(row and row[0])
            known = {
                r[0] for r in await (await db.execute(
                    "SELECT sha FROM commit_feed_commits WHERE repo = ?", (repo.full_name,)
                )).fetchall()
            }
            fresh = [c for c in reversed(commits) if c.sha not in known]  # oldest first
            for commit in fresh:
                status = "baseline" if not seeded else ("merge" if commit.is_merge else "pending")
                await db.execute(
                    "INSERT OR IGNORE INTO commit_feed_commits(repo, sha, status, first_seen, data) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (repo.full_name, commit.sha, status, _iso(now), commit.to_json()),
                )
            if not seeded:
                head = commits[0].sha if commits else ""
                await db.execute(
                    "INSERT INTO commit_feed_repos(repo, default_branch, branch_checked_at, last_posted_sha, seeded_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(repo) DO UPDATE SET last_posted_sha = excluded.last_posted_sha, "
                    "seeded_at = excluded.seeded_at",
                    (repo.full_name, branch, _iso(now), head, _iso(now)),
                )
                notes.append(f"{repo.full_name}: baseline of {len(commits)} commits recorded")
                continue
            pending = await (await db.execute(
                "SELECT sha, first_seen, data FROM commit_feed_commits WHERE repo = ? AND status = 'pending' "
                "ORDER BY first_seen, rowid",
                (repo.full_name,),
            )).fetchall()
            if not pending:
                continue
            seen_times = [t for t in (_parse(p[1]) for p in pending) if t]
            newest, oldest = max(seen_times, default=now), min(seen_times, default=now)
            quiet = now - newest >= timedelta(minutes=quiet_minutes)
            overdue = now - oldest >= timedelta(minutes=max_wait_minutes)
            if not (quiet or overdue):
                continue
            ready.append(RepoBatch(
                repo=repo,
                branch=branch,
                commits=[Commit.from_json(p[0], p[2]) for p in pending],
                previous_sha=str(row[1] or "") if row else "",
            ))
        await db.commit()
    return ready, notes


async def mark_posted(store: Any, batches: list[RepoBatch], *, now: datetime | None = None) -> None:
    now = now or _now()
    async with store._connect() as db:
        await db.executescript(SCHEMA)
        for batch in batches:
            for commit in batch.commits:
                await db.execute(
                    "UPDATE commit_feed_commits SET status = 'posted', posted_at = ? WHERE repo = ? AND sha = ?",
                    (_iso(now), batch.repo.full_name, commit.sha),
                )
            if batch.commits:
                await db.execute(
                    "UPDATE commit_feed_repos SET last_posted_sha = ? WHERE repo = ?",
                    (batch.commits[-1].sha, batch.repo.full_name),
                )
        await db.commit()


def _short(text: str, limit: int = MESSAGE_PREVIEW) -> str:
    text = " ".join(text.split()).replace("[", "(").replace("]", ")")
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def render_embed(batch: RepoBatch, *, max_lines: int = 8) -> dict[str, Any]:
    """One GitHub-style embed: ``[Label:branch] N new commits``, newest line last like the webhook it replaces."""
    commits = batch.commits
    count = len(commits)
    repo_url = f"https://github.com/{batch.repo.full_name}"
    if count == 1:
        url = commits[0].url or f"{repo_url}/commit/{commits[0].sha}"
    elif batch.previous_sha:
        url = f"{repo_url}/compare/{batch.previous_sha[:12]}...{commits[-1].sha[:12]}"
    else:
        url = f"{repo_url}/commits/{batch.branch}"
    shown = commits[-max_lines:] if count > max_lines else commits
    lines = [
        f"[`{c.sha[:7]}`]({c.url or f'{repo_url}/commit/{c.sha}'}) {_short(c.title)} - {c.author}" for c in shown
    ]
    if count > len(shown):
        lines.insert(0, f"[…and {count - len(shown)} earlier]({url})")
    description = "\n".join(lines)
    while len(description) > DESCRIPTION_LIMIT and len(lines) > 1:
        lines.pop(1)
        description = "\n".join(lines)
    newest = commits[-1]
    embed: dict[str, Any] = {
        "title": f"[{batch.repo.label}:{batch.branch}] {count} new commit{'s' if count != 1 else ''}",
        "url": url,
        "description": description,
        "color": EMBED_COLOR,
        "footer": {"text": batch.repo.full_name},
        "author": {"name": newest.author, "url": f"https://github.com/{newest.author}"},
    }
    if newest.avatar:
        embed["author"]["icon_url"] = newest.avatar
    return embed


def _embed_chars(embed: dict[str, Any]) -> int:
    return sum(len(str(embed.get(k) or "")) for k in ("title", "description")) + len(
        str((embed.get("footer") or {}).get("text") or "")
    ) + len(str((embed.get("author") or {}).get("name") or ""))


def pack_messages(embeds: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group embeds into as few messages as Discord allows (10 embeds and ~6000 characters per message)."""
    messages: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for embed in embeds:
        chars = _embed_chars(embed)
        if current and (len(current) >= MESSAGE_EMBED_LIMIT or size + chars > MESSAGE_CHAR_BUDGET):
            messages.append(current)
            current, size = [], 0
        current.append(embed)
        size += chars
    if current:
        messages.append(current)
    return messages
