"""Tool-fault signatures and the owner-only reporting path (D-394/D-396).

A fake tool server (a session whose ``call_tool`` answers like HOI4 Agent Tools 4.x) and a fake ``gh`` (the reporter's
``run`` hook) stand in for everything external: no test reaches GitHub, Discord or an MCP process.
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

from chaosx_bot import tool_faults
from chaosx_bot.bot import admin_faults_text
from chaosx_bot.focus_trees import FocusTreeError, _structured_content, recorded_call

MEMBER_TEXT = "Holly's secret event hollyland.7 <@123456789012345678>"
MEMBER_ID = "123456789012345678"

KIT_CANDIDATES = [
    os.environ.get("CHAOSX_TEST_KIT_REPORTER", ""),
    str(Path(__file__).resolve().parents[2] / "kit-wt-lessons3" / ".tools" / "report_fault.py"),
    str(Path(__file__).resolve().parents[2] / "agentic-hoi4-modding" / ".tools" / "report_fault.py"),
]
KIT_REPORTER = next((Path(p) for p in KIT_CANDIDATES if p and Path(p).is_file()), None)
needs_kit = pytest.mark.skipif(KIT_REPORTER is None, reason="the kit's .tools/report_fault.py is not checked out here")


class FakeToolServer:
    """Answers like Agent Tools 4.x: structuredContent with status/code/blockers; the text echoes the input."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.calls.append((name, arguments))
        answer = self.answers[name]
        if isinstance(answer, BaseException):
            raise answer
        echo = json.dumps({"message": f"could not handle {arguments}", **answer})
        return CallToolResult(
            content=[TextContent(type="text", text=echo)],
            structuredContent={**answer, "message": f"failed on {arguments}"},
            isError=answer.get("status") == "error",
        )


@pytest.fixture()
def store(tmp_path: Path):
    fault_store = tool_faults.FaultStore(tmp_path / "bot.db")
    tool_faults.install(tool_faults.FaultRecorder(fault_store, version="4.12.0"))
    yield fault_store
    tool_faults.install(None)


def _db_text(path: Path) -> str:
    return path.read_bytes().decode("latin-1")


async def test_failed_call_records_signature_without_member_input(store, tmp_path: Path):
    server = FakeToolServer({
        "hoi4.focus_render": {
            "status": "error",
            "code": "LAYOUT_ENGINE_CRASH",
            "blockers": [{"code": "RENDER_FAILED", "message": MEMBER_TEXT, "details": {"who": MEMBER_ID}}],
        }
    })
    with pytest.raises(FocusTreeError):
        _structured_content(await recorded_call(server, "hoi4.focus_render", {"treeId": MEMBER_TEXT, "user": MEMBER_ID}))
    rows = store.rows()
    assert len(rows) == 1
    row = rows[0]
    assert (row["tool"], row["version"], row["call"], row["status"]) == ("hoi4-agent-tools", "4.12.0", "hoi4.focus_render", "error")
    assert json.loads(row["codes"]) == ["LAYOUT_ENGINE_CRASH", "RENDER_FAILED"]
    assert row["classification"] == "tool"
    stored = _db_text(tmp_path / "bot.db") + "".join(
        p.read_bytes().decode("latin-1") for p in tmp_path.glob("bot.db-*")
    )
    for leaked in ("Holly", "hollyland", MEMBER_ID):
        assert leaked not in stored


async def test_repeat_counts_and_ok_records_nothing(store):
    server = FakeToolServer({
        "hoi4.gui_render": {"status": "blocked", "code": "GUI_LAYOUT_UNSUPPORTED"},
        "hoi4.tech_render": {"status": "ok", "artifacts": []},
    })
    for _ in range(3):
        with pytest.raises(FocusTreeError):
            _structured_content(await recorded_call(server, "hoi4.gui_render", {"windowName": MEMBER_TEXT}))
    _structured_content(await recorded_call(server, "hoi4.tech_render", {}))
    rows = store.rows()
    assert [(r["call"], r["count"], r["status"]) for r in rows] == [("hoi4.gui_render", 3, "blocked")]


async def test_raised_failure_and_private_tools(store):
    server = FakeToolServer({
        "hoi4.reference_search": TimeoutError(MEMBER_TEXT),
        "chaosx.visual_revision": {"status": "error", "code": "PLUGIN_BROKEN"},
    })
    with pytest.raises(TimeoutError):
        await recorded_call(server, "hoi4.reference_search", {"query": MEMBER_TEXT})
    with pytest.raises(FocusTreeError):
        _structured_content(await recorded_call(server, "chaosx.visual_revision", {}))
    rows = store.rows()
    assert len(rows) == 1  # the private plugin is never a public fault
    assert json.loads(rows[0]["codes"]) == ["EXCEPTION_TimeoutError"]
    assert rows[0]["classification"] == "environment"


def test_classification_and_code_filter():
    caller = tool_faults.signature_from_payload(
        "hoi4.event_render", {"structuredContent": {"status": "blocked", "code": "EVENT_NOT_FOUND"}}, version="1"
    )
    assert caller is not None and caller.classification == "caller"
    odd = tool_faults.signature_from_payload(
        "hoi4.event_render",
        {"isError": True, "structuredContent": {"status": "error", "code": MEMBER_TEXT, "blockers": [{"code": "lower_case"}]}},
        version="1",
    )
    assert odd is not None and odd.codes == ()
    assert tool_faults.version_from_args("-y hoi4-agent-tools@4.12.0") == "4.12.0"
    assert tool_faults.version_from_args("/srv/tools/dist/bin/stdio.js") == "unpinned"


class FakeGh:
    def __init__(self, existing: list[dict[str, Any]] | None = None) -> None:
        self.existing = existing or []
        self.commands: list[list[str]] = []

    def __call__(self, arguments):
        args = list(arguments)
        self.commands.append(args)
        if args[:3] == ["gh", "auth", "status"]:
            return 0, "Logged in"
        if args[:3] == ["gh", "issue", "list"]:
            return 0, json.dumps(self.existing)
        if args[:3] == ["gh", "issue", "create"]:
            body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.filed_body = body
            self.filed_title = args[args.index("--title") + 1]
            return 0, "https://github.com/hoops-mccann-dev/hoi4-agent-tools/issues/999"
        return 1, "unexpected"


def _bot(tmp_path: Path, fault_store, reporter: Path | None) -> Any:
    mod = tmp_path / "mod"
    (mod / "common" / "country_tags").mkdir(parents=True)
    (mod / "common" / "country_tags" / "01_mod.txt").write_text('ZZQ = "countries/Zzq.txt"\n', encoding="utf-8")
    settings = SimpleNamespace(
        fault_reporter_path=str(reporter or ""),
        extra_knowledge_roots="",
        fault_report_state_dir=tmp_path / "fault-reports",
        db_path=tmp_path / "bot.db",
        focus_tree_repo=mod,
        chaos_redux_repo=mod,
    )
    return SimpleNamespace(fault_store=fault_store, settings=settings)


async def _seed(store) -> int:
    server = FakeToolServer({"hoi4.focus_render": {"status": "error", "code": "LAYOUT_ENGINE_CRASH"}})
    with pytest.raises(FocusTreeError):
        _structured_content(await recorded_call(server, "hoi4.focus_render", {"treeId": MEMBER_TEXT}))
    return store.rows()[0]["id"]


@needs_kit
async def test_owner_draft_then_file_through_kit_reporter(store, tmp_path: Path):
    fault_id = await _seed(store)
    bot = _bot(tmp_path, store, KIT_REPORTER)
    gh = FakeGh()
    text, _ = await admin_faults_text(bot, "draft", fault_id, run=gh, gh_present=True)
    assert "exit 0" in text and "no open duplicate" in text
    assert not any(c[:3] == ["gh", "issue", "create"] for c in gh.commands)  # a draft never files
    assert store.get(fault_id)["state"] == "drafted"

    text, _ = await admin_faults_text(bot, "file", fault_id, run=gh, gh_present=True)
    assert "issues/999" in text
    row = store.get(fault_id)
    assert row["state"] == "filed" and row["url"].endswith("/999")
    public = gh.filed_title + gh.filed_body
    assert "LAYOUT_ENGINE_CRASH" in public and "hoi4.focus_render" in public
    for leaked in ("Holly", "hollyland", MEMBER_ID, str(tmp_path)):
        assert leaked not in public
    settings = json.loads((tmp_path / "fault-reports" / ".hoi4-agent" / "settings.json").read_text(encoding="utf-8"))
    assert settings == {"report_tool_faults_automatically": False}


@needs_kit
async def test_duplicate_gets_a_comment_not_a_second_issue(store, tmp_path: Path):
    fault_id = await _seed(store)
    gh = FakeGh(existing=[{"number": 7, "title": "focus_render crash", "url": "https://github.com/x/y/issues/7"}])
    text, _ = await admin_faults_text(_bot(tmp_path, store, KIT_REPORTER), "draft", fault_id, run=gh, gh_present=True)
    assert "#7" in text and "add this comment" in text


@needs_kit
def test_mod_content_is_refused_before_filing(tmp_path: Path):
    # A field that carries one of the mod's own country tags must be refused by the kit's filter, never filed.
    fault = {"id": 1, "call": "hoi4.focus_render", "version": "ZZQ", "status": "error",
        "codes": json.dumps(["LAYOUT_ENGINE_CRASH"]), "count": 1, "first_seen": "2026-12-19", "last_seen": "2026-12-19"}
    mod = tmp_path / "mod" / "common" / "country_tags"
    mod.mkdir(parents=True)
    (mod / "01_mod.txt").write_text('ZZQ = "countries/Zzq.txt"\n', encoding="utf-8")
    gh = FakeGh()
    status, output, url = tool_faults.run_reporter(fault, reporter=KIT_REPORTER, mod_root=tmp_path / "mod",
        state_dir=tmp_path / "state", file=True, run=gh, gh_present=True)
    assert status == 1 and "REFUSED" in output and url == ""
    assert gh.commands == []


def test_bot_privacy_filter_catches_discord_ids_and_mentions():
    assert tool_faults.bot_privacy_problems(f"seen by <@{MEMBER_ID}>") == ["a Discord-id-shaped number", "a mention"]
    assert tool_faults.bot_privacy_problems("hoi4.focus_render 4.12.0 LAYOUT_ENGINE_CRASH") == []


async def test_missing_reporter_and_unknown_actions(store, tmp_path: Path):
    fault_id = await _seed(store)
    bot = _bot(tmp_path, store, None)
    text, _ = await admin_faults_text(bot, "file", fault_id)
    assert "not on this host" in text
    text, _ = await admin_faults_text(bot, "post-it-publicly", fault_id)
    assert "Use `action:faults`" in text
    text, _ = await admin_faults_text(bot, "dismiss", fault_id)
    assert store.rows() == []
    text, _ = await admin_faults_text(SimpleNamespace(fault_store=None, settings=None), "list", 0)
    assert "off" in text


def test_faults_path_is_owner_only_and_nothing_public_reaches_it():
    source = (Path(__file__).resolve().parents[1] / "src" / "chaosx_bot" / "bot.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    jobs = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "admin_jobs"]
    assert len(jobs) == 1
    body = ast.get_source_segment(source, jobs[0]) or ""
    assert "run_owner_op" in body and "admin_faults_text" in body
    callers = [line for line in source.splitlines() if "admin_faults_text(" in line and "def admin_faults_text" not in line]
    assert len(callers) == 1  # only the owner command calls it
    assert source.count("tool_faults.run_reporter") == 1


async def test_choke_point_keeps_codes_in_the_error_and_the_audit_summary(store):
    from chaosx_bot.event_visuals import EventVisualError

    server = FakeToolServer({
        "hoi4.event_render": {"status": "blocked", "code": "GRAPH_TOO_LARGE", "blockers": [{"code": "NODE_LIMIT", "message": MEMBER_TEXT}]},
        "chaosx.visual_revision": {"status": "error", "code": "PLUGIN_BROKEN"},
    })
    with pytest.raises(FocusTreeError) as caught:
        _structured_content(await recorded_call(server, "hoi4.event_render", {"selector": MEMBER_TEXT}))
    assert "hoi4.event_render blocked GRAPH_TOO_LARGE,NODE_LIMIT" in str(caught.value)
    try:
        raise EventVisualError("Event chain render failed") from caught.value
    except EventVisualError as wrapped:
        summary = tool_faults.fault_summary(wrapped)
    assert summary == "hoi4-agent-tools 4.12.0 hoi4.event_render blocked GRAPH_TOO_LARGE,NODE_LIMIT"
    assert "Holly" not in summary and MEMBER_ID not in summary

    with pytest.raises(FocusTreeError) as private:
        _structured_content(await recorded_call(server, "chaosx.visual_revision", {}))
    assert tool_faults.fault_summary(private.value).startswith("chaosx-plugin 4.12.0 chaosx.visual_revision error PLUGIN_BROKEN")
    assert [row["call"] for row in store.rows()] == ["hoi4.event_render"]  # the plugin is described, never stored


async def test_raised_failure_summary_names_the_call_not_the_message(store):
    server = FakeToolServer({"hoi4.reference_read": RuntimeError(MEMBER_TEXT)})
    with pytest.raises(RuntimeError) as caught:
        await recorded_call(server, "hoi4.reference_read", {"id": MEMBER_TEXT})
    summary = tool_faults.fault_summary(caught.value)
    assert summary == "hoi4-agent-tools 4.12.0 hoi4.reference_read exception EXCEPTION_RuntimeError"
    assert tool_faults.fault_summary(ValueError(MEMBER_TEXT)) == "ValueError"


def test_installed_version_follows_a_local_install_and_prefers_a_pin(tmp_path):
    package = tmp_path / "mcp4" / "node_modules" / "hoi4-agent-tools"
    (package / "dist").mkdir(parents=True)
    (package / "package.json").write_text('{"name": "hoi4-agent-tools", "version": "4.12.0"}', encoding="utf-8")
    (package / "dist" / "index.js").write_text("", encoding="utf-8")
    script = (package / "dist" / "index.js").as_posix()  # shlex would eat Windows backslashes
    assert tool_faults.installed_version("node", script) == ("4.12.0", f"installed at {package}")
    assert tool_faults.installed_version("npx", f"--prefix {(tmp_path / 'mcp4').as_posix()} hoi4-agent-tools")[0] == "4.12.0"
    assert tool_faults.installed_version("npx", "-y hoi4-agent-tools@4.22.3") == ("4.22.3", "pinned in CHAOSX_FOCUS_MCP_ARGS")
    assert tool_faults.installed_version("node", "/nowhere/index.js")[0] == ""
