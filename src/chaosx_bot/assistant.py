"""ChaosX as a chat assistant on the site, in web Setup and in desktop Setup (contract: assistant/1).

The widget talks to the accounts service, which signs the user in and forwards to this API on the bot's server
(`127.0.0.1:8789` by default, never a public port) with the bot's service token. One conversation store, keyed by
account, holds the web messages, and the Discord help exchanges of a member who linked their account with sharing
on are stored under their Discord id. The thread joins both, so a conversation continues across surfaces.

Rules, each covered by `tests/test_assistant.py`:
- The answer path is the Discord ask path: the same prompt builder, boundary, knowledge base and model.
- The support state is used only when the request says sharing is on and carries it, and it is never stored.
- Per-account hourly and daily limits and a service-wide daily cap bound what open web chat can cost.
- Stored messages keep only the surface and page with the text, and are deleted after 90 days or on request.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from .account_link import SupportState
from .db import connect as _db_connect

SURFACES = {"site", "web", "desktop"}
MAX_MESSAGE = 2000
HISTORY_TURNS = 10
RETENTION_DAYS = 90
ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DISCORD_ID = re.compile(r"^\d{5,25}$")
CODE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    at TEXT NOT NULL,
    surface TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    page TEXT
);
CREATE INDEX IF NOT EXISTS assistant_messages_owner ON assistant_messages (owner, id);
CREATE INDEX IF NOT EXISTS assistant_messages_at ON assistant_messages (at);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def account_key(account_id: str) -> str:
    return f"account:{account_id}"


def discord_key(discord_user_id: int | str) -> str:
    return f"discord:{int(discord_user_id)}"


class AssistantStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    def add(self, owner: str, *, surface: str, role: str, text: str, page: str | None = None, at: datetime | None = None) -> int:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            cursor = conn.execute(
                "INSERT INTO assistant_messages (owner, at, surface, role, text, page) VALUES (?, ?, ?, ?, ?, ?)",
                (owner, _stamp(at or _now()), surface, role, text[:8000], (page or None)),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def thread(self, owners: list[str], *, limit: int = 50) -> list[dict[str, Any]]:
        if not owners:
            return []
        marks = ",".join("?" for _ in owners)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT id, at, surface, role, text, page FROM assistant_messages WHERE owner IN ({marks}) "
                "ORDER BY id DESC LIMIT ?",
                (*owners, max(1, min(200, int(limit)))),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def delete(self, owners: list[str]) -> int:
        if not owners:
            return 0
        marks = ",".join("?" for _ in owners)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            count = conn.execute(f"DELETE FROM assistant_messages WHERE owner IN ({marks})", owners).rowcount
            conn.commit()
            return int(count)

    def prune(self, *, now: datetime | None = None) -> int:
        cutoff = _stamp((now or _now()) - timedelta(days=RETENTION_DAYS))
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            count = conn.execute("DELETE FROM assistant_messages WHERE at < ?", (cutoff,)).rowcount
            conn.commit()
            return int(count)

    def web_questions(self, *, owner: str | None, since: datetime) -> int:
        """User messages sent from a web surface (Discord exchanges never count against the web caps)."""
        query = "SELECT COUNT(*) FROM assistant_messages WHERE role = 'user' AND surface != 'discord' AND at >= ?"
        args: list[Any] = [_stamp(since)]
        if owner is not None:
            query += " AND owner = ?"
            args.append(owner)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            return int(conn.execute(query, args).fetchone()[0])


@dataclass(frozen=True)
class Limits:
    hourly: int = 10
    daily: int = 40
    service_daily: int = 800


def check_limits(store: AssistantStore, owner: str, limits: Limits, *, now: datetime | None = None) -> tuple[str, int, dict[str, int]]:
    """('', 0, left) when the message may go; else (error code, retry seconds, left)."""
    now = now or _now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    until_midnight = int((day_start + timedelta(days=1) - now).total_seconds()) + 1
    hour_used = store.web_questions(owner=owner, since=now - timedelta(hours=1))
    day_used = store.web_questions(owner=owner, since=day_start)
    left = {"hour_left": max(0, limits.hourly - hour_used), "day_left": max(0, limits.daily - day_used)}
    if limits.service_daily <= 0 or limits.daily <= 0 or limits.hourly <= 0:
        return "service_cap", until_midnight, left
    if store.web_questions(owner=None, since=day_start) >= limits.service_daily:
        return "service_cap", until_midnight, left
    if day_used >= limits.daily:
        return "daily_cap", until_midnight, left
    if hour_used >= limits.hourly:
        return "rate_limited", 3600, left
    return "", 0, left


def page_context_block(context: dict[str, Any]) -> str:
    """Where the user is, from the widget's context, as prompt material (only known keys, bounded)."""
    parts = []
    surface = context.get("surface")
    label = {"site": "the hoi4factory.app website", "web": "the web edition of HOI4 Agentic Setup",
             "desktop": "the desktop HOI4 Agentic Setup app"}.get(str(surface), "")
    if label:
        parts.append(f"They are chatting from {label}.")
    page = str(context.get("page") or "")[:100]
    if page:
        parts.append(f"Current page or step: {page}.")
    for key, name in (("app_version", "App version"), ("os", "OS family")):
        value = str(context.get(key) or "")[:40]
        if value:
            parts.append(f"{name}: {value}.")
    error = str(context.get("last_error") or "")
    if CODE.match(error):
        parts.append(f"The error on their screen: {error}.")
    return ("Where the user is right now: " + " ".join(parts)) if parts else ""


def history_block(messages: list[dict[str, Any]]) -> str:
    if not messages:
        return ""
    lines = ["Earlier in this conversation (across Discord, the site and Setup), oldest first:"]
    for item in messages[-HISTORY_TURNS * 2:]:
        who = "User" if item["role"] == "user" else "ChaosX"
        lines.append(f"{who} ({item['surface']}): {item['text'][:800]}")
    return "\n".join(lines)


Answer = Callable[[str, str, str, SupportState | None, dict[str, Any]], Awaitable[tuple[str, str]]]


def _error(status: int, code: str, message: str, **extra: Any) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message, **extra}}, status=status)


class AssistantServer:
    """The bot side of assistant/1. ``answer(message, page_context, history, support) -> (reply, model)``."""

    def __init__(self, *, store: AssistantStore, token: Callable[[], str], answer: Answer, limits: Limits,
                 host: str = "127.0.0.1", port: int = 8789) -> None:
        self.store = store
        self.token = token
        self.answer = answer
        self.limits = limits
        self.host = host
        self.port = port
        self.runner: web.AppRunner | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024)
        app.router.add_post("/v1/assistant/messages", self.post_message)
        app.router.add_get("/v1/assistant/conversation", self.get_conversation)
        app.router.add_delete("/v1/assistant/conversation", self.delete_conversation)
        return app

    async def start(self) -> bool:
        if not self.token():
            return False
        self.runner = web.AppRunner(self.app())
        await self.runner.setup()
        await web.TCPSite(self.runner, self.host, self.port).start()
        return True

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    def _authorized(self, request: web.Request) -> bool:
        token = self.token()
        given = request.headers.get("Authorization", "")
        return bool(token) and hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

    @staticmethod
    def _owners(account_id: str, discord_user_id: Any) -> list[str] | None:
        if not ID.match(account_id or ""):
            return None
        owners = [account_key(account_id)]
        if discord_user_id not in (None, ""):
            if not DISCORD_ID.match(str(discord_user_id)):
                return None
            owners.append(discord_key(discord_user_id))
        return owners

    async def post_message(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _error(401, "unauthorized", "Bad service token.")
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error(400, "message_invalid", "The body is not JSON.")
        if not isinstance(body, dict):
            return _error(400, "message_invalid", "The body is not an object.")
        message = str(body.get("message") or "").strip()
        owners = self._owners(str(body.get("account_id") or ""), body.get("discord_user_id"))
        if owners is None or not message or len(message) > MAX_MESSAGE:
            return _error(400, "message_invalid", f"A message of 1 to {MAX_MESSAGE} characters and an account id are required.")
        context = body.get("context") if isinstance(body.get("context"), dict) else {}
        surface = str(context.get("surface") or "site")
        surface = surface if surface in SURFACES else "site"
        page = str(context.get("page") or "")[:100] or None
        owner = owners[0]
        code, retry, left = check_limits(self.store, owner, self.limits)
        if code:
            texts = {
                "rate_limited": "You have sent the most messages for this hour.",
                "daily_cap": "You have used today's messages. The chat is back at 00:00 UTC, and Discord still works.",
                "service_cap": "The assistant has reached its daily limit. It is back at 00:00 UTC, and Discord still works.",
            }
            return _error(429, code, texts[code], retry_after_seconds=retry)
        # Consent: the state is used only when the accounts service says sharing is on and sends it.
        support = None
        if body.get("sharing") is True and isinstance(body.get("support"), dict):
            support = SupportState.from_payload(body["support"])
        history = history_block(self.store.thread(owners, limit=HISTORY_TURNS * 2))
        # Who is asking, only from what the accounts service forwards from the signed-in session.
        display_name = str(body.get("display_name") or (support.display_name if support else "") or "").strip()[:80]
        identity = {"display_name": display_name, "discord_user_id": int(owners[1].split(":", 1)[1]) if len(owners) > 1 else None}
        try:
            reply, model = await self.answer(message, page_context_block(context), history, support, identity)
        except Exception:  # the model failed: nothing is stored, so the limits are not charged
            return _error(503, "model_unavailable", "ChaosX could not answer just now. Try again in a minute.")
        reply = (reply or "").strip()
        if not reply:
            return _error(503, "model_unavailable", "ChaosX could not answer just now. Try again in a minute.")
        self.store.add(owner, surface=surface, role="user", text=message, page=page)
        message_id = self.store.add(owner, surface=surface, role="assistant", text=reply, page=page)
        left = {"hour_left": max(0, left["hour_left"] - 1), "day_left": max(0, left["day_left"] - 1)}
        return web.json_response({"reply": reply, "message_id": message_id, "model": model, "limits": left})

    async def get_conversation(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _error(401, "unauthorized", "Bad service token.")
        owners = self._owners(request.query.get("account_id", ""), request.query.get("discord_user_id"))
        if owners is None:
            return _error(400, "message_invalid", "An account id is required.")
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            limit = 50
        return web.json_response({"messages": self.store.thread(owners, limit=limit)})

    async def delete_conversation(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _error(401, "unauthorized", "Bad service token.")
        owners = self._owners(request.query.get("account_id", ""), request.query.get("discord_user_id"))
        if owners is None:
            return _error(400, "message_invalid", "An account id is required.")
        self.store.delete(owners)
        return web.Response(status=204)
