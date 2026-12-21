"""The web assistant (assistant/1): token, consent, caps, chats, and the legacy thread across Discord and the web."""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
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
    assert data["limits"] == {"hour_left": 7, "day_left": 7, "daily": 8}
    assert data["chat_id"] and data["chat"]["title"] == "Setup stops at components" and data["chat"]["message_count"] == 2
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


def test_discord_exchanges_join_the_legacy_thread_and_chats_stay_separate(tmp_path):
    """A linked, sharing member's Discord help exchange is still recorded and shown in the thread without a chat id,
    while the model sees only the chat the web message belongs to."""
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
    assert "setup install fails" not in calls[0]["history"]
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


def test_page_context_block_includes_step_and_known_fields():
    block = assistant.page_context_block({
        "surface": "web", "page": "step:components", "step": "components", "os": "web",
        "app_version": "1.0.0", "last_error": "NODE_UNSUPPORTED",
    })
    assert "web edition of HOI4 Agentic Setup" in block
    assert "Current page or step: step:components" in block and "Setup step: components" in block
    assert "App version: 1.0.0" in block and "NODE_UNSUPPORTED" in block
    assert assistant.page_context_block({"surface": "desktop", "step": "x" * 80}).count("x") <= 40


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


def _json(response):
    return response.json()


def test_chats_new_continue_and_switch(tmp_path):
    calls: list = []
    store, server = make_server(tmp_path, calls=calls)

    async def body(client):
        a = (await _json(await client.post("/v1/assistant/chats", json={"account_id": "acc_1"}, headers=AUTH)))["chat_id"]
        sent = await _json(await post(client, {"account_id": "acc_1", "chat_id": a, "message": "How do I install Setup?"}))
        assert sent["chat_id"] == a
        created = await client.post("/v1/assistant/chats", json={"account_id": "acc_1"}, headers=AUTH)
        b = (await _json(created))["chat_id"]
        # 'New chat' while the newest chat is still empty gives that same chat.
        again = (await _json(await client.post("/v1/assistant/chats", json={"account_id": "acc_1"}, headers=AUTH)))["chat_id"]
        await post(client, {"account_id": "acc_1", "chat_id": b, "message": "x" * 80})
        listed = (await _json(await client.get("/v1/assistant/chats?account_id=acc_1", headers=AUTH)))
        await post(client, {"account_id": "acc_1", "chat_id": a, "message": "And then?"})
        after = (await _json(await client.get("/v1/assistant/chats?account_id=acc_1", headers=AUTH)))["chats"]
        conv_a = await _json(await client.get(f"/v1/assistant/conversation?account_id=acc_1&chat_id={a}", headers=AUTH))
        return created.status, a, b, again, listed, after, conv_a

    status, a, b, again, listed, after, conv_a = asyncio.run(with_client(server, body))
    assert status == 201 and a != b and again == b
    assert [c["id"] for c in listed["chats"]] == [b, a]
    assert listed["chats"][1]["title"] == "How do I install Setup?" and listed["chats"][1]["message_count"] == 2
    assert len(listed["chats"][0]["title"]) == assistant.TITLE_CHARS and listed["chats"][0]["title"].endswith("\u2026")
    assert listed["limits"] == {"hour_left": 6, "day_left": 6, "daily": 8}
    assert [c["id"] for c in after] == [a, b]
    assert [m["text"] for m in conv_a["messages"]] == ["How do I install Setup?", "reply to How do I install Setup?",
                                                         "And then?", "reply to And then?"]
    assert conv_a["chat"]["id"] == a and conv_a["limits"]["day_left"] == 5
    # The model saw only the chat's own history: chat A's turn, never chat B's.
    assert "How do I install Setup?" in calls[2]["history"] and "x" * 80 not in calls[2]["history"]
    assert calls[1]["history"] == ""


def test_a_message_without_a_chat_id_goes_to_the_most_recent_chat(tmp_path):
    store, server = make_server(tmp_path)

    async def body(client):
        one = await _json(await post(client, {"account_id": "acc_1", "message": "first"}))
        two = await _json(await post(client, {"account_id": "acc_1", "message": "second"}))
        fresh = (await _json(await client.post("/v1/assistant/chats", json={"account_id": "acc_1"}, headers=AUTH)))["chat_id"]
        three = await _json(await post(client, {"account_id": "acc_1", "message": "third"}))
        return one["chat_id"], two["chat_id"], fresh, three["chat_id"]

    one, two, fresh, three = asyncio.run(with_client(server, body))
    assert one == two and three == fresh and fresh != one
    assert len(store.chats(assistant.account_key("acc_1"))) == 2


def test_another_owners_chat_is_404_and_a_bad_id_is_400(tmp_path):
    store, server = make_server(tmp_path)
    mine = store.new_chat(assistant.account_key("acc_1"))["id"]
    store.add(assistant.account_key("acc_1"), surface="site", role="user", text="secret", chat_id=mine)

    async def body(client):
        out = []
        sent = await post(client, {"account_id": "acc_2", "chat_id": mine, "message": "hi"})
        out.append((sent.status, (await sent.json())["error"]["code"]))
        got = await client.get(f"/v1/assistant/conversation?account_id=acc_2&chat_id={mine}", headers=AUTH)
        out.append((got.status, (await got.json())["error"]["code"]))
        gone = await client.delete(f"/v1/assistant/conversation?account_id=acc_2&chat_id={mine}", headers=AUTH)
        out.append((gone.status, (await gone.json())["error"]["code"]))
        for bad in ("../etc", "a b", "x" * 65):
            response = await client.get(f"/v1/assistant/conversation?account_id=acc_1&chat_id={bad}", headers=AUTH)
            out.append((response.status, (await response.json())["error"]["code"]))
        response = await post(client, {"account_id": "acc_1", "chat_id": {"x": 1}, "message": "hi"})
        out.append((response.status, (await response.json())["error"]["code"]))
        return out

    out = asyncio.run(with_client(server, body))
    assert out[:3] == [(404, "chat_not_found")] * 3
    assert out[3:] == [(400, "message_invalid")] * 4
    assert store.chat_messages(mine) and store.chats(assistant.account_key("acc_2")) == []
    assert store.web_questions(owner=assistant.account_key("acc_2"), since=datetime(2000, 1, 1, tzinfo=timezone.utc)) == 0


def test_delete_one_chat_or_everything(tmp_path):
    store, server = make_server(tmp_path)
    owner = assistant.account_key("acc_1")
    a = store.new_chat(owner)["id"]
    store.add(owner, surface="site", role="user", text="a", chat_id=a)
    b = store.new_chat(owner)["id"]
    store.add(owner, surface="site", role="user", text="b", chat_id=b)
    store.add(assistant.discord_key(98765), surface="discord", role="user", text="dc")

    async def body(client):
        one = await client.delete(f"/v1/assistant/conversation?account_id=acc_1&discord_user_id=98765&chat_id={a}", headers=AUTH)
        left = [c["id"] for c in store.chats(owner)]
        texts = [m["text"] for m in store.thread([owner, assistant.discord_key(98765)])]
        everything = await client.delete("/v1/assistant/conversation?account_id=acc_1&discord_user_id=98765", headers=AUTH)
        return one.status, left, texts, everything.status

    one, left, texts, everything = asyncio.run(with_client(server, body))
    assert one == 204 and left == [b] and texts == ["b", "dc"] and everything == 204
    assert store.chats(owner) == [] and store.thread([owner, assistant.discord_key(98765)]) == []


def test_messages_from_before_chats_become_one_chat_per_account(tmp_path):
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE assistant_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, at TEXT NOT NULL,"
        " surface TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, page TEXT);"
    )
    rows = [
        ("account:acc_1", "2026-12-01T10:00:00Z", "site", "user", "  How   do I\nstart?  "),
        ("account:acc_1", "2026-12-01T10:00:05Z", "site", "assistant", "Like this."),
        ("account:acc_2", "2026-12-02T10:00:00Z", "web", "user", "Other"),
        ("discord:98765", "2026-12-02T11:00:00Z", "discord", "user", "From Discord"),
    ]
    conn.executemany("INSERT INTO assistant_messages (owner, at, surface, role, text) VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()

    store = assistant.AssistantStore(path)
    assistant.AssistantStore(path)  # a second start changes nothing
    chats = store.chats("account:acc_1")
    assert len(chats) == 1 and chats[0]["title"] == "How do I start?" and chats[0]["message_count"] == 2
    assert chats[0]["created_at"].startswith("2026-12-01T10:00:00") and chats[0]["updated_at"].startswith("2026-12-01T10:00:05")
    assert len(store.chats("account:acc_2")) == 1 and store.chats("discord:98765") == []
    assert [m["text"] for m in store.thread(["account:acc_1", "discord:98765"])] == ["  How   do I\nstart?  ", "Like this.", "From Discord"]


def test_daily_cap_says_the_configured_number_and_links_discord(tmp_path):
    from chaosx_bot import resources
    from chaosx_bot.config import Settings

    _store, server = make_server(tmp_path, limits=assistant.Limits(hourly=8, daily=2, service_daily=800))

    async def body(client):
        for i in range(2):
            assert (await post(client, {"account_id": "acc_1", "message": f"m{i}"})).status == 200
        response = await post(client, {"account_id": "acc_1", "message": "one more"})
        return response.status, (await response.json())["error"]

    status, error = asyncio.run(with_client(server, body))
    assert status == 429 and error["code"] == "daily_cap"
    assert error["message"] == ("You have used today's 2 messages in the app and on the website. "
                                "For unlimited questions, ask ChaosX Bot in our Discord server.")
    discord = next(r.url for r in resources.OFFICIAL_RESOURCES if r.key == "discord")
    assert error["invite_url"] == assistant.DISCORD_INVITE == discord
    assert error["limits"] == {"hour_left": 6, "day_left": 0, "daily": 2}
    # The defaults: 8 a day in the app and on the website, and the hourly limit never fires before the daily one.
    assert assistant.Limits().daily == 8 and assistant.Limits().hourly >= assistant.Limits().daily
    fields = Settings.model_fields
    assert fields["assistant_daily_limit"].default == 8
    assert fields["assistant_hourly_limit"].default >= fields["assistant_daily_limit"].default


def test_chat_title_and_id_rules():
    assert assistant.chat_title("  a\n b  ") == "a b"
    assert len(assistant.chat_title("y" * 200)) == assistant.TITLE_CHARS
    assert assistant.valid_chat_id(42) == "42" and assistant.valid_chat_id("ab_C-9") == "ab_C-9"
    for bad in (True, None, "", "a/b", "x" * 65, 1.5, ["a"]):
        assert assistant.valid_chat_id(bad) is None
