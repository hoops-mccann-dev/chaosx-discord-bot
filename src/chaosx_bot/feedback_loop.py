"""The feedback and learning loop: written feedback, owner-taught answers, gap reports, issue follow-up.

Three things feed back into the bot (Hoops, 2026-11-29: "improve the bot" should start from what people
actually told it):

* **Written feedback.** A reply to a ChaosX answer saying "that's wrong, X is actually Y", "ChaosX you should
  ...", or the owner saying "don't do that" used to live only in the conversation logs. ``detect_feedback``
  spots it with cheap regex heuristics (an optional small model check settles the ambiguous ones) and
  ``record_written_feedback`` stores it in ``bot_feedback``. Nothing is ever said publicly about it.
* **Weekly gaps.** ``collect_gaps`` + ``gaps_post_text`` summarise 👎 answers, repeated or unanswered
  help-center questions, written corrections, and which README probably lacks the answer.
* **Closing the loop on issues.** Every GitHub issue filed from Discord is kept in ``discord_issues``; a
  routine checks their state and DMs the reporter once when one is closed as completed.

Pure SQLite and plain functions, so the logic is testable without Discord; the bot layer stays thin.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from . import help_center, projects

# Help-center style channels whose questions feed the gaps report (help center + #issues).
DEFAULT_HELP_CHANNEL_IDS: tuple[int, ...] = (1576569379028598914, 1490285093955309850)
FEEDBACK_KINDS = ("correction", "complaint", "praise", "request")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id TEXT NOT NULL,
    channel_id TEXT,
    message_id TEXT,
    parent_bot_message_id TEXT,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    bot_answer_excerpt TEXT NOT NULL DEFAULT '',
    from_owner INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'live',
    reviewed INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_feedback_message
    ON bot_feedback(message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_bot_feedback_created ON bot_feedback(created_at);

CREATE TABLE IF NOT EXISTS discord_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    project_key TEXT NOT NULL DEFAULT '',
    reporter_id TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    state TEXT NOT NULL DEFAULT 'open',
    state_reason TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT '',
    notify_status TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_discord_issues_repo_number ON discord_issues(repo, number);
CREATE TABLE IF NOT EXISTS discord_issue_followers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    reporter_id TEXT NOT NULL,
    channel_id TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT '',
    UNIQUE(repo, number, reporter_id)
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime | None = None) -> str:
    return (moment or _now()).astimezone(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(SCHEMA)
    return conn


def ensure_schema(db_path: str | Path) -> None:
    conn = connect(db_path)
    conn.close()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _one_line(text: str, limit: int) -> str:
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------------------------------------------
# (A) Written feedback detection
# ---------------------------------------------------------------------------------------------------------------

_I = re.I
_CORRECTION_STRONG = [
    re.compile(
        r"\b(?:that'?s|thats|that is|this is|it'?s|its|you'?re|you are|ur|this answer is|your answer is)\s+"
        r"(?:(?:just|completely|totally|absolutely|simply|clearly|still|so|very|dead|kinda|kind of|partly|also)\s+)?"
        r"(?:wrong|incorrect|not (?:true|right|correct|accurate)|outdated|false|inaccurate|out of date)\b",
        _I,
    ),
    re.compile(r"\b(?:wrong|incorrect|outdated) (?:answer|info(?:rmation)?|link|command|channel|version|name|number|steps?)\b", _I),
    re.compile(r"\byou (?:got|have|had) (?:it|that|this|the \w+) (?:wrong|backwards|mixed up)\b", _I),
    re.compile(r"\b(?:it|that|this|the \w+) (?:is|are|was) actually\b", _I),
    re.compile(r"\bit'?s actually\b", _I),
    re.compile(r"\bthe (?:correct|right|actual|real) (?:answer|way|one|command|link|name|channel|version|steps?) (?:is|are)\b", _I),
    re.compile(r"\b(?:does ?n[o']t|doesnt) work (?:like that|that way)\b", _I),
    re.compile(r"\byou(?:'re| are) (?:mixing|confusing)\b", _I),
    re.compile(r"\b(?:no longer|not anymore|isn'?t (?:true|the case) anymore)\b", _I),
]
_CORRECTION_WEAK = [
    re.compile(r"^\s*(?:no|nope|nah|wrong)\b[,.!\s]", _I),
    re.compile(r"\bactually\b", _I),
    re.compile(r"\bwrong\b", _I),
    re.compile(r"\b(?:there is no|there'?s no|doesn'?t exist|does not exist|isn'?t a thing)\b", _I),
    re.compile(r"\bnot (?:true|correct|accurate|right)\b", _I),
]
_COMPLAINT = [
    re.compile(r"\b(?:useless|unhelpful|not (?:very )?helpful|does ?n[o']t help|did ?n[o']t help|didnt help|no help)\b", _I),
    re.compile(r"\b(?:you )?did ?n[o']t (?:answer|read|understand|listen)\b", _I),
    re.compile(r"\bnot what i (?:asked|meant|said)\b", _I),
    re.compile(r"\b(?:you )?misunderst(?:ood|and)\b", _I),
    re.compile(r"\bhallucinat\w*\b|\bmade (?:that|it|this) up\b|\bmaking (?:things|stuff|it) up\b", _I),
    re.compile(r"\b(?:way |too |so )(?:long|verbose|wordy)\b|\btl;?dr\b", _I),
    re.compile(r"\b(?:stop spamming|spamming|annoying|irrelevant|makes no sense|nonsense)\b", _I),
    re.compile(r"\b(?:bad|terrible|awful|garbage|trash|worst|dumb|stupid) (?:answer|reply|response|bot|advice)\b", _I),
    re.compile(r"\byou(?:'re| are) (?:useless|broken|dumb|stupid|wrong again)\b", _I),
    re.compile(r"\b(?:you ignored|you keep|you always|i already (?:said|told|asked)|read the question)\b", _I),
    re.compile(r"\bwhy (?:did|do|would) you\b", _I),
]
_PRAISE = [
    re.compile(r"\b(?:good|great|nice|smart|best) (?:bot|answer|job|one|reply|explanation)\b", _I),
    re.compile(r"\bwell done\b|\bspot on\b|\bnailed it\b", _I),
    re.compile(r"\b(?:that|this|it|you) (?:helped|worked|fixed it|solved it)\b", _I),
    re.compile(r"\b(?:very|really|super|so) (?:helpful|useful)\b", _I),
    re.compile(r"\byou(?:'re| are) (?:right|correct|the best|a legend|awesome|amazing)\b", _I),
    re.compile(r"\b(?:exactly|perfect) what i (?:needed|wanted|was looking for)\b", _I),
    re.compile(r"\blove (?:it|this|that|you)\b", _I),
]
_REQUEST = [
    re.compile(r"\byou (?:should(?:n'?t| not)?|need to|must|ought to)\b", _I),
    re.compile(r"\b(?:next time|from now on|in (?:the )?future|going forward)\b", _I),
    re.compile(r"\b(?:please )?(?:don'?t|do not|stop|never|quit) (?:do(?:ing)?|say(?:ing)?|us(?:e|ing)|post(?:ing)?|"
               r"ping(?:ing)?|mention(?:ing)?|repl(?:y|ying)|answer(?:ing)?|add(?:ing)?|send(?:ing)?|link(?:ing)?|"
               r"suggest(?:ing)?|recommend(?:ing)?|call(?:ing)?|that|this)\b", _I),
    re.compile(r"\balways (?:say|use|answer|reply|post|mention|include|link|ask|check)\b", _I),
    re.compile(r"\bit would be (?:nice|better|cool|great|good|helpful) if you\b|\bi wish you\b", _I),
    re.compile(r"\b(?:feature request|you could also|could you also|can you also|can you start|can you stop)\b", _I),
]
_QUESTION_ONLY = re.compile(r"^\s*(?:what|how|why|where|which|who|when|can|could|does|do|is|are|should i)\b", _I)


@dataclass
class Detection:
    kind: str
    confidence: float
    ambiguous: bool
    reason: str = ""


def _hits(patterns: list[re.Pattern[str]], text: str) -> list[str]:
    out: list[str] = []
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            out.append(match.group(0).strip())
    return out


def detect_feedback(text: str, *, addressed: bool = True, is_owner: bool = False) -> Detection | None:
    """Is this message (addressed to the bot) feedback about the bot? Cheap heuristics only.

    Returns None for "not feedback". ``ambiguous`` marks the cases a small model check should settle; callers
    without a model drop them. Only messages already addressed to the bot (reply / mention / name) should be
    passed in — the patterns are too generic for arbitrary chat.
    """
    raw = (text or "").strip()
    if not addressed or not raw:
        return None
    clean = re.sub(r"<@!?\d+>", " ", raw)
    clean = re.sub(r"https?://\S+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) < 4:
        return None
    if help_center._ACK_RE.match(clean) or help_center._LAUGH_RE.match(clean):
        return None
    correction = _hits(_CORRECTION_STRONG, clean)
    complaint = _hits(_COMPLAINT, clean)
    praise = _hits(_PRAISE, clean)
    request = _hits(_REQUEST, clean)
    weak = _hits(_CORRECTION_WEAK, clean)
    is_question = clean.endswith("?") or bool(_QUESTION_ONLY.match(clean))
    long_text = len(clean) > 280

    scored: list[tuple[str, list[str]]] = [
        ("correction", correction),
        ("complaint", complaint),
        ("request", request),
        ("praise", praise),
    ]
    strong = [(kind, hits) for kind, hits in scored if hits]
    if strong:
        # Precedence: a correction carries the most information, then a complaint, then a request, then praise.
        kind, hits = strong[0]
        ambiguous = False
        confidence = 0.85
        if kind == "praise" and (correction or complaint):
            ambiguous = True
        if is_question and kind in {"correction", "request"}:
            # "is that wrong?", "should you not mention X?" — a question about it, maybe not a verdict.
            ambiguous = True
            confidence = 0.55
        if long_text and kind == "request" and not is_owner:
            ambiguous = True  # a long message with "you should" is usually a task, not feedback
            confidence = 0.5
        if long_text and kind == "request" and is_owner:
            ambiguous = True  # the owner's admin asks are long task descriptions with "don't" in them
            confidence = 0.5
        if kind == "complaint" and all(h.lower().startswith("why") for h in hits):
            ambiguous = True  # "why did you ..." is often a genuine question
            confidence = 0.55
        return Detection(kind=kind, confidence=confidence, ambiguous=ambiguous, reason=", ".join(hits)[:200])
    if weak and not long_text:
        return Detection(kind="correction", confidence=0.4, ambiguous=True, reason=", ".join(weak)[:200])
    return None


MODEL_CHECK_SYSTEM = (
    "You classify one Discord message sent to ChaosX, a community help bot. Decide whether it is FEEDBACK about the "
    "bot's previous answer or behaviour (a correction, a complaint, praise, or a request for how the bot should "
    "behave). A new question, a follow-up question, a task for the bot, or chat is NOT feedback. Reply with one "
    "JSON object and nothing else."
)


def model_check_prompt(text: str, *, bot_answer: str = "") -> str:
    return (
        f"Bot's previous answer (may be empty):\n{_one_line(bot_answer, 900) or '(unknown)'}\n\n"
        f"Message to the bot:\n{_one_line(text, 900)}\n\n"
        'Reply exactly: {"feedback": true|false, "kind": "correction"|"complaint"|"praise"|"request"}'
    )


def parse_model_check(text: str) -> tuple[bool, str]:
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return False, ""
    try:
        data = json.loads(match.group(0))
    except (ValueError, TypeError):
        return False, ""
    if not isinstance(data, dict) or not data.get("feedback"):
        return False, ""
    kind = str(data.get("kind") or "").strip().lower()
    return (True, kind) if kind in FEEDBACK_KINDS else (False, "")


def record_written_feedback(
    db_path: str | Path,
    *,
    user_id: int | str,
    kind: str,
    text: str,
    channel_id: int | str | None = None,
    message_id: int | str | None = None,
    parent_bot_message_id: int | str | None = None,
    bot_answer_excerpt: str = "",
    from_owner: bool = False,
    confidence: float = 0.0,
    source: str = "live",
    created_at: str | None = None,
) -> int:
    """Store one piece of written feedback; a message is stored once (returns 0 when it already was)."""
    if kind not in FEEDBACK_KINDS:
        raise ValueError(f"unknown feedback kind {kind!r}")
    conn = connect(db_path)
    try:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO bot_feedback
                (created_at, user_id, channel_id, message_id, parent_bot_message_id, kind, text,
                 bot_answer_excerpt, from_owner, confidence, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                created_at or _iso(),
                str(user_id),
                str(channel_id) if channel_id else None,
                str(message_id) if message_id else None,
                str(parent_bot_message_id) if parent_bot_message_id else None,
                kind,
                str(text or "")[:2000],
                str(bot_answer_excerpt or "")[:600],
                1 if from_owner else 0,
                float(confidence),
                source,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid or 0) if cursor.rowcount else 0
    finally:
        conn.close()


def written_feedback(
    conn: sqlite3.Connection, *, since_iso: str = "", unreviewed_only: bool = True, limit: int = 200
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "bot_feedback"):
        return []
    where = ["created_at >= ?"]
    params: list[Any] = [since_iso or ""]
    if unreviewed_only:
        where.append("reviewed = 0")
    rows = conn.execute(
        f"""
        SELECT id, created_at, user_id, channel_id, message_id, parent_bot_message_id, kind, text,
               bot_answer_excerpt, from_owner, confidence, source
        FROM bot_feedback WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    keys = ("id", "created_at", "user_id", "channel_id", "message_id", "parent_bot_message_id", "kind", "text",
            "bot_answer_excerpt", "from_owner", "confidence", "source")
    return [dict(zip(keys, row)) for row in rows]


# ---------------------------------------------------------------------------------------------------------------
# Backfill over the stored conversation history
# ---------------------------------------------------------------------------------------------------------------

_BOT_NAME_RE = re.compile(r"\b(?:chaosx|chaos\s*x|chaos\s*bot)\b", re.I)


@dataclass
class BackfillCandidate:
    user_id: int
    channel_id: int
    message_id: int
    text: str
    created_at: str
    parent_bot_message_id: int | None = None
    bot_answer_excerpt: str = ""
    origin: str = ""  # reply_chain | mention | follows_bot
    detection: Detection | None = None


def primary_bot_id(conn: sqlite3.Connection) -> int | None:
    """ChaosX's own user id, read from the archive rows of the answers it stored."""
    if not (_table_exists(conn, "message_archive") and _table_exists(conn, "message_ask_memory")):
        return None
    row = conn.execute(
        """
        SELECT a.author_id, COUNT(*) FROM message_archive a
        JOIN message_ask_memory m ON m.bot_message_id = a.message_id
        GROUP BY a.author_id ORDER BY COUNT(*) DESC LIMIT 1
        """
    ).fetchone()
    return int(row[0]) if row else None


def backfill_candidates(
    conn: sqlite3.Connection,
    *,
    owner_id: int,
    bot_id: int | None = None,
    follow_seconds: int = 180,
) -> list[BackfillCandidate]:
    """Messages in the stored history that were addressed to the bot, each run through ``detect_feedback``.

    Three ways a stored message counts as addressed: it is a reply in a ChaosX answer chain
    (``message_ask_memory.parent_bot_message_id``), it mentions or names the bot, or it came right after a ChaosX
    message in the same channel (only strong, non-ambiguous detections count for that last kind).
    """
    bot_id = bot_id or primary_bot_id(conn)
    bot_ids: set[int] = set()
    if _table_exists(conn, "users"):
        bot_ids = {int(r[0]) for r in conn.execute("SELECT user_id FROM users WHERE is_bot = 1")}
    if bot_id:
        bot_ids.add(int(bot_id))
    out: dict[int, BackfillCandidate] = {}

    answers: dict[int, str] = {}
    if _table_exists(conn, "message_ask_memory"):
        for bot_message_id, output in conn.execute("SELECT bot_message_id, output_excerpt FROM message_ask_memory"):
            answers[int(bot_message_id)] = str(output or "")
        for actor_id, channel_id, source_id, parent_id, request, created_at in conn.execute(
            """
            SELECT actor_id, channel_id, source_message_id, parent_bot_message_id, request, created_at
            FROM message_ask_memory WHERE parent_bot_message_id IS NOT NULL AND source_message_id IS NOT NULL
            """
        ):
            if int(actor_id) in bot_ids:
                continue
            out[int(source_id)] = BackfillCandidate(
                user_id=int(actor_id),
                channel_id=int(channel_id or 0),
                message_id=int(source_id),
                text=str(request or ""),
                created_at=str(created_at),
                parent_bot_message_id=int(parent_id),
                bot_answer_excerpt=answers.get(int(parent_id), ""),
                origin="reply_chain",
            )

    rows: list[tuple[int, int, int, str, str]] = []
    seen_ids: set[int] = set()
    for table in ("message_archive", "conversation_messages"):
        if not _table_exists(conn, table):
            continue
        for message_id, channel_id, author_id, content, created_at in conn.execute(
            f"SELECT message_id, channel_id, author_id, content, created_at FROM {table} ORDER BY channel_id, created_at"
        ):
            mid = int(message_id or 0)
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)
            rows.append((mid, int(channel_id), int(author_id), str(content or ""), str(created_at)))
    rows.sort(key=lambda r: (r[1], r[4]))
    last_bot: dict[int, tuple[int, str, datetime | None]] = {}
    mention_re = re.compile(rf"<@!?{int(bot_id)}>") if bot_id else None
    any_mention_re = re.compile(r"<@!?(\d+)>")
    for mid, channel_id, author_id, content, created_at in rows:
        when = _parse_when(created_at)
        if author_id in bot_ids:
            last_bot[channel_id] = (mid, content, when)
            continue
        if not mid or mid in out:
            continue
        mentioned = bool(mention_re and mention_re.search(content)) or bool(_BOT_NAME_RE.search(content))
        mentions_other = any(int(uid) not in bot_ids for uid in any_mention_re.findall(content))
        if mentions_other and not mentioned:
            continue  # aimed at another member
        origin = "mention" if mentioned else ""
        parent: tuple[int, str, datetime | None] | None = None
        prev = last_bot.get(channel_id)
        if prev and when and prev[2] and 0 <= (when - prev[2]).total_seconds() <= follow_seconds:
            parent = prev
            if not origin:
                origin = "follows_bot"
        if not origin:
            continue
        out[mid] = BackfillCandidate(
            user_id=author_id,
            channel_id=channel_id,
            message_id=mid,
            text=content,
            created_at=created_at,
            parent_bot_message_id=parent[0] if parent else None,
            bot_answer_excerpt=(answers.get(parent[0]) or parent[1]) if parent else "",
            origin=origin,
        )
    candidates = sorted(out.values(), key=lambda c: c.created_at)
    for candidate in candidates:
        detection = detect_feedback(candidate.text, addressed=True, is_owner=candidate.user_id == owner_id)
        if detection and candidate.origin == "follows_bot" and (
            detection.ambiguous or detection.kind not in {"correction", "complaint"}
        ):
            # Weak evidence of address: only a clear correction or complaint counts (a "you should ..." right
            # after the bot is usually advice to another member).
            detection = None
        candidate.detection = detection
    return candidates


def backfill_counts(candidates: Iterable[BackfillCandidate], *, owner_id: int) -> dict[str, Any]:
    counts: dict[str, Any] = {
        "candidates": 0,
        "by_origin": {},
        "feedback": 0,
        "ambiguous": 0,
        "by_kind": {},
        "owner": 0,
    }
    for candidate in candidates:
        counts["candidates"] += 1
        counts["by_origin"][candidate.origin] = counts["by_origin"].get(candidate.origin, 0) + 1
        detection = candidate.detection
        if detection is None:
            continue
        if detection.ambiguous:
            counts["ambiguous"] += 1
            continue
        counts["feedback"] += 1
        counts["by_kind"][detection.kind] = counts["by_kind"].get(detection.kind, 0) + 1
        if candidate.user_id == owner_id:
            counts["owner"] += 1
    return counts


def write_backfill(db_path: str | Path, candidates: Iterable[BackfillCandidate], *, owner_id: int) -> int:
    """Store the strong (non-ambiguous) detections through the normal storage call."""
    stored = 0
    for candidate in candidates:
        detection = candidate.detection
        if detection is None or detection.ambiguous:
            continue
        if record_written_feedback(
            db_path,
            user_id=candidate.user_id,
            kind=detection.kind,
            text=candidate.text,
            channel_id=candidate.channel_id,
            message_id=candidate.message_id,
            parent_bot_message_id=candidate.parent_bot_message_id,
            bot_answer_excerpt=candidate.bot_answer_excerpt,
            from_owner=candidate.user_id == owner_id,
            confidence=detection.confidence,
            source="backfill",
            created_at=candidate.created_at,
        ):
            stored += 1
    return stored


def _parse_when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------------------------------------------
# (C) Question detection (used by the gaps report)
# ---------------------------------------------------------------------------------------------------------------


def looks_like_question(text: str, *, has_attachments: bool = False) -> bool:
    clean = (text or "").strip()
    if not clean and not has_attachments:
        return False
    if help_center._ACK_RE.match(clean) or help_center._LAUGH_RE.match(clean):
        return False
    return help_center.classify(clean, has_attachments=has_attachments, in_followup=False) == "help"


# ---------------------------------------------------------------------------------------------------------------
# (E) Issues filed from Discord
# ---------------------------------------------------------------------------------------------------------------

_ISSUE_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")


def parse_issue_url(text: str) -> tuple[str, int, str] | None:
    match = _ISSUE_URL_RE.search(text or "")
    if not match:
        return None
    return match.group(1), int(match.group(2)), match.group(0)


def display_title(title: str) -> str:
    """The member's title without the "[Bug] " prefix the bot adds for GitHub."""
    return re.sub(r"^\s*\[[A-Za-z ]{2,20}\]\s*", "", title or "").strip() or (title or "").strip()


def record_issue(
    db_path: str | Path,
    *,
    url_text: str,
    title: str,
    project_key: str,
    reporter_id: int | str,
    channel_id: int | str | None,
    source: str,
) -> int:
    """Remember an issue filed from Discord. ``url_text`` is what ``gh issue create`` printed."""
    parsed = parse_issue_url(url_text)
    if not parsed:
        return 0
    repo, number, url = parsed
    conn = connect(db_path)
    try:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO discord_issues
                (created_at, repo, number, url, title, project_key, reporter_id, channel_id, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_iso(), repo, number, url, title[:300], project_key, str(reporter_id), str(channel_id or ""),
             source if source in {"auto", "idea", "correction"} else "manual"),
        )
        conn.commit()
        return int(cursor.lastrowid or 0) if cursor.rowcount else 0
    finally:
        conn.close()


def follow_issue(db_path: str | Path, *, url_text: str, title: str, project_key: str, reporter_id: int | str,
        channel_id: int | str | None) -> bool:
    """A member who hit an already-tracked problem follows its issue and hears when it is fixed, like its reporter.
    The issue is tracked too when Discord did not file it. Returns True when the member was added."""
    parsed = parse_issue_url(url_text)
    if not parsed:
        return False
    repo, number, url = parsed
    record_issue(db_path, url_text=url, title=title, project_key=project_key, reporter_id="", channel_id=channel_id,
        source="auto")
    conn = connect(db_path)
    try:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO discord_issue_followers (created_at, repo, number, reporter_id, channel_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (_iso(), repo, number, str(reporter_id), str(channel_id or "")),
        )
        conn.commit()
        return bool(cursor.rowcount)
    finally:
        conn.close()


def issue_followers(db_path: str | Path, repo: str, number: int) -> list[tuple[int, str]]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, reporter_id FROM discord_issue_followers WHERE repo = ? AND number = ? AND notified_at = ''",
            (repo, int(number)),
        ).fetchall()
    finally:
        conn.close()
    return [(int(row[0]), str(row[1])) for row in rows]


def mark_follower_notified(db_path: str | Path, follower_id: int) -> None:
    conn = connect(db_path)
    try:
        conn.execute("UPDATE discord_issue_followers SET notified_at = ? WHERE id = ?", (_iso(), int(follower_id)))
        conn.commit()
    finally:
        conn.close()


_ISSUE_KEYS = ("id", "repo", "number", "url", "title", "project_key", "reporter_id", "channel_id", "source", "state",
               "state_reason", "checked_at", "notified_at")


def issues_to_check(db_path: str | Path, *, limit: int = 40, max_age_days: int = 365) -> list[dict[str, Any]]:
    """Issues whose reporter has not been told yet and that are not closed for good."""
    cutoff = _iso(_now() - timedelta(days=max_age_days))
    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT {', '.join(_ISSUE_KEYS)} FROM discord_issues
            WHERE notified_at = '' AND state != 'closed' AND created_at >= ?
            ORDER BY checked_at ASC, id ASC LIMIT ?
            """,
            (cutoff, int(limit)),
        ).fetchall()
    finally:
        conn.close()
    return [dict(zip(_ISSUE_KEYS, row)) for row in rows]


def update_issue_state(db_path: str | Path, issue_id: int, *, state: str, state_reason: str, closed_at: str = "") -> None:
    conn = connect(db_path)
    try:
        conn.execute(
            "UPDATE discord_issues SET state = ?, state_reason = ?, closed_at = ?, checked_at = ? WHERE id = ?",
            (state, state_reason, closed_at, _iso(), int(issue_id)),
        )
        conn.commit()
    finally:
        conn.close()


def mark_issue_notified(db_path: str | Path, issue_id: int, *, status: str) -> None:
    conn = connect(db_path)
    try:
        conn.execute(
            "UPDATE discord_issues SET notified_at = ?, notify_status = ? WHERE id = ?",
            (_iso(), status, int(issue_id)),
        )
        conn.commit()
    finally:
        conn.close()


def fixed_dm_text(*, title: str, project_name: str, url: str) -> str:
    return (f'The problem you reported, "{display_title(title)}" for {project_name}, was closed as fixed: {url}. '
        "If it still happens with the newest version, say so in #help-center.")


def idea_done_dm_text(*, title: str, url: str) -> str:
    """For an accepted community idea (``idea_issues``): its author and voters follow the issue."""
    return (f'The event idea "{display_title(title)}" that you filed or voted for is done in Chaos Redux: {url}. '
        "It comes with the next release.")


def correction_done_dm_text(*, project_name: str, url: str) -> str:
    """For a member whose correction of ChaosX became a doc fix (``correction_fixes``)."""
    return (f"Thanks for correcting ChaosX. Your correction is now in the {project_name} docs: {url}. "
        "The bot answers from them after its next sync.")


def classify_issue_state(state: str, state_reason: str) -> str:
    """``fixed`` | ``closed`` (not as completed) | ``open``."""
    state = (state or "").upper()
    reason = (state_reason or "").upper()
    if state == "CLOSED":
        return "fixed" if reason == "COMPLETED" else "closed"
    return "open"


async def github_issue_state(repo: str, number: int, *, timeout_seconds: float = 25.0) -> dict[str, str] | None:
    """State of one issue through the same ``gh`` CLI auth the bot files issues with. None on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "issue", "view", str(int(number)), "--repo", repo, "--json", "state,stateReason,closedAt,title",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return None
    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except (TimeoutError, asyncio.TimeoutError):
        proc.kill()
        await proc.communicate()
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return {
        "state": str(data.get("state") or ""),
        "state_reason": str(data.get("stateReason") or ""),
        "closed_at": str(data.get("closedAt") or ""),
    }


@dataclass
class FollowupSummary:
    checked: int = 0
    fixed: int = 0
    dm_sent: int = 0
    dm_closed: int = 0
    closed_other: int = 0
    errors: int = 0
    notes: list[str] = field(default_factory=list)

    def detail(self) -> str:
        return (
            f"checked {self.checked}, fixed {self.fixed}, DMs sent {self.dm_sent}, DMs closed {self.dm_closed}, "
            f"closed (not completed) {self.closed_other}, lookup errors {self.errors}"
        )


async def run_issue_followup(
    db_path: str | Path,
    *,
    fetch_state: Callable[[str, int], Awaitable[dict[str, str] | None]] = github_issue_state,
    send_dm: Callable[[int, str], Awaitable[str]],
    limit: int = 40,
    on_fixed: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> FollowupSummary:
    """Check every tracked issue and DM the reporter once when it is closed as completed.

    ``send_dm(user_id, text)`` returns ``sent`` | ``closed`` (DMs off / user gone — recorded, never retried) |
    ``error`` (transient — retried next run). Nothing is ever posted in a channel.
    """
    summary = FollowupSummary()
    for issue in await asyncio.to_thread(issues_to_check, db_path, limit=limit):
        summary.checked += 1
        state = await fetch_state(str(issue["repo"]), int(issue["number"]))
        if state is None:
            summary.errors += 1
            continue
        verdict = classify_issue_state(state.get("state", ""), state.get("state_reason", ""))
        if verdict == "open":
            await asyncio.to_thread(update_issue_state, db_path, int(issue["id"]), state="open",
                                    state_reason=state.get("state_reason", ""))
            continue
        if verdict == "closed":
            summary.closed_other += 1
            await asyncio.to_thread(update_issue_state, db_path, int(issue["id"]), state="closed",
                                    state_reason=state.get("state_reason", ""), closed_at=state.get("closed_at", ""))
            continue
        summary.fixed += 1
        await asyncio.to_thread(update_issue_state, db_path, int(issue["id"]), state="fixed",
                                state_reason=state.get("state_reason", ""), closed_at=state.get("closed_at", ""))
        if on_fixed is not None:  # e.g. an accepted idea moves to shipped; its failure must not stop the DMs
            try:
                await on_fixed(issue)
            except Exception as exc:
                summary.notes.append(f"on_fixed failed for {issue['url']}: {type(exc).__name__}")
        project = projects.BY_KEY.get(str(issue.get("project_key") or ""))
        project_name = project.name if project else str(issue["repo"])
        if issue.get("source") == "idea":
            text = idea_done_dm_text(title=str(issue.get("title") or ""), url=str(issue["url"]))
        elif issue.get("source") == "correction":
            text = correction_done_dm_text(project_name=project_name, url=str(issue["url"]))
        else:
            text = fixed_dm_text(title=str(issue.get("title") or ""), project_name=project_name, url=str(issue["url"]))
        # Members who hit the same problem later follow the issue (follow_issue) and are told too, once each.
        for follower_id, follower in await asyncio.to_thread(issue_followers, db_path, str(issue["repo"]), int(issue["number"])):
            if follower.isdigit() and await send_dm(int(follower), text) in {"sent", "closed"}:
                summary.dm_sent += 1
                await asyncio.to_thread(mark_follower_notified, db_path, follower_id)
        reporter = int(str(issue.get("reporter_id") or "0") or 0)
        if not reporter:
            await asyncio.to_thread(mark_issue_notified, db_path, int(issue["id"]), status="no_reporter")
            continue
        outcome = await send_dm(reporter, text)
        if outcome == "sent":
            summary.dm_sent += 1
            await asyncio.to_thread(mark_issue_notified, db_path, int(issue["id"]), status="sent")
        elif outcome == "closed":
            summary.dm_closed += 1
            await asyncio.to_thread(mark_issue_notified, db_path, int(issue["id"]), status="dm_closed")
        else:
            summary.notes.append(f"DM to {reporter} failed; retrying next run")
    return summary


# ---------------------------------------------------------------------------------------------------------------
# Help-center questions: dislikes, repeats, unanswered, and which docs are missing the answer
# ---------------------------------------------------------------------------------------------------------------

_STOP = {
    "the", "and", "for", "with", "that", "this", "how", "what", "why", "when", "where", "who", "does", "can", "you",
    "your", "are", "was", "were", "not", "but", "from", "about", "into", "have", "has", "had", "will", "would",
    "could", "should", "there", "here", "they", "them", "their", "use", "get", "got", "any", "all", "just", "like",
    "its", "it's", "i'm", "im", "dont", "don't", "doesnt", "doesn't", "want", "need", "know", "help", "please",
    "anyone", "someone", "thanks", "hey", "hello", "still", "also", "then", "than", "some", "one", "out", "now",
    "chaosx", "bot", "work", "working", "try", "tried", "make", "way", "thing",
}


def question_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9][a-z0-9'+.-]{2,}", (text or "").lower())
    return {w.strip(".'") for w in words if w.strip(".'") not in _STOP}


def _similar(a: set[str], b: set[str], threshold: float = 0.5) -> bool:
    if not a or not b:
        return False
    overlap = len(a & b)
    return overlap >= 2 and overlap / len(a | b) >= threshold


def cluster_questions(items: list[dict[str, Any]], *, min_size: int = 2, min_users: int = 2) -> list[dict[str, Any]]:
    """Group near-identical questions. Each item has ``text`` and ``user_id``; returns the repeated groups."""
    groups: list[dict[str, Any]] = []
    for item in items:
        tokens = question_tokens(item["text"])
        if len(tokens) < 2:
            continue
        for group in groups:
            if _similar(tokens, group["tokens"]):
                group["items"].append(item)
                group["users"].add(str(item.get("user_id")))
                break
        else:
            groups.append({"tokens": tokens, "items": [item], "users": {str(item.get("user_id"))}})
    repeated = [
        {"text": g["items"][0]["text"], "count": len(g["items"]), "users": len(g["users"]), "items": g["items"]}
        for g in groups
        if len(g["items"]) >= min_size and len(g["users"]) >= min_users
    ]
    repeated.sort(key=lambda g: (-g["count"], -g["users"]))
    return repeated


_DOC_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mod-setup", ("agentic setup", "mod setup", "setup app", "installer", "install", "diagnostics", "repair", "update →", "provider")),
    ("live-tools", ("live tools", "live-tools", "debug mode", "launch hoi4", "error.log", "save file", "fire event")),
    ("agent-tools", ("agent tools", "agent-tools", "mcp", "focus tree render", "scripted gui", "validate", "map")),
    ("imagegen", ("imagegen", "image gen", "generate image", "icon generation")),
    ("comfyui-portraits", ("comfyui", "portrait", "lora", "checkpoint", "workflow json")),
    ("agentic-modding", ("skill", "skills", "codex", "claude", "opus", "sonnet", "gpt", "agentic", "model", "agents.md",
                         "ai tool", "the agent")),
    ("chaosx", ("chaosx", "the bot", "tier", "leaderboard", "/issue", "command")),
)


def doc_project_for(text: str) -> projects.Project:
    lowered = (text or "").lower()
    best_key, best_hits = projects.DEFAULT_KEY, 0
    for key, words in _DOC_KEYWORDS:
        hits = sum(1 for word in words if word in lowered)
        if hits > best_hits:
            best_key, best_hits = key, hits
    return projects.get(best_key)


def doc_hints(questions: Iterable[str], *, limit: int = 4) -> list[dict[str, Any]]:
    """Which project README most likely lacks each answer, grouped by project."""
    grouped: dict[str, dict[str, Any]] = {}
    for question in questions:
        if not question or not question.strip():
            continue
        project = doc_project_for(question)
        entry = grouped.setdefault(project.key, {"project": project, "count": 0, "examples": []})
        entry["count"] += 1
        if len(entry["examples"]) < 2:
            entry["examples"].append(_one_line(question, 80))
    ranked = sorted(grouped.values(), key=lambda e: -e["count"])
    return ranked[:limit]


def _bot_author_ids(conn: sqlite3.Connection) -> set[int]:
    ids: set[int] = set()
    if _table_exists(conn, "users"):
        ids |= {int(r[0]) for r in conn.execute("SELECT user_id FROM users WHERE is_bot = 1")}
    bot_id = primary_bot_id(conn)
    if bot_id:
        ids.add(bot_id)
    return ids


def downvoted_answers(conn: sqlite3.Connection, *, since_iso: str, unreviewed_only: bool = False) -> list[dict[str, Any]]:
    if not _table_exists(conn, "answer_feedback"):
        return []
    where = "rating = 'down' AND created_at >= ?" + (" AND reviewed = 0" if unreviewed_only else "")
    rows = conn.execute(
        f"SELECT id, message_id, user_id, question, answer, comment, created_at FROM answer_feedback WHERE {where} "
        "ORDER BY created_at DESC",
        (since_iso,),
    ).fetchall()
    channel_of: dict[str, int] = {}
    if rows and _table_exists(conn, "message_ask_memory"):
        ids = [str(r[1]) for r in rows if r[1]]
        for i in range(0, len(ids), 200):
            chunk = ids[i : i + 200]
            for bot_message_id, channel_id in conn.execute(
                f"SELECT CAST(bot_message_id AS TEXT), channel_id FROM message_ask_memory "
                f"WHERE CAST(bot_message_id AS TEXT) IN ({','.join('?' * len(chunk))})",
                chunk,
            ):
                channel_of[str(bot_message_id)] = int(channel_id or 0)
    keys = ("id", "message_id", "user_id", "question", "answer", "comment", "created_at")
    out = []
    for row in rows:
        item: dict[str, Any] = dict(zip(keys, row))
        item["channel_id"] = channel_of.get(str(item["message_id"]), 0)
        out.append(item)
    return out


def help_questions(
    conn: sqlite3.Connection, *, since_iso: str, channel_ids: Iterable[int], owner_id: int
) -> list[dict[str, Any]]:
    """Questions asked in the help channels: answered asks plus member lines in the archive."""
    ids = [int(c) for c in channel_ids]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    items: list[dict[str, Any]] = []
    if _table_exists(conn, "message_ask_memory"):
        for actor_id, channel_id, source_id, request, created_at, output in conn.execute(
            f"SELECT actor_id, channel_id, source_message_id, request, created_at, output_excerpt FROM message_ask_memory "
            f"WHERE channel_id IN ({marks}) AND created_at >= ? AND actor_id != ? ORDER BY created_at",
            (*ids, since_iso, owner_id),
        ):
            items.append({"user_id": int(actor_id), "channel_id": int(channel_id or 0), "message_id": source_id,
                          "text": str(request or ""), "created_at": str(created_at), "answered": True,
                          "answer": str(output or "")})
    return items


def unanswered_questions(
    conn: sqlite3.Connection,
    *,
    since_iso: str,
    channel_ids: Iterable[int],
    owner_id: int,
    reply_window_seconds: int = 15 * 60,
    owner_window_seconds: int = 3 * 3600,
) -> list[dict[str, Any]]:
    """Member questions in the help channels that neither the bot nor the owner followed up on."""
    ids = [int(c) for c in channel_ids]
    if not ids or not _table_exists(conn, "message_archive"):
        return []
    bots = _bot_author_ids(conn)
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT message_id, channel_id, author_id, author_name, content, created_at FROM message_archive "
        f"WHERE channel_id IN ({marks}) AND created_at >= ? ORDER BY channel_id, created_at",
        (*ids, since_iso),
    ).fetchall()
    by_channel: dict[int, list[tuple]] = {}
    seen_ids: set[int] = set()
    for row in rows:
        mid = int(row[0] or 0)
        if mid and mid in seen_ids:
            continue  # the archive can hold the same message twice
        seen_ids.add(mid)
        by_channel.setdefault(int(row[1]), []).append(row)
    out: list[dict[str, Any]] = []
    for channel_id, items in by_channel.items():
        for index, (mid, _cid, author_id, author_name, content, created_at) in enumerate(items):
            author_id = int(author_id)
            if author_id in bots or author_id == owner_id:
                continue
            text = str(content or "").strip()
            words_only = re.sub(r"https?://\S+|<a?:\w+:\d+>|<@!?\d+>", " ", text).strip()
            if len(words_only) < 15 or not looks_like_question(words_only):
                continue  # link-only posts, emoji and pings are not questions
            when = _parse_when(created_at)
            if when is None:
                continue
            followed = False
            owner_attributable = True
            for later in items[index + 1 :]:
                later_when = _parse_when(later[5])
                if later_when is None:
                    continue
                delta = (later_when - when).total_seconds()
                if delta > owner_window_seconds:
                    break
                later_author = int(later[2])
                if later_author in bots and delta <= reply_window_seconds:
                    followed = True
                    break
                if later_author == owner_id and owner_attributable:
                    followed = True
                    break
                if later_author not in bots and later_author not in {owner_id, author_id}:
                    # Another member asked next: an owner line after that answers them, not this question.
                    if looks_like_question(str(later[4] or "")):
                        owner_attributable = False
            if not followed:
                out.append({"user_id": author_id, "user_name": str(author_name or ""), "channel_id": channel_id,
                            "message_id": mid, "text": text, "created_at": str(created_at)})
    out.sort(key=lambda r: r["created_at"])
    return out


def open_knowledge_gaps(conn: sqlite3.Connection, *, limit: int = 8) -> list[tuple[str, int, str]]:
    if not _table_exists(conn, "knowledge_gaps"):
        return []
    return [
        (str(t), int(d), str(q))
        for t, d, q in conn.execute(
            "SELECT topic, dislikes, sample_question FROM knowledge_gaps WHERE status = 'open' "
            "ORDER BY dislikes DESC, updated_at DESC LIMIT ?",
            (limit,),
        )
    ]


def display_names(conn: sqlite3.Connection) -> dict[int, str]:
    if not _table_exists(conn, "users"):
        return {}
    return {int(uid): str(name) for uid, name in conn.execute("SELECT user_id, display_name FROM users") if name}


def collect_gaps(
    conn: sqlite3.Connection,
    *,
    since_iso: str,
    owner_id: int,
    help_channel_ids: Iterable[int] = DEFAULT_HELP_CHANNEL_IDS,
) -> dict[str, Any]:
    help_ids = [int(c) for c in help_channel_ids]
    downvoted = downvoted_answers(conn, since_iso=since_iso)
    asked = help_questions(conn, since_iso=since_iso, channel_ids=help_ids, owner_id=owner_id)
    unanswered = unanswered_questions(conn, since_iso=since_iso, channel_ids=help_ids, owner_id=owner_id)
    repeated = cluster_questions(asked + unanswered)
    corrections = [
        row for row in written_feedback(conn, since_iso=since_iso, unreviewed_only=False)
        if row["kind"] in {"correction", "complaint"}
    ]
    gap_questions = (
        [str(d.get("question") or "") for d in downvoted]
        + [str(g["text"]) for g in repeated]
        + [str(u["text"]) for u in unanswered]
        + [str(c.get("bot_answer_excerpt") or c.get("text") or "") for c in corrections if c["kind"] == "correction"]
    )
    return {
        "since": since_iso,
        "downvoted": downvoted,
        "repeated": repeated,
        "unanswered": unanswered,
        "corrections": corrections,
        "knowledge_gaps": open_knowledge_gaps(conn),
        "doc_hints": doc_hints(gap_questions),
        "names": display_names(conn),
    }


def gaps_has_news(facts: dict[str, Any]) -> bool:
    return any(facts.get(key) for key in ("downvoted", "repeated", "unanswered", "corrections"))


def gaps_post_text(facts: dict[str, Any], *, max_items: int = 4) -> str:
    """The weekly #moderator-only post. Empty string when the week brought nothing new (stay silent)."""
    if not gaps_has_news(facts):
        return ""
    names: dict[int, str] = facts.get("names") or {}

    def who(user_id: Any) -> str:
        try:
            return names.get(int(user_id), "a member")
        except (TypeError, ValueError):
            return "a member"

    since = _parse_when(facts.get("since"))
    label = f" since {since.strftime('%d %b')}" if since else ""
    lines = [f"**Help center gaps{label}**"]
    downvoted = facts.get("downvoted") or []
    if downvoted:
        lines.append(f"\n**👎 answers ({len(downvoted)})**")
        for item in downvoted[:max_items]:
            note = str(item.get("comment") or "").strip()
            note = "" if note in {"", "(rated by reaction)"} else f" — “{_one_line(note, 90)}”"
            lines.append(f"- {_one_line(str(item.get('question') or '(question not stored)'), 110)}{note}")
    repeated = facts.get("repeated") or []
    if repeated:
        lines.append(f"\n**Asked again and again ({len(repeated)})**")
        for group in repeated[:max_items]:
            lines.append(f"- {_one_line(group['text'], 110)} — ×{group['count']} by {group['users']} members")
    unanswered = facts.get("unanswered") or []
    if unanswered:
        lines.append(f"\n**Unanswered ({len(unanswered)})**")
        for item in unanswered[:max_items]:
            lines.append(f"- {who(item['user_id'])}: {_one_line(item['text'], 110)}")
    corrections = facts.get("corrections") or []
    if corrections:
        lines.append(f"\n**Written corrections ({len(corrections)})**")
        for item in corrections[:max_items]:
            lines.append(f"- {who(item['user_id'])} ({item['kind']}): {_one_line(item['text'], 120)}")
    hints = facts.get("doc_hints") or []
    if hints:
        lines.append("\n**Docs that likely lack it**")
        for hint in hints:
            project = hint["project"]
            example = f" (e.g. {hint['examples'][0]})" if hint["examples"] else ""
            lines.append(f"- {project.name} README — {hint['count']} question(s){example}")
    lines.append("\n-# Full detail: `scripts/feedback_report.py` on the host.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------------------
# (B) The maintainer report
# ---------------------------------------------------------------------------------------------------------------


def unreviewed_ratings(conn: sqlite3.Connection, *, since_iso: str) -> list[dict[str, Any]]:
    if not _table_exists(conn, "answer_feedback"):
        return []
    keys = ("id", "message_id", "user_id", "question", "answer", "rating", "comment", "created_at")
    return [
        dict(zip(keys, row))
        for row in conn.execute(
            f"SELECT {', '.join(keys)} FROM answer_feedback WHERE reviewed = 0 AND created_at >= ? ORDER BY created_at DESC",
            (since_iso,),
        )
    ]


def triage_decisions(conn: sqlite3.Connection, *, since_iso: str, limit: int = 30) -> list[dict[str, Any]]:
    if not _table_exists(conn, "audit_log"):
        return []
    rows = conn.execute(
        """
        SELECT created_at, actor_id, channel_id, command, summary FROM audit_log
        WHERE created_at >= ? AND (command LIKE 'auto issue%' OR command IN ('issue', 'issue duplicate'))
        ORDER BY created_at DESC LIMIT ?
        """,
        (since_iso, limit),
    ).fetchall()
    keys = ("created_at", "actor_id", "channel_id", "command", "summary")
    return [dict(zip(keys, row)) for row in rows]


def tracked_issues(conn: sqlite3.Connection, *, since_iso: str, limit: int = 30) -> list[dict[str, Any]]:
    if not _table_exists(conn, "discord_issues"):
        return []
    keys = ("created_at", "repo", "number", "url", "title", "source", "state", "state_reason", "notified_at", "notify_status")
    return [
        dict(zip(keys, row))
        for row in conn.execute(
            f"SELECT {', '.join(keys)} FROM discord_issues WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (since_iso, limit),
        )
    ]


def build_report(
    conn: sqlite3.Connection,
    *,
    since_iso: str,
    owner_id: int,
    help_channel_ids: Iterable[int] = DEFAULT_HELP_CHANNEL_IDS,
) -> tuple[str, dict[str, list[int]]]:
    """Markdown report for a maintainer agent, plus the row ids it covered (for --mark-reviewed)."""
    names = display_names(conn)

    def who(user_id: Any) -> str:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return str(user_id)
        if uid == owner_id:
            return "Hoops McCann (owner)"
        return f"{names.get(uid, 'member')} ({uid})"

    ratings = unreviewed_ratings(conn, since_iso=since_iso)
    written = written_feedback(conn, since_iso=since_iso, unreviewed_only=True)
    owner_rows = [row for row in written if int(row["from_owner"] or 0)]
    member_rows = [row for row in written if not int(row["from_owner"] or 0)]
    gaps = collect_gaps(conn, since_iso=since_iso, owner_id=owner_id, help_channel_ids=help_channel_ids)
    help_ids = {int(c) for c in help_channel_ids}
    triage = triage_decisions(conn, since_iso=since_iso)
    issues = tracked_issues(conn, since_iso=since_iso)

    out: list[str] = [f"# ChaosX feedback report (since {since_iso[:10]})", ""]
    out.append(
        f"Unreviewed ratings: {len(ratings)} · written feedback: {len(member_rows)} · owner instructions: "
        f"{len(owner_rows)} · help-center 👎: {sum(1 for d in gaps['downvoted'] if d['channel_id'] in help_ids)} · "
        f"repeated questions: {len(gaps['repeated'])} · unanswered: {len(gaps['unanswered'])}"
    )

    out += ["", "## Owner instructions (highest priority)"]
    if not owner_rows:
        out.append("_None unreviewed._")
    for row in owner_rows:
        out.append(f"- {row['created_at'][:16]} [{row['kind']}] {_one_line(row['text'], 400)}")
        if row["bot_answer_excerpt"]:
            out.append(f"  - replying to: {_one_line(row['bot_answer_excerpt'], 200)}")

    out += ["", "## Unreviewed 👍/👎"]
    if not ratings:
        out.append("_None unreviewed._")
    for row in ratings:
        mark = "👍" if row["rating"] == "up" else "👎"
        out.append(f"- {mark} {row['created_at'][:16]} by {who(row['user_id'])} — Q: {_one_line(row['question'] or '(not stored)', 200)}")
        comment = str(row.get("comment") or "").strip()
        if comment and comment != "(rated by reaction)":
            out.append(f"  - comment: {_one_line(comment, 300)}")
        if row["rating"] == "down" and row.get("answer"):
            out.append(f"  - answer: {_one_line(row['answer'], 300)}")

    out += ["", "## Written feedback from members"]
    if not member_rows:
        out.append("_None unreviewed._")
    for kind in FEEDBACK_KINDS:
        rows = [row for row in member_rows if row["kind"] == kind]
        if not rows:
            continue
        out.append(f"### {kind.title()} ({len(rows)})")
        for row in rows:
            origin = "" if row["source"] == "live" else f" _{row['source']}_"
            out.append(f"- {row['created_at'][:16]} {who(row['user_id'])}{origin}: {_one_line(row['text'], 300)}")
            if row["bot_answer_excerpt"]:
                out.append(f"  - bot had said: {_one_line(row['bot_answer_excerpt'], 200)}")

    out += ["", "## Help-center questions that got 👎"]
    help_down = [d for d in gaps["downvoted"] if d["channel_id"] in help_ids]
    if not help_down:
        out.append("_None._")
    for row in help_down:
        out.append(f"- {row['created_at'][:16]} {_one_line(row['question'] or '(not stored)', 200)}")

    out += ["", "## Repeated help-center questions"]
    if not gaps["repeated"]:
        out.append("_None._")
    for group in gaps["repeated"][:15]:
        out.append(f"- ×{group['count']} ({group['users']} members): {_one_line(group['text'], 200)}")

    out += ["", "## Unanswered help-center questions"]
    if not gaps["unanswered"]:
        out.append("_None._")
    for row in gaps["unanswered"][:20]:
        out.append(f"- {row['created_at'][:16]} {who(row['user_id'])}: {_one_line(row['text'], 200)}")

    out += ["", "## Docs that likely lack the answer"]
    if not gaps["doc_hints"] and not gaps["knowledge_gaps"]:
        out.append("_Nothing stands out._")
    for hint in gaps["doc_hints"]:
        project = hint["project"]
        out.append(f"- {project.name} (`{project.repo}` README): {hint['count']} question(s) — e.g. {'; '.join(hint['examples'])}")
    for topic, dislikes, sample in gaps["knowledge_gaps"]:
        out.append(f"- open knowledge gap `{topic}` ({dislikes} 👎): {_one_line(sample, 150)}")

    out += ["", "## Auto-issue triage and filed issues"]
    if not triage and not issues:
        out.append("_None in this window._")
    for row in triage:
        out.append(f"- {row['created_at'][:16]} `{row['command']}` {_one_line(row['summary'], 240)}")
    for row in issues:
        state = row["state"] + (f"/{row['state_reason'].lower()}" if row["state_reason"] else "")
        told = f", reporter told ({row['notify_status']})" if row["notified_at"] else ""
        out.append(f"- {row['source']} {row['repo']}#{row['number']} [{state}{told}] {_one_line(row['title'], 120)}")

    covered = {
        "answer_feedback": [int(r["id"]) for r in ratings],
        "bot_feedback": [int(r["id"]) for r in written],
    }
    return "\n".join(out).rstrip() + "\n", covered


def mark_reviewed(conn: sqlite3.Connection, covered: dict[str, list[int]]) -> dict[str, int]:
    done: dict[str, int] = {}
    for table, ids in covered.items():
        if table not in {"answer_feedback", "bot_feedback"} or not ids or not _table_exists(conn, table):
            done[table] = 0
            continue
        total = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            cursor = conn.execute(
                f"UPDATE {table} SET reviewed = 1 WHERE id IN ({','.join('?' * len(chunk))})", chunk
            )
            total += cursor.rowcount
        done[table] = total
    conn.commit()
    return done
