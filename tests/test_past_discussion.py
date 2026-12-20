"""ChaosX recalls what was said before from the public archive (replaced the approve-a-Q&A playbook drafts)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from chaosx_bot.server_intel import past_discussion_block

OWNER = 789
BOT = 555


def _db(tmp_path):
    db = tmp_path / "a.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE message_archive (id INTEGER PRIMARY KEY, message_id INTEGER, channel_id INTEGER, author_id INTEGER,"
        " author_name TEXT, content TEXT, created_at TEXT, visibility TEXT DEFAULT 'public')"
    )
    now = datetime.now(timezone.utc)

    def add(mid, author, name, content, *, hours_ago=48, visibility="public"):
        when = (now - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at, visibility)"
            " VALUES (?, 1, ?, ?, ?, ?, ?)",
            (mid, author, name, content, when, visibility),
        )

    add(1, 42, "member", "Should I use Bypass Group Nodes in the Restore Details section of the workflow?")
    add(2, OWNER, "Hoops", "No, just disable the group nodes in Restore Details. No need to bypass anything.", hours_ago=47)
    add(3, BOT, "ChaosX", "Bypass group nodes restore details answer from the bot itself")
    add(4, 43, "other", "secret bypass group nodes restore details talk", visibility="private")
    add(5, 44, "fresh", "bypass group nodes in restore details, asked a minute ago", hours_ago=0)
    add(6, 45, "chatter", "what a nice day")
    conn.commit()
    conn.close()
    return db


def test_recalls_matching_public_messages_with_the_owner_first(tmp_path):
    block = past_discussion_block(
        _db(tmp_path), "do I bypass the group nodes in restore details?", exclude_author_ids=(BOT,), owner_id=OWNER
    )
    lines = block.splitlines()
    assert lines[0].startswith("Said earlier in the server")
    assert "Hoops McCann: No, just disable" in lines[1]  # owner first on equal relevance
    assert "member: Should I use Bypass" in block
    assert "from the bot itself" not in block  # the bot's own answers are not memory
    assert "secret" not in block  # private messages never reach a public answer
    assert "a minute ago" not in block  # the live channel context already has fresh lines
    assert "nice day" not in block
    assert "never quote it back word for word" in block


def test_the_answer_that_followed_is_recalled_even_without_the_question_words(tmp_path):
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    base = datetime.now(timezone.utc) - timedelta(days=4)

    def add(mid, author, name, content, minutes):
        conn.execute(
            "INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at, visibility)"
            " VALUES (?, 7, ?, ?, ?, ?, 'public')",
            (mid, author, name, content, (base + timedelta(minutes=minutes)).isoformat(timespec="seconds")),
        )

    add(20, 50, "asker", "If I get banned from Claude, what alternative should I pick?", 0)
    add(21, BOT, "ChaosX", "bot reply that must not show", 1)
    add(22, OWNER, "Hoops", "Alt acc? If not, then Gemini I guess. ChatGPT if you also care about imagegen", 3)
    add(23, 51, "late", "way later and unrelated", 90)
    conn.commit()
    conn.close()
    block = past_discussion_block(db, "banned from claude, which alternative should I pick", exclude_author_ids=(BOT,), owner_id=OWNER)
    assert "asker: If I get banned from Claude" in block
    assert "  ↳ " in block and "Hoops McCann: Alt acc? If not, then Gemini" in block
    assert "bot reply" not in block and "way later" not in block


def test_nothing_relevant_means_no_block(tmp_path):
    assert past_discussion_block(_db(tmp_path), "how do I install the music pack?", owner_id=OWNER) == ""
    assert past_discussion_block(tmp_path / "missing.db", "bypass group nodes", owner_id=OWNER) == ""


def test_lines_are_trimmed_and_mentions_never_ping(tmp_path):
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at, visibility)"
        " VALUES (9, 1, 46, 'long', ?, ?, 'public')",
        ("<@123> bypass group nodes restore details " + "x" * 600, old),
    )
    conn.commit()
    conn.close()
    block = past_discussion_block(db, "bypass group nodes restore details", owner_id=OWNER, max_chars_each=120)
    long_line = next(line for line in block.splitlines() if "long:" in line)
    assert "<@123>" not in long_line and "@member" in long_line
    assert long_line.endswith("…") and len(long_line) < 160


def test_one_member_repeating_a_claim_fills_one_recall_slot_only(tmp_path):
    """A single member saying the same thing over and over must not become "what the server said" for everyone."""
    db = tmp_path / "spam.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE message_archive (id INTEGER PRIMARY KEY, message_id INTEGER, channel_id INTEGER, author_id INTEGER,"
        " author_name TEXT, content TEXT, created_at TEXT, visibility TEXT DEFAULT 'public')"
    )
    base = datetime.now(timezone.utc) - timedelta(days=3)
    rows = [(100 + i, 77, "loud", f"the chaos meter resets every single day, trust me ({i})") for i in range(5)]
    rows.append((200, 78, "quiet", "the chaos meter does not reset daily, it decays slowly"))
    rows.append((300, OWNER, "Hoops", "chaos meter decays, it never resets every day"))
    rows.append((301, OWNER, "Hoops", "again: the chaos meter never resets every day, it decays"))
    for offset, (mid, author, name, content) in enumerate(rows):
        conn.execute(
            "INSERT INTO message_archive (message_id, channel_id, author_id, author_name, content, created_at)"
            " VALUES (?, 1, ?, ?, ?, ?)",
            (mid, author, name, content, (base + timedelta(hours=offset * 5)).isoformat(timespec="seconds")),
        )
    conn.commit()
    conn.close()
    block = past_discussion_block(db, "does the chaos meter reset every day?", owner_id=OWNER, reply_window_minutes=0)
    hit_lines = [line for line in block.splitlines() if line.startswith("- ")]
    assert sum("loud:" in line for line in hit_lines) == 1
    assert any("quiet:" in line for line in hit_lines)
    # The owner's own words are not capped.
    assert sum("Hoops McCann:" in line for line in hit_lines) == 2
