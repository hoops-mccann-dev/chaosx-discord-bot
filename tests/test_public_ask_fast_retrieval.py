"""Public-ask retrieval reads the FTS index only, and returns exactly what the old joined query returned.

On the 1 GB host the old statement joined every FTS match to `source_docs` and computed `snippet()` for every match
before ORDER BY ... LIMIT: a six-term OR query read ~105 MB of document pages (59 s cold) and the always-run digest
query ~180 MB (121 s). These tests pin the replacement to the old statement's results and pin the guards that keep
unusable queries (digest, extra phrase stages) and blocking work (capability rebuilds, full mtime walks) off the
answer path.
"""

from __future__ import annotations

import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest

from chaosx_bot import capability_catalog, indexer, knowledge as K
from chaosx_bot.indexer import VAULT_ALLOWED_ROOTS, connect
from chaosx_bot.knowledge import PUBLIC_ASK_DIGEST_QUERY, PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES, Knowledge


DOCS = [
    ("README.md", "repository_document", "Chaos Redux mod readme: install the mod from the Steam Workshop."),
    ("docs/events/zombie.md", "canonical_documentation", "Zombie outbreak event chain. The focus tree unlocks."),
    ("docs/systems/tiers.md", "canonical_documentation", "Chaos tiers rise as chaos grows; focus tree changes."),
    ("AGENTS.md", "agent_skill_or_contract", "Agents install the mod and edit the focus tree. Zombie."),
    (".agents/skills/x/SKILL.md", "agent_skill_or_contract", "Skill: zombie focus tree install chaos tiers."),
    ("vault/Events/Event Specs/002 - Zombie Outbreak.md", "vault_event_spec", "Zombie outbreak spreads; focus tree."),
    ("vault/Systems/Chaos Tiers.md", "vault_system_note", "How chaos tiers work on the server: earn chaos."),
    ("vault/Systems/Commands.md", "vault_system_note", "ChaosX commands: /ask, /event, /tiers on the server."),
    ("vault/Scratch/private.md", "vault_project_note", "Private scratch: zombie focus tree install chaos tiers."),
    ("VAULT/events/odd case.md", "vault_project_note", "Odd-case vault path about the zombie focus tree."),
    ("vault/Archive/old.md", "vault_project_note", "Archived: install chaos redux, zombie outbreak."),
    ("qoder/repowiki/en/content/focus.md", "qoder_repo_knowledge", "Focus tree rendering; install notes; zombie."),
    ("tooling/live-tools/README.md", "tooling_doc", "HOI4 Live Tools: install, live testing of the focus tree."),
    ("tooling/live-tools/src/main.rs#1", "tooling_doc", "// fn main zombie install focus tree chaos"),
    ("tooling/mod-setup/docs/install_guide.md", "tooling_doc", "The installer app installs it for you."),
    ("docs/plans/roadmap_backlog.md", "working_plan_or_addendum", "Roadmap: next is the focus tree overhaul."),
    ("localisation/english/zombie_l_english.yml", "player_facing_localisation", "zombie_outbreak: Zombie Outbreak"),
]
# Duplicate text under several paths gives identical bm25 scores: ties must come out the same way too.
DOCS += [(f"docs/events/dup_{n}.md", "canonical_documentation", "Zombie focus tree duplicate chunk.") for n in range(4)]


def _build(db: Path, docs=DOCS) -> None:
    conn = connect(db)
    with conn:
        for path, source_class, content in docs:
            conn.execute(
                "INSERT INTO source_docs(path, source_class, file_type, commit_sha, mtime, content_hash, indexed_at,"
                " content) VALUES (?, ?, 'md', 'c1', 0, ?, 0, ?)",
                (path, source_class, path, content),
            )
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('commit_sha', 'c1')")
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('indexed_at', '1')")
    conn.close()


def _legacy_fts_rows(db: Path, safe_query: str, limit: int, server_question: bool) -> list[tuple]:
    """The statement public asks used before (snippet dropped: it is the only column that changed)."""
    conn = connect(db)
    try:
        vault_allow = " OR ".join(f"d.path LIKE 'vault/{root}/%'" for root in sorted(VAULT_ALLOWED_ROOTS))
        return conn.execute(
            f"""
            SELECT path, source_class, rank FROM (
                SELECT d.path AS path, d.source_class AS source_class, bm25(source_docs_fts) AS rank
                FROM source_docs_fts JOIN source_docs d ON d.id = source_docs_fts.rowid
                WHERE source_docs_fts MATCH ?
                  AND d.source_class NOT IN ({", ".join("?" for _ in PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES)})
                  AND NOT (d.path LIKE 'vault/%' AND NOT ({vault_allow}))
                ORDER BY bm25(source_docs_fts) LIMIT ?
            )
            ORDER BY rank - CASE WHEN ? = 1 AND path LIKE 'vault/Systems/%' THEN 3.0
                                 WHEN path LIKE 'vault/%' THEN 3.0
                                 WHEN path LIKE 'qoder/%' THEN 1.5 ELSE 0.0 END
            LIMIT ?
            """,
            (safe_query, *sorted(PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES), max(limit * 6, 60), int(server_question), limit),
        ).fetchall()
    finally:
        conn.close()


def _legacy_path_rows(db: Path, terms: list[str], limit: int) -> list[tuple]:
    conn = connect(db)
    try:
        vault_allow = " OR ".join(f"d.path LIKE 'vault/{root}/%'" for root in sorted(VAULT_ALLOWED_ROOTS))
        score = " + ".join(f"(CASE WHEN d.path LIKE ? THEN {K._term_weight(t)} ELSE 0 END)" for t in terms)
        likes = " OR ".join("d.path LIKE ?" for _ in terms)
        params: list = [max(terms, key=len).lower()]
        params += [f"%{t}%" for t in terms] + [f"%{t}%" for t in terms]
        params += sorted(PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES) + [max(4, limit * 2)]
        return conn.execute(
            f"""
            SELECT d.path, d.source_class,
                   substr(replace(replace(d.content, char(10), ' '), char(13), ' '),
                          max(1, instr(lower(d.content), ?) - 300), 700) AS snip,
                   -({score}) AS rank
            FROM source_docs d
            WHERE ({likes})
              AND d.source_class NOT IN ({", ".join("?" for _ in PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES)})
              AND NOT (d.path LIKE 'vault/%' AND NOT ({vault_allow}))
            ORDER BY rank LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()


@pytest.fixture()
def kb(tmp_path: Path) -> Knowledge:
    db = tmp_path / "k.db"
    _build(db)
    k = Knowledge(tmp_path, db, autorebuild=False)
    object.__setattr__(k, "_last_freshness_check", 1e12)  # no background refresh in these tests
    return k


QUERIES = [
    '"zombie"',
    '"focus tree"',
    '"zombie" AND "focus"',
    '"install" OR "zombie" OR "chaos" OR "tiers" OR "focus"',
    '"chaos tiers"',
    '"commands" OR "server"',
    PUBLIC_ASK_DIGEST_QUERY,
]


@pytest.mark.parametrize("query", QUERIES)
@pytest.mark.parametrize("limit", [1, 2, 6, 24])
@pytest.mark.parametrize("server_question", [False, True])
def test_fts_rows_match_the_legacy_joined_query(kb: Knowledge, query, limit, server_question):
    new = kb._public_ask_fts_rows(query, limit, server_question=server_question)
    old = _legacy_fts_rows(kb.db_path, query, limit, server_question)
    assert [(p, c, r) for p, c, _snip, r in new] == old
    assert all(not path.lower().startswith(("vault/scratch", "vault/archive", "agents")) for path, *_ in new)


@pytest.mark.parametrize(
    "terms", [["zombie"], ["focus", "tree"], ["install", "guide"], ["readme"], ["events", "zombie", "chaos"]]
)
def test_path_rows_match_the_legacy_scan(kb: Knowledge, terms):
    assert kb._public_ask_path_rows(terms, 3) == _legacy_path_rows(kb.db_path, terms, 3)


@pytest.mark.parametrize(
    "pattern,text",
    [
        ("vault/%", "vault/Events/x.md"),
        ("vault/%", "VAULT/events/x.md"),
        ("vault/Systems/%", "vault/systems/Tiers.md"),
        ("vault/Systems/%", "vault/Systemsx/Tiers.md"),
        ("%focus_tree%", "common/focus-tree.txt"),
        ("%focus_tree%", "common/focus_tree.txt"),
        ("%focus_tree%", "common/focustree.txt"),
        ("%install%", "docs/INSTALL.md"),
        ("%é%", "docs/É.md"),
        ("%a%b%", "xaxxbx"),
        ("%ab%ba%", "aba"),
        ("qoder/%", "qoder"),
        ("abc", "ABC"),
    ],
)
def test_sql_like_matches_sqlite(pattern, text):
    conn = sqlite3.connect(":memory:")
    expected = bool(conn.execute("SELECT ? LIKE ?", (text, pattern)).fetchone()[0])
    assert K._sql_like(pattern, text) is expected


def test_ranked_rows_skip_queries_that_cannot_add_rows(kb: Knowledge, monkeypatch):
    calls: list[str] = []
    original = Knowledge._public_ask_fts_rows

    def spy(self, safe_query, limit, *, server_question=False):
        calls.append(safe_query)
        return original(self, safe_query, limit, server_question=server_question)

    monkeypatch.setattr(Knowledge, "_public_ask_fts_rows", spy)
    rows = kb.public_ask_rows("zombie focus tree install", limit=2)
    assert len(rows) == 2
    assert PUBLIC_ASK_DIGEST_QUERY not in calls  # the answer was full before the digest stage
    # The 4-word phrase finds nothing public and the first 3-word phrase fills the answer: the remaining phrase,
    # AND, OR, filename and digest stages used to run anyway (seven more statements).
    assert len(calls) == 2


def test_digest_still_grounds_a_question_with_no_matches(kb: Knowledge):
    rows = kb.public_ask_rows("qwertyuiop asdfghjkl", limit=3)
    assert rows, "public retrieval must never come back empty on a healthy index"


def test_doc_map_follows_index_changes(kb: Knowledge):
    assert not kb._public_ask_fts_rows('"brandnewterm"', 4)
    conn = connect(kb.db_path)
    with conn:
        conn.execute(
            "INSERT INTO source_docs(path, source_class, file_type, commit_sha, mtime, content_hash, indexed_at,"
            " content) VALUES ('docs/new.md', 'canonical_documentation', 'md', 'c2', 0, 'h', 0, 'brandnewterm')"
        )
    conn.close()
    assert [row[0] for row in kb._public_ask_fts_rows('"brandnewterm"', 4)] == ["docs/new.md"]


def test_ask_context_cache_does_not_survive_a_rebuild(kb: Knowledge):
    first = kb.public_ask_context("brandnewterm")
    conn = connect(kb.db_path)
    with conn:
        conn.execute(
            "INSERT INTO source_docs(path, source_class, file_type, commit_sha, mtime, content_hash, indexed_at,"
            " content) VALUES ('docs/new2.md', 'canonical_documentation', 'md', 'c2', 0, 'h', 0,"
            " 'brandnewterm explained in full')"
        )
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('commit_sha', 'c2')")
    conn.close()
    assert "brandnewterm explained" not in first
    assert "brandnewterm explained" in kb.public_ask_context("brandnewterm")


def test_server_notes_found_without_scanning_documents(kb: Knowledge):
    notes = kb.server_note_context("how do chaos tiers work on the server?")
    assert notes.startswith("vault/Systems/Chaos Tiers.md")


def test_full_mtime_walk_skipped_when_this_host_never_rebuilds(tmp_path: Path, monkeypatch):
    db = tmp_path / "k.db"
    _build(db)
    conn = connect(db)
    with conn:
        conn.execute(
            "INSERT INTO catalog_scenarios(row_key, scenario_id, name, details, type_options, intensity_scaling,"
            " status, indexed_at) VALUES ('r', '1', 's', '', '', '', '', 0)"
        )
    conn.close()

    def boom(*_args, **_kwargs):
        raise AssertionError("full mtime walk ran on a host that cannot rebuild")

    monkeypatch.setattr(K, "_latest_indexable_mtime", boom)
    k = Knowledge(tmp_path, db, autorebuild=False)
    k._ensure_index_sync()  # must not walk


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_tooling_mtime_walk_is_memoised_on_git_state(tmp_path: Path, monkeypatch):
    root = tmp_path / "tool"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("one", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")
    walks: list[int] = []
    original = indexer._latest_tooling_mtime

    def counting(roots):
        walks.append(1)
        return original(roots)

    monkeypatch.setattr(indexer, "_latest_tooling_mtime", counting)
    indexer._TOOLING_MTIME_MEMO.clear()
    first = indexer.index_commit(tmp_path, extra_roots=[("tool", root)])
    assert indexer.index_commit(tmp_path, extra_roots=[("tool", root)]) == first
    assert len(walks) == 1  # unchanged checkout: no second walk
    time.sleep(0.02)
    (root / "docs" / "b.md").write_text("two", encoding="utf-8")  # untracked edit shows in git status
    second = indexer.index_commit(tmp_path, extra_roots=[("tool", root)])
    assert len(walks) == 2 and second != first
    time.sleep(0.02)
    (root / "docs" / "b.md").write_text("two, edited again", encoding="utf-8")  # same status line, new mtime
    assert indexer.index_commit(tmp_path, extra_roots=[("tool", root)]) != second
    assert len(walks) == 3


def test_capabilities_never_block_on_a_rebuild(tmp_path: Path, monkeypatch):
    db = tmp_path / "k.db"
    _build(db)
    tools = tmp_path / "tools"
    tools.mkdir()
    revision = {"value": "rev1 2026-12-01"}
    release = threading.Event()
    builds: list[int] = []

    def fake_build(roots):
        builds.append(1)
        if len(builds) > 1:
            release.wait(10)
        return [capability_catalog.Capability("tools", "Tools", "skill", f"cap{len(builds)}", "s", "documented", "p")]

    monkeypatch.setattr(capability_catalog, "root_revision", lambda root: revision["value"])
    monkeypatch.setattr(capability_catalog, "build_catalog", fake_build)
    k = Knowledge(tmp_path, db, autorebuild=False, extra_roots=[("tools", tools)])
    assert [c.name for c in k.capabilities()] == ["cap1"]  # first build is waited for
    assert Path(f"{db}.capabilities.json").exists()

    revision["value"] = "rev2 2026-12-02"
    object.__setattr__(k, "_capabilities", (0.0, *k._capabilities[1:]))  # past the 60 s throttle
    started = time.monotonic()
    assert [c.name for c in k.capabilities()] == ["cap1"]  # stale served while rebuilding
    assert time.monotonic() - started < 2
    release.set()
    k._capability_build.join(5)
    object.__setattr__(k, "_capabilities", (0.0, *k._capabilities[1:]))
    assert [c.name for c in k.capabilities()] == ["cap2"]

    # A new process starts from the persisted catalog instead of rebuilding.
    builds.clear()
    fresh = Knowledge(tmp_path, db, autorebuild=False, extra_roots=[("tools", tools)])
    assert [c.name for c in fresh.capabilities()] == ["cap2"]
    assert builds == []
