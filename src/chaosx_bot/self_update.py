"""Update the bot from Discord, so a deploy needs no server login (owner-only, under `/admin jobs`).

The maintainer could not reach the server from his PC, so the deploy moves into the bot itself, behind the same
owner gate as every `/admin` command (`run_owner_op`):

- `action:update` shows the commits between the running build and `origin/main`, main's CI status for the target
  commit, whether the dependencies (`uv.lock`, `pyproject.toml`) or the vault plugin change, and what blocks it.
- `action:update-apply` does it, refusing when CI for the target is not green, the checkout has local changes,
  or main does not fast-forward. It fast-forwards the bot, fast-forwards the vault when its plugin file changed,
  runs `uv sync --frozen` only when the lock changed, writes the previous commit to `self-update.json` and asks
  for the existing safe restart (`schedule_chaosx_restart`). After the restart the bot DMs the owner the commit it
  runs and whether the command sync passed (`after_restart_text`).
- `action:update-rollback` moves the checkout back to the commit before the last update (`git reset --keep`,
  which refuses rather than lose local changes), syncs dependencies when the lock differs, and restarts the same way.

One path owns the pull and the restart: this one. The server's operator agent does not `git pull` or restart the
unit itself; when it is asked to deploy it runs the same path from a shell, with the same refusals and the same
rollback record (`/home/ubuntu/.local/bin/uv run python -m chaosx_bot.self_update plan|apply|rollback`
in the bot checkout; the service user's PATH has no uv). Every start compares the commit the process
runs with the last one this path deployed; a build that arrived another way is reported to the owner once.

Everything that touches the host goes through an injected ``Runner`` so the tests use a fake git, gh and uv.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_FILE = "hoi4-agent-tools-plugin/chaosx-plugin.mjs"
DEPENDENCY_FILES = ("uv.lock", "pyproject.toml")
MAX_COMMITS = 20

Runner = Callable[[Sequence[str], Path, float], Awaitable[tuple[int, str, str]]]


def running_commit(root: Path = REPO_ROOT) -> str:
    """The checkout's HEAD, read once when the process starts: the code that is actually running. '' if unknown."""
    try:
        done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def build_line(running: str, checkout: str = "") -> str:
    """One line for `/admin health`: the running commit, and the checkout when it moved without a restart."""
    if not running:
        return "Running build: unknown (no git checkout)."
    line = f"Running build: `{running[:7]}`."
    if checkout and checkout != running:
        line += f" The checkout is at `{checkout[:7]}`: it was moved without a restart."
    return line


async def run(argv: Sequence[str], cwd: Path, timeout: float = 120.0) -> tuple[int, str, str]:
    """One host command in ``cwd``; never raises (a missing binary is rc 127, a timeout rc 124)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        proc.kill()
        await proc.communicate()
        return 124, "", "timed out"
    return int(proc.returncode or 0), out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


@dataclass
class Plan:
    head: str = ""
    target: str = ""
    commits: list[str] = field(default_factory=list)
    ci: str = "unknown"  # success | failure | pending | unknown
    dirty: list[str] = field(default_factory=list)
    fast_forward: bool = False
    dependencies_changed: bool = False
    plugin_changed: bool = False
    vault_problem: str = ""
    problems: list[str] = field(default_factory=list)
    running: str = ""  # the commit the process started on; differs from head when the checkout moved without a restart

    @property
    def up_to_date(self) -> bool:
        return bool(self.head) and self.head == self.target

    @property
    def blockers(self) -> list[str]:
        found = list(self.problems)
        if self.up_to_date:
            return found
        if self.dirty:
            found.append(f"the checkout has local changes ({', '.join(self.dirty[:5])})")
        if not self.fast_forward:
            found.append("main does not fast-forward from the running commit")
        if self.ci != "success":
            found.append(f"CI for {self.target[:7]} is {self.ci}, not green")
        if self.vault_problem:
            found.append(self.vault_problem)
        if self.dependencies_changed and not find_uv():
            found.append(UV_MISSING + ": the lock changed, so nothing is changed until uv is installed")
        return found


async def _git(runner: Runner, root: Path, *args: str, timeout: float = 60.0) -> tuple[int, str, str]:
    return await runner(["git", *args], root, timeout)


async def ci_status(runner: Runner, repo: str, sha: str, root: Path) -> str:
    """``success`` only when every check run on the commit completed and none failed; at least one must exist."""
    rc, out, _err = await runner(["gh", "api", f"repos/{repo}/commits/{sha}/check-runs"], root, 30)
    if rc != 0:
        return "unknown"
    try:
        runs = json.loads(out or "{}").get("check_runs") or []
    except (json.JSONDecodeError, AttributeError):
        return "unknown"
    if not runs:
        return "pending"
    if any(r.get("status") != "completed" for r in runs):
        return "pending"
    if all(r.get("conclusion") in {"success", "skipped", "neutral"} for r in runs):
        return "success"
    return "failure"


async def _vault_check(runner: Runner, vault: Path | None) -> tuple[bool, str]:
    """(plugin file changes upstream, problem). A vault that is missing or not a git checkout changes nothing."""
    if vault is None or not (vault / ".git").exists():
        return False, ""
    rc, _o, err = await _git(runner, vault, "fetch", "--quiet", "origin")
    if rc != 0:
        return False, f"the vault could not fetch ({err.strip()[:120]})"
    rc, out, _e = await _git(runner, vault, "diff", "--name-only", "HEAD", "@{u}", "--", PLUGIN_FILE)
    if rc != 0 or not out.strip():
        return False, ""
    rc, dirty, _e = await _git(runner, vault, "status", "--porcelain", "--untracked-files=no")
    if dirty.strip():
        return True, "the vault has local changes, so its plugin cannot be fast-forwarded"
    rc, _o, _e = await _git(runner, vault, "merge-base", "--is-ancestor", "HEAD", "@{u}")
    if rc != 0:
        return True, "the vault does not fast-forward to its upstream"
    return True, ""


async def plan(runner: Runner, *, repo: str, root: Path = REPO_ROOT, vault: Path | None = None,
        running: str = "") -> Plan:
    result = Plan(running=running)
    rc, _o, err = await _git(runner, root, "fetch", "--quiet", "origin", "main")
    if rc != 0:
        result.problems.append(f"git fetch failed ({err.strip()[:160]})")
        return result
    result.head = (await _git(runner, root, "rev-parse", "HEAD"))[1].strip()
    result.target = (await _git(runner, root, "rev-parse", "origin/main"))[1].strip()
    if not result.head or not result.target:
        result.problems.append("could not read the running or the target commit")
        return result
    if result.up_to_date:
        return result
    dirty = (await _git(runner, root, "status", "--porcelain", "--untracked-files=no"))[1]
    result.dirty = [line[3:] for line in dirty.splitlines() if line.strip()]
    result.fast_forward = (await _git(runner, root, "merge-base", "--is-ancestor", result.head, result.target))[0] == 0
    log = (await _git(runner, root, "log", "--oneline", "--no-decorate", f"{result.head}..{result.target}"))[1]
    result.commits = [line for line in log.splitlines() if line.strip()]
    changed = (await _git(runner, root, "diff", "--name-only", result.head, result.target, "--", *DEPENDENCY_FILES))[1]
    result.dependencies_changed = bool(changed.strip())
    result.ci = await ci_status(runner, repo, result.target, root)
    result.plugin_changed, result.vault_problem = await _vault_check(runner, vault)
    return result


def plan_text(p: Plan) -> str:
    if p.problems and not p.head:
        return "Update check failed: " + "; ".join(p.problems)
    moved = ""
    if p.running and p.running != p.head:
        moved = (f"The process runs `{p.running[:7]}`, but the checkout is at `{p.head[:7]}`: it was moved without a "
                 "restart. Applying restarts onto the newer one.\n")
    if p.up_to_date:
        if moved:
            return moved + f"The checkout is `origin/main`. `/admin jobs action:update-apply` restarts onto it."
        return f"ChaosX runs `{p.head[:7]}`, which is `origin/main`. Nothing to update."
    lines = [moved + f"Checkout `{p.head[:7]}` → `origin/main` `{p.target[:7]}` ({len(p.commits)} commit(s)), CI: **{p.ci}**"]
    lines += [f"- {c[:110]}" for c in p.commits[:MAX_COMMITS]]
    if len(p.commits) > MAX_COMMITS:
        lines.append(f"- …and {len(p.commits) - MAX_COMMITS} more")
    lines.append(f"Dependencies: {'change, `uv sync --frozen` runs' if p.dependencies_changed else 'unchanged'}. "
        f"Vault plugin: {'changes, the vault is fast-forwarded' if p.plugin_changed else 'unchanged'}.")
    blockers = p.blockers
    lines.append("Blocked: " + "; ".join(blockers) + "." if blockers else "Ready: `/admin jobs action:update-apply`.")
    return "\n".join(lines)


def state_path(db_path: Path | str) -> Path:
    return Path(db_path).resolve().parent / "self-update.json"


def read_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(state, sort_keys=True).encode("utf-8"))


UV_MISSING = "uv not found (not on PATH, not in ~/.local/bin), dependencies not synced"


def find_uv() -> str:
    """uv on PATH, else the installer's ~/.local/bin/uv (the service user's PATH has none); '' when neither exists."""
    found = shutil.which("uv")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "uv"
    return str(local) if local.is_file() else ""


async def _sync_dependencies(runner: Runner, root: Path) -> str:
    """'' when done; else the problem.

    `--inexact` keeps packages the lock does not list. The host venv carries runtime extras installed with
    `uv pip install` (pynacl, davey, faster-whisper, edge-tts, yt-dlp, av<19, pytest; see chaosx-micro-setup.sh),
    and an exact sync removes them: voice, video transcripts and the on-host test suite break with no error at start.
    """
    uv = find_uv()
    if not uv:
        return UV_MISSING + "."
    rc, _o, err = await runner([uv, "sync", "--frozen", "--inexact"], root, 600)
    return "" if rc == 0 else f"`uv sync --frozen --inexact` failed (exit {rc}): {err.strip()[:200]}"


async def apply(runner: Runner, *, repo: str, db_path: Path | str, root: Path = REPO_ROOT,
        vault: Path | None = None, running: str = "") -> tuple[bool, str]:
    """(restart needed, text). Changes nothing unless every check passes."""
    p = await plan(runner, repo=repo, root=root, vault=vault, running=running)
    if p.up_to_date and p.running and p.running != p.head and not p.problems:
        write_state(state_path(db_path), {"previous": p.running, "current": p.head, "action": "update",
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "reported": False})
        return True, plan_text(p).split("\n")[0] + f"\nRestarting onto `{p.head[:7]}` now."
    if p.up_to_date or p.blockers:
        return False, plan_text(p) + "\nNothing was changed."
    if p.plugin_changed and vault is not None:
        rc, _o, err = await _git(runner, vault, "merge", "--ff-only", "@{u}")
        if rc != 0:
            return False, f"The vault did not fast-forward ({err.strip()[:200]}). Nothing was changed."
    rc, _o, err = await _git(runner, root, "merge", "--ff-only", p.target)
    if rc != 0:
        return False, f"`git merge --ff-only` failed ({err.strip()[:200]}). The bot checkout is unchanged."
    if p.dependencies_changed:
        problem = await _sync_dependencies(runner, root)
        if problem:
            await _git(runner, root, "reset", "--keep", p.head)
            return False, problem + f" The checkout was moved back to `{p.head[:7]}`; no restart."
    write_state(state_path(db_path), {"previous": p.head, "current": p.target, "action": "update",
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "reported": False})
    return True, (plan_text(p).split("\nReady:")[0] + f"\nUpdated to `{p.target[:7]}`. Restarting now; I will DM you "
        "the running commit and the command sync result. `/admin jobs action:update-rollback` goes back to "
        f"`{p.head[:7]}`.")


async def rollback(runner: Runner, *, db_path: Path | str, root: Path = REPO_ROOT) -> tuple[bool, str]:
    path = state_path(db_path)
    state = read_state(path)
    previous = str(state.get("previous") or "")
    if not previous:
        return False, "No previous commit is recorded: nothing to roll back to."
    head = (await _git(runner, root, "rev-parse", "HEAD"))[1].strip()
    if head == previous:
        return False, f"ChaosX already runs `{previous[:7]}`."
    changed = (await _git(runner, root, "diff", "--name-only", head, previous, "--", *DEPENDENCY_FILES))[1]
    if changed.strip() and not find_uv():
        return False, UV_MISSING + ": the lock differs, so nothing was changed."
    rc, _o, err = await _git(runner, root, "reset", "--keep", previous)
    if rc != 0:
        return False, f"`git reset --keep {previous[:7]}` refused ({err.strip()[:200]}). Nothing was changed."
    if changed.strip():
        problem = await _sync_dependencies(runner, root)
        if problem:
            await _git(runner, root, "reset", "--keep", head)
            return False, problem + f" The checkout was moved back to `{head[:7]}`; no restart."
    write_state(path, {"previous": head, "current": previous, "action": "rollback",
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "reported": False})
    return True, f"Rolled back `{head[:7]}` → `{previous[:7]}`. Restarting now; I will DM you when it is back."


async def after_restart_text(runner: Runner, *, db_path: Path | str, sync_status: str,
        root: Path = REPO_ROOT, running: str = "") -> str:
    """The owner's DM after a start, once; '' when there is nothing to report.

    After an update or rollback this path made: the commit it runs and the command sync. After a start on a commit
    this path did not deploy (someone pulled and restarted by hand, or the operator agent did): that it arrived
    another way, so the two never disagree in silence. The first start with no record only notes the commit."""
    path = state_path(db_path)
    state = read_state(path)
    head = running or (await _git(runner, root, "rev-parse", "HEAD"))[1].strip()
    if not head:
        return ""
    if not state:
        write_state(path, {"current": head, "action": "baseline", "reported": True})
        return ""
    if state.get("reported"):
        if head == str(state.get("current") or ""):
            return ""
        state.update({"previous": str(state.get("current") or ""), "current": head, "action": "outside"})
        write_state(path, state)
        return (f"ChaosX started on `{head[:7]}`, which did not come through `/admin jobs action:update`. "
                f"Command sync: {sync_status}. `update-rollback` goes back to `{state['previous'][:7]}`.")
    state["reported"] = True
    write_state(path, state)
    expected = str(state.get("current") or "")
    match = "" if head == expected else f" (expected `{expected[:7]}`)"
    what = "Rollback" if state.get("action") == "rollback" else "Update"
    return f"{what} done: ChaosX now runs `{head[:7]}`{match}. Command sync: {sync_status}."


async def _cli(argv: Sequence[str]) -> int:
    """The same path from a shell, for the server's operator agent: plan | apply | rollback."""
    import argparse

    from .config import load_settings

    parser = argparse.ArgumentParser(prog="python -m chaosx_bot.self_update", description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("plan", "apply", "rollback"))
    verb = parser.parse_args(list(argv)).verb
    settings = load_settings()
    vault = Path(settings.obsidian_vault_path) if getattr(settings, "obsidian_vault_path", None) else None
    vault = vault if vault is not None and vault.is_dir() else None
    restart = False
    if verb == "plan":
        text = plan_text(await plan(run, repo=settings.self_update_repo, vault=vault))
    elif verb == "apply":
        restart, text = await apply(run, repo=settings.self_update_repo, db_path=settings.db_path, vault=vault)
    else:
        restart, text = await rollback(run, db_path=settings.db_path)
    print(text, flush=True)
    if restart:
        from .bot import schedule_chaosx_restart

        await schedule_chaosx_restart(int(datetime.now(timezone.utc).timestamp()))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_cli(sys.argv[1:])))
