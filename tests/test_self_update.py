"""Deploy from Discord: /admin jobs action:update|update-apply|update-rollback, with a fake git, gh, uv and restart."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import pytest

from chaosx_bot import self_update


@pytest.fixture(autouse=True)
def _uv_found(monkeypatch):
    """uv exists unless a test says otherwise (CI has none on PATH)."""
    monkeypatch.setattr(self_update, "find_uv", lambda: "/home/ubuntu/.local/bin/uv")
from chaosx_bot.bot import admin_update_text

OLD = "a" * 40
NEW = "b" * 40
ROOT = Path("/srv/bot")
VAULT = Path("/srv/vault")


class FakeHost:
    """A bot checkout at OLD with origin/main at NEW, a vault, gh check runs and uv. Records every command."""

    def __init__(self, *, ci: str = "success", dirty: str = "", ff: bool = True, lock_changed: bool = False,
            plugin_changed: bool = False, vault_dirty: str = "", uv_rc: int = 0) -> None:
        self.head = OLD
        self.ci, self.dirty, self.ff = ci, dirty, ff
        self.lock_changed, self.plugin_changed, self.vault_dirty, self.uv_rc = lock_changed, plugin_changed, vault_dirty, uv_rc
        self.calls: list[tuple[str, list[str]]] = []

    async def __call__(self, argv: Sequence[str], cwd: Path, timeout: float):
        args = list(argv)
        where = "vault" if cwd == VAULT else "bot"
        self.calls.append((where, args))
        if args[0] == "gh":
            runs = {"success": [{"status": "completed", "conclusion": "success"}],
                    "failure": [{"status": "completed", "conclusion": "failure"}],
                    "pending": [{"status": "in_progress", "conclusion": None}]}[self.ci]
            return 0, json.dumps({"check_runs": runs}), ""
        if Path(args[0]).stem.lower() == "uv":
            return self.uv_rc, "", "resolution failed" if self.uv_rc else ""
        git = args[1:]
        if where == "vault":
            if git[0] == "diff":
                return 0, (self_update.PLUGIN_FILE + "\n") if self.plugin_changed else "", ""
            if git[0] == "status":
                return 0, self.vault_dirty, ""
            return 0, "", ""
        if git[0] == "rev-parse":
            return 0, (self.head if git[1] == "HEAD" else NEW) + "\n", ""
        if git[0] == "status":
            return 0, self.dirty, ""
        if git[0] == "merge-base":
            return (0 if self.ff else 1), "", ""
        if git[0] == "log":
            return 0, "bbbbbbb Retire the weekly gaps note\nccccccc Corrections become doc fixes\n", ""
        if git[0] == "diff":
            return 0, "uv.lock\n" if self.lock_changed else "", ""
        if git[0] == "merge":
            self.head = git[-1]
            return 0, "", ""
        if git[0] == "reset":
            self.head = git[-1]
            return 0, "", ""
        return 0, "", ""

    def ran(self, *words: str) -> bool:
        return any(all(w in args for w in words) for _where, args in self.calls)


def _bot(tmp_path: Path):
    return SimpleNamespace(settings=SimpleNamespace(self_update_repo="hoops-mccann-dev/chaosx-discord-bot",
        db_path=tmp_path / "chaosx.db", obsidian_vault_path=None))


async def test_update_shows_commits_and_ci_and_changes_nothing(tmp_path: Path):
    host = FakeHost()
    text, audit, restart = await admin_update_text(_bot(tmp_path), "update", runner=host, root=ROOT)
    assert "`aaaaaaa` → `origin/main` `bbbbbbb` (2 commit(s)), CI: **success**" in text
    assert "Retire the weekly gaps note" in text and "Ready:" in text and restart is False
    assert not host.ran("merge", "--ff-only") and host.head == OLD


@pytest.mark.parametrize("kwargs, reason", [
    ({"ci": "failure"}, "is failure, not green"),
    ({"ci": "pending"}, "is pending, not green"),
    ({"dirty": " M src/chaosx_bot/bot.py\n"}, "local changes"),
    ({"ff": False}, "does not fast-forward"),
])
async def test_apply_refuses_and_changes_nothing(tmp_path: Path, kwargs, reason):
    host = FakeHost(**kwargs)
    text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-apply", runner=host, root=ROOT)
    assert reason in text and "Nothing was changed" in text and restart is False
    assert host.head == OLD and not host.ran("merge", "--ff-only") and not self_update.state_path(tmp_path / "chaosx.db").exists()


async def test_apply_fast_forwards_records_previous_and_asks_for_restart(tmp_path: Path):
    host = FakeHost()
    text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-apply", runner=host, root=ROOT)
    assert restart is True and host.head == NEW and "Updated to `bbbbbbb`" in text
    assert not any(Path(args[0]).stem.lower() == "uv" for _w, args in host.calls)  # lock unchanged: no dependency sync
    state = json.loads(self_update.state_path(tmp_path / "chaosx.db").read_text(encoding="utf-8"))
    assert state["previous"] == OLD and state["current"] == NEW and state["reported"] is False

    dm = await self_update.after_restart_text(host, db_path=tmp_path / "chaosx.db", sync_status="passed", root=ROOT)
    assert dm == "Update done: ChaosX now runs `bbbbbbb`. Command sync: passed."
    assert await self_update.after_restart_text(host, db_path=tmp_path / "chaosx.db", sync_status="passed", root=ROOT) == ""

    text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-rollback", runner=host, root=ROOT)
    assert restart is True and host.head == OLD and "Rolled back `bbbbbbb` → `aaaaaaa`" in text
    assert host.ran("reset", "--keep", OLD)
    dm = await self_update.after_restart_text(host, db_path=tmp_path / "chaosx.db", sync_status="FAILED (HTTPException)", root=ROOT)
    assert dm.startswith("Rollback done: ChaosX now runs `aaaaaaa`") and "FAILED" in dm


async def test_dependencies_sync_only_when_the_lock_changed_and_failure_moves_back(tmp_path: Path):
    host = FakeHost(lock_changed=True)
    _text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-apply", runner=host, root=ROOT)
    # --inexact: an exact sync would remove the host's runtime extras (voice, video, tests) that the lock does not list
    assert restart is True and host.ran("sync", "--frozen", "--inexact")
    host = FakeHost(lock_changed=True, uv_rc=1)
    text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-apply", runner=host, root=ROOT)
    assert restart is False and host.head == OLD and "uv sync --frozen --inexact` failed" in text


async def test_vault_plugin_moves_only_when_it_changed_and_the_vault_is_clean(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / ".git").mkdir(parents=True)
    host = FakeHost(plugin_changed=True, vault_dirty=" M Temp.md\n")

    async def runner(argv, cwd, timeout):
        return await host(argv, VAULT if cwd == vault else cwd, timeout)

    restart, text = await self_update.apply(runner, repo="r/r", db_path=tmp_path / "c.db", root=ROOT, vault=vault)
    assert restart is False and "vault has local changes" in text and host.head == OLD
    host = FakeHost(plugin_changed=True)
    restart, _text = await self_update.apply(runner, repo="r/r", db_path=tmp_path / "d.db", root=ROOT, vault=vault)
    assert restart is True and any(w == "vault" and a[1:3] == ["merge", "--ff-only"] for w, a in host.calls)
    host = FakeHost(plugin_changed=False)  # the plugin file did not change: the vault is left alone
    restart, _text = await self_update.apply(runner, repo="r/r", db_path=tmp_path / "e.db", root=ROOT, vault=vault)
    assert restart is True and not any(w == "vault" and "merge" in a for w, a in host.calls)


async def test_rollback_without_a_recorded_update(tmp_path: Path):
    text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-rollback", runner=FakeHost(), root=ROOT)
    assert restart is False and "nothing to roll back" in text


def test_update_path_is_owner_only_and_restarts_through_the_safe_restart():
    source = (Path(__file__).resolve().parents[1] / "src" / "chaosx_bot" / "bot.py").read_text(encoding="utf-8")
    callers = [line for line in source.splitlines() if "admin_update_text(" in line and "def admin_update_text" not in line]
    assert len(callers) == 1  # inside /admin jobs, whose work runs through run_owner_op
    jobs = source[source.index("async def admin_jobs("):]
    jobs = jobs[: jobs.index("bot.tree.add_command")]
    assert "run_owner_op(bot, interaction" in jobs and "schedule_chaosx_restart(interaction.id)" in jobs


def test_health_line_names_the_running_build_and_a_checkout_moved_without_restart():
    assert self_update.build_line(OLD) == "Running build: `aaaaaaa`."
    assert "checkout is at `bbbbbbb`: it was moved without a restart" in self_update.build_line(OLD, NEW)
    assert "unknown" in self_update.build_line("")


async def test_checkout_pulled_by_someone_else_is_shown_and_apply_restarts_onto_it(tmp_path: Path):
    host = FakeHost()
    host.head = NEW  # the operator agent pulled, but did not restart: the process still runs OLD
    bot = _bot(tmp_path)
    bot.running_commit = OLD
    text, _audit, restart = await admin_update_text(bot, "update", runner=host, root=ROOT)
    assert "The process runs `aaaaaaa`, but the checkout is at `bbbbbbb`" in text and restart is False
    text, _audit, restart = await admin_update_text(bot, "update-apply", runner=host, root=ROOT)
    assert restart is True and "Restarting onto `bbbbbbb`" in text
    assert not host.ran("merge", "--ff-only")
    assert self_update.read_state(self_update.state_path(bot.settings.db_path))["previous"] == OLD


async def test_a_build_that_did_not_come_through_update_is_reported_once(tmp_path: Path):
    host = FakeHost()
    db = tmp_path / "chaosx.db"
    first = await self_update.after_restart_text(host, db_path=db, sync_status="passed", root=ROOT, running=OLD)
    assert first == ""  # the first start only records the baseline
    again = await self_update.after_restart_text(host, db_path=db, sync_status="passed", root=ROOT, running=OLD)
    assert again == ""
    outside = await self_update.after_restart_text(host, db_path=db, sync_status="passed", root=ROOT, running=NEW)
    assert "started on `bbbbbbb`, which did not come through `/admin jobs action:update`" in outside
    assert "goes back to `aaaaaaa`" in outside
    assert await self_update.after_restart_text(host, db_path=db, sync_status="passed", root=ROOT, running=NEW) == ""
    host.head = NEW  # the outside deploy moved the checkout
    restart, text = await self_update.rollback(host, db_path=db, root=ROOT)
    assert restart is True and host.head == OLD  # rollback works after an outside deploy too


def test_the_operator_agent_has_the_same_path_from_a_shell():
    source = Path(self_update.__file__).read_text(encoding="utf-8")
    assert 'choices=("plan", "apply", "rollback")' in source and "schedule_chaosx_restart" in source


async def test_without_uv_a_lock_change_is_refused_before_anything_moves(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(self_update, "find_uv", lambda: "")
    host = FakeHost(lock_changed=True)
    text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-apply", runner=host, root=ROOT)
    assert restart is False and host.head == OLD and not host.ran("merge", "--ff-only")
    assert "uv not found (not on PATH, not in ~/.local/bin), dependencies not synced" in text
    host = FakeHost()  # no lock change: uv is not needed
    _text, _audit, restart = await admin_update_text(_bot(tmp_path), "update-apply", runner=host, root=ROOT)
    assert restart is True


def test_find_uv_falls_back_to_local_bin(tmp_path: Path, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(self_update.shutil, "which", lambda name: None)
    monkeypatch.setattr(self_update.Path, "home", classmethod(lambda cls: tmp_path))
    assert self_update.find_uv() == ""
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    (tmp_path / ".local" / "bin" / "uv").write_bytes(b"")
    assert self_update.find_uv() == str(tmp_path / ".local" / "bin" / "uv")


async def test_role_colour_refusal_is_logged_once_and_the_owner_command_still_says_it():
    import discord

    from chaosx_bot.bot import ChaosXBot

    calls = []

    async def edit(**_kwargs):
        calls.append(1)
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")

    role = SimpleNamespace(id=5, name="ChaosX bot", colour=SimpleNamespace(value=0), is_default=lambda: False, edit=edit)
    guild = SimpleNamespace(me=SimpleNamespace(top_role=role))
    bot = SimpleNamespace(settings=SimpleNamespace(chaosx_role_color=0xC0392B))
    apply = ChaosXBot._apply_chaosx_role_color
    first, second, forced = ({"created": [], "failed": []} for _ in range(3))
    await apply(bot, guild, first)
    await apply(bot, guild, second)
    await apply(bot, guild, forced, force=True)
    assert len(first["failed"]) == 1 and "Server Settings > Roles" in first["failed"][0]
    assert second["failed"] == [] and len(calls) == 2 and len(forced["failed"]) == 1
