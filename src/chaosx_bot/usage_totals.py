"""Daily usage totals for the improvement loop (contract section 2, the ChaosX paragraph; D-396, D-397).

The bot is the one client that sends no record per task: it sends one ``usage-record/1`` per question category and
outcome a day, with the number of questions in ``counts.turns``. What is kept on the way there:

* **Locally, per question:** the day, the category (from a fixed keyword map), the outcome, whether no tool does what was
  asked, the bot's own fault if one happened, and a salted hash of the member's id. Never the question's text, a name
  or an id. The hash exists for one reason: ``/usage-data opt-out`` removes that member's questions from the totals not
  yet sent and keeps them out of future totals.
* **Sent, per day:** the vendored shared library (``vendor/usage_record.py``) builds, validates, queues and sends the
  records. No ``note`` is ever sent, because its text would come from a member. Only the bot's own faults go in (its
  fixed tool list below), never another tool's: Agent Tools reports its own.

The operator's switch is ``CHAOSX_SHARE_USAGE_DATA`` (on by default, D-397). Off empties the outbox and stops counting.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .db import connect as _db_connect
from .vendor import usage_record

CLIENT = "chaosx"
OWN_TOOLS = ("chaosx.ask", "chaosx.help_center")
FAULT_CODE = re.compile(r"^[a-z0-9_:.-]{1,64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    member_key TEXT NOT NULL,
    category TEXT NOT NULL,
    outcome TEXT NOT NULL,
    missing_capability INTEGER NOT NULL DEFAULT 0,
    tool TEXT NOT NULL,
    fault_code TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_usage_questions_day ON usage_questions(day);
CREATE TABLE IF NOT EXISTS usage_optout (
    member_key TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_unanswered_days (
    day TEXT PRIMARY KEY
);
"""

# Checked in order; the first category whose pattern matches wins. Questions about the mod's own content (an event,
# a scenario) land in the matching modding category, everything else in `explain` or `other`.
CATEGORY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("crash_debug", r"\bcrash|\bctd\b|error\.log|\berrors?\b|\bfreez|\bbroken\b|doesn'?t (?:work|load|start)|won'?t (?:load|start|launch)"),
    ("install_setup", r"\binstall|\bsetup\b|set up|\bdownload|\bsubscribe|workshop|launcher|\bnode(?:\.js)?\b|\bnpx\b|\bmcp\b|\bconfig"),
    ("compatibility", r"compatib|\bconflict|\bsubmod|other mods?\b|load order|\bpatch\b"),
    ("focus_tree", r"focus(?:es)?\b|focus tree|national focus"),
    ("events", r"\bevents?\b|event chain|\bnews event"),
    ("decisions", r"\bdecisions?\b|\bmissions?\b"),
    ("ideas", r"\bideas?\b|national spirit|\bspirits?\b|\blaws?\b|\badvisors?\b"),
    ("technology", r"\btech(?:nolog(?:y|ies))?\b|\bresearch\b|doctrine"),
    ("characters", r"\bcharacters?\b|\bleaders?\b|\bgenerals?\b|\bministers?\b"),
    ("portraits", r"\bportraits?\b|comfyui"),
    ("units_3d", r"\b3d\b|\bunit models?\b|\bmeshes?\b|\.mesh\b|\bblender\b"),
    ("map", r"\bmap\b|\bprovinces?\b|\bstates?\b|\bterrain\b|\brivers?\b|\bstrategic regions?\b"),
    ("localisation", r"locali[sz]ation|\bloc\b|\btranslat"),
    ("interface", r"\bgui\b|\binterface\b|\bscripted gui\b|\bwindows?\b|\bbuttons?\b"),
    ("graphics", r"\bgfx\b|\bsprites?\b|\bicons?\b|\btextures?\b|\bflags?\b|\bdds\b|\bimages?\b"),
    ("ai", r"\bai\b|\bai strateg"),
    ("balance", r"\bbalance|\bover ?powered\b|\bop\b|\btoo (?:strong|weak|easy|hard)"),
    ("live_testing", r"\bplaytest|live test|\btesting\b|\btest(?:er|ers)?\b"),
    ("release", r"\brelease|\bupdate|\bchangelog|\bversion\b|\bpatch notes"),
    ("explain", r"^\s*(?:what|how|why|when|where|who|which|is|are|does|do|can)\b"),
)
_COMPILED = tuple((name, re.compile(pattern, re.IGNORECASE)) for name, pattern in CATEGORY_PATTERNS)

DONT_KNOW = re.compile(
    r"\b(?:i'?m not sure|i do not know|i don'?t know|not sure|no information|couldn'?t find|could not find|"
    r"don'?t have (?:any )?(?:info|information|details)|isn'?t covered|is not covered)\b",
    re.IGNORECASE,
)
CAPABILITY_QUESTION = re.compile(
    r"\b(?:is there (?:a|any) (?:tool|way|skill|workflow)|can (?:the |a )?(?:tools?|kit|mcp|agent|chaosx|you) |"
    r"does (?:the |it |hoi4 agent tools |the kit )?(?:support|have|do)|how (?:do|can) i (?:make|generate|create|draw|automate))",
    re.IGNORECASE,
)


def category_for(question: str) -> str:
    text = question or ""
    for name, pattern in _COMPILED:
        if pattern.search(text):
            return name
    return "other"


def model_family(model: str) -> str:
    lowered = (model or "").lower()
    for family in ("haiku", "sonnet", "opus", "fable"):
        if family in lowered:
            return family
    if lowered.startswith(("gpt", "o1", "o3", "o4")) or "gpt" in lowered:
        return "gpt"
    return "other" if lowered else "none"


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class UsageTotals:
    """Counts questions locally and turns finished days into shared records."""

    def __init__(self, db_path: Path | str, *, home: Path, enabled: bool, client_version: str, model: str) -> None:
        self.db_path = Path(db_path)
        self.home = Path(home)
        self.enabled = enabled
        self.client_version = client_version if usage_record.SEMVER.match(client_version or "") else "0.0.0"
        self.model_family = model_family(model)
        # Set by the bot: the help channels whose unanswered member questions are counted, and who is not a member.
        self.help_channel_ids: tuple[int, ...] = ()
        self.owner_id = 0
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.executescript(SCHEMA)
            conn.commit()
        # The operator's switch is the consent of contract section 2: written as the library's key, so emit and send
        # obey it and "off" empties the outbox.
        if usage_record.consent(self.home) is not enabled:
            usage_record.set_consent(enabled, self.home)
        if not enabled:
            with contextlib.closing(_db_connect(self.db_path)) as conn:
                conn.execute("DELETE FROM usage_questions")
                conn.commit()

    # -- members ---------------------------------------------------------------------------------------------------

    def _salt(self) -> str:
        settings = usage_record.read_settings(self.home)
        salt = settings.get("chaosx_member_salt")
        if isinstance(salt, str) and len(salt) >= 32:
            return salt
        salt = secrets.token_hex(32)
        settings["chaosx_member_salt"] = salt
        usage_record._write_settings(settings, self.home)
        return salt

    def member_key(self, member_id: int) -> str:
        return hashlib.sha256(f"{self._salt()}:{int(member_id)}".encode()).hexdigest()

    def opted_out(self, member_id: int) -> bool:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            return conn.execute("SELECT 1 FROM usage_optout WHERE member_key = ?", (self.member_key(member_id),)).fetchone() is not None

    def opt_out(self, member_id: int) -> int:
        """Remove the member's unsent questions and keep their future ones out. Returns how many were removed."""
        key = self.member_key(member_id)
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            removed = conn.execute("DELETE FROM usage_questions WHERE member_key = ?", (key,)).rowcount
            conn.execute("INSERT OR IGNORE INTO usage_optout (member_key, created_at) VALUES (?, ?)", (key, _today()))
            conn.commit()
        return int(removed or 0)

    def opt_in(self, member_id: int) -> None:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.execute("DELETE FROM usage_optout WHERE member_key = ?", (self.member_key(member_id),))
            conn.commit()

    # -- counting --------------------------------------------------------------------------------------------------

    def note_question(
        self,
        member_id: int,
        question: str,
        *,
        answer: str = "",
        ok: bool = True,
        refused: bool = False,
        timed_out: bool = False,
        tool: str = "chaosx.ask",
    ) -> None:
        """Count one member question. The text is read here to classify it and is not stored. Never raises."""
        if not self.enabled:
            return
        with contextlib.suppress(Exception):
            if self.opted_out(member_id):
                return
            category = category_for(question)
            fault = "timeout" if timed_out else ("" if ok else "failed")
            if refused:
                outcome = "refused"
            elif fault or DONT_KNOW.search(answer or ""):
                outcome = "failed"
            else:
                outcome = "worked"
            missing = outcome == "failed" and not fault and bool(CAPABILITY_QUESTION.search(question or ""))
            with contextlib.closing(_db_connect(self.db_path)) as conn:
                conn.execute(
                    "INSERT INTO usage_questions (day, member_key, category, outcome, missing_capability, tool, fault_code)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (_today(), self.member_key(member_id), category, outcome, int(missing),
                        tool if tool in OWN_TOOLS else "chaosx.ask", fault),
                )
                conn.commit()

    def note_dislike(self, member_id: int, question: str) -> bool:
        """A member's 👎 on an answer: their latest ``worked`` question of the same category today becomes ``failed``.

        This is how the retired weekly gaps note's 👎 list reaches the shared records. Only today's rows change,
        because finished days may already be sent. Returns True when a row changed. Never raises."""
        if not self.enabled:
            return False
        with contextlib.suppress(Exception):
            if self.opted_out(member_id):
                return False
            with contextlib.closing(_db_connect(self.db_path)) as conn:
                changed = conn.execute(
                    "UPDATE usage_questions SET outcome = 'failed' WHERE rowid = (SELECT rowid FROM usage_questions"
                    " WHERE day = ? AND member_key = ? AND category = ? AND outcome = 'worked' ORDER BY rowid DESC LIMIT 1)",
                    (_today(), self.member_key(member_id), category_for(question)),
                ).rowcount
                conn.commit()
            return bool(changed)
        return False

    def count_unanswered(self, now: datetime | None = None, *, window_hours: int = 6) -> int:
        """Help-center questions that no human or bot answered, counted per category as ``abandoned`` (no text, no
        ids: only the hashed member key, like every question). A day is counted once, after its last question's
        window has passed; at most the last seven days, and never history from before this ran. Never raises."""
        if not self.enabled or not self.help_channel_ids:
            return 0
        from . import feedback_loop

        now = now or datetime.now(timezone.utc)
        added = 0
        with contextlib.suppress(Exception):
            with contextlib.closing(_db_connect(self.db_path)) as conn:
                last = conn.execute("SELECT MAX(day) FROM usage_unanswered_days").fetchone()[0]
                newest = (now - timedelta(hours=window_hours)).date() - timedelta(days=1)
                first = (datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=1)) if last else newest
                first = max(first, newest - timedelta(days=6))
                day = first
                while day <= newest:
                    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
                    found = feedback_loop.questions_without_reply(
                        conn, start=start, end=start + timedelta(days=1), channel_ids=self.help_channel_ids,
                        skip_authors=[self.owner_id] if self.owner_id else [], window_seconds=window_hours * 3600,
                    )
                    for author, text in found:
                        if self.opted_out(author):
                            continue
                        conn.execute(
                            "INSERT INTO usage_questions (day, member_key, category, outcome, missing_capability, tool,"
                            " fault_code) VALUES (?, ?, ?, 'abandoned', 0, '', '')",
                            (day.isoformat(), self.member_key(author), category_for(text)),
                        )
                        added += 1
                    conn.execute("INSERT OR IGNORE INTO usage_unanswered_days (day) VALUES (?)", (day.isoformat(),))
                    conn.commit()
                    day += timedelta(days=1)
        return added

    # -- the daily records -----------------------------------------------------------------------------------------

    def records_for(self, day: str) -> list[dict[str, Any]]:
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                # A negative outcome (failed, abandoned, refused) counts once per member per category a day: one
                # member repeating a question or pressing 👎 again and again must not look like many members
                # failing. Successful questions keep their plain count.
                "SELECT category, outcome,"
                " CASE WHEN outcome = 'worked' THEN COUNT(*) ELSE COUNT(DISTINCT member_key) END AS n,"
                " MAX(missing_capability) AS missing,"
                " GROUP_CONCAT(DISTINCT tool) AS tools,"
                " GROUP_CONCAT(DISTINCT CASE WHEN fault_code != '' THEN tool || '|' || fault_code END) AS faults"
                " FROM usage_questions WHERE day = ? GROUP BY category, outcome ORDER BY category, outcome",
                (day,),
            ).fetchall()
        records = []
        for row in rows:
            faults = []
            for pair in (row["faults"] or "").split(","):
                tool, _, code = pair.partition("|")
                if tool in OWN_TOOLS and FAULT_CODE.match(code):
                    faults.append({"tool": tool, "code": code})
            record = usage_record.make_record(
                CLIENT,
                self.client_version,
                task_category=row["category"],
                request_shape="question",
                autonomy="interactive",
                outcome=row["outcome"],
                agent_client="none",
                model_family=self.model_family,
                home=self.home,
                known_tools=OWN_TOOLS,
                tools_used=[t for t in (row["tools"] or "").split(",") if t],
                faults=faults[:10],
                counts={"turns": int(row["n"])},
                missing_capability=bool(row["missing"]),
            )
            record["os"] = "linux" if record.get("os") not in usage_record.OS_VALUES else record["os"]
            records.append(record)
        return records

    def flush(self, *, today: str | None = None, sender: Callable[..., dict] | None = None) -> dict[str, Any]:
        """Emit the records of every finished day, forget those days' rows, then send the outbox."""
        result: dict[str, Any] = {"days": 0, "emitted": 0, "invalid": 0}
        if not self.enabled:
            return result
        result["unanswered"] = self.count_unanswered()
        today = today or _today()
        with contextlib.closing(_db_connect(self.db_path)) as conn:
            days = [r[0] for r in conn.execute("SELECT DISTINCT day FROM usage_questions WHERE day < ? ORDER BY day", (today,))]
        for day in days:
            for record in self.records_for(day):
                if usage_record.validate(record):
                    result["invalid"] += 1
                elif usage_record.emit(record, self.home):
                    result["emitted"] += 1
            with contextlib.closing(_db_connect(self.db_path)) as conn:
                conn.execute("DELETE FROM usage_questions WHERE day = ?", (day,))
                conn.commit()
            result["days"] += 1
        send = sender or usage_record.send
        result["send"] = send(self.home)
        return result


def send_log_line(result: dict[str, Any]) -> str:
    """The one log line of a flush: how many records the shared store accepted and refused, nothing else.
    Empty when nothing was sent or refused."""
    sent = result.get("send") if isinstance(result.get("send"), dict) else {}
    accepted, refused = int(sent.get("sent") or 0), int(sent.get("refused") or 0)
    return f"[usage] accepted {accepted}, refused {refused}" if accepted or refused else ""


PRIVACY_NOTE = (
    "ChaosX counts the questions it is asked in daily totals to help improve the HOI4 modding tools: per day, how many "
    "questions of each kind (for example focus trees or install help) it answered, could not answer, or refused, and "
    "its own failures. It never sends your question, your name or your Discord id, and no total is made for one member. "
    "`/usage-data opt-out` removes your questions from the totals not yet sent and keeps them out from then on."
)
