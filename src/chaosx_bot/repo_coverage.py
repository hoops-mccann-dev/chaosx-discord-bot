"""Daily comparison: every public, non-archived repository under the GitHub owner is registered with ChaosX.

Hoops, 2026-12-25: "once a day compare my public, not archived repositories under hoopsmc with these lists.
If one is missing, tell me privately with its name and link. Never post an unknown repository in public by
yourself."

Read-only and private by construction: the repositories are listed with the host's ``gh`` sign-in and compared
with the bot's four registries (commit feed, release-announcement projects, /issue routes, official links). The
names go to the owner's DM only — nothing in this module posts anywhere.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from . import commit_feed, issue_drafts, projects, resources

Runner = Callable[[list[str]], Awaitable[tuple[int, str, str]]]
GITHUB_PREFIX = "https://github.com/"

# The four places that list a project's repository, in the order a message names them.
REGISTRY_LABELS = ("commit feed", "projects", "issue routes", "official links")


async def _run(args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "", f"timeout after {timeout}s"
    return proc.returncode or 0, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")


def owner(settings: Any) -> str:
    """The GitHub owner whose repositories are compared (from the bot's own repository setting)."""
    repo = str(getattr(settings, "github_repo", "") or "").strip()
    if "/" in repo:
        return repo.split("/", 1)[0]
    return "hoopsmc"


def registered_repos(settings: Any) -> dict[str, list[str]]:
    """Lower-cased ``owner/repo`` -> which registries list it."""
    found: dict[str, list[str]] = {}

    def note(repo: str, registry: str) -> None:
        name = (repo or "").strip().strip("/").lower()
        if not name or "/" not in name:
            return
        found.setdefault(name, [])
        if registry not in found[name]:
            found[name].append(registry)

    feed = getattr(settings, "commit_feed_repos", "") or commit_feed.DEFAULT_REPOS
    for feed_repo in commit_feed.parse_repos(feed):
        note(feed_repo.full_name, "commit feed")
    for project in projects.PROJECTS:
        note(project.repo, "projects")
    routes = issue_drafts.parse_routes(
        getattr(settings, "issue_drafts_routes", "") or issue_drafts.DEFAULT_ROUTES
    )
    for repo in routes.values():
        note(repo, "issue routes")
    for resource in resources.OFFICIAL_RESOURCES:
        if resource.url.startswith(GITHUB_PREFIX):
            parts = resource.url[len(GITHUB_PREFIX):].strip("/").split("/")
            if len(parts) >= 2:
                note(f"{parts[0]}/{parts[1]}", "official links")
    return found


def missing_repos(owned: list[dict[str, Any]], registered: dict[str, list[str]]) -> list[dict[str, str]]:
    """The owner's public, non-archived repositories that no registry lists, with their links."""
    missing: list[dict[str, str]] = []
    for repo in owned or []:
        if repo.get("isPrivate") or repo.get("isArchived"):
            continue
        full = str(repo.get("nameWithOwner") or "").strip()
        if not full or full.lower() in registered:
            continue
        missing.append({
            "name": str(repo.get("name") or full.split("/", 1)[-1]),
            "full_name": full,
            "url": str(repo.get("url") or f"{GITHUB_PREFIX}{full}"),
        })
    missing.sort(key=lambda row: row["full_name"].lower())
    return missing


async def list_owner_repos(owner_name: str, *, run: Runner | None = None) -> tuple[bool, list[dict[str, Any]], str]:
    """Every repository under the owner, private ones included so the caller can filter and report them all."""
    runner = run or _run
    code, out, err = await runner([
        "gh", "repo", "list", owner_name, "--limit", "300",
        "--json", "nameWithOwner,name,isPrivate,isArchived,url",
    ])
    if code != 0:
        return False, [], (err or out or f"gh exited {code}").strip()[:200]
    try:
        items = json.loads(out or "[]")
    except json.JSONDecodeError:
        return False, [], "unparseable gh output"
    if not isinstance(items, list):
        return False, [], "unexpected gh output"
    return True, items, ""


async def check(settings: Any, *, run: Runner | None = None) -> dict[str, Any]:
    """List the owner's repositories and report the public, non-archived ones nothing has registered."""
    owner_name = owner(settings)
    ok, owned, error = await list_owner_repos(owner_name, run=run)
    if not ok:
        return {"ok": False, "missing": [], "error": error, "owner": owner_name, "public_total": 0}
    public = [repo for repo in owned if not repo.get("isPrivate") and not repo.get("isArchived")]
    missing = missing_repos(owned, registered_repos(settings))
    return {"ok": True, "missing": missing, "error": "", "owner": owner_name, "public_total": len(public)}


def missing_message(missing: list[dict[str, str]], *, owner_name: str = "hoopsmc") -> str:
    """The private note: one line per repository, with its link. No pings, no public posting."""
    lines = [
        f"Public repositories under **{owner_name}** that ChaosX does not follow yet "
        "(not in the commit feed, the release announcements, the /issue routes or the official links):"
    ]
    for row in missing:
        lines.append(f"- `{row['name']}` — {row['url']}")
    lines.append(
        "If one is a community tool, register it in the bot's lists; otherwise it can stay as is. "
        "Nothing was posted publicly."
    )
    return "\n".join(lines)
