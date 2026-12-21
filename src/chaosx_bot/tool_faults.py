"""Tool-fault signatures: what failed in HOI4 Agent Tools, kept so the owner can report it upstream (D-394, D-396).

When an Agent Tools call returns ``blocked`` or ``error`` (or the MCP layer raises), the bot keeps a *fault signature*:
the tool, its version, the call name, the status and the error codes. Nothing else. The call's arguments come from a
member's command (an event name, a query), so they are never read here, and neither is the tool's message text, which
may echo them back. Codes are kept only when they have the shape of an error code (``UPPER_SNAKE``).

Reporting is automatic, as D-395 makes it for every agent, because a signature holds nothing a member wrote. Filing goes
through the kit's own fault reporter (``.tools/report_fault.py`` of Agentic HOI4 Modding: repository mapping, duplicate
search, privacy filter, flood cap). The report is written only from the signature with invented example values, and a
second privacy check here refuses anything that looks like a Discord id or a mention before the kit reporter runs.

The risk of automatic filing on a public bot is volume (members can provoke faults), so ``auto_file`` caps it:
- only ``tool`` faults (never ``caller`` or ``environment``) in state ``new``;
- only after the signature occurred on ``min_days`` separate UTC days (default 3), so one member provoking one
  fault, however often in one day, files nothing;
- at most ``daily_cap`` new filings a day (default 3), on top of the kit's own once-per-signature and 3-a-day ledger;
- one filing per signature ever: the row becomes ``filed`` (or ``drafted`` when the reporter did not file it) and is
  never tried again. The kit reporter searches for a duplicate first and comments there instead of opening a new issue.

When the reporter is missing or cannot load, the fault stays recorded and is not filed, with one log line; nothing
raises into a member's command. ``/admin jobs action:faults`` lists the signatures for review; ``fault-draft``,
``fault-file`` and ``fault-dismiss`` stay for the owner (a dismissed signature is never filed).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import shlex
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable, Sequence

from .db import connect as _db_connect

TOOL_NAME = "hoi4-agent-tools"
SETUP_TOOL = "hoi4-agentic-setup"
REPO_FOR_TOOL = {TOOL_NAME: "hoops-mccann-dev/hoi4-agent-tools", SETUP_TOOL: "hoops-mccann-dev/HOI4-Mod-Setup"}
PUBLIC_CALL = re.compile(r"^hoi4\.[a-z][a-z0-9_]{1,63}$")
CODE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
EXCEPTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
MAX_CODES = 6

# Codes that say the caller (the bot's config or the member's target) was wrong, not the tool.
CALLER_CODES = re.compile(r"^(?:CONFIG_|WORKSPACE_|INVALID_|INPUT_)|_(?:NOT_FOUND|INVALID|UNKNOWN|MISSING|AMBIGUOUS)$")
# Exceptions that say the host was slow or short of memory, not that the tool is wrong.
ENVIRONMENT_EXCEPTIONS = {"TimeoutError", "CancelledError", "MemoryError", "BrokenPipeError", "FileNotFoundError"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_faults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signature TEXT NOT NULL UNIQUE,
    tool TEXT NOT NULL,
    version TEXT NOT NULL,
    call TEXT NOT NULL,
    status TEXT NOT NULL,
    codes TEXT NOT NULL,
    classification TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'new',
    url TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tool_fault_days (
    signature TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (signature, day)
);
CREATE TABLE IF NOT EXISTS tool_fault_filings (
    signature TEXT NOT NULL,
    time TEXT NOT NULL,
    outcome TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class FaultSignature:
    tool: str
    version: str
    call: str
    status: str
    codes: tuple[str, ...]

    @property
    def key(self) -> str:
        return "|".join([self.tool, self.version, self.call, self.status, *self.codes])

    @property
    def classification(self) -> str:
        if any(code.startswith("EXCEPTION_") and code[len("EXCEPTION_"):] in ENVIRONMENT_EXCEPTIONS for code in self.codes):
            return "environment"
        if any(CALLER_CODES.search(code) for code in self.codes if not code.startswith("EXCEPTION_")):
            return "caller"
        return "tool"


def installed_version(command: str, args: str) -> tuple[str, str]:
    """(version, where it came from) of the Agent Tools the launcher really runs.

    A pin in the arguments (``-y hoi4-agent-tools@4.22.3``) wins. Otherwise a path in the command or arguments (a
    local install such as ``node /home/ubuntu/mcp4/node_modules/hoi4-agent-tools/dist/index.js``, or a folder with
    ``node_modules/hoi4-agent-tools``) is followed to the package's own package.json. ('', reason) when unknown."""
    pinned = version_from_args(args)
    if pinned != "unpinned":
        return pinned, "pinned in CHAOSX_FOCUS_MCP_ARGS"
    parts: list[str] = [command or ""]
    with contextlib.suppress(ValueError):
        parts += shlex.split(args or "")
    for part in parts:
        if not part or part.startswith("-"):
            continue
        path = Path(part).expanduser()
        if not path.exists():
            continue
        candidates = [path / "node_modules" / "hoi4-agent-tools" / "package.json"]
        candidates += [parent / "package.json" for parent in [path, *path.parents][:8]]
        for candidate in candidates:
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("name") == "hoi4-agent-tools" and data.get("version"):
                    return str(data["version"]), f"installed at {candidate.parent}"
    return "", "no version pin in CHAOSX_FOCUS_MCP_ARGS and no hoi4-agent-tools package.json on its paths"


def version_from_args(args: str) -> str:
    """The pinned Agent Tools version from the launcher arguments (``-y hoi4-agent-tools@4.12.0``), else ``unpinned``."""
    with contextlib.suppress(ValueError):
        for part in shlex.split(args or ""):
            found = re.fullmatch(r"hoi4-agent-tools@(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)", part)
            if found:
                return found.group(1)
    return "unpinned"


def _clean_codes(values: Iterable[Any]) -> tuple[str, ...]:
    codes: list[str] = []
    for value in values:
        if isinstance(value, str) and CODE.fullmatch(value) and len(value) <= 64 and value not in codes:
            codes.append(value)
    return tuple(sorted(codes)[:MAX_CODES])


def signature_from_payload(call: str, payload: dict[str, Any], *, version: str) -> FaultSignature | None:
    """A signature from a tool result's ``model_dump``, or None when it is ok or not a public Agent Tools call.

    Reads only ``isError``, ``structuredContent.status``, ``.code`` and ``.blockers[].code``: never arguments,
    messages or details, which can echo the member's input.
    """
    if not PUBLIC_CALL.fullmatch(call or ""):
        return None
    structured = payload.get("structuredContent")
    structured = structured if isinstance(structured, dict) else {}
    status = structured.get("status")
    if status == "ok" and not payload.get("isError"):
        return None
    status = status if status in {"blocked", "error"} else ("error" if payload.get("isError") else "malformed")
    blockers = structured.get("blockers") if isinstance(structured.get("blockers"), list) else []
    codes = _clean_codes([structured.get("code"), *(b.get("code") for b in blockers if isinstance(b, dict))])
    return FaultSignature(TOOL_NAME, version, call, status, codes)


def signature_from_exception(call: str, exc: BaseException, *, version: str) -> FaultSignature | None:
    if not PUBLIC_CALL.fullmatch(call or ""):
        return None
    name = type(exc).__name__
    name = name if EXCEPTION_NAME.fullmatch(name) else "Exception"
    return FaultSignature(TOOL_NAME, version, call, "exception", (f"EXCEPTION_{name}",))


class FaultStore:
    """The ``tool_faults`` table: one row per signature, with a count and the owner's state for it."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    def record(self, signature: FaultSignature, *, now: str | None = None) -> None:
        now = now or _now()
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO tool_faults (signature, tool, version, call, status, codes, classification, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signature) DO UPDATE SET count = count + 1, last_seen = excluded.last_seen
                """,
                (
                    signature.key, signature.tool, signature.version, signature.call, signature.status,
                    json.dumps(list(signature.codes)), signature.classification, now, now,
                ),
            )
            conn.execute("INSERT OR IGNORE INTO tool_fault_days (signature, day) VALUES (?, ?)", (signature.key, now[:10]))
            conn.commit()

    def days_seen(self, signature: str) -> int:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM tool_fault_days WHERE signature = ?", (signature,)).fetchone()[0])

    def auto_candidates(self, min_days: int) -> list[dict[str, Any]]:
        """Tool faults in state ``new`` seen on at least ``min_days`` separate days, oldest first."""
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            found = conn.execute(
                """
                SELECT f.*, COUNT(d.day) AS days FROM tool_faults f JOIN tool_fault_days d ON d.signature = f.signature
                WHERE f.state = 'new' AND f.classification = 'tool'
                GROUP BY f.id HAVING COUNT(d.day) >= ? ORDER BY f.first_seen
                """,
                (max(1, int(min_days)),),
            ).fetchall()
        return [dict(row) for row in found]

    def filings_on(self, day: str) -> int:
        """Automatic filings that opened or commented on an issue on this UTC day."""
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM tool_fault_filings WHERE time LIKE ? AND outcome = 'filed'", (f"{day}%",)
            ).fetchone()[0])

    def note_filing(self, signature: str, outcome: str, url: str = "", *, now: str | None = None) -> None:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO tool_fault_filings (signature, time, outcome, url) VALUES (?, ?, ?, ?)",
                (signature, now or _now(), outcome, url),
            )
            conn.commit()

    def rows(self, *, include_closed: bool = False) -> list[dict[str, Any]]:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            where = "" if include_closed else "WHERE state IN ('new', 'drafted')"
            found = conn.execute(f"SELECT * FROM tool_faults {where} ORDER BY last_seen DESC LIMIT 50").fetchall()
        return [dict(row) for row in found]

    def get(self, fault_id: int) -> dict[str, Any] | None:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tool_faults WHERE id = ?", (fault_id,)).fetchone()
        return dict(row) if row else None

    def set_state(self, fault_id: int, state: str, url: str = "") -> None:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.execute("UPDATE tool_faults SET state = ?, url = COALESCE(NULLIF(?, ''), url) WHERE id = ?", (state, url, fault_id))
            conn.commit()


class FaultRecorder:
    """What the MCP call sites talk to. Recording never raises into a member's command."""

    def __init__(self, store: FaultStore, *, version: str) -> None:
        self.store = store
        self.version = version
        set_version(version)

    def payload(self, call: str, payload: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            signature = signature_from_payload(call, payload, version=self.version)
            if signature:
                self.store.record(signature)

    def exception(self, call: str, exc: BaseException) -> None:
        with contextlib.suppress(Exception):
            signature = signature_from_exception(call, exc, version=self.version)
            if signature:
                self.store.record(signature)


_recorder: FaultRecorder | None = None
_version = "unknown"


def set_version(version: str) -> None:
    global _version
    _version = version or "unknown"


def describe(signature: FaultSignature) -> str:
    """One line for logs and audit rows: ``hoi4-agent-tools 4.12.0 hoi4.focus_render error LAYOUT_CRASH``."""
    return " ".join([signature.tool, signature.version, signature.call, signature.status, ",".join(signature.codes) or "-"])


def payload_signature(call: str, payload: dict[str, Any]) -> FaultSignature | None:
    """The signature of a failed result for the error and the audit row. Public Agent Tools calls are the ones the
    recorder stores; a private plugin call (``chaosx.*``) is described the same way but never stored."""
    if PUBLIC_CALL.fullmatch(call or ""):
        return signature_from_payload(call, payload, version=_version)
    if not re.fullmatch(r"chaosx\.[a-z][a-z0-9_]{1,63}", call or ""):
        return None
    shaped = signature_from_payload("hoi4.plugin", payload, version=_version)
    return FaultSignature("chaosx-plugin", _version, call, shaped.status, shaped.codes) if shaped else None


def fault_summary(exc: BaseException) -> str:
    """What an audit row stores for a failed visual or lookup: the fault signature found in the exception chain,
    else the exception class names. Never the exception's message, which may carry a member's input."""
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(names) < 6:
        seen.add(id(current))
        signature = getattr(current, "fault_signature", None)
        if isinstance(signature, FaultSignature):
            return describe(signature)
        names.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    return " <- ".join(names)


def install(recorder: FaultRecorder | None) -> None:
    global _recorder
    _recorder = recorder


def record_payload(call: str, payload: dict[str, Any]) -> None:
    if _recorder is not None and call:
        _recorder.payload(call, payload)


def record_exception(call: str, exc: BaseException) -> None:
    if _recorder is not None and call:
        _recorder.exception(call, exc)


# --- drafting through the kit's reporter -------------------------------------------------------------------------

REPORTER_RELATIVE = Path(".tools") / "report_fault.py"
DISCORD_ID = re.compile(r"(?<!\d)\d{17,20}(?!\d)")
MENTION = re.compile(r"<[@#][!&]?\d+>|@\w")
OWNER_YES = "The ChaosX operator confirmed this report in the owner-only /admin jobs command."


def find_reporter(explicit: str, extra_roots: str) -> Path | None:
    """The kit's ``report_fault.py``: the configured path, else the first tooling root that carries it."""
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None
    for entry in (extra_roots or "").split(":"):
        _, _, raw = entry.partition("=")
        if raw.strip():
            candidate = Path(raw.strip()) / REPORTER_RELATIVE
            if candidate.is_file():
                return candidate
    return None


def load_reporter(path: Path) -> ModuleType:
    """Load the kit's reporter. It imports its own helpers as ``lib.*`` from its ``.tools`` folder (the shared
    ``lib/usage_record.py`` among them), so that folder is on ``sys.path`` while it loads; the bot has no ``lib``."""
    import sys

    spec = importlib.util.spec_from_file_location("chaosx_kit_report_fault", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path.name}")
    module = importlib.util.module_from_spec(spec)
    tools_dir = str(Path(path).resolve().parent)
    # A ``lib`` imported before (another tool's, or a failed import) would shadow the kit's: set it aside meanwhile.
    shadowed = {name: sys.modules.pop(name) for name in list(sys.modules) if name == "lib" or name.startswith("lib.")}
    sys.path.insert(0, tools_dir)
    try:
        spec.loader.exec_module(module)
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(tools_dir)
        for name in [name for name in sys.modules if name == "lib" or name.startswith("lib.")]:
            del sys.modules[name]
        sys.modules.update(shadowed)
    return module


def report_texts(fault: dict[str, Any]) -> tuple[str, str, str]:
    """asked, happened and repro for the kit reporter, made only from the signature's fields and invented values."""
    codes = json.loads(fault.get("codes") or "[]")
    code_text = ", ".join(f"`{code}`" for code in codes) or "no error code"
    if fault.get("tool") == SETUP_TOOL:
        # A Setup error reported by several linked members (account_link): the step and the code, nothing else.
        asked = (
            "Several different people ran HOI4 Agentic Setup and reached the step below. Their setup states, shared "
            "with a Discord help bot, carry the same error signature. No member text is included."
        )
        happened = f"Setup stopped at `{fault['call']}` with {code_text}, for several different people."
        repro = "\n".join([
            f"step: {fault['call']}",
            f"app version: {fault['version']}",
            f"error signature: {','.join(codes) or '-'}",
        ])
        return asked, happened, repro
    asked = (
        f"A read-only MCP client (a Discord bot that renders previews) called `{fault['call']}` over stdio with a "
        "configured workspace and an existing target. The names below are invented examples, not the real call."
    )
    # No counts or dates here: the kit reporter builds its once-per-signature key from this text.
    happened = f"The tool answered with status `{fault['status']}` and {code_text}, on several separate days."
    repro = "\n".join([
        f"tool: {fault['call']}",
        'arguments: {"workspaceId": "example_mod", "target": "example.1"}',
        f"result: status={fault['status']} codes={','.join(codes) or '-'}",
    ])
    return asked, happened, repro


def bot_privacy_problems(text: str) -> list[str]:
    problems = []
    if DISCORD_ID.search(text):
        problems.append("a Discord-id-shaped number")
    if MENTION.search(text):
        problems.append("a mention")
    return problems


Runner = Callable[[Sequence[str]], tuple[int, str]]


def run_reporter(
    fault: dict[str, Any],
    *,
    reporter: Path,
    mod_root: Path | None,
    state_dir: Path,
    file: bool,
    automatic: bool = False,
    run: Runner | None = None,
    gh_present: bool | None = None,
) -> tuple[int, str, str]:
    """Run the kit reporter on one fault. Returns (exit code, its output, the filed URL or '').

    ``automatic`` files under the shared setting (D-395); otherwise ``file`` passes the owner's action as the yes.
    A reporter that cannot load (missing, or its ``lib`` helpers absent) is a NOT FILED result, never an exception."""
    asked, happened, repro = report_texts(fault)
    text = "\n".join([fault["call"], fault["version"], asked, happened, repro])
    try:
        module = load_reporter(reporter)
    except Exception as exc:  # an older or partial kit checkout must not break the caller
        return 1, f"NOT FILED: the kit reporter at {Path(reporter).name} could not load ({type(exc).__name__}: {exc})", ""
    problems = bot_privacy_problems(text)
    if mod_root is not None and hasattr(module, "privacy_problems"):
        # The kit's filter with the mod checkout as root: its tags, namespaces and name are refused too.
        problems += list(module.privacy_problems(text, mod_root))
    if problems:
        return 1, "REFUSED before the kit reporter ran: " + "; ".join(problems), ""
    state_dir.mkdir(parents=True, exist_ok=True)
    settings = state_dir / ".hoi4-agent" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_bytes(json.dumps({"report_tool_faults_automatically": bool(automatic)}).encode("utf-8"))
    repro_file = state_dir / f"repro-{int(fault['id'])}.txt"
    repro_file.write_bytes(repro.encode("utf-8"))
    argv = ["--tool", fault["call"], "--version", fault["version"], "--asked", asked, "--happened", happened,
        "--repro", str(repro_file), "--repo", REPO_FOR_TOOL.get(str(fault.get("tool") or ""), "hoops-mccann-dev/hoi4-agent-tools")]
    if automatic:
        argv += ["--file"]
    elif file:
        argv += ["--file", "--user-said", OWNER_YES]
    if gh_present is not None:
        module.gh_available = lambda: gh_present
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            status = module.main(argv, root=state_dir, run=run) if run else module.main(argv, root=state_dir)
    finally:
        repro_file.unlink(missing_ok=True)
    output = buffer.getvalue()
    url = ""
    filed = re.search(r"FILED .*?: (https://github\.com/\S+)", output)
    if filed:
        url = filed.group(1)
    return int(status or 0), output, url


def auto_file(
    store: FaultStore,
    *,
    reporter: Path | None,
    mod_root: Path | None,
    state_dir: Path,
    min_days: int = 3,
    daily_cap: int = 3,
    run: Runner | None = None,
    gh_present: bool | None = None,
    now: str | None = None,
    log: Callable[[str], None] = lambda line: print(line, flush=True),
) -> list[dict[str, Any]]:
    """File the tool faults that earned it, under the caps above. Returns one entry per filing attempt.

    Never raises: every problem becomes a log line and the fault stays recorded for the owner's review."""
    results: list[dict[str, Any]] = []
    try:
        candidates = store.auto_candidates(min_days)
        if not candidates:
            return results
        if reporter is None:
            log(f"[faults] {len(candidates)} fault(s) recorded, not filed: the kit reporter (.tools/report_fault.py) is not on this host")
            return results
        today = (now or _now())[:10]
        for fault in candidates:
            if store.filings_on(today) >= daily_cap:
                log(f"[faults] daily cap of {daily_cap} automatic filings reached; the rest wait for tomorrow")
                break
            status, output, url = run_reporter(
                fault, reporter=reporter, mod_root=mod_root, state_dir=state_dir, file=True, automatic=True,
                run=run, gh_present=gh_present,
            )
            if url:
                store.set_state(fault["id"], "filed", url)
                store.note_filing(fault["signature"], "filed", url, now=now)
                outcome = "filed"
            elif "already filed from this workspace today" in output:
                outcome = "waiting"  # the kit's own daily cap: try again tomorrow
            elif "could not load" in output:
                log(f"[faults] recorded, not filed: {output.strip()[:300]}")
                return results  # the reporter itself is broken; no fault can be filed this round
            else:
                store.set_state(fault["id"], "drafted")
                store.note_filing(fault["signature"], "not-filed", now=now)
                outcome = "not filed"
            log(f"[faults] #{fault['id']} {fault['call']} {outcome} (exit {status}){': ' + url if url else ''}")
            results.append({"id": fault["id"], "call": fault["call"], "outcome": outcome, "url": url, "output": output})
    except Exception as exc:  # the worker must survive anything
        log(f"[faults] recorded, not filed: automatic filing failed ({type(exc).__name__}: {exc})")
    return results


def format_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No open tool faults recorded."
    lines = ["Tool faults (signature only, no member input). Tool faults seen on 3 separate days are filed automatically "
        "(at most 3 a day). `/admin jobs action:fault-draft job:<n>` drafts, `action:fault-file` files now, "
        "`action:fault-dismiss` stops one from being filed."]
    for row in rows:
        codes = ", ".join(json.loads(row["codes"] or "[]")) or "-"
        lines.append(
            f"`#{row['id']}` {row['classification']} · `{row['call']}` {row['version']} · {row['status']} {codes}"
            f" · ×{row['count']} · last {row['last_seen'][:16]} · {row['state']}"
        )
    return "\n".join(lines)
