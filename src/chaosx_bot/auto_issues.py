"""Autonomous GitHub issues for real problems members run into (Hoops, 2026-11-29).

"the bot should sometimes automatically format issues for real like problems autonomously, so they would appear in
github for the relevant repos". After ChaosX answers a support conversation in #help-center or #issues, a strict
triage pass decides whether the member hit a genuine defect in one of the projects. Only then — and only when it is
not already tracked — the bot files a formatted issue in that project's repository and says so in the channel.

Guard rails, because a wrong issue costs Hoops more than a missed one:
* bugs and crashes only (requests stay manual through /issue), confidence >= 0.8;
* never for questions, user error, setup mistakes, or anything the known-answers playbook already explains or calls
  fixed;
* duplicate check against the target repo's issues — a likely match is skipped, not re-filed;
* no per-member limit (Hoops: a member reporting several real problems is fine); duplicates are caught by the
  duplicate check instead. A high global SAFETY_CEILING only guards against a runaway loop.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from . import projects

SAFETY_CEILING = 25  # per day, all members together; a bug guard, not a user limit
MIN_CONFIDENCE = 0.8
DUPLICATE_SKIP_SCORE = 0.6

TRIAGE_SYSTEM = """You triage support conversations for Hoops McCann's HOI4 modding projects and decide whether one
should become a GitHub issue. You are strict: a wrong issue is worse than a missed one. Reply with one JSON object and
nothing else."""


def triage_prompt(*, conversation: str, answer: str, playbook: str) -> str:
    keys = "\n".join(f"- {p.key}: {p.name}" for p in projects.PROJECTS)
    return f"""Decide whether this conversation reports a GENUINE DEFECT (bug or crash) in one of these projects:
{keys}

File only when ALL hold:
- the member describes software misbehaving (an error, a crash, a wrong result, a step that fails), not a question
  about how something works, not a feature wish, not general chat;
- the evidence points at the project, not at user error, a wrong setting, an unsupported setup, or something the
  answer below already resolved as a usage mistake;
- the known answers below do not already describe it as known, expected, or fixed in a newer version;
- there is enough concrete detail (what they did, what happened, ideally the error text) for a developer to act.

Known answers (anything listed as fixed or explained here must NOT be filed):
{playbook or '(none)'}

Conversation (member's messages, oldest first):
{conversation[:3500]}

ChaosX's answer to them:
{answer[:2000]}

Reply with exactly this JSON (no code fence):
{{"file": true|false, "confidence": 0.0-1.0, "project": "<key from the list>", "type": "bug"|"crash",
"title": "<concise issue title, no project name>", "summary": "<2-4 sentences: what fails and where>",
"steps": "<numbered steps as far as known>", "expected": "<expected result>", "actual": "<actual result>",
"error": "<exact error text from the conversation, verbatim, or empty>", "environment": "<OS, app/version, provider if
stated>", "reason": "<one sentence why it should or should not be filed>"}}"""


def parse_triage(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def should_file(data: dict[str, Any] | None) -> tuple[bool, str]:
    if not data:
        return False, "no triage result"
    if not data.get("file"):
        return False, str(data.get("reason") or "triage said no")[:200]
    try:
        confidence = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < MIN_CONFIDENCE:
        return False, f"confidence {confidence:.2f} below {MIN_CONFIDENCE}"
    if str(data.get("type") or "") not in {"bug", "crash"}:
        return False, "only bugs and crashes are filed automatically"
    if str(data.get("project") or "") not in projects.BY_KEY:
        return False, "unknown project"
    if len(str(data.get("title") or "").strip()) < 8 or len(str(data.get("summary") or "").strip()) < 30:
        return False, "not enough detail"
    return True, "ok"


def issue_body(data: dict[str, Any], *, reporter: str, channel_name: str, jump_url: str) -> str:
    sections = [f"## Summary\n{str(data.get('summary') or '').strip()}"]
    for key, heading in (("steps", "Steps to reproduce"), ("expected", "Expected"), ("actual", "Actual")):
        value = str(data.get(key) or "").strip()
        if value:
            sections.append(f"## {heading}\n{value}")
    error = str(data.get("error") or "").strip()
    if error:
        sections.append(f"## Error output\n```text\n{error[:3000]}\n```")
    env = str(data.get("environment") or "").strip()
    if env:
        sections.append(f"## Environment\n{env}")
    source = f"- Reported by {reporter} in #{channel_name} on the Chaos Redux Discord"
    if jump_url:
        source += f" ([conversation]({jump_url}))"
    sections.append(
        "## Source\n" + source + "\n- Filed automatically by ChaosX after a support conversation; triage: "
        + str(data.get("reason") or "").strip()[:300]
    )
    return "\n\n".join(sections)


@dataclass
class AutoIssueLimiter:
    filed_times: list[float] = field(default_factory=list)
    member_last: dict[int, float] = field(default_factory=dict)

    def allow(self, member_id: int, now: float | None = None) -> tuple[bool, str]:
        now = time.time() if now is None else now
        self.filed_times = [t for t in self.filed_times if now - t < 86400]
        if len(self.filed_times) >= SAFETY_CEILING:
            return False, "safety ceiling reached"
        return True, "ok"

    def note(self, member_id: int, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.filed_times.append(now)
        self.member_last[int(member_id)] = now


# --- Raised to the ecosystem's standard (D-396, 2026-12-19) ---------------------------------------------------------
# Evidence is scrubbed with the shared privacy patterns (vendor/usage_record.py) before it becomes public text; the
# duplicate search asks GitHub with the error codes and key words first (as the kit's report_fault.py does), over open
# and closed issues; an open duplicate gets the new evidence as a comment and the member follows it; a duplicate that
# was closed as fixed is filed as a possible regression instead of being called "known".

EVIDENCE_FIELDS = ("summary", "steps", "expected", "actual", "error", "environment")
ERROR_CODE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){1,}\b")
_HOME_DIR = re.compile(r"(?i)\b([A-Z]:[\\/](?:Users|Documents and Settings)[\\/])[^\\/\s\"']+|(/(?:home|Users)/)[^/\s\"']+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_MENTION = re.compile(r"<@[!&]?\d+>|<#\d+>")
_SNOWFLAKE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")
_SEARCH_STOP = {
    "the", "and", "that", "this", "with", "from", "when", "into", "what", "which", "would", "should", "could", "there",
    "their", "were", "have", "been", "does", "only", "then", "than", "also", "still", "after", "before", "error",
    "fails", "failed", "crash", "crashes", "issue", "problem", "works", "working",
}


def scrub_text(text: str) -> str:
    from .vendor import usage_record

    tokens = dict(usage_record.NOTE_PATTERNS)["a token-shaped string"]
    text = _HOME_DIR.sub(lambda m: (m.group(1) or m.group(2)) + "<user>", text or "")
    text = _EMAIL.sub("<email>", text)
    text = _MENTION.sub("<member>", text)
    text = _SNOWFLAKE.sub("<id>", text)
    return tokens.sub("<redacted>", text)


def scrub_evidence(data: dict[str, Any]) -> dict[str, Any]:
    """The triage result with its member-derived fields scrubbed of home folders, emails, mentions, ids and tokens."""
    clean = dict(data)
    for key in (*EVIDENCE_FIELDS, "title"):
        if clean.get(key):
            clean[key] = scrub_text(str(clean[key]))
    return clean


def privacy_left(data: dict[str, Any]) -> list[str]:
    """What the shared filter still finds in the scrubbed evidence that must never be public: tokens and emails."""
    from .vendor import usage_record

    text = "\n".join(str(data.get(key) or "") for key in (*EVIDENCE_FIELDS, "title"))
    found = [reason for reason, pattern in usage_record.NOTE_PATTERNS
        if reason in {"a token-shaped string", "an email address"} and pattern.search(text)]
    return found


def search_terms(data: dict[str, Any]) -> list[str]:
    """Error codes first, then the few longest distinctive words of what happened (the kit reporter's order)."""
    text = " ".join(str(data.get(key) or "") for key in ("error", "actual", "summary"))
    codes = list(dict.fromkeys(ERROR_CODE.findall(text)))
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{4,}", " ".join(str(data.get(k) or "") for k in ("actual", "title")))
        if w.lower() not in _SEARCH_STOP and w not in codes]
    ranked = sorted(dict.fromkeys(words), key=lambda w: (-len(w), w))[:3]
    return codes[:2] + ranked


def search_queries(data: dict[str, Any]) -> list[str]:
    terms = search_terms(data)
    codes = [t for t in terms if ERROR_CODE.fullmatch(t)]
    queries = [f'"{code}"' for code in codes]
    words = [t for t in terms if t not in codes]
    if words:
        queries.append(" ".join(words))
    return queries


def duplicate_action(candidate: Any) -> str:
    """``comment`` on an open duplicate, ``regression`` when it was closed as fixed, ``declined`` when it was closed
    for another reason (not planned, duplicate of something else)."""
    state = str(getattr(candidate, "state", "") or "").upper()
    reason = str(getattr(candidate, "state_reason", "") or "").upper()
    if state != "CLOSED":
        return "comment"
    return "regression" if reason in {"COMPLETED", ""} else "declined"


def duplicate_comment(data: dict[str, Any], *, channel_name: str) -> str:
    parts = ["Seen again in a support conversation on the Chaos Redux Discord (#" + channel_name + ")."]
    for key, heading in (("summary", "What happens"), ("actual", "Actual"), ("error", "Error output"), ("environment", "Environment")):
        value = str(data.get(key) or "").strip()
        if value:
            parts.append(f"**{heading}**\n" + (f"```text\n{value[:2000]}\n```" if key == "error" else value))
    parts.append("Added automatically by ChaosX after a strict triage; the member is told when this issue is closed.")
    return "\n\n".join(parts)
