"""Automatic tool-fault filing (D-395) under the caps: N separate days, one filing per signature, three a day.

The reporter here is a small stand-in with the kit reporter's interface (``main(argv, root, run)``): it files only when
``--file`` is passed and the workspace setting allows it, and prints the kit's ``FILED ...: <url>`` line. The last test
runs the real kit reporter when it is checked out beside the bot.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chaosx_bot import tool_faults
from chaosx_bot.bot import ChaosXBot, admin_faults_text
from chaosx_bot.focus_trees import FocusTreeError, _structured_content, recorded_call
from chaosx_bot.tool_faults import FaultSignature

from test_tool_faults import KIT_REPORTER, MEMBER_ID, MEMBER_TEXT, FakeGh, FakeToolServer, needs_kit

FAKE_REPORTER = r"""
import json, sys
from pathlib import Path
CALLS = []
def main(argv, root, run=None):
    automatic = json.loads((Path(root) / ".hoi4-agent" / "settings.json").read_text()).get("report_tool_faults_automatically")
    CALLS.append(list(argv))
    with (Path(root) / "calls.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(list(argv)) + "\n")
    if "--file" not in argv:
        print("report-fault: draft")
        return 0
    if not automatic and "--user-said" not in argv:
        print("report-fault: NOT FILED: setting is off")
        return 1
    tool = argv[argv.index("--tool") + 1]
    n = len((Path(root) / "calls.jsonl").read_text().splitlines())
    print(f"report-fault: FILED the issue '{tool}' in hoops-mccann-dev/hoi4-agent-tools: https://github.com/hoops-mccann-dev/hoi4-agent-tools/issues/{n}")
    return 0
"""

BROKEN_REPORTER = "from lib import usage_record  # the kit main of today has no lib/ beside report_fault.py\n"


@pytest.fixture()
def store(tmp_path: Path):
    fault_store = tool_faults.FaultStore(tmp_path / "bot.db")
    tool_faults.install(tool_faults.FaultRecorder(fault_store, version="4.22.3"))
    yield fault_store
    tool_faults.install(None)


def _reporter(tmp_path: Path, text: str = FAKE_REPORTER) -> Path:
    path = tmp_path / "kit" / ".tools" / "report_fault.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _sig(call: str = "hoi4.focus_render", code: str = "LAYOUT_ENGINE_CRASH") -> FaultSignature:
    return FaultSignature(tool_faults.TOOL_NAME, "4.22.3", call, "error", (code,))


def _on_days(store, signature: FaultSignature, days: list[str], times: int = 1) -> int:
    for day in days:
        for _ in range(times):
            store.record(signature, now=f"{day}T10:00:00Z")
    return next(row["id"] for row in store.rows(include_closed=True) if row["signature"] == signature.key)


def _file(store, tmp_path: Path, reporter: Path | None, *, now: str = "2026-12-19T12:00:00Z", **kwargs) -> tuple[list, list]:
    logs: list[str] = []
    results = tool_faults.auto_file(store, reporter=reporter, mod_root=None, state_dir=tmp_path / "state", now=now,
        log=logs.append, **kwargs)
    return results, logs


def test_one_member_on_one_day_files_nothing(store, tmp_path: Path):
    fault_id = _on_days(store, _sig(), ["2026-12-19"], times=50)  # one member hammering the same fault all day
    results, _ = _file(store, tmp_path, _reporter(tmp_path))
    assert results == [] and store.get(fault_id)["state"] == "new"
    _on_days(store, _sig(), ["2026-12-18"])
    assert _file(store, tmp_path, _reporter(tmp_path))[0] == []  # two days are still not enough


def test_three_separate_days_files_once_automatically(store, tmp_path: Path):
    fault_id = _on_days(store, _sig(), ["2026-12-17", "2026-12-18", "2026-12-19"])
    reporter = _reporter(tmp_path)
    results, logs = _file(store, tmp_path, reporter)
    assert [r["outcome"] for r in results] == ["filed"]
    row = store.get(fault_id)
    assert row["state"] == "filed" and row["url"].startswith("https://github.com/hoops-mccann-dev/hoi4-agent-tools/issues/")
    settings = json.loads((tmp_path / "state" / ".hoi4-agent" / "settings.json").read_text(encoding="utf-8"))
    assert settings == {"report_tool_faults_automatically": True}
    assert any("filed" in line for line in logs)
    # One issue per signature ever: more days later file nothing new.
    _on_days(store, _sig(), ["2026-12-20", "2026-12-21"])
    assert _file(store, tmp_path, reporter, now="2026-12-21T12:00:00Z")[0] == []


def test_at_most_three_a_day_and_the_rest_wait(store, tmp_path: Path):
    days = ["2026-12-15", "2026-12-16", "2026-12-17"]
    ids = [_on_days(store, _sig(code=f"RENDER_FAULT_{n}"), days) for n in range(5)]
    reporter = _reporter(tmp_path)
    first, logs = _file(store, tmp_path, reporter)
    assert len(first) == 3 and any("daily cap" in line for line in logs)
    assert _file(store, tmp_path, reporter)[0] == []  # same day: cap still reached
    second, _ = _file(store, tmp_path, reporter, now="2026-12-20T09:00:00Z")
    assert len(second) == 2
    assert {store.get(i)["state"] for i in ids} == {"filed"}


def test_caller_environment_and_dismissed_faults_are_never_filed(store, tmp_path: Path):
    days = ["2026-12-17", "2026-12-18", "2026-12-19"]
    caller = _on_days(store, _sig(code="TARGET_NOT_FOUND"), days)
    environment = _on_days(store, FaultSignature(tool_faults.TOOL_NAME, "4.22.3", "hoi4.focus_render", "exception",
        ("EXCEPTION_TimeoutError",)), days)
    dismissed = _on_days(store, _sig(code="LAYOUT_ENGINE_CRASH"), days)
    store.set_state(dismissed, "dismissed")
    assert _file(store, tmp_path, _reporter(tmp_path))[0] == []
    assert [store.get(i)["state"] for i in (caller, environment, dismissed)] == ["new", "new", "dismissed"]


async def test_no_member_text_reaches_the_reporter(store, tmp_path: Path):
    server = FakeToolServer({"hoi4.focus_render": {"status": "error", "code": "LAYOUT_ENGINE_CRASH"}})
    with pytest.raises(FocusTreeError):  # the member's own call, with their text in the arguments
        _structured_content(await recorded_call(server, "hoi4.focus_render", {"treeId": MEMBER_TEXT}))
    _on_days(store, _sig(), ["2026-01-01", "2026-01-02"])  # the same signature on two earlier days
    assert store.days_seen(store.rows()[0]["signature"]) == 3
    reporter = _reporter(tmp_path)
    results, _ = _file(store, tmp_path, reporter)
    assert results and results[0]["outcome"] == "filed"
    module_text = (tmp_path / "state" / "calls.jsonl").read_text(encoding="utf-8") + results[0]["output"]
    for leaked in ("Holly", "hollyland", MEMBER_ID):
        assert leaked not in module_text


def test_missing_or_unloadable_reporter_means_recorded_not_filed(store, tmp_path: Path):
    """Deploy today with the kit's main checkout: the reporter is absent or cannot import its lib/ helpers."""
    fault_id = _on_days(store, _sig(), ["2026-12-17", "2026-12-18", "2026-12-19"])
    results, logs = _file(store, tmp_path, None)
    assert results == [] and logs == ["[faults] 1 fault(s) recorded, not filed: the kit reporter (.tools/report_fault.py) is not on this host"]

    broken = _reporter(tmp_path, BROKEN_REPORTER)
    results, logs = _file(store, tmp_path, broken)
    assert results == [] and len(logs) == 1 and logs[0].startswith("[faults] recorded, not filed: NOT FILED: the kit reporter")
    assert "Error" in logs[0]  # ModuleNotFoundError, or ImportError where some other `lib` folder exists
    assert store.get(fault_id)["state"] == "new"  # kept for a later round and for the owner's review


async def test_unloadable_reporter_in_owner_command_and_member_path(store, tmp_path: Path):
    broken = _reporter(tmp_path, BROKEN_REPORTER)
    # The member-facing path only records; it never loads the reporter, and raises only its own error.
    server = FakeToolServer({"hoi4.focus_render": {"status": "error", "code": "LAYOUT_ENGINE_CRASH"}})
    with pytest.raises(FocusTreeError):
        _structured_content(await recorded_call(server, "hoi4.focus_render", {"treeId": "example"}))
    fault_id = store.rows()[0]["id"]
    settings = SimpleNamespace(fault_reporter_path=str(broken), extra_knowledge_roots="", fault_report_state_dir=tmp_path / "s",
        db_path=tmp_path / "bot.db", focus_tree_repo=None, chaos_redux_repo=None)
    text, audit = await admin_faults_text(SimpleNamespace(fault_store=store, settings=settings), "draft", fault_id)
    assert "NOT FILED" in text and "could not load" in text and "exit 1" in audit


class FakeOwnerDm:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str, **_: Any) -> None:
        self.sent.append(text)


async def test_bot_round_tells_the_owner_what_was_filed(store, tmp_path: Path):
    _on_days(store, _sig(), ["2026-12-16", "2026-12-17", "2026-12-18"])
    dm = FakeOwnerDm()

    async def owner_dm():
        return dm

    settings = SimpleNamespace(fault_report_auto=True, fault_report_daily_cap=3, fault_report_min_days=3,
        fault_reporter_path=str(_reporter(tmp_path)), extra_knowledge_roots="", fault_report_state_dir=tmp_path / "s",
        db_path=tmp_path / "bot.db", focus_tree_repo=None, chaos_redux_repo=None)
    bot = SimpleNamespace(settings=settings, fault_store=store, _owner_dm_channel=owner_dm)
    results = await ChaosXBot.file_tool_faults(bot)
    assert [r["outcome"] for r in results] == ["filed"]
    assert len(dm.sent) == 1 and "issues/" in dm.sent[0] and "/admin jobs action:faults" in dm.sent[0]
    settings.fault_report_auto = False
    _on_days(store, _sig(code="OTHER_CRASH"), ["2026-12-16", "2026-12-17", "2026-12-18"])
    assert await ChaosXBot.file_tool_faults(bot) == []


@needs_kit
def test_automatic_filing_through_the_kit_reporter(store, tmp_path: Path):
    fault_id = _on_days(store, _sig(), ["2026-12-17", "2026-12-18", "2026-12-19"])
    gh = FakeGh()
    results, _ = _file(store, tmp_path, KIT_REPORTER, run=gh, gh_present=True)
    assert [r["outcome"] for r in results] == ["filed"], results
    assert store.get(fault_id)["url"].endswith("/999")
    assert any(c[:3] == ["gh", "issue", "create"] for c in gh.commands)
    assert not any("--user-said" in " ".join(c) for c in gh.commands)
