"""Setup-aware help: the shared setup state reaches only a private reply, never a public one."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chaosx_bot import account_link, tool_faults
from chaosx_bot.account_link import AccountsClient, LinkStore, SupportState

SRC = Path(__file__).resolve().parents[1] / "src" / "chaosx_bot"

STATE_PAYLOAD: dict[str, Any] = {
    "display_name": "Zorblax Quentworth",
    "linked_at": "2026-12-20T10:00:00Z",
    "preferences": {"default_client": "claude_code", "theme_choice": "midnight-lagoon"},
    "last_assistant": {
        "surface": "web",
        "page": "step:components",
        "step": "components",
        "project_id": "ctx-proj-77",
        "app_version": "1.0.0",
        "os": "web",
        "last_error": "NODE_UNSUPPORTED",
        "updated_at": "2026-12-20T09:05:00Z",
    },
    "projects": [
        {
            "name": "Frostmarch Overhaul",
            "mod_folder": "frostmarch_overhaul_dev",
            "updated_at": "2026-12-20T09:00:00Z",
            "support_state": {
                "schema": 1,
                "edition": "desktop",
                "app_version": "1.0.0",
                "os": {"family": "windows", "version": "11", "arch": "x86_64"},
                "goal": "Make a frost themed alternate history focus tree",
                "step": "components",
                "steps_done": ["description", "identity"],
                "status": "failed",
                "components": [{"id": "mcp.hoi4_agent_tools", "chosen": True, "installed_version": None}],
                "clients": [{"id": "claude_code", "version": "2.1.0"}],
                "last_errors": [
                    {"at": "2026-12-20T08:59:00Z", "step": "install", "signature": "NODE_UNSUPPORTED",
                     "message": "Node 18.4.2 at ~/qrystal-node is too old"},
                    {"at": "2026-12-20T08:58:00Z", "step": "install", "signature": "not a code",
                     "message": "free text from Plimbo"},
                ],
                "diagnostics": {"disk": "C: 3.1 GB free on volume Vellichor"},
                "updated_at": "2026-12-20T09:00:00Z",
            },
        }
    ],
}

PRIVATE_FIELDS = [
    "Zorblax Quentworth", "Frostmarch Overhaul", "frostmarch_overhaul_dev", "frost themed alternate history",
    "qrystal-node", "Plimbo", "Vellichor", "midnight-lagoon", "step:components", "ctx-proj-77",
]


def fetcher(status: int, body: Any, seen: list[tuple[str, dict[str, str]]] | None = None):
    async def fetch(url: str, headers: dict[str, str]):
        if seen is not None:
            seen.append((url, headers))
        return status, body

    return fetch


def run(coro):
    return asyncio.run(coro)


def test_client_reads_with_service_token_and_context(tmp_path):
    token = tmp_path / "bot.token"
    token.write_bytes(b"svc-token-123\n")
    seen: list = []
    client = AccountsClient("https://api.example.test/api/v1/", str(token), fetch=fetcher(200, STATE_PAYLOAD, seen))
    state = run(client.support_state(42, context="help-thread"))
    assert state is not None and state.display_name == "Zorblax Quentworth"
    url, headers = seen[0]
    assert url == "https://api.example.test/api/v1/support/discord/42?context=help-thread"
    assert headers["Authorization"] == "Bearer svc-token-123"


def test_client_not_shared_unreadable_token_and_errors(tmp_path):
    assert not AccountsClient("https://x.test", str(tmp_path / "missing")).enabled
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(404, {"error": {"code": "not_shared"}}))
    assert run(client.support_state(1, context="ask")) is None and client.last_problem == ""
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(401, None))
    assert run(client.support_state(1, context="ask")) is None and "401" in client.last_problem

    async def boom(url, headers):
        raise OSError("down")

    client = AccountsClient("https://x.test", "", token="t", fetch=boom)
    assert run(client.support_state(1, context="ask")) is None and "unreachable" in client.last_problem


def test_only_well_formed_codes_become_signatures():
    state = SupportState.from_payload(STATE_PAYLOAD)
    assert state.error_signatures() == [("NODE_UNSUPPORTED", "install", "1.0.0")]


class Recorder:
    def __init__(self, delivered: bool = True) -> None:
        self.private: list[str] = []
        self.delivered = delivered

    async def send(self, text: str) -> bool:
        self.private.append(text)
        return self.delivered


def test_shared_state_goes_only_to_the_private_reply(tmp_path):
    prompts: list[str] = []

    async def model(system: str, prompt: str) -> str:
        prompts.append(prompt)
        return "Your Node at ~/qrystal-node is too old: install Node 22."

    out = Recorder()
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(200, STATE_PAYLOAD))
    result = run(account_link.setup_aware_followup(
        client=client, store=LinkStore(tmp_path / "db.sqlite"), user_id=7,
        question="Setup fails at install, help?", public_answer="General install steps.", context="ask",
        model=model, send_private=out.send,
    ))
    assert result == "answered"
    assert "NODE_UNSUPPORTED" in prompts[0] and "Frostmarch Overhaul" in prompts[0]
    assert len(out.private) == 1 and "qrystal-node" in out.private[0]


def test_failed_private_delivery_is_dropped_not_posted(tmp_path):
    async def model(system: str, prompt: str) -> str:
        return "details"

    out = Recorder(delivered=False)
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(200, STATE_PAYLOAD))
    result = run(account_link.setup_aware_followup(
        client=client, store=None, user_id=7, question="install error help", public_answer="", context="ask",
        model=model, send_private=out.send,
    ))
    assert result == "undelivered"


def test_not_shared_gets_one_brief_hint_ever(tmp_path):
    async def model(system: str, prompt: str) -> str:  # pragma: no cover - must not be called
        raise AssertionError("no model call without a shared state")

    store = LinkStore(tmp_path / "db.sqlite")
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(404, None))
    out = Recorder()
    kwargs = dict(client=client, store=store, user_id=9, question="mcp install broken", public_answer="",
                  context="ask", model=model, send_private=out.send)
    assert run(account_link.setup_aware_followup(**kwargs)) == "hinted"
    assert run(account_link.setup_aware_followup(**kwargs)) == "not-shared"
    assert out.private == [account_link.LINK_HINT]


def test_non_help_questions_do_not_read_the_state():
    seen: list = []
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(200, STATE_PAYLOAD, seen))

    async def model(system, prompt):  # pragma: no cover
        raise AssertionError

    out = Recorder()
    result = run(account_link.setup_aware_followup(
        client=client, store=None, user_id=1, question="what is the lore of the frost event?", public_answer="",
        context="ask", model=model, send_private=out.send,
    ))
    assert result == "skipped" and seen == [] and out.private == []


def test_scrub_public_removes_every_private_field():
    state = SupportState.from_payload(STATE_PAYLOAD)
    values = state.private_values()
    assert "Zorblax Quentworth" in values and "free text from Plimbo" in values
    leaked = "Answer: " + " / ".join(values)
    clean = account_link.scrub_public(leaked, state)
    for value in PRIVATE_FIELDS:
        assert value.lower() not in clean.lower()


def test_public_reply_never_contains_a_support_state_field(monkeypatch, tmp_path):
    """End to end through the mention-ask path: the public reply holds no field, the DM holds the help."""
    from chaosx_bot import bot as bot_module

    public_texts: list[str] = []
    dms: list[str] = []
    prompts: list[str] = []

    async def fake_completion(**kwargs):
        prompts.append(kwargs["prompt"])
        return SimpleNamespace(stdout="Your setup at frostmarch_overhaul_dev needs Node 22 (NODE_UNSUPPORTED).")

    monkeypatch.setattr(bot_module, "_public_model_completion", fake_completion)

    class Author:
        id = 77

        async def send(self, text, **kwargs):
            dms.append(text)

    fake_bot = SimpleNamespace(
        settings=SimpleNamespace(owner_id=1, ask_model="m", hermes_timeout_seconds=60, linked_fault_min_members=3),
        accounts=AccountsClient("https://x.test", "", token="t", fetch=fetcher(200, STATE_PAYLOAD)),
        link_store=LinkStore(tmp_path / "db.sqlite"),
        fault_store=None,
    )
    public_answer = "Install Node 22, then rerun the components step."
    public_texts.append(public_answer)
    result = run(bot_module.setup_aware_followup(
        fake_bot, user_id=Author.id, question="setup install fails, help", public_answer=public_answer,
        context="mention-ask", send_private=bot_module._dm_sender(Author()),
    ))
    assert result == "answered"
    assert len(dms) == 1 and "frostmarch_overhaul_dev" in dms[0]
    for text in public_texts:
        for value in PRIVATE_FIELDS + ["NODE_UNSUPPORTED"]:
            assert value not in text


def test_public_prompt_paths_never_take_the_state():
    """The public prompt builders get no support state: only the private follow-up reads it."""
    source = (SRC / "bot.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "build_public_prompt"
    ]
    assert calls
    for call in calls:
        assert "support_state" not in ast.unparse(call) and "prompt_block" not in ast.unparse(call)
    assert source.count("support_state(") == 1  # the /link status read; asks go through setup_aware_followup


def test_followup_senders_are_private_only():
    source = (SRC / "bot.py").read_text(encoding="utf-8")
    start = source.index("def _dm_sender(")
    end = source.index("def _member_answers_private(")
    block = source[start:end]
    assert "ephemeral=True" in block and "user.send(" in block
    assert "channel.send" not in block and "message.reply" not in block


def test_usage_totals_and_account_link_stay_apart():
    for name in ("account_link.py",):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        imported = {
            getattr(node, "module", "") or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
        assert "usage_totals" not in imported
    assert "account_link" not in (SRC / "usage_totals.py").read_text(encoding="utf-8")


def test_recurring_signature_reaches_fault_store_only_from_several_members(tmp_path):
    db = tmp_path / "db.sqlite"
    store = LinkStore(db)
    faults = tool_faults.FaultStore(db)
    sig = [("NODE_UNSUPPORTED", "install", "1.0.0")]
    for member in (1, 2):
        for ready in store.note_errors(member, sig, min_members=3):
            faults.record(account_link.fault_signature(*ready))
    assert faults.rows() == []
    assert store.note_errors(2, sig, min_members=3) == []  # the same member again counts once
    for ready in store.note_errors(3, sig, min_members=3):
        faults.record(account_link.fault_signature(*ready))
    rows = faults.rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "hoi4-agentic-setup" and row["call"] == "setup.install"
    assert json.loads(row["codes"]) == ["NODE_UNSUPPORTED"] and row["version"] == "1.0.0"
    # Only a hash of the member is kept, never the id.
    import sqlite3

    with sqlite3.connect(db) as conn:
        hashes = [r[0] for r in conn.execute("SELECT member_hash FROM linked_error_sightings")]
    assert all(h not in {"1", "2", "3"} and len(h) == 20 for h in hashes)
    asked, happened, repro = tool_faults.report_texts(row)
    assert "NODE_UNSUPPORTED" in repro and "Discord" not in repro
    assert tool_faults.REPO_FOR_TOOL[row["tool"]] == "hoops-mccann-dev/HOI4-Mod-Setup"


@pytest.mark.parametrize("shared,needle", [(True, "linked"), (False, "cannot see"), (None, "cannot reach")])
def test_link_status_text(shared, needle):
    text = account_link.link_status_text(shared)
    assert needle in text and account_link.ACCOUNT_PAGE in text and "/usage-data" in text
    assert "page or setup step you were last on" in text


def test_last_assistant_context_is_read_and_shown_in_the_private_prompt():
    state = SupportState.from_payload(STATE_PAYLOAD)
    assert state.last_assistant["page"] == "step:components"
    assert state.last_assistant["step"] == "components"
    line = state.last_assistant_line()
    assert "Last on the website/app:" in line
    assert "the web edition of HOI4 Agentic Setup" in line
    assert "page `step:components`" in line and "setup step `components`" in line
    assert "error on their screen NODE_UNSUPPORTED" in line
    assert "Last on the website/app:" in state.prompt_block()
    # The context values join the private values so the public guard scrubs them too.
    values = state.private_values()
    assert "ctx-proj-77" in values and "step:components" in values
    # Missing, malformed or unbounded context is ignored or bounded.
    bare = SupportState.from_payload({"display_name": "x", "last_assistant": ["not", "an", "object"]})
    assert bare.last_assistant == {} and bare.last_assistant_line() == ""
    odd = SupportState.from_payload({
        "display_name": "x",
        "last_assistant": {"page": "p" * 500, "evil": "kept", "os": 7, "last_error": "not a code"},
    })
    assert odd.last_assistant["page"] == "p" * 100
    assert "evil" not in odd.last_assistant and "os" not in odd.last_assistant
    assert "error on their screen" not in odd.last_assistant_line()


def test_private_followup_uses_last_page_step_and_error(tmp_path):
    """The Discord help follow-up sees the last web/app page, step and error in the private prompt only."""
    seen: list[tuple[str, str]] = []

    async def model(system: str, prompt: str) -> str:
        seen.append((system, prompt))
        return "You stopped on the components step; fix the Node error first."

    out = Recorder()
    client = AccountsClient("https://x.test", "", token="t", fetch=fetcher(200, STATE_PAYLOAD))
    result = run(account_link.setup_aware_followup(
        client=client, store=LinkStore(tmp_path / "db.sqlite"), user_id=7,
        question="Setup is stuck, help?", public_answer="General steps.", context="help-thread",
        model=model, send_private=out.send,
    ))
    assert result == "answered"
    system, prompt = seen[0]
    assert "last website/app page" in system
    assert "Last on the website/app:" in prompt
    assert "step:components" in prompt and "setup step `components`" in prompt
    assert "NODE_UNSUPPORTED" in prompt
    # Still private only: one DM, never a public post.
    assert len(out.private) == 1 and "components step" in out.private[0]


def test_token_file_that_appears_later_is_picked_up(tmp_path):
    token = tmp_path / "token"
    client = AccountsClient("https://x.test", str(token), fetch=fetcher(404, None))
    assert not client.enabled
    token.write_bytes(b"late-token\n")
    assert client.enabled and client.token() == "late-token"
