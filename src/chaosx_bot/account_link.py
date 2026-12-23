"""Setup-aware help for members who linked their HOI4 Factory account and turned on support sharing.

The accounts service owns the Discord link, the consent switch and the read log (contract: accounts 0.4.0,
`GET /support/discord/{discord_user_id}` with the bot's service token). This module only reads.

Privacy rules, each covered by tests (`tests/test_account_link.py`):

- The state is requested only for the member who asked, only when they ask for help.
- It is shown only in an ephemeral reply or a DM to that member. The public answer is made without it, and a
  private delivery that fails is dropped, never posted publicly instead.
- Nothing from the state is stored. The one exception is the recurring-error count: an error signature (an
  `UPPER_SNAKE` code, never its message) and a salted hash of the member, so the same fault seen from several
  members reaches the existing fault filing as a count and a signature only. The accounts service keeps the
  last page and setup step from the web/app chat while sharing is on (it clears them when sharing stops or
  Discord is unlinked); the bot only reads them in the private answer.
- This path never touches the anonymous usage totals (`usage_totals`), which have their own switch.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

from .db import connect as _db_connect

DEFAULT_URL = "https://api.hoi4factory.app/api/v1"
DEFAULT_TOKEN_FILE = "/etc/hoi4-accounts-bot/token"
ACCOUNT_PAGE = "https://hoi4factory.app/account"
SETUP_TOOL = "hoi4-agentic-setup"

CODE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
STEP = re.compile(r"^[a-z][a-z0-9_.-]{0,40}$")
VERSION = re.compile(r"^\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.-]{1,20})?$")

# What a help question looks like: setup, install and tool trouble. Other questions get the public answer only.
HELP_QUESTION = re.compile(
    r"\binstall|\bsetup\b|set up|\bagentic\b|\bmcp\b|\bnode(?:\.js)?\b|\bnpx\b|\bclaude code\b|\bcodex\b|"
    r"\bagent tools\b|\blive tools\b|\bimagegen\b|\bcomfyui\b|\berrors?\b|\bfail|\bbroken\b|\bcrash|"
    r"doesn'?t (?:work|start|load|run)|won'?t (?:work|start|load|run)|\bstuck\b|\bhelp\b",
    re.IGNORECASE,
)

LINK_HINT = (
    "Tip: log in to your HOI4 Factory account and link Discord — in the app, or at "
    f"{ACCOUNT_PAGE} (Profile → Discord) — then turn on \"Let ChaosX Bot see my setup state\". "
    "With that on I can see exactly where you are in Setup and answer you privately without you explaining it "
    "or sending screenshots. I only say this once."
)

PRIVATE_SYSTEM = (
    "You are ChaosX, helping one member privately with HOI4 Agentic Setup and the HOI4 Factory tools. "
    "Their setup state below was shared by them for this question. Use it to give concrete next steps for their "
    "situation, in at most 8 short lines. If a last website/app page and setup step is shown, start from where "
    "they left off and name it, so they do not have to repeat it. Do not repeat the general answer they already "
    "got; add what their state changes. If the state and the docs do not tell you the cause, say you do not know "
    "and what to send instead. Never invent tool behaviour. If the shared state is empty (no projects and no "
    "last page), say in one line that the account is linked but nothing has synced yet, and tell them to be "
    "signed in to the app with that account with \"Let ChaosX Bot see my setup state\" turned on, then ask again."
)

# Bounded context fields the accounts service keeps for the last assistant page (and updated_at).
LAST_CONTEXT_KEYS = (
    "surface", "page", "step", "project_id", "app_version", "os", "last_error", "updated_at",
)
SURFACE_NAMES = {
    "site": "the hoi4factory.app website",
    "web": "the web edition of HOI4 Agentic Setup",
    "desktop": "the desktop HOI4 Agentic Setup app",
}


@dataclass(frozen=True)
class SupportState:
    """The bot's view of one member's shared setup state (the 200 answer of the accounts service)."""

    display_name: str = ""
    projects: list[dict[str, Any]] = field(default_factory=list)
    preferences: dict[str, Any] = field(default_factory=dict)
    last_assistant: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "SupportState":
        projects = [p for p in (payload.get("projects") or []) if isinstance(p, dict)]
        prefs = payload.get("preferences") if isinstance(payload.get("preferences"), dict) else {}
        last = payload.get("last_assistant") if isinstance(payload.get("last_assistant"), dict) else {}
        last = {
            key: str(last[key]).strip()[:100]
            for key in LAST_CONTEXT_KEYS
            if isinstance(last.get(key), str) and str(last.get(key)).strip()
        }
        return cls(
            display_name=str(payload.get("display_name") or ""),
            projects=projects,
            preferences=prefs,
            last_assistant=last,
        )

    def states(self) -> list[dict[str, Any]]:
        return [p["support_state"] for p in self.projects if isinstance(p.get("support_state"), dict)]

    def private_values(self) -> list[str]:
        """Every text value in the state that identifies the member or their work (for the public guard)."""
        values: list[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                for item in node.values():
                    walk(item)
            elif isinstance(node, list):
                for item in node:
                    walk(item)
            elif isinstance(node, str) and len(node.strip()) >= 4:
                values.append(node.strip())

        walk(self.display_name)
        walk(self.preferences)
        walk(self.last_assistant)
        for project in self.projects:
            walk(project.get("name"))
            walk(project.get("mod_folder"))
            state = project.get("support_state")
            if isinstance(state, dict):
                walk(state.get("goal"))
                walk(state.get("diagnostics"))
                for error in state.get("last_errors") or []:
                    if isinstance(error, dict):
                        walk(error.get("message"))
        return sorted(set(values), key=len, reverse=True)

    def error_signatures(self) -> list[tuple[str, str, str]]:
        """(signature, step, app_version) of each recent error, with only well-formed codes kept."""
        out: list[tuple[str, str, str]] = []
        for state in self.states():
            version = str(state.get("app_version") or "")
            version = version if VERSION.match(version) else "unknown"
            for error in state.get("last_errors") or []:
                if not isinstance(error, dict):
                    continue
                signature = str(error.get("signature") or "")
                step = str(error.get("step") or state.get("step") or "")
                if CODE.match(signature):
                    out.append((signature, step if STEP.match(step) else "unknown", version))
        return out

    def last_assistant_line(self) -> str:
        """Where the member last was in the web/app chat, as one private prompt line (empty when absent)."""
        ctx = self.last_assistant
        if not ctx:
            return ""
        parts: list[str] = []
        surface = str(ctx.get("surface") or "")
        if surface:
            parts.append(SURFACE_NAMES.get(surface, surface))
        page = str(ctx.get("page") or "")
        if page:
            parts.append(f"page `{page}`")
        step = str(ctx.get("step") or (page[5:] if page.startswith("step:") else ""))
        if step:
            parts.append(f"setup step `{step}`")
        for key, label in (("app_version", "app version"), ("os", "OS"), ("project_id", "project id")):
            value = str(ctx.get(key) or "")
            if value:
                parts.append(f"{label} {value}")
        error = str(ctx.get("last_error") or "")
        if error and CODE.match(error):
            parts.append(f"error on their screen {error}")
        when = str(ctx.get("updated_at") or "")
        age = _age_text(when)
        if age:
            parts.append(age)
        elif when:
            parts.append(f"at {when}")
        return ("Last on the website/app: " + ", ".join(parts) + ".") if parts else ""

    def prompt_block(self) -> str:
        """The state as prompt material for the private answer only."""
        lines = ["Their shared setup state (private, from their HOI4 Factory account):"]
        last = self.last_assistant_line()
        if last:
            lines.append(last)
        if not self.states():
            lines.append("- No synced project has a setup state yet.")
        for project in self.projects:
            state = project.get("support_state")
            if not isinstance(state, dict):
                continue
            slim = {
                key: state.get(key)
                for key in (
                    "edition", "app_version", "os", "goal", "step", "steps_done", "status", "components",
                    "clients", "last_errors", "diagnostics", "updated_at",
                )
                if state.get(key) not in (None, "", [], {})
            }
            lines.append(f"- Project {project.get('name') or '?'}: {json.dumps(slim, ensure_ascii=False)[:6000]}")
        return "\n".join(lines)


def is_help_question(text: str) -> bool:
    return bool(HELP_QUESTION.search(text or ""))


def scrub_public(text: str, state: SupportState | None) -> str:
    """Remove any private value of the state from text meant for a public channel."""
    if not state or not text:
        return text
    for value in state.private_values():
        text = re.sub(re.escape(value), "[private]", text, flags=re.IGNORECASE)
    return text


Fetcher = Callable[[str, dict[str, str]], Awaitable[tuple[int, Any]]]


async def _aiohttp_fetch(url: str, headers: dict[str, str]) -> tuple[int, Any]:  # pragma: no cover - network
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as response:
            body: Any = None
            with contextlib.suppress(Exception):
                body = await response.json(content_type=None)
            return response.status, body


class AccountsClient:
    """Reads one member's shared support state. Off when the service token is not readable on this host."""

    def __init__(self, base_url: str, token_file: str, *, fetch: Fetcher | None = None, token: str | None = None) -> None:
        self.base_url = (base_url or DEFAULT_URL).rstrip("/")
        self.token_file = token_file
        self._token = token
        self._fetch = fetch or _aiohttp_fetch
        self.last_problem = ""

    def token(self) -> str:
        # An empty result is read again next time: a token file that appears or becomes readable after the bot
        # started (the accounts install ran later) turns the feature on without a restart.
        if not self._token:
            try:
                self._token = Path(self.token_file).read_text(encoding="utf-8").strip()
            except OSError as exc:
                self.last_problem = f"service token not readable at {self.token_file} ({type(exc).__name__})"
                self._token = ""
        return self._token

    @property
    def enabled(self) -> bool:
        return bool(self.token())

    async def support_state(self, discord_user_id: int, *, context: str) -> SupportState | None:
        """The member's shared state, or None when they have not shared it or the service cannot answer."""
        token = self.token()
        if not token:
            return None
        self.last_problem = ""
        url = f"{self.base_url}/support/discord/{int(discord_user_id)}?context={quote(context[:200])}"
        try:
            status, body = await self._fetch(url, {"Authorization": f"Bearer {token}", "User-Agent": "chaosx-bot"})
        except Exception as exc:  # a down service must never cost the member their answer
            self.last_problem = f"accounts service unreachable ({type(exc).__name__})"
            return None
        if status == 200 and isinstance(body, dict):
            self.last_problem = ""
            return SupportState.from_payload(body)
        if status == 401:
            self.last_problem = "accounts service refused the bot's token (401)"
            self._token = None  # read the file again next time, in case it was rotated
        elif status != 404:
            self.last_problem = f"accounts service answered {status}"
        return None

    def describe(self) -> str:
        if not self.enabled:
            return f"off: {self.last_problem or 'no service token'}"
        return f"on ({self.base_url}){': ' + self.last_problem if self.last_problem else ''}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS account_link_hints (
    member_hash TEXT PRIMARY KEY,
    time TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS linked_error_sightings (
    signature TEXT NOT NULL,
    member_hash TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (signature, member_hash)
);
CREATE TABLE IF NOT EXISTS account_link_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class LinkStore:
    """Only what the bot must remember: who got the one-time hint, and signature counts per hashed member."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.executescript(SCHEMA)
            row = conn.execute("SELECT value FROM account_link_meta WHERE key = 'salt'").fetchone()
            if not row:
                conn.execute("INSERT INTO account_link_meta (key, value) VALUES ('salt', ?)", (secrets.token_hex(16),))
            conn.commit()

    def member_hash(self, user_id: int) -> str:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            salt = conn.execute("SELECT value FROM account_link_meta WHERE key = 'salt'").fetchone()[0]
        return hashlib.sha256(f"{salt}:{int(user_id)}".encode()).hexdigest()[:20]

    def claim_hint(self, user_id: int) -> bool:
        """True the first time only: the member gets the linking hint once, ever."""
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO account_link_hints (member_hash, time) VALUES (?, ?)",
                (self.member_hash(user_id), _now()),
            )
            conn.commit()
            return cursor.rowcount == 1

    def note_errors(self, user_id: int, signatures: list[tuple[str, str, str]], *, min_members: int) -> list[tuple[str, str, str]]:
        """Count each signature once per member. Returns the signatures that are now seen from enough members and
        got a new member this time (each such sighting is passed on to the fault store)."""
        member = self.member_hash(user_id)
        ready: list[tuple[str, str, str]] = []
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            for signature, step, version in dict.fromkeys(signatures):
                key = f"{signature}|{step}"
                new = conn.execute(
                    "INSERT OR IGNORE INTO linked_error_sightings (signature, member_hash, day) VALUES (?, ?, ?)",
                    (key, member, _now()[:10]),
                ).rowcount == 1
                members = conn.execute(
                    "SELECT COUNT(*) FROM linked_error_sightings WHERE signature = ?", (key,)
                ).fetchone()[0]
                if new and members >= max(2, int(min_members)):
                    ready.append((signature, step, version))
            conn.commit()
        return ready

    def members_for(self, signature: str, step: str) -> int:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM linked_error_sightings WHERE signature = ?", (f"{signature}|{step}",)
            ).fetchone()[0])


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_text(stamp: str) -> str:
    """A short '12 minutes ago' for an ISO timestamp, or '' when it is missing or unreadable."""
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = (datetime.now(timezone.utc) - when).total_seconds()
    if seconds < 90:
        return "just now" if seconds >= 0 else ""
    minutes = int(seconds // 60)
    if minutes < 120:
        return f"{minutes} minutes ago"
    hours = int(minutes // 60)
    if hours < 48:
        return f"{hours} hours ago"
    return f"{hours // 24} days ago"


def fault_signature(signature: str, step: str, version: str):
    """The recurring Setup error as a tool-fault signature: tool, version, step and code, nothing else."""
    from .tool_faults import FaultSignature

    return FaultSignature(tool=SETUP_TOOL, version=version, call=f"setup.{step}", status="failed", codes=(signature,))


def private_prompt(question: str, public_answer: str, state: SupportState) -> str:
    return "\n\n".join([
        f"Their question: {question.strip()[:1500]}",
        f"The general answer they already got:\n{(public_answer or '(none)').strip()[:3000]}",
        state.prompt_block(),
    ])


PrivateSender = Callable[[str], Awaitable[bool]]
Model = Callable[[str, str], Awaitable[str]]


async def setup_aware_followup(
    *,
    client: AccountsClient | None,
    store: LinkStore | None,
    user_id: int,
    question: str,
    public_answer: str,
    context: str,
    model: Model,
    send_private: PrivateSender,
    note_fault: Callable[[Any], None] | None = None,
    min_members: int = 3,
    hint: bool = True,
    record: Callable[[str, str], None] | None = None,
) -> str:
    """After a help answer: a private, state-aware addition for a member who shared their state.

    Returns what happened: ``skipped``, ``hinted``, ``not-shared``, ``answered`` or ``undelivered``. Every message
    goes through ``send_private`` (ephemeral or DM); this function has no way to post publicly."""
    if client is None or not client.enabled or not is_help_question(question):
        return "skipped"
    state = await client.support_state(user_id, context=context)
    if state is None:
        if hint and store is not None and store.claim_hint(user_id):
            await send_private(LINK_HINT)
            return "hinted"
        return "not-shared"
    if store is not None and note_fault is not None:
        with contextlib.suppress(Exception):
            for signature, step, version in store.note_errors(user_id, state.error_signatures(), min_members=min_members):
                note_fault(fault_signature(signature, step, version))
    text = (await model(PRIVATE_SYSTEM, private_prompt(question, public_answer, state))).strip()
    if not text:
        return "skipped"
    delivered = await send_private("With your shared setup state (only you see this):\n" + text[:1800])
    if delivered and record is not None:
        # The member linked and shares: the exchange joins their one conversation across Discord and the web.
        with contextlib.suppress(Exception):
            record(question, (public_answer.strip() + "\n\n" + text[:1800]).strip())
    return "answered" if delivered else "undelivered"


def link_status_text(shared: bool | None) -> str:
    if shared is None:
        state = "I cannot reach the accounts service right now, so I cannot see whether you shared your setup state."
    elif shared:
        state = "Your HOI4 Factory account is linked and you share your setup state with me."
    else:
        state = "I cannot see a shared setup state for you (not linked, or sharing is off)."
    return (
        f"{state}\n\n"
        f"Link or manage it on {ACCOUNT_PAGE} (Profile, Discord). Linking lets me know who you are. "
        "With \"Let ChaosX Bot see my setup state\" on, I read your setup progress, chosen tools, recent errors "
        "and the page or setup step you were last on in the website or app, only when you ask me for help, and "
        "I answer with it only privately. Your account page lists every read.\n"
        "This is separate from the anonymous usage totals (`/usage-data`), which have their own switch."
    )


UNLINK_TEXT = (
    f"Unlinking is done on {ACCOUNT_PAGE}: Profile, Discord, Unlink. It also turns sharing off and clears the "
    "last page I could see. To keep the link but stop me reading your setup state, turn off \"Let ChaosX Bot "
    "see my setup state\" there; it takes effect at once. I keep no copy of your setup state, so there is "
    "nothing for me to delete here."
)
