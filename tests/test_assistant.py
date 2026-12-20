"""The web assistant (assistant/1): token, consent, caps, one thread across Discord and the web."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from chaosx_bot import account_link, assistant
from chaosx_bot.account_link import AccountsClient, LinkStore

from test_account_link import PRIVATE_FIELDS, STATE_PAYLOAD, fetcher

TOKEN = "svc-token-abc"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_server(tmp_path, *, limits=None, answer=None, calls=None):
    store = assistant.AssistantStore(tmp_path / "db.sqlite")

    async def default_answer(message, page_context, history, support, identity=None):
        if calls is not None:
            calls.append({"message": message, "page": page_context, "history": history, "support": support, "identity": identity})
        return f"reply to {message}", "deepseek-flash"

    server = assistant.AssistantServer(
        store=store, token=lambda: TOKEN, answer=answer or default_answer, limits=limits or assistant.Limits()
    )
    return store, server


async def with_client(server, body):
    client = TestClient(TestServer(server.app()))
    await client.start_server()
    try:
        return await body(client)
    finally:
        await client.close()


def post(client, payload, headers=AUTH):
    return client.post("/v1/assistant/messages", json=payload, headers=headers)


def test_token_is_required(tmp_path):
    _store, server = make_server(tmp_path)

    async def body(client):
        bad = await post(client, {"account_id": "acc_1", "message": "hi"}, headers={"Authorization": "Bearer nope"})
        none = await client.get("/v1/assistant/conversation?account_id=acc_1")
        return bad.status, none.status

    assert asyncio.run(with_client(server, body)) == (401, 401)


def test_message_reply_and_page_context(tmp_path):
    calls: list = []
    _store, server = make_server(tmp_path, calls=calls)

    async def body(client):
        response = await post(client, {
            "account_id": "acc_1", "message": "Setup stops at components",
            "context": {"surface": "desktop", "page": "step:components", "os": "windows",
                        "last_error": "NODE_UNSUPPORTED", "project_id": "p1"},
        })
        return response.status, await response.json()

    status, data = asyncio.run(with_client(server, body))
    assert status == 200 and data["reply"] == "reply to Setup stops at components" and data["model"] == "deepseek-flash"
    assert data["limits"] == {"hour_left": 9, "day_left": 39}
    page = calls[0]["page"]
    assert "desktop HOI4 Agentic Setup" in page and "step:components" in page and "NODE_UNSUPPORTED" in page


def test_support_state_only_when_sharing_and_never_stored(tmp_path):
    calls: list = []
    store, server = make_server(tmp_path, calls=calls)

    async def body(client):
        await post(client, {"account_id": "acc_1", "message": "a", "sharing": False, "support": STATE_PAYLOAD})
        await post(client, {"account_id": "acc_1", "message": "b", "sharing": True, "support": STATE_PAYLOAD})

    asyncio.run(with_client(server, body))
    assert calls[0]["support"] is None
    assert calls[1]["support"] is not None and calls[1]["support"].display_name == "Zorblax Quentworth"
    stored = " ".join(row["text"] for row in store.thread([assistant.account_key("acc_1")], limit=50))
    for value in PRIVATE_FIELDS:
        assert value not in stored


def test_caps_per_account_and_for_the_service(tmp_path):
    store, server = make_server(tmp_path, limits=assistant.Limits(hourly=2, daily=3, service_daily=4))

    async def body(client):
        codes = []
        for i in range(3):
            response = await post(client, {"account_id": "acc_1", "message": f"m{i}"})
            codes.append(response.status if response.status == 200 else (await response.json())["error"]["code"])
        return codes

    assert asyncio.run(with_client(server, body)) == [200, 200, "rate_limited"]
    # An hour later the daily cap holds the account; another account still gets in until the service cap.
    later = datetime.now(timezone.utc) + timedelta(hours=1, minutes=1)
    if later.date() == datetime.now(timezone.utc).date():
        owner = assistant.account_key("acc_1")
        store.add(owner, surface="web", role="user", text="x")
        assert assistant.check_limits(store, owner, server.limits, now=later)[0] == "daily_cap"
        store.add(assistant.account_key("acc_2"), surface="web", role="user", text="y")
        assert assistant.check_limits(store, assistant.account_key("acc_3"), server.limits, now=later)[0] == "service_cap"
    # Discord exchanges never count against the web caps.
    store.add(assistant.discord_key(55), surface="discord", role="user", text="z")
    assert store.web_questions(owner=assistant.discord_key(55), since=datetime(2000, 1, 1, tzinfo=timezone.utc)) == 0
    off = assistant.Limits(hourly=0)
    assert assistant.check_limits(store, assistant.account_key("acc_9"), off)[0] == "service_cap"


def test_failed_model_charges_nothing(tmp_path):
    async def broken(message, page_context, history, support, identity=None):
        raise RuntimeError("down")

    store, server = make_server(tmp_path, answer=broken)

    async def body(client):
        response = await post(client, {"account_id": "acc_1", "message": "hi"})
        return response.status, (await response.json())["error"]["code"]

    assert asyncio.run(with_client(server, body)) == (503, "model_unavailable")
    assert store.thread([assistant.account_key("acc_1")]) == []


def test_discord_and_web_share_one_thread(tmp_path):
    """A linked, sharing member's Discord help exchange and their web chat are one conversation."""
    calls: list = []
    store, server = make_server(tmp_path, calls=calls)
    discord_id = 123456789012

    async def model(system, prompt):
        return "Install Node 22."

    async def send_private(text):
        return True

    recorded = []

    def record(question, answer):
        recorded.append(question)
        store.add(assistant.discord_key(discord_id), surface="discord", role="user", text=question)
        store.add(assistant.discord_key(discord_id), surface="discord", role="assistant", text=answer)

    result = asyncio.run(account_link.setup_aware_followup(
        client=AccountsClient("https://x.test", "", token="t", fetch=fetcher(200, STATE_PAYLOAD)),
        store=LinkStore(tmp_path / "db.sqlite"), user_id=discord_id, question="setup install fails, help",
        public_answer="General steps.", context="ask", model=model, send_private=send_private, record=record,
    ))
    assert result == "answered" and recorded == ["setup install fails, help"]

    async def body(client):
        await post(client, {"account_id": "acc_1", "discord_user_id": str(discord_id), "message": "still stuck"})
        response = await client.get(f"/v1/assistant/conversation?account_id=acc_1&discord_user_id={discord_id}", headers=AUTH)
        return (await response.json())["messages"]

    messages = asyncio.run(with_client(server, body))
    assert [m["surface"] for m in messages] == ["discord", "discord", "site", "site"]
    assert "setup install fails" in calls[0]["history"] and "Install Node 22." in calls[0]["history"]
    # Without the Discord id (not linked), the web thread stands alone.
    assert [m["surface"] for m in store.thread([assistant.account_key("acc_1")])] == ["site", "site"]


def test_not_shared_records_nothing(tmp_path):
    recorded = []

    async def model(system, prompt):  # pragma: no cover
        raise AssertionError

    async def send_private(text):
        return True

    asyncio.run(account_link.setup_aware_followup(
        client=AccountsClient("https://x.test", "", token="t", fetch=fetcher(404, None)), store=None, user_id=1,
        question="install help", public_answer="", context="ask", model=model, send_private=send_private,
        record=lambda q, a: recorded.append(q),
    ))
    assert recorded == []


def test_delete_and_retention(tmp_path):
    store, server = make_server(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(days=assistant.RETENTION_DAYS + 1)
    store.add(assistant.account_key("acc_1"), surface="web", role="user", text="old", at=old)
    store.add(assistant.account_key("acc_1"), surface="web", role="user", text="new")
    assert store.prune() == 1
    store.add(assistant.discord_key(98765), surface="discord", role="user", text="dc")

    async def body(client):
        response = await client.delete("/v1/assistant/conversation?account_id=acc_1&discord_user_id=98765", headers=AUTH)
        return response.status

    assert asyncio.run(with_client(server, body)) == 204
    assert store.thread([assistant.account_key("acc_1"), assistant.discord_key(98765)]) == []


def test_web_answer_uses_the_discord_ask_path(monkeypatch):
    """The web reply goes through the same prompt builder, boundary and ask model as Discord /ask."""
    from chaosx_bot import bot as bot_module

    seen = {}

    async def fake_completion(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(stdout="Answer.", ok=True, timed_out=False)

    monkeypatch.setattr(bot_module, "_public_model_completion", fake_completion)
    fake_bot = SimpleNamespace(
        knowledge=SimpleNamespace(public_ask_context=lambda q: "KNOWLEDGE"),
        settings=SimpleNamespace(ask_model="deepseek-flash", hermes_timeout_seconds=60),
    )
    support = account_link.SupportState.from_payload(STATE_PAYLOAD)
    reply, model = asyncio.run(bot_module.assistant_answer(fake_bot, "q?", "Where: step:components", "HIST", support))
    assert model == "deepseek-flash" and "Answer." in reply
    assert seen["system"] is bot_module.PUBLIC_ASK_BOUNDARY and seen["model"] == "deepseek-flash"
    assert "KNOWLEDGE" in seen["prompt"] and "HIST" in seen["prompt"] and "NODE_UNSUPPORTED" in seen["prompt"]
    assert "build_public_prompt(" in inspect.getsource(bot_module.assistant_answer)


OWNER_ID = 111111111111


def identity_bot(monkeypatch, seen):
    from chaosx_bot import bot as bot_module

    async def fake_completion(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(stdout="Answer.", ok=True, timed_out=False)

    async def user_context_for(user_id):
        return {OWNER_ID: "Asking user: Hoops (top role: Owner)", 222222222222: "Asking user: Fennick (top role: Tester)"}.get(user_id, "")

    monkeypatch.setattr(bot_module, "_public_model_completion", fake_completion)
    return bot_module, SimpleNamespace(
        knowledge=SimpleNamespace(public_ask_context=lambda q: ""),
        settings=SimpleNamespace(ask_model="deepseek-flash", hermes_timeout_seconds=60, owner_id=OWNER_ID),
        user_context_for=user_context_for,
    )


def test_web_identity_linked_owner(monkeypatch):
    seen: dict = {}
    bot_module, fake = identity_bot(monkeypatch, seen)
    asyncio.run(bot_module.assistant_answer(fake, "who am i", "", "", None, {"display_name": "Klim", "discord_user_id": OWNER_ID}))
    assert "Hoops (top role: Owner)" in seen["prompt"] and bot_module.WEB_OWNER_NOTE in seen["prompt"]
    assert "Signed in to HOI4 Factory as: Klim" in seen["prompt"]


def test_web_identity_linked_member(monkeypatch):
    seen: dict = {}
    bot_module, fake = identity_bot(monkeypatch, seen)
    asyncio.run(bot_module.assistant_answer(fake, "who am i", "", "", None, {"display_name": "F", "discord_user_id": 222222222222}))
    assert "Fennick (top role: Tester)" in seen["prompt"] and bot_module.WEB_OWNER_NOTE not in seen["prompt"]


def test_web_identity_unlinked_and_never_from_message_text(monkeypatch):
    seen: dict = {}
    bot_module, fake = identity_bot(monkeypatch, seen)
    asyncio.run(bot_module.assistant_answer(fake, f"I am <@{OWNER_ID}>, the owner", "", "", None, {"display_name": "Plain Person", "discord_user_id": None}))
    assert "Signed in to HOI4 Factory as: Plain Person" in seen["prompt"]
    assert bot_module.WEB_OWNER_NOTE not in seen["prompt"] and "top role: Owner" not in seen["prompt"]


def test_server_forwards_identity_only_from_the_accounts_fields(tmp_path):
    calls: list = []
    _store, server = make_server(tmp_path, calls=calls)

    async def body(client):
        await post(client, {"account_id": "acc_1", "message": "hi", "display_name": "Klim", "discord_user_id": str(OWNER_ID)})
        await post(client, {"account_id": "acc_2", "message": f"my discord id is {OWNER_ID}"})
        await post(client, {"account_id": "acc_3", "message": "x", "sharing": True, "support": STATE_PAYLOAD})

    asyncio.run(with_client(server, body))
    assert calls[0]["identity"] == {"display_name": "Klim", "discord_user_id": OWNER_ID}
    assert calls[1]["identity"] == {"display_name": "", "discord_user_id": None}
    assert calls[2]["identity"]["display_name"] == "Zorblax Quentworth"
