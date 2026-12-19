"""Bot-side wiring of the feedback loop, driven with stub Discord objects (no gateway)."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord

from chaosx_bot import bot as bot_module
from chaosx_bot import feedback_loop, help_center
from chaosx_bot.routine_posts import FEEDBACK_GAPS, ISSUE_FOLLOWUP, RoutinePostResult

OWNER = 789502982122373150
BOT_ID = 1526134739122262077
HELP = 1576569379028598914
MOD = 1395464062367698977


def _settings(db):
    return SimpleNamespace(
        db_path=db, owner_id=OWNER, moderator_channel_id=MOD, help_center_channel_id=HELP,
        issues_channel_id=1490285093955309850, allowed_guild_id=1, ask_model="m", ask_provider="deepseek",
        model_pricing={},
    )


class _Store:
    def __init__(self):
        self.audits: list[dict] = []
        self.routine: list[tuple] = []

    async def audit(self, **kwargs):
        self.audits.append(kwargs)

    async def record_routine_post(self, name, **kwargs):
        self.routine.append((name, kwargs))


def _author(uid, *, bot=False, name="member"):
    return SimpleNamespace(id=uid, bot=bot, display_name=name, name=name)


def _message(mid, text, author, *, channel, reference=None, created=None, attachments=()):
    return SimpleNamespace(
        id=mid, content=text, author=author, channel=channel, reference=reference, attachments=list(attachments),
        mentions=[], guild=SimpleNamespace(id=1), webhook_id=None,
        created_at=created or datetime.now(timezone.utc), jump_url=f"https://discord.com/channels/1/{channel.id}/{mid}",
    )


class _Channel:
    def __init__(self, cid, history=()):
        self.id = cid
        self.parent_id = None
        self._history = list(history)
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    def history(self, limit=10, before=None):
        items = list(self._history)

        async def gen():
            for item in items[:limit]:
                yield item

        return gen()

    async def fetch_message(self, mid):
        for item in self._history:
            if item.id == mid:
                return item
        raise discord.NotFound(SimpleNamespace(status=404, reason="nf"), "missing")

    async def send(self, content, **kwargs):
        self.sent.append({"content": content, **kwargs})
        return SimpleNamespace(id=900 + len(self.sent))

    def get_partial_message(self, mid):
        channel = self

        class _Partial:
            async def edit(self, **kwargs):
                channel.edited.append({"id": mid, **kwargs})

        return _Partial()


def _bot(db, channels=None):
    channels = channels or {}
    return SimpleNamespace(
        settings=_settings(db), user=SimpleNamespace(id=BOT_ID), store=_Store(),
        get_channel=lambda cid: channels.get(int(cid)),
    )


# --- (A) written feedback ------------------------------------------------------------------------------------------


def test_reply_to_the_bot_with_a_correction_is_stored_silently(tmp_path):
    db = tmp_path / "a.db"
    channel = _Channel(HELP)
    bot_answer = _message(10, "Open Update and pick Repair.", _author(BOT_ID, bot=True), channel=channel)
    ref = SimpleNamespace(message_id=10, resolved=bot_answer)
    msg = _message(11, "that's wrong, Repair moved to Settings in 2.1", _author(7), channel=channel, reference=ref)
    bot = _bot(db)
    asyncio.run(bot_module.capture_written_feedback(bot, msg, mentioned=False, replies_to_bot=True,
                                                    name_addressed=False, parent_id=10))
    rows = sqlite3.connect(db).execute(
        "SELECT kind, text, bot_answer_excerpt, parent_bot_message_id, from_owner, source FROM bot_feedback"
    ).fetchall()
    assert rows == [("correction", "that's wrong, Repair moved to Settings in 2.1", "Open Update and pick Repair.", "10", 0, "live")]
    assert channel.sent == []  # never replies


def test_reply_to_another_member_is_not_feedback_to_the_bot(tmp_path):
    db = tmp_path / "a.db"
    channel = _Channel(HELP)
    human = _message(10, "use Repair", _author(8), channel=channel)
    msg = _message(11, "that's wrong", _author(7), channel=channel, reference=SimpleNamespace(message_id=10, resolved=human))
    asyncio.run(bot_module.capture_written_feedback(_bot(db), msg, mentioned=False, replies_to_bot=False,
                                                    name_addressed=False, parent_id=10))
    assert sqlite3.connect(db).execute(
        "SELECT name FROM sqlite_master WHERE name = 'bot_feedback'"
    ).fetchone() is None or not sqlite3.connect(db).execute("SELECT * FROM bot_feedback").fetchall()


def test_ambiguous_feedback_uses_the_small_model_check(tmp_path, monkeypatch):
    db = tmp_path / "a.db"
    channel = _Channel(5)
    calls: list[str] = []

    async def fake_completion(bot, *, system, user, timeout_seconds=45.0):
        calls.append(user)
        return '{"feedback": true, "kind": "correction"}'

    monkeypatch.setattr(bot_module, "_cheap_completion", fake_completion)
    msg = _message(21, "no, the other one", _author(OWNER, name="Hoops McCann"), channel=channel)
    asyncio.run(bot_module.capture_written_feedback(_bot(db), msg, mentioned=True, replies_to_bot=False,
                                                    name_addressed=False, parent_id=None))
    assert len(calls) == 1
    assert sqlite3.connect(db).execute("SELECT kind, from_owner, source FROM bot_feedback").fetchall() == [
        ("correction", 1, "live-model")
    ]


# --- (D)/(E) routines ----------------------------------------------------------------------------------------------


def _routine_stub(db):
    delivered: list[str] = []

    async def deliver(spec, *, text, preview):
        delivered.append(text)
        return RoutinePostResult(name=spec.name, action="posted", channel_id=MOD, message_id=5, text=text)

    async def record_weekly(spec, result):
        stub.recorded = result

    stub = SimpleNamespace(
        settings=_settings(db), store=_Store(), _deliver_routine_post=deliver,
        _record_weekly_routine_post=record_weekly, _scrub_never_mention=lambda text: text,
        _help_channel_ids=lambda: [HELP], recorded=None,
    )
    return stub, delivered


def test_weekly_gaps_post_is_silent_then_posts_when_there_is_news(tmp_path):
    db = tmp_path / "d.db"
    sqlite3.connect(db).close()
    stub, delivered = _routine_stub(db)
    result = asyncio.run(bot_module.ChaosXBot._post_feedback_gaps(stub, FEEDBACK_GAPS, preview=False))
    assert result.action == "skipped" and delivered == []
    assert stub.store.routine[0][1]["status"] == "quiet" and stub.store.routine[0][1]["period_key"]
    feedback_loop.record_written_feedback(db, user_id=7, kind="correction", text="that's wrong, it's in Settings", message_id=1)
    result = asyncio.run(bot_module.ChaosXBot._post_feedback_gaps(stub, FEEDBACK_GAPS, preview=False))
    assert result.action == "posted" and "Written corrections (1)" in delivered[0]
    assert stub.recorded is result


def test_issue_followup_routine_dms_via_the_bot(tmp_path, monkeypatch):
    db = tmp_path / "e.db"
    feedback_loop.record_issue(db, url_text="https://github.com/klimPaskov/HOI4-Mod-Setup/issues/3",
                               title="[Bug] Repair hangs", project_key="mod-setup", reporter_id=7, channel_id=HELP,
                               source="manual")

    async def fake_state(repo, number):
        return {"state": "CLOSED", "state_reason": "COMPLETED", "closed_at": ""}

    monkeypatch.setattr(feedback_loop, "github_issue_state", fake_state)
    stub, _delivered = _routine_stub(db)
    dms: list[tuple[int, str]] = []

    async def dm(user_id, text):
        dms.append((user_id, text))
        return "sent"

    stub._dm_member = dm
    stub._idea_issue_fixed = lambda issue: bot_module.ChaosXBot._idea_issue_fixed(stub, issue)  # not an idea: no-op
    result = asyncio.run(bot_module.ChaosXBot._run_issue_followup(stub, ISSUE_FOLLOWUP, preview=False))
    assert result.action == "notified"
    assert dms == [(7, 'The problem you reported, "Repair hangs" for HOI4 Agentic Setup, was closed as fixed: https://github.com/klimPaskov/HOI4-Mod-Setup/issues/3. If it still happens with the newest version, say so in #help-center.')]
    asyncio.run(bot_module.ChaosXBot._run_issue_followup(stub, ISSUE_FOLLOWUP, preview=False))
    assert len(dms) == 1  # once


def test_dm_member_reports_closed_dms(tmp_path):
    class _User:
        async def send(self, text, **kwargs):
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages to this user")

    stub = SimpleNamespace(get_user=lambda uid: _User())
    assert asyncio.run(bot_module.ChaosXBot._dm_member(stub, 7, "hi")) == "closed"
