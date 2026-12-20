from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import time
import sqlite3
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .formatting import block, bullets, heading, section, small
from .vault_index import refresh_vault_indexes, vault_indexes_are_stale

LOGGER = logging.getLogger("chaosx.knowledge")

# Knowledge is a frozen dataclass, so this cache lives at module level: (db path, doc path) -> lowercased text.
_DOC_CONTENT_CACHE: dict[tuple[str, str], str] = {}
# Documents that describe a bundled route say it in their own words ("Installs it for you", "part of the …
# toolkit", "the installer script sets it up"). The excerpt used to jump straight to the manual steps, so the
# answer told people to download the zip even when a tool exists that wires the component up for them.
_BUNDLED_ROUTE_RE = re.compile(
    r"(?i)(installs? (?:it|this|them|everything) for you|part of the [^\n]{0,40}toolkit|"
    r"installer (?:app|script|that)|sets? (?:it|this|them|everything) up for you)"
)

from .indexer import (
    CatalogReadError,
    INDEX_SCHEMA_VERSION,
    VAULT_ALLOWED_ROOTS,
    catalog_fingerprint,
    connect,
    index_commit,
    iter_indexable_files,
    iter_qoder_indexable_files,
    iter_vault_indexable_files,
    rebuild_index,
    refresh_tooling_roots,
    tooling_tokens,
    _latest_tooling_mtime,
)
from . import capability_catalog

MAX_EXCERPT_CHARS = 1400
PRIVATE_SOURCE_CLASSES = {"accepted_source_specification", "planning_document"}
PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES = {"agent_skill_or_contract"}
_INDEX_WRITE_LOCK = threading.Lock()
MAX_CONTEXT_CHARS = 6000
# Last-resort fallback for public asks: guaranteed-hit digest terms so the
# answering model always gets real docs/notes/code ground truth from the index
# instead of answering from memory.
PUBLIC_ASK_DIGEST_QUERY = '"chaos redux" OR chaos_redux OR hoi4 OR event OR scenario OR mod OR mechanic OR focus'
# Freshness checks must never block a command: the check itself (git commit,
# workbook hash) runs at most this often, and the expensive full-repo mtime
# walk happens on a background thread (see FULL_FRESHNESS_CHECK_SECONDS).
INDEX_FRESHNESS_CHECK_SECONDS = 60.0
# How often the background freshness worker performs the full indexable-file
# walk. Between full walks it relies on the much cheaper commit/workbook
# fingerprint, so uncommitted working-tree edits appear within this window
# while commands never pay for the walk.
FULL_FRESHNESS_CHECK_SECONDS = 300.0
# A public answer must never wait for the capability catalog to be rebuilt (reading every tooling file took ~90 s
# on the 1 GB host after a tooling pull). A stale catalog is served while the rebuild runs on a thread; only the
# very first build, with nothing cached in memory or on disk, is waited for, and only this long.
CAPABILITY_FIRST_BUILD_WAIT_SECONDS = 8.0


def _fuzzy_name_row(conn, table: str, value: str):
    """Find the best catalog row by word-overlap on the name column (index 2).

    Handles multi-word name queries that fail the substring LIKE (e.g.
    "civil war namibia" -> "Namibian Civil War"). Matches when at least half
    the query words (min 2) appear in a row's name; returns the best-scoring
    row or None.
    """
    words = [w for w in re.split(r"\W+", (value or "").casefold()) if len(w) > 1]
    if len(words) < 2:
        return None
    rows = conn.execute(f"SELECT * FROM {table}").fetchall()
    best = None
    best_score = 0
    for row in rows:
        name = str(row[2] or "").casefold()
        score = sum(1 for word in words if word in name)
        if score > best_score:
            best, best_score = row, score
    threshold = max(2, (len(words) + 1) // 2)
    return best if best_score >= threshold else None


@dataclass(frozen=True)
class Knowledge:
    repo: Path
    db_path: Path
    vault_path: Path | None = None
    qoder_path: Path | None = None
    catalog_repo: Path | None = None
    # False on a host that serves an index built somewhere else (the PC's working tree, where the authoritative
    # corpus and catalog live). Staleness then means "the index came from a different revision", and rebuilding it
    # locally would index this host's copy instead and silently drop documents that only exist in the other tree —
    # which is how the interim host lost its zombie-outbreak knowledge. An empty index is still built, so the bot
    # can never run with no knowledge at all.
    autorebuild: bool = True
    extra_roots: list[tuple[str, Path]] | None = None
    _last_freshness_check: float = field(default=0.0, init=False, repr=False, compare=False)
    _last_full_freshness: float = field(default=0.0, init=False, repr=False, compare=False)
    _refresh_in_flight: bool = field(default=False, init=False, repr=False, compare=False)
    _refresh_thread: Any = field(default=None, init=False, repr=False, compare=False)
    _refresh_error: BaseException | None = field(default=None, init=False, repr=False, compare=False)
    _capabilities: Any = field(default=None, init=False, repr=False, compare=False)
    _capability_build: Any = field(default=None, init=False, repr=False, compare=False)
    _warm_started: bool = field(default=False, init=False, repr=False, compare=False)

    def ensure_index(self) -> None:
        now = datetime.now(tz=timezone.utc).timestamp()
        if now - self._last_freshness_check < INDEX_FRESHNESS_CHECK_SECONDS:
            return
        object.__setattr__(self, "_last_freshness_check", now)
        conn = connect(self.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
        finally:
            conn.close()
        if count == 0:
            # Nothing to serve yet: the first build must complete before any
            # lookup can return content.
            self._ensure_index_sync()
            return
        self._start_warmup()
        if self._refresh_in_flight:
            return
        object.__setattr__(self, "_refresh_in_flight", True)
        thread = threading.Thread(
            target=self._refresh_worker, name="chaosx-index-refresh", daemon=True
        )
        # The handle and the error are kept so a caller (a test, or a future health check) can wait for the
        # rebuild and see why it failed instead of polling the database and guessing.
        object.__setattr__(self, "_refresh_thread", thread)
        thread.start()

    def _refresh_worker(self) -> None:
        # A manual rebuild holds the write lock; the refresh must wait its turn instead of dying with a traceback
        # and leaving `_refresh_in_flight` looking like a crash to anyone reading the log.
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                self._ensure_index_sync()
                object.__setattr__(self, "_refresh_error", None)
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == attempts:
                    object.__setattr__(self, "_refresh_error", exc)
                    print(f"[index] refresh gave up after {attempt} attempt(s): {exc}", flush=True)
                    break
                time.sleep(20 * attempt)
            except BaseException as exc:  # recorded, then re-raised so the thread reports it too
                object.__setattr__(self, "_refresh_error", exc)
                raise
        object.__setattr__(self, "_refresh_in_flight", False)

    def _refresh_changed_tooling(self, old_commit: str, new_commit: str) -> list[str]:
        """Re-index the tooling roots whose fingerprint moved; return their names."""
        old, new = tooling_tokens(old_commit), tooling_tokens(new_commit)
        changed = [(name, root) for name, root in (self.extra_roots or []) if name in new and old.get(name) != new[name]]
        if not changed:
            return []
        written = refresh_tooling_roots(self.db_path, changed, old_commit=old_commit, new_commit=new_commit)
        _ASK_CONTEXT_CACHE.clear()
        _DOC_CONTENT_CACHE.clear()
        object.__setattr__(self, "_capabilities", None)
        print(f"[index] refreshed tooling roots {[n for n, _ in changed]}: {written} docs", flush=True)
        return [name for name, _root in changed]

    def _start_warmup(self) -> None:
        """Load what every public answer needs (doc map, capability catalog) once, off the request path."""
        if self._warm_started:
            return
        object.__setattr__(self, "_warm_started", True)
        threading.Thread(target=self._warmup_worker, name="chaosx-knowledge-warmup", daemon=True).start()

    def _warmup_worker(self) -> None:
        started = time.monotonic()
        try:
            conn = connect(self.db_path)
            try:
                docs = _public_doc_map(conn, self.db_path)
            finally:
                conn.close()
            self.capabilities()
            print(
                f"[knowledge] warm: {len(docs.docs)} docs mapped in {time.monotonic() - started:.1f}s",
                flush=True,
            )
        except Exception as exc:  # warming is an optimisation; a lookup still loads what it needs itself
            print(f"[knowledge] warm-up skipped: {type(exc).__name__}: {exc}", flush=True)

    def capabilities(self) -> list:
        """The capability catalog for the tooling roots, rebuilt when any root's revision changes.

        Never blocks an answer on a rebuild: a changed revision starts a background build and the previous catalog
        (in memory, or persisted beside the database across restarts) is served until it finishes. Only when no
        catalog exists at all does a caller wait, for at most ``CAPABILITY_FIRST_BUILD_WAIT_SECONDS``.
        """
        roots = [(name, Path(root)) for name, root in (self.extra_roots or [])]
        if not roots:
            return []
        now = time.time()
        cached = getattr(self, "_capabilities", None)
        if cached and now - cached[0] < 60:
            return cached[2]
        revisions = {name: capability_catalog.root_revision(root) for name, root in roots}
        if cached is None:
            cached = self._load_persisted_capabilities()
            if cached is not None:
                object.__setattr__(self, "_capabilities", cached)
        if cached and cached[1] == revisions:
            object.__setattr__(self, "_capabilities", (now, revisions, cached[2], cached[3]))
            return cached[2]
        build = self._start_capability_build(roots, revisions)
        if cached:
            return cached[2]
        build.join(CAPABILITY_FIRST_BUILD_WAIT_SECONDS)
        fresh = getattr(self, "_capabilities", None)
        return fresh[2] if fresh else []

    def _start_capability_build(self, roots: list[tuple[str, Path]], revisions: dict[str, str]) -> threading.Thread:
        with _CAPABILITY_BUILD_LOCK:
            running = getattr(self, "_capability_build", None)
            if running is not None and running.is_alive():
                return running
            thread = threading.Thread(
                target=self._build_capabilities,
                args=(roots, revisions),
                name="chaosx-capability-catalog",
                daemon=True,
            )
            object.__setattr__(self, "_capability_build", thread)
            thread.start()
            return thread

    def _build_capabilities(self, roots: list[tuple[str, Path]], revisions: dict[str, str]) -> None:
        try:
            catalog = capability_catalog.build_catalog(roots)
        except Exception as exc:  # keep serving the previous catalog
            print(f"[capabilities] rebuild failed: {type(exc).__name__}: {exc}", flush=True)
            return
        dates = {name: rev.split(" ", 1)[1] for name, rev in revisions.items() if " " in rev}
        object.__setattr__(self, "_capabilities", (time.time(), revisions, catalog, dates))
        self._persist_capabilities(revisions, catalog, dates)

    def _capability_cache_path(self) -> Path:
        return Path(f"{self.db_path}.capabilities.json")

    def _persist_capabilities(self, revisions: dict[str, str], catalog: list, dates: dict[str, str]) -> None:
        path = self._capability_cache_path()
        try:
            payload = {
                "version": 1,
                "revisions": revisions,
                "dates": dates,
                "entries": [dataclasses.asdict(entry) for entry in catalog],
            }
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:  # a cache that cannot be written only costs a rebuild after a restart
            print(f"[capabilities] could not persist catalog: {type(exc).__name__}: {exc}", flush=True)

    def _load_persisted_capabilities(self):
        path = self._capability_cache_path()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("version") != 1:
                return None
            catalog = [capability_catalog.Capability(**entry) for entry in payload["entries"]]
            # Timestamp 0: the revisions are re-checked on the next call, so a stale file starts a rebuild.
            return (0.0, dict(payload["revisions"]), catalog, dict(payload.get("dates") or {}))
        except FileNotFoundError:
            return None
        except Exception as exc:
            print(f"[capabilities] ignoring unreadable catalog cache: {type(exc).__name__}: {exc}", flush=True)
            return None

    def capability_context(self, query: str, limit: int = 6) -> str:
        try:
            catalog = self.capabilities()
            entries = capability_catalog.match(catalog, query, limit=limit)
            dates = (getattr(self, "_capabilities", None) or (0, {}, [], {}))[3]
            return capability_catalog.render(entries, freshness=dates)
        except Exception as exc:  # the catalog is an aid; retrieval must still answer without it
            print(f"[capabilities] lookup failed: {type(exc).__name__}: {exc}", flush=True)
            return ""

    def _refresh_vault_indexes_if_stale(self) -> bool:
        """Regenerate the vault's index files when a deletion left stale listings behind.

        Hoops (2026-09-24): "the bot shouldn't use deleted information ever". Note-level rows are pruned
        by the rebuild (it deletes and re-reads), but the index files are only regenerated on a capture,
        so a human deleting notes in Obsidian used to leave listings the bot then quoted as fact.
        """
        if not self.vault_path or not Path(self.vault_path).exists():
            return False
        try:
            if not vault_indexes_are_stale(vault_path=Path(self.vault_path)):
                return False
            refresh_vault_indexes(
                vault_path=Path(self.vault_path),
                reason="Regenerated automatically: an index listed notes that no longer exist.",
            )
        except Exception as exc:  # never block a lookup on vault housekeeping
            LOGGER.warning("vault index refresh skipped: %s", exc)
            return False
        return True

    def _ensure_index_sync(self) -> None:
        # The background refresh thread and the tooling-sync worker both land here; two index writers in one
        # process only queue on the sqlite lock and the loser died with `database is locked`.
        with _INDEX_WRITE_LOCK:
            self._ensure_index_sync_locked()

    def _ensure_index_sync_locked(self) -> None:
        now = datetime.now(tz=timezone.utc).timestamp()
        vault_indexes_refreshed = self._refresh_vault_indexes_if_stale()
        conn = connect(self.db_path)
        try:
            meta = dict(conn.execute("SELECT key, value FROM index_meta").fetchall())
            count = conn.execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
            scenarios = conn.execute("SELECT COUNT(*) FROM catalog_scenarios").fetchone()[0]
        finally:
            conn.close()
        indexed_at = _float_meta(meta.get("indexed_at"))
        current_commit = index_commit(self.repo, self.vault_path, self.qoder_path, self.extra_roots)
        catalog_root = self.catalog_repo or self.repo
        current_catalog_fingerprint = catalog_fingerprint(catalog_root)
        latest_source_mtime = 0.0
        # The full walk (~40k files through pathlib, close to a minute of CPU on the 1 GB host) only matters when
        # this host may rebuild: with autorebuild off, a moved mtime can trigger nothing — the tooling refresh
        # below is driven by the commit fingerprint alone — so the walk would only compete with answers.
        if self.autorebuild and now - self._last_full_freshness >= FULL_FRESHNESS_CHECK_SECONDS:
            latest_source_mtime = max(
                _latest_indexable_mtime(self.repo),
                _latest_vault_indexable_mtime(self.vault_path),
                _latest_qoder_indexable_mtime(self.qoder_path),
                _latest_tooling_mtime(self.extra_roots or []),
                _latest_catalog_mtime(catalog_root),
            )
            object.__setattr__(self, "_last_full_freshness", now)
        needs_rebuild = (
            count == 0
            or scenarios == 0
            or meta.get("schema_version") != INDEX_SCHEMA_VERSION
            or meta.get("commit_sha") != current_commit
            or meta.get("catalog_fingerprint") != current_catalog_fingerprint
            or (latest_source_mtime > indexed_at)
            or vault_indexes_refreshed
        )
        if needs_rebuild and not self.autorebuild and count > 0 and scenarios > 0:
            # Serving an index built elsewhere: leave the mod/vault corpus alone rather than replacing it with this
            # host's revision — but the tooling clones here ARE authoritative, so their rows follow the clones.
            self._refresh_changed_tooling(meta.get("commit_sha") or "", current_commit)
            return
        if needs_rebuild:
            try:
                rebuild_index(
                    self.repo,
                    self.db_path,
                    self.vault_path,
                    catalog_repo=self.catalog_repo,
                    qoder_path=self.qoder_path,
                    extra_roots=self.extra_roots,
                )
            except CatalogReadError:
                if count == 0 or scenarios == 0:
                    raise
                # Excel can briefly replace the workbook while saving. Keep the
                # last complete index and retry naturally on the next command.
                return
        object.__setattr__(self, "_last_freshness_check", now)

    def status(self) -> str:
        self.ensure_index()
        conn = connect(self.db_path)
        try:
            docs = conn.execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
            events = conn.execute("SELECT COUNT(*) FROM catalog_events").fetchone()[0]
            repeatable_events = conn.execute("SELECT COUNT(*) FROM catalog_events WHERE type LIKE '%Repeatable%'").fetchone()[0]
            fire_once_events = conn.execute("SELECT COUNT(*) FROM catalog_events WHERE type LIKE '%Fire-Once%'").fetchone()[0]
            major_events = conn.execute("SELECT COUNT(*) FROM catalog_events WHERE type LIKE '%Major%'").fetchone()[0]
            scenarios = conn.execute("SELECT COUNT(*) FROM catalog_scenarios").fetchone()[0]
            clusters = conn.execute("SELECT COUNT(*) FROM catalog_clusters").fetchone()[0]
            status_rows = conn.execute("SELECT COALESCE(NULLIF(status, ''), 'Unmarked') AS status, COUNT(*) FROM catalog_events GROUP BY 1 ORDER BY COUNT(*) DESC, status LIMIT 6").fetchall()
        finally:
            conn.close()
        status_text = ", ".join(f"{name}: {count}" for name, count in status_rows) or "none"
        return (
            "## Chaos Redux catalog status\n"
            f"- Events: `{events}` total\n"
            f"- Repeatable events: `{repeatable_events}`\n"
            f"- Fire-once events: `{fire_once_events}`\n"
            f"- Major events: `{major_events}`\n"
            f"- Triggerable scenarios: `{scenarios}`\n"
            f"- Clusters: `{clusters}`\n"
            f"- Indexed docs/files: `{docs}`\n"
            f"- Event status breakdown: {status_text}\n"
        )

    def testing_queue(self) -> str:
        """Every event marked `Needs Testing`, one compact line each.

        Hoops (2026-09-24): "you should be able to select any event that is currently marked as needing
        testing" - the list used to stop at the first few. Rows stay compact on purpose so the whole
        queue fits in one message as the catalog grows; the ballot below the message holds the voting.
        """
        self.ensure_index()
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT event_id, name, type, cluster_id
                FROM catalog_events
                WHERE status LIKE '%Needs Testing%'
                ORDER BY CAST(event_id AS INTEGER)
                """
            ).fetchall()
            others = {
                family: conn.execute(
                    f"SELECT COUNT(*) FROM catalog_{family}s WHERE status LIKE '%Needs Testing%'"
                ).fetchone()[0]
                for family in ("scenario", "cluster")
            }
        finally:
            conn.close()
        if not rows:
            return block(
                heading("Testing queue", "🕹️"),
                small("No events are currently marked `Needs Testing` in the catalog."),
            )
        lines: list[str] = []
        used = 0
        for event_id, name, type_, cluster_id in rows:
            line = f"`Event {int(event_id):03d}` **{name}**"
            if type_:
                line += f" - {type_}"
            if used + len(line) > 1700 and lines:
                break
            lines.append(line)
            used += len(line) + 1
        hidden = len(rows) - len(lines)
        return block(
            heading(f"Testing queue - {len(rows)} event(s)", "🕹️"),
            bullets(lines),
            small(f"and {hidden} more - the ballot below lists every one.") if hidden else None,
            small(
                f"Also on the ballot: {others['scenario']} scenario(s), {others['cluster']} cluster(s), "
                "plus anything a member nominates - testing is not only about events."
            ),
            small(
                "Pick any event, play it, then use `/playtest report` with the event ID and what happened. "
                "Vote on what gets tested next with the button below."
            ),
        )

    def testing_candidate_count(self) -> int:
        """How many candidates are on the ballot across every family."""
        try:
            return sum(len(items) for items in self.testing_candidates().values())
        except Exception:
            return 0

    def testing_candidates(self) -> dict[str, list[tuple[str, str, str]]]:
        """Every object currently marked `Needs Testing`, grouped by family.

        Hoops (2026-09-24): the poll used to show only the first five events. This returns the whole
        ballot - all events, scenarios and clusters whose catalog status says Needs Testing - and the
        caller pages it because Discord allows 25 options per select.

        Each entry is ``(vote key, label carrying the catalog ID, detail line)``: the ID has to be on
        screen because a tester quotes it in `/playtest report`.
        """
        from .testing_poll import candidate_detail, candidate_key, candidate_label

        self.ensure_index()
        grouped: dict[str, list[tuple[str, str, str]]] = {"event": [], "scenario": [], "cluster": []}
        queries = {
            "event": ("catalog_events", "event_id", "name"),
            "scenario": ("catalog_scenarios", "scenario_id", "name"),
            "cluster": ("catalog_clusters", "cluster_id", "name"),
        }
        conn = connect(self.db_path)
        try:
            for kind, (table, id_column, name_column) in queries.items():
                extra_columns = ", type, cluster_id" if kind == "event" else ""
                try:
                    rows = conn.execute(
                        f"SELECT {id_column}, {name_column}{extra_columns} FROM {table} "
                        f"WHERE status LIKE '%Needs Testing%' "
                        f"ORDER BY CAST({id_column} AS INTEGER), {name_column}"
                    ).fetchall()
                except sqlite3.Error:
                    continue
                for row in rows:
                    ident, name = row[0], row[1]
                    detail = ""
                    if kind == "event":
                        type_ = str(row[2] or "").strip() if len(row) > 2 else ""
                        cluster_id = str(row[3] or "").strip() if len(row) > 3 else ""
                        detail = " · ".join(
                            part for part in (type_, f"cluster {cluster_id}" if cluster_id else "") if part
                        )
                    grouped[kind].append(
                        (
                            candidate_key(kind, str(ident)),
                            candidate_label(kind, ident, name),
                            candidate_detail(kind, detail),
                        )
                    )
        finally:
            conn.close()
        return grouped

    def search(self, query: str, scope: str = "all", limit: int = 5, show_evidence: bool = False) -> str:
        self.ensure_index()
        safe_query = _fts_query(product_alias_query(query))
        conn = connect(self.db_path)
        try:
            params: list[object] = [safe_query]
            where = "source_docs_fts MATCH ?"
            if not show_evidence:
                where += " AND d.source_class NOT IN ({})".format(",".join("?" for _ in PRIVATE_SOURCE_CLASSES))
                params.extend(sorted(PRIVATE_SOURCE_CLASSES))
            if scope != "all":
                where += " AND d.source_class LIKE ?"
                params.append(f"%{scope}%")
            rows = conn.execute(
                f"""
                SELECT d.path, d.source_class, d.commit_sha, d.indexed_at,
                       snippet(source_docs_fts, 2, '**', '**', ' … ', 18) AS snip,
                       bm25(source_docs_fts) AS rank
                FROM source_docs_fts
                JOIN source_docs d ON d.id = source_docs_fts.rowid
                WHERE {where}
                ORDER BY rank
                LIMIT ?
                """,
                (*params, max(limit * 4, 12)),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return f"No indexed results for `{query}`."
        # Chunked source files win FTS on keyword overlap but answer badly for "how does testing work": a paragraph
        # of a third-party module outranks the page that explains it. Unless the question is about code, whole
        # documents come first and chunks follow, so both remain reachable.
        codey = any(
            hint in query.lower()
            for hint in ("function", "code", "error", "traceback", "rust", "python", "typescript", "file", "line ", "mcp")
        )
        if not codey:
            rows = sorted(rows, key=lambda row: (1 if "#" in row[0] else 0, row[5]))[:limit]
        else:
            rows = rows[:limit]
        lines = [f"## Search results for `{query}`"]
        for i, (path, source_class, commit, indexed_at, snip, _rank) in enumerate(rows, 1):
            item = f"{i}. `{path}`\n   {snip}"
            if show_evidence:
                item += f"\n   Evidence: `{source_class}` · commit `{commit[:12]}` · synced `{_fmt_ts(indexed_at)}`"
            lines.append(item)
        return "\n".join(lines)

    def _excerpt_for_terms(
        self, path: str, terms: list[str], window: int = 900, anchors: list[str] | None = None
    ) -> str:
        """A passage from `path` centred on the most specific query term the document contains.

        FTS snippets window around the *first* match, which for a README is the badge header — the line
        that answers "how do I install this" sits 15 lines below it and never reaches the model. Anchoring
        on the longest term the document actually contains puts the answer in the window instead.
        """
        conn = connect(self.db_path)
        try:
            row = conn.execute("SELECT content FROM source_docs WHERE path = ?", (path,)).fetchone()
        finally:
            conn.close()
        if not row:
            return ""
        content = str(row[0] or "")
        if not content:
            return ""
        lowered = content.lower()
        anchor = 0
        # A caller-supplied anchor (the project term the question carried) beats the longest query word:
        # "how do I debug a crash?" centred on "debug" and never showed the crash passage at all.
        ordered = list(anchors or []) + sorted(terms, key=len, reverse=True)
        for term in ordered:
            if len(term) < 4:
                continue
            index = lowered.find(term)
            if index >= 0:
                anchor = index
                break
        start = max(0, anchor - 220)
        passage = content[start : start + window]
        passage = re.sub(r"[ \t]+", " ", passage).strip()
        excerpt = f" … {passage}" if start else passage
        # If the document itself says something else installs this for the reader, that line belongs next to
        # the manual steps — otherwise the answer leads with "download the release zip" and contradicts the
        # bundled route it recommends elsewhere.
        bundled = _BUNDLED_ROUTE_RE.search(content)
        if bundled:
            b_start = max(0, bundled.start() - 120)
            extra = " ".join(content[b_start : bundled.start() + 260].split())
            if extra and extra not in excerpt:
                excerpt = f"{extra} … {excerpt}"
        return excerpt

    def public_ask_context(
        self,
        query: str,
        limit: int = 6,
        include_sources: bool = False,
        anchors: list[str] | None = None,
    ) -> str:
        """Return internal retrieval snippets for public /ask.

        Broad ask may use specs and planning docs for accuracy, but user-facing
        answers should not expose source paths/classes/commits by default. When
        the user explicitly asks for files/sources, include repo-relative paths.
        Retrieval never returns empty on a healthy index: a precise AND query
        falls back to the looser OR query, then to a fixed project digest, so
        the answering model always has docs/notes/code ground truth to use.
        """
        self.ensure_index()
        # Retrieval costs seconds on a 27k-document index; the same question asked twice should not pay twice,
        # and a quick action re-asks the original question with a prompt appended, so repeats are common.
        # The index fingerprint is part of the key, so a rebuild (including the nightly one run by another
        # process) never serves context from the previous corpus.
        conn = connect(self.db_path)
        try:
            fingerprint = _public_doc_map(conn, self.db_path).fingerprint
        finally:
            conn.close()
        cache_key = (
            str(self.db_path), fingerprint, query.strip().casefold(), limit, bool(include_sources),
            tuple(anchors or ()),
        )
        cached = _ASK_CONTEXT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        query = product_alias_query(query)
        rows = self._public_ask_ranked_rows(query, limit)
        # BM25 ordering happily returns a strong document that never mentions the subject: "what is next on
        # the roadmap?" surfaced specs and the bot's own help video while
        # tooling/mod-setup/docs/21_roadmap_backlog.md sat outside the window. When the caller names the
        # subject, rows that actually contain it come first and the ranking fills the rest.
        if anchors:
            anchor_words = {
                token
                for anchor in anchors
                for token in str(anchor).casefold().split()
                if len(token) >= 4
            }
            if anchor_words:
                hit, rest = [], []
                for row in rows:
                    content = self._doc_content(row[0])
                    if content and any(word in content for word in anchor_words):
                        hit.append(row)
                    else:
                        rest.append(row)
                if not hit:
                    # Nothing in the ranked window mentions the subject at all: fetch documents that do
                    # rather than answering from documents that merely share vocabulary with the question.
                    for word in sorted(anchor_words):
                        extra = self._public_ask_fts_rows(f'"{word}"', 2)
                        if extra:
                            hit = extra
                            break
                rows = (hit + rest)[:limit]
        terms = expand_terms(_query_terms(query))
        snippets: list[str] = []
        total = 0
        seen_snips: set[str] = set()
        for i, (path, source_class, snip, _rank) in enumerate(rows, 1):
            clean = self._excerpt_for_terms(path, terms, anchors=anchors) or _clean_snippet(snip)
            if not clean:
                continue
            # Duplicate chunks (same doc indexed under several paths) add length, not information.
            fingerprint = clean[:200]
            if fingerprint in seen_snips:
                continue
            seen_snips.add(fingerprint)
            item = f"{i}. {clean}"
            if include_sources:
                item = f"{item}\n   Source: {path} ({source_class})"
            if total + len(item) > MAX_CONTEXT_CHARS:
                break
            snippets.append(item)
            total += len(item)
        result = "\n".join(snippets)
        # What the tool repositories say exists, ahead of the ranked excerpts: BM25 ranked plan documents above the
        # 3D pipeline skill, and the answer then denied the workflow existed (Hoops, 2026-10-31).
        # What the server's own systems do (tiers, XP, testing, commands) outranks anything the
        # ranked window happened to bring back: those notes are short and authoritative.
        server_notes = self.server_note_context(query)
        if server_notes:
            result = f"{server_notes}\n\n{result}" if result else server_notes
        capabilities = self.capability_context(query)
        if capabilities:
            result = f"{capabilities}\n\n{result}" if result else capabilities
        if len(_ASK_CONTEXT_CACHE) > 128:
            _ASK_CONTEXT_CACHE.clear()
        _ASK_CONTEXT_CACHE[cache_key] = result
        return result

    def server_note_context(self, query: str) -> str:
        """The note that documents ChaosX's own systems, when the question is about the server itself.

        BM25 prefers an event spec that says "chaos tiers" once over the note that defines the
        ladder, so "how do tiers work" came back as "I don't know" (Hoops, 2026-11-02).
        """
        if not _is_server_question(query):
            return ""
        terms = [t for t in _query_terms(query) if len(t) > 2]
        if not terms:
            return ""
        conn = connect(self.db_path)
        try:
            # The path filter runs on the doc map: `path LIKE 'vault/Systems/%'` cannot use the path index
            # (LIKE is case-insensitive) and scanned the whole document table, ~110 MB cold on the host.
            docs = _public_doc_map(conn, self.db_path)
            ids = [
                doc_id for doc_id, (path, _cls) in docs.docs.items() if _sql_like("vault/Systems/%", path)
            ]
            rows = (
                conn.execute(
                    f"SELECT path, content FROM source_docs WHERE id IN ({', '.join('?' for _ in ids)}) ORDER BY id",
                    ids,
                ).fetchall()
                if ids
                else []
            )
        finally:
            conn.close()
        scored: list[tuple[int, str]] = []
        for path, content in rows:
            body = (content or "").casefold()
            if not body:
                continue
            hits = sum(body.count(term) for term in terms)
            hits += 8 * sum(1 for term in terms if term in path.casefold())
            if hits:
                scored.append((hits, path))
        if not scored:
            return ""
        scored.sort(reverse=True)
        parts: list[str] = []
        budget = 3400
        for _hits, path in scored[:1]:
            excerpt = self._matching_paragraphs(path, terms, budget=budget)
            if not excerpt:
                continue
            item = f"{path}\n{excerpt}"
            parts.append(item)
            budget -= len(item)
            if budget <= 0:
                break
        return "\n\n".join(parts)

    def _matching_paragraphs(self, path: str, terms: list[str], *, budget: int = 3400) -> str:
        """The paragraphs of a note that mention the question's terms, in document order."""
        conn = connect(self.db_path)
        try:
            row = conn.execute("SELECT content FROM source_docs WHERE path = ?", (path,)).fetchone()
        finally:
            conn.close()
        content = (row[0] if row else "") or ""
        if not content:
            return ""
        # A short note fits as it is: the whole thing beats picking it apart.
        if len(content) <= budget:
            return content.strip()
        blocks = [block.strip() for block in content.split("\n\n") if block.strip()]
        ranked = []
        for index, block in enumerate(blocks):
            hits = sum(block.count(term) for term in terms)
            if hits:
                ranked.append((hits, index, block))
        if not ranked:
            return ""
        keep: set[int] = set()
        used = 0
        for _hits, index, block in sorted(ranked, key=lambda r: (-r[0], r[1])):
            if used + len(block) > budget:
                continue
            keep.add(index)
            used += len(block)
            if used >= budget * 0.95:
                break
        return "\n\n".join(blocks[i] for i in sorted(keep))

    def _doc_content(self, path: str) -> str:
        """Lowercased document text, or "" when the path is gone."""
        key = (str(self.db_path), path)
        if key in _DOC_CONTENT_CACHE:
            return _DOC_CONTENT_CACHE[key]
        conn = connect(self.db_path)
        try:
            row = conn.execute("SELECT content FROM source_docs WHERE path = ?", (path,)).fetchone()
        finally:
            conn.close()
        text = (row[0] or "").casefold() if row else ""
        if len(_DOC_CONTENT_CACHE) > 512:
            _DOC_CONTENT_CACHE.clear()
        _DOC_CONTENT_CACHE[key] = text
        return text

    def _public_ask_ranked_rows(self, query: str, limit: int) -> list[tuple]:
        """Best available retrieval for a natural-language question, never empty.

        Order: the query as phrases longest-first, then all meaningful terms, then any single
        meaningful term, then files NAMED after the subject (a file's head is rarely its answer, so
        this only fills gaps), then a fixed digest so the answerer always has ground truth. Results
        are spread across source folders: keyword-stuffed headers otherwise crowd out short, on-topic
        documents.
        """
        query = product_alias_query(query)
        server_q = _is_server_question(query)
        base_terms = _query_terms(query)
        terms = expand_terms(base_terms)
        rows: list[tuple] = []
        seen: set[str] = set()
        per_source: dict[str, int] = {}

        def _source_of(doc_path: str) -> str:
            parts = doc_path.split("/")
            if parts[0] in ("vault", "docs", "tooling") and len(parts) > 1:
                return "/".join(parts[:2])
            return parts[0]

        def take(candidates, cap: int = 0, per_source_cap: int = 2) -> None:
            # Authority is a within-stage tiebreak: a curated vault copy outranks a raw ingest of the same
            # text, but a later stage can never jump ahead of an earlier one (phrase beats digest).
            ordered = sorted(candidates, key=_row_sort_key)
            for row in ordered:
                if len(rows) >= limit:
                    return
                if cap and len(rows) >= cap:
                    return
                if row[0] in seen:
                    continue
                source = _source_of(row[0])
                if per_source_cap and per_source.get(source, 0) >= per_source_cap:
                    continue
                seen.add(row[0])
                rows.append(row)
                per_source[source] = per_source.get(source, 0) + 1

        # 1. Phrases, longest first: "zombie outbreak" before its individual words. FTS snippets
        #    window around the matched terms, which is what the answering model actually needs.
        #    `take` adds nothing once the answer is full, so a query whose rows could not be used is not run.
        if len(base_terms) >= 2:
            for size in range(min(4, len(base_terms)), 1, -1):
                for start in range(0, len(base_terms) - size + 1):
                    if len(rows) >= limit:
                        break
                    phrase = '"' + " ".join(base_terms[start : start + size]) + '"'
                    take(self._public_ask_fts_rows(phrase, limit, server_question=server_q))
                if len(rows) >= limit:
                    break
        # 2. All terms, then any term — each only if the earlier stage left gaps. The loosest query is the
        #    expensive one (it scores every document that shares a single word), so it must not run once the
        #    stricter stages have already filled the answer.
        if terms and len(rows) < limit:
            take(self._public_ask_fts_rows(" AND ".join(f'"{t}"' for t in terms[:8]), limit, server_question=server_q))
        if terms and len(rows) < limit:
            # Deeper pool for the loosest query so the per-source cap has a spread to choose from.
            take(self._public_ask_fts_rows(" OR ".join(f'"{t}"' for t in terms[:10]), limit * 4, server_question=server_q))
        # 3. Filename matches, but only to fill gaps: a file's head is usually not its answer, so
        #    this must never displace a matched-region snippet above.
        if len(rows) < limit:
            take(self._public_ask_path_rows(terms, max(2, limit // 2)))
        # 4. Guaranteed baseline — only when the stages above left gaps (it matches most of the corpus).
        if len(rows) < limit:
            digest = self._public_ask_fts_rows(PUBLIC_ASK_DIGEST_QUERY, limit)
            take(digest, per_source_cap=1)
            if not rows:  # never hand the answerer an empty context
                take(digest, per_source_cap=0)
        return rows

    def commit_sha(self) -> str:
        """The revision the shipped index was built from. Used to stamp cached answers."""
        cached = getattr(self, "_commit_sha_cache", None)
        if cached is not None:
            return cached
        conn = connect(self.db_path)
        try:
            row = conn.execute("SELECT value FROM index_meta WHERE key = 'commit_sha'").fetchone()
        finally:
            conn.close()
        value = str(row[0]) if row else ""
        # Knowledge is a frozen dataclass (its config must not drift mid-run), so a cache goes in
        # through object.__setattr__. Assigning the field normally raised FrozenInstanceError inside
        # /ask, which surfaced to members as "the command failed".
        object.__setattr__(self, "_commit_sha_cache", value)
        return value

    def known_paths(self, *, ttl_seconds: float = 600.0) -> set[str]:
        """Every path in the index, for citation checking.

        Cached, because the index only changes on a rebuild and this is called once per answer.
        """
        now = time.time()
        cached = getattr(self, "_known_paths_cache", None)
        if cached and now - cached[0] < ttl_seconds:
            return cached[1]
        conn = connect(self.db_path)
        try:
            paths = {row[0] for row in conn.execute("SELECT path FROM source_docs")}
        finally:
            conn.close()
        object.__setattr__(self, "_known_paths_cache", (now, paths))
        return paths

    def public_ask_rows(self, query: str, limit: int = 8) -> list[tuple]:
        """The rows a public answer would be built from. Used by tests and answer telemetry."""
        return self._public_ask_ranked_rows(query, limit)

    def _public_ask_path_rows(self, terms: list[str], limit: int) -> list[tuple]:
        """Documents whose path/filename contains the query terms, best overlap first.

        The path test runs on the in-memory doc map (it used to scan every row of the document table, ~110 MB on
        the host's cold disk); only the returned rows are read, for their excerpt.
        """
        if not terms:
            return []
        conn = connect(self.db_path)
        try:
            docs = _public_doc_map(conn, self.db_path)
            patterns = [(f"%{t}%", _term_weight(t)) for t in terms]
            scored: list[tuple[int, int]] = []
            for doc_id, (path, _source_class) in docs.docs.items():  # ascending id, as the table scan was
                if doc_id in docs.excluded:
                    continue
                score = 0
                matched = False
                for pattern, weight in patterns:
                    if _sql_like(pattern, path):
                        score += weight
                        matched = True
                if matched:
                    scored.append((-score, doc_id))
            scored.sort(key=lambda item: item[0])  # stable: ties keep table (id) order, as the scan did
            chosen = scored[: max(4, limit * 2)]
            if not chosen:
                return []
            window_term = max(terms, key=len).lower()
            ids = [doc_id for _rank, doc_id in chosen]
            snips = dict(
                conn.execute(
                    f"""
                    SELECT id,
                           substr(
                               replace(replace(content, char(10), ' '), char(13), ' '),
                               max(1, instr(lower(content), ?) - 300),
                               700
                           )
                    FROM source_docs WHERE id IN ({", ".join("?" for _ in ids)})
                    """,
                    (window_term, *ids),
                ).fetchall()
            )
        finally:
            conn.close()
        return [
            (docs.docs[doc_id][0], docs.docs[doc_id][1], snips.get(doc_id, ""), rank)
            for rank, doc_id in chosen
            if doc_id in snips
        ]

    def _public_ask_fts_rows(self, safe_query: str, limit: int, *, server_question: bool = False) -> list[tuple]:
        conn = connect(self.db_path)
        try:
            docs = _public_doc_map(conn, self.db_path)
            cache_key = (str(self.db_path), docs.fingerprint, safe_query, limit, bool(server_question))
            cached = _FTS_ROWS_CACHE.get(cache_key)
            if cached is not None:
                return list(cached)
            rows = _fts_ranked_public_rows(conn, docs, safe_query, limit, bool(server_question))
        finally:
            conn.close()
        if len(_FTS_ROWS_CACHE) > 512:
            _FTS_ROWS_CACHE.clear()
        _FTS_ROWS_CACHE[cache_key] = rows
        return list(rows)

    def resolve_event_id(self, event: str) -> int | None:
        """Resolve a public event ID/name query to its numeric catalog ID."""
        self.ensure_index()
        requested_event_id = _explicit_numeric_lookup_id(event, "event")
        row = self._find_event_by_id(requested_event_id) if requested_event_id else self._find_event(event)
        if not row or row[1] is None:
            return None
        try:
            return int(row[1])
        except (TypeError, ValueError):
            return None

    def event(self, event: str, view: str = "overview", show_evidence: bool = False) -> str:
        self.ensure_index()
        requested_event_id = _explicit_numeric_lookup_id(event, "event")
        row = self._find_event_by_id(requested_event_id) if requested_event_id else self._find_event(event)
        if not row:
            if requested_event_id:
                return self._missing_event_id_message(requested_event_id)
            return self.search(event, scope="all", limit=5, show_evidence=show_evidence) + "\n\nNo exact event match; showing search results instead."
        keys = ["row_key", "event_id", "name", "details", "evo_i", "evo_ii", "evo_iii", "evo_iv", "evo_v", "world_end", "type", "cluster_id", "member_severity", "chaos_level", "status", "indexed_at"]
        data = dict(zip(keys, row))
        event_label = f"Event {data['event_id']}: {data['name']}" if data["event_id"] else f"Unassigned event idea: {data['name']}"
        evos = [("Evo I", data["evo_i"]), ("Evo II", data["evo_ii"]), ("Evo III", data["evo_iii"]), ("Evo IV", data["evo_iv"]), ("Evo V", data["evo_v"])]
        evolution_stage_count = sum(1 for _label, text in evos if text)
        has_world_end_scenario = bool((data["world_end"] or "").strip())
        chaos_level = (data["chaos_level"] or "").strip()
        lines = [
            f"## {event_label}",
            f"- Type: `{data['type'] or 'unknown'}`",
            f"- Chaos level: `{chaos_level or 'unknown'}`",
            f"- Evolution stages: `{evolution_stage_count}`",
            f"- World-end scenario(s): `{'Yes' if has_world_end_scenario else 'No'}`",
            f"- Status: `{data['status'] or 'unknown'}`",
            f"- Cluster: `{data['cluster_id'] or 'none'}`",
            f"- Member severity: `{data['member_severity'] or 'none'}`",
            "",
            data["details"][:MAX_EXCERPT_CHARS] or "No details available.",
        ]
        shown_evos = [f"- **{label}:** {text[:400]}" for label, text in evos if text]
        if shown_evos and view in {"overview", "design", "history"}:
            lines += ["", "### Evolution stages", *shown_evos]
        if data["world_end"]:
            lines += ["", "### World-end scenario", data["world_end"][:700]]
        if show_evidence:
            paths = self._entity_paths(data["event_id"], data["name"])
            if paths:
                lines += ["", "### Private source paths", *[f"- `{p}` — {sc}" for p, sc in paths[:12]]]
            lines += ["", self._footer("catalog workbook", "docs/spreadsheets/chaos_redux_events_catalog.xlsx")]
        return "\n".join(lines)

    def scenario(self, scenario: str, show_evidence: bool = False) -> str:
        self.ensure_index()
        requested_scenario_id = _explicit_numeric_lookup_id(scenario, "scenario", "scn")
        row = self._find_scenario_by_id(requested_scenario_id) if requested_scenario_id else self._find_scenario(scenario)
        if not row:
            if requested_scenario_id:
                return f"No scenario for id `{requested_scenario_id}` was found."
            return self.search(scenario, scope="all", limit=5, show_evidence=show_evidence) + "\n\nNo exact scenario match; showing public search results instead."
        keys = [
            "row_key",
            "scenario_id",
            "name",
            "details",
            "type_options",
            "intensity_scaling",
            "status",
            "indexed_at",
        ]
        data = dict(zip(keys, row))
        scenario_label = f"SCN-{int(data['scenario_id']):03d}: {data['name']}" if data["scenario_id"] else f"Unassigned scenario idea: {data['name']}"
        lines = [
            f"## {scenario_label}",
            f"- Type options: {data['type_options'] or 'Not specified'}",
            f"- Intensity scaling: {data['intensity_scaling'] or 'Not specified'}",
            f"- Status: `{data['status'] or 'unknown'}`",
            "",
            data["details"][:MAX_EXCERPT_CHARS] or "No details available.",
        ]
        if show_evidence:
            lines += ["", self._footer("scenario catalog", "docs/spreadsheets/chaos_redux_events_catalog.xlsx")]
        return "\n".join(lines)

    def cluster(self, cluster: str, show_evidence: bool = False) -> str:
        self.ensure_index()
        requested_cluster_id = _explicit_numeric_lookup_id(cluster, "cluster")
        conn = connect(self.db_path)
        try:
            if requested_cluster_id:
                row = conn.execute("SELECT * FROM catalog_clusters WHERE cluster_id = ?", (requested_cluster_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM catalog_clusters WHERE lower(name) LIKE ? ORDER BY cluster_id LIMIT 1", (f"%{cluster.lower()}%",)).fetchone()
        finally:
            conn.close()
        if not row:
            if requested_cluster_id:
                return f"No cluster for id `{requested_cluster_id}` was found."
            return f"No registered cluster match for `{cluster}`. Planned clusters without IDs remain unassigned."
        row_key, cluster_id, name, details, members, type_, chaos_level, status, indexed_at = row
        label = f"Cluster {cluster_id}: {name}" if cluster_id else f"Planned cluster idea: {name}"
        member_lines = self._cluster_member_lines(members)
        member_text = "\n".join(member_lines) if member_lines else (members or "none")
        text = (
            f"## {label}\n"
            f"- Type: `{type_ or 'unknown'}`\n"
            f"- Chaos level: `{chaos_level or 'unknown'}`\n"
            f"- Members:\n{member_text}\n"
            f"- Status: `{status or 'unknown'}`\n\n"
            f"{details or 'No details available.'}"
        )
        if show_evidence:
            text += f"\n\n{self._footer('catalog workbook', 'docs/spreadsheets/chaos_redux_events_catalog.xlsx')}"
        return text

    def _cluster_member_lines(self, members: str) -> list[str]:
        # The workbook lists one membership row per event variant ("4, 4, 4, 4, 7, 7, ..."), so the same event
        # used to be printed four times under one cluster. One line per event.
        ids = list(dict.fromkeys(str(int(i)) for i in re.findall(r"\d+", members or "")))
        if not ids:
            return []
        conn = connect(self.db_path)
        try:
            lines: list[str] = []
            for event_id in ids[:20]:
                row = conn.execute("SELECT event_id, name FROM catalog_events WHERE event_id = ?", (str(int(event_id)),)).fetchone()
                if row:
                    lines.append(f"  - `{int(row[0]):03d}` {row[1]}")
                else:
                    lines.append(f"  - `{int(event_id):03d}`")
            return lines
        finally:
            conn.close()

    def source(self, query: str, show_evidence: bool = False) -> str:
        self.ensure_index()
        paths = self._entity_paths(_extract_number(query) or query, query)
        if not paths:
            return self.search(query, limit=5, show_evidence=show_evidence)
        lines = [f"## Source map for `{query}`"]
        for path, source_class in paths[:20]:
            lines.append(f"- `{path}` — {source_class}")
        if show_evidence:
            lines.append("\nPrivate source precedence: accepted specs for intended design; implementation files for current behavior; localisation for player-facing text; catalogs for status/overview; plans as queued/dispositioned work.")
        return "\n".join(lines)

    def file_excerpt(self, rel_path: str, lines: str = "") -> str:
        path = (self.repo / rel_path).resolve()
        if not str(path).startswith(str(self.repo.resolve())):
            return "Blocked: path escapes repository root."
        if not path.exists() or not path.is_file():
            return f"File not found: `{rel_path}`"
        text = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        start, end = _parse_lines(lines, len(text))
        excerpt = "\n".join(f"{i+1}|{_redact(line)}" for i, line in enumerate(text[start:end], start))
        if len(excerpt) > 1800:
            excerpt = excerpt[:1800] + "\n… truncated"
        return f"## `{rel_path}` lines {start+1}-{end}\n```text\n{excerpt}\n```"

    def help(self, topic: str = "all") -> str:
        return (
            "## ChaosX help\n"
            "Community commands: `/ask`, `/event`, `/preview`, `/scenario`, `/cluster`, `/status`, `/playtest queue`, `/suggestion`, `/event-idea`, `/issue`, `/playtest report`.\n"
            "Commands that use AI say so in `/help`; lookup commands are usually faster for exact event, scenario, cluster, and testing info."
        )

    def _find_event(self, event: str):
        value = event.strip()
        conn = connect(self.db_path)
        try:
            number = _extract_number(value)
            if number:
                row = conn.execute("SELECT * FROM catalog_events WHERE event_id = ?", (str(int(number)),)).fetchone()
                if row:
                    return row
            row = conn.execute("SELECT * FROM catalog_events WHERE lower(name) LIKE ? ORDER BY CAST(event_id AS INTEGER) LIMIT 1", (f"%{value.lower()}%",)).fetchone()
            if row:
                return row
            return _fuzzy_name_row(conn, "catalog_events", value)
        finally:
            conn.close()

    def _missing_event_id_message(self, event_id: str) -> str:
        """Plain miss for a numeric /event id: catalog-only hints, never search or web results."""
        message = f"No Chaos Redux event with id {event_id}."
        conn = connect(self.db_path)
        try:
            ids = sorted(
                {
                    int(value)
                    for (value,) in conn.execute("SELECT event_id FROM catalog_events WHERE event_id IS NOT NULL")
                    if str(value).strip().isdigit()
                }
            )
        finally:
            conn.close()
        if not ids:
            return message
        wanted = int(event_id)
        if wanted > ids[-1]:
            return f"{message} Event ids currently go up to {ids[-1]}."
        nearest = sorted(sorted(ids, key=lambda value: (abs(value - wanted), value))[:3])
        return f"{message} Nearest ids: {', '.join(str(value) for value in nearest)}."

    def _find_event_by_id(self, event_id: str):
        conn = connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM catalog_events WHERE event_id = ?", (event_id,)).fetchone()
        finally:
            conn.close()

    def _find_scenario(self, scenario: str):
        value = scenario.strip()
        conn = connect(self.db_path)
        try:
            number = _extract_number(value)
            if number:
                row = conn.execute("SELECT * FROM catalog_scenarios WHERE scenario_id = ?", (str(int(number)),)).fetchone()
                if row:
                    return row
            row = conn.execute("SELECT * FROM catalog_scenarios WHERE lower(name) LIKE ? ORDER BY CAST(scenario_id AS INTEGER) LIMIT 1", (f"%{value.lower()}%",)).fetchone()
            if row:
                return row
            return _fuzzy_name_row(conn, "catalog_scenarios", value)
        finally:
            conn.close()

    def _find_scenario_by_id(self, scenario_id: str):
        conn = connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM catalog_scenarios WHERE scenario_id = ?", (scenario_id,)).fetchone()
        finally:
            conn.close()

    def _entity_paths(self, entity_id: str, name: str) -> list[tuple[str, str]]:
        terms = []
        if entity_id and str(entity_id).isdigit():
            n = int(entity_id)
            terms += [f"/{n:03d}_", f"/{n:03d}", f"{n:03d}_", f"Event {n}"]
        if name:
            slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
            terms += [name, slug]
        conn = connect(self.db_path)
        try:
            found: list[tuple[str, str]] = []
            for term in terms:
                rows = conn.execute("SELECT path, source_class FROM source_docs WHERE lower(path) LIKE ? OR lower(content) LIKE ? LIMIT 8", (f"%{term.lower()}%", f"%{term.lower()}%"))
                for row in rows.fetchall():
                    if row not in found:
                        found.append(row)
            return found
        finally:
            conn.close()

    def _footer(self, source_class: str, path: str) -> str:
        conn = connect(self.db_path)
        try:
            meta = dict(conn.execute("SELECT key, value FROM index_meta").fetchall())
        finally:
            conn.close()
        return f"Private source detail: {source_class} · `{path}` · commit `{meta.get('commit_sha', 'unknown')[:12]}` · synced `{_fmt_ts(meta.get('indexed_at'))}` · confidence high"


def _git(repo: Path, args: list[str]) -> str:
    try:
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return ""


def _fmt_ts(value) -> str:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return "unknown"


def _float_meta(value) -> float:
    try:
        return float(value)
    except Exception:
        return 0.0


def _latest_indexable_mtime(repo: Path) -> float:
    latest = 0.0
    for path in iter_indexable_files(repo):
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def _latest_catalog_mtime(repo: Path) -> float:
    catalog_root = repo / "docs/spreadsheets"
    candidates = [
        catalog_root / "chaos_redux_events_catalog.xlsx",
        catalog_root / "chaos_redux_events_catalog.csv",
        catalog_root / "chaos_redux_scenarios_catalog.csv",
        catalog_root / "chaos_redux_clusters_catalog.csv",
    ]
    mtimes: list[float] = []
    for path in candidates:
        try:
            mtimes.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(mtimes, default=0.0)


def _latest_vault_indexable_mtime(vault_path: Path | None) -> float:
    if not vault_path or not vault_path.exists():
        return 0.0
    latest = 0.0
    for path in iter_vault_indexable_files(vault_path):
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def _latest_qoder_indexable_mtime(qoder_path: Path | None) -> float:
    if not qoder_path or not qoder_path.exists():
        return 0.0
    latest = 0.0
    for path in iter_qoder_indexable_files(qoder_path):
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def _extract_number(value: str) -> str | None:
    m = re.search(r"\b(?:event\s*)?(\d{1,3})\b", value, re.I)
    return m.group(1) if m else None


def _explicit_numeric_lookup_id(value: str, *prefixes: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    # Any digit run is an id lookup: a long id like 999999 used to fall through to name search and then
    # to an unrelated web result instead of a plain miss.
    if re.fullmatch(r"\d{1,9}", value):
        return str(int(value))
    prefix_pattern = "|".join(re.escape(prefix) for prefix in prefixes)
    match = re.fullmatch(rf"(?i)(?:{prefix_pattern})[\s#:_-]*(\d{{1,9}})", value)
    return str(int(match.group(1))) if match else None


# Words that carry no retrieval signal. Leaving them in let a question like "what is the zombie
# outbreak super event" rank documents that only share "what/is/the" above the document about zombies.
QUERY_STOPWORDS = frozenset(
    """a an the is are was were be been being do does did doing have has had having i me my we our you
    your he she it they them this that these those what which who whom whose when where why how can
    could should would will shall may might must of in on at to for with from by about into over
    after before between under above or and but if then than so not no yes there here please tell
    known does any some about me use uses using used make makes making get gets getting need needs
    want wants work works working show shows give gives find finds look looking""".split()
)


# Community vocabulary, not the mod's own spelling. Each key maps to extra literal terms FTS should try.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "superevent": ("super", "event"),
    "super": ("superevent",),
    "focus": ("focus_tree",),
    "focus_tree": ("focus",),
    "tree": ("focus_tree",),
    "ai": ("artificial", "intelligence", "strategy"),
    "country": ("tag",),
    "tag": ("country",),
    "decision": ("decisions",),
    "localisation": ("localization", "loc"),
    "localization": ("localisation", "loc"),
    "mio": ("military_industrial_organisation",),
    "modifier": ("modifiers",),
}


# Products that were renamed: members (and older docs, videos and posts) keep using the old name, while the
# corpus moves to the new one. A question naming either one retrieves documents that use the other.
PRODUCT_NAME_ALIASES: tuple[tuple[str, ...], ...] = (
    ("agentic setup", "mod setup"),  # HOI4 Agentic Setup, formerly HOI4 Mod Setup
)


def product_alias_query(query: str) -> str:
    """The query plus every other name of a renamed product it mentions (no-op when none is named)."""
    text = query or ""
    folded = " " + " ".join(re.findall(r"[a-z0-9]+", text.casefold())) + " "
    extra: list[str] = []
    for names in PRODUCT_NAME_ALIASES:
        if any(f" {name} " in folded for name in names):
            extra.extend(name for name in names if f" {name} " not in folded and name not in extra)
    return f"{text} {' '.join(extra)}" if extra else text


def expand_terms(terms: list[str]) -> list[str]:
    """Query terms plus the vocabulary members actually use, order preserved, no duplicates."""
    expanded: list[str] = []
    for term in terms:
        for candidate in (term, *_SYNONYMS.get(term, ())):
            if candidate not in expanded:
                expanded.append(candidate)
    return expanded


# Which copy of a document to trust when several say the same thing. The vault is hand-curated, docs/ is
# generated from the repo, qoder/ is an external summary, and raw/ is machine ingest of everything.
_AUTHORITY: dict[str, int] = {"vault": 0, "docs": 1, "tooling": 2, "qoder": 2, "raw": 3}


def _authority(path: str) -> int:
    text = str(path)
    if "/" not in text:
        # Repo-root docs (README, CONTRIBUTING) are curated entry points, not incidental files.
        return 0
    return _AUTHORITY.get(text.split("/", 1)[0], 4)


def _row_sort_key(row: tuple) -> tuple[int, float]:
    """Authority first, then relevance. bm25 is lower-is-better, so both parts sort ascending."""
    rank = float(row[3]) if len(row) > 3 and row[3] is not None else 0.0
    return (_authority(row[0]), rank)


SERVER_QUESTION_HINTS = (
    "server",
    "discord",
    "chaosx",
    "bot",
    "leaderboard",
    "ladder",
    "xp",
    "chaos xp",
    "chaos meter",
    "perk",
    "tier panel",
    "my tier",
    "ballot",
    "quick action",
    "slash",
    "command",
    "help",
    "reminder",
    "hide me",
    "playtest",
    "testing",
    "testers",
    "nominate",
    "nomination",
    "idea",
    "suggestion",
    "issue",
    "warn",
    "vote",
    "title",
)


def _is_server_question(query: str) -> bool:
    """True when the question is about the Discord server/bot rather than the mod's content."""
    lowered = str(query).casefold()
    return any(hint in lowered for hint in SERVER_QUESTION_HINTS)


def _query_terms(query: str) -> list[str]:
    """Meaningful query terms, in the order the question gave them."""
    tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9_]+", query)]
    return [t for t in tokens if len(t) > 1 and t not in QUERY_STOPWORDS]


def _term_weight(term: str) -> int:
    """Longer terms are more distinctive, so they count for more in a filename match."""
    return 3 if len(term) >= 6 else 1


# Question scaffolding carries no signal: ranking on "how", "does" and "work" puts a transcript that happens to use
# those words above the page that answers the question. Content words only.
_QUERY_STOPWORDS = {
    "a", "about", "an", "and", "any", "are", "as", "at", "be", "been", "but", "by", "can", "could", "did", "do",
    "does", "doing", "for", "from", "get", "got", "has", "have", "how", "i", "if", "in", "into", "is", "it", "its",
    "just", "like", "me", "my", "no", "not", "of", "on", "or", "our", "should", "so", "some", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "to", "up", "us", "was", "we", "were", "what", "when", "where",
    "which", "who", "why", "will", "with", "work", "works", "working", "would", "you", "your",
}


_ASK_CONTEXT_CACHE: dict[tuple, str] = {}
_CAPABILITY_BUILD_LOCK = threading.Lock()


# --- Public-ask retrieval without touching the document table -------------------------------------------------
#
# Measured on the 1 GB host (slow network block volume, ~170 random 4 KiB reads/s, ~550 MB page cache, 1.4 GB DB):
# the old public-ask query joined every FTS match to `source_docs` to filter it and computed `snippet()` for every
# match before ORDER BY ... LIMIT. A six-term OR query matched ~26k documents, so it read ~105 MB of document pages
# (59 s cold, and still 70 s "warm" because that much never stays cached); the fixed digest query read ~180 MB
# (121 s) on every question. FTS alone - rowid + bm25 - reads ~3 MB for the same query (2 s cold, 0.6 s warm).
# So ranking now runs on the FTS index only; the path/source-class filter and the path weighting are applied in
# Python from an in-memory id -> (path, source_class) map loaded from the two covering indexes (a few MB), and the
# document text is read only for the handful of rows an answer actually uses. The row order is the same: the
# filter, the window size and the CASE weighting are the SQL ones, evaluated with SQLite's LIKE semantics.


@dataclass(frozen=True)
class _DocMap:
    fingerprint: tuple
    docs: dict  # id -> (path, source_class), ascending id order
    # ids a public answer may not use (PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES / vault allowlist). Stored as the
    # exclusion because it is a handful of ids, where the allowed set is the whole corpus (memory on a 1 GB host).
    excluded: frozenset

    def is_public(self, doc_id: int) -> bool:
        return doc_id in self.docs and doc_id not in self.excluded


_DOC_MAPS: dict[str, _DocMap] = {}
_DOC_MAP_LOCK = threading.Lock()
_FTS_ROWS_CACHE: dict[tuple, list[tuple]] = {}
_LIKE_RE_CACHE: dict[str, re.Pattern] = {}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _sql_like(pattern: str, text: str) -> bool:
    """``text LIKE pattern`` exactly as SQLite evaluates it: ASCII-only case folding, ``%``/``_`` wildcards."""
    if "_" not in pattern:
        lowered_pattern = pattern.translate(_ASCII_LOWER)
        lowered_text = text.translate(_ASCII_LOWER)
        pieces = lowered_pattern.split("%")
        if len(pieces) == 1:
            return lowered_text == lowered_pattern
        if not lowered_text.startswith(pieces[0]) or not lowered_text.endswith(pieces[-1]):
            return False
        position = len(pieces[0])
        end = len(lowered_text) - len(pieces[-1])
        if position > end:
            return False
        for piece in pieces[1:-1]:
            found = lowered_text.find(piece, position, end)
            if found < 0:
                return False
            position = found + len(piece)
        return True
    regex = _LIKE_RE_CACHE.get(pattern)
    if regex is None:
        body = "".join(".*" if ch == "%" else "." if ch == "_" else re.escape(ch) for ch in pattern)
        regex = re.compile(body, re.IGNORECASE | re.ASCII | re.DOTALL)
        if len(_LIKE_RE_CACHE) > 512:
            _LIKE_RE_CACHE.clear()
        _LIKE_RE_CACHE[pattern] = regex
    return regex.fullmatch(text) is not None


def _public_ask_allowed(path: str, source_class: str) -> bool:
    """The public-ask WHERE clause: excluded source classes and vault folders outside the allowlist are out."""
    if source_class in PUBLIC_ASK_EXCLUDED_SOURCE_CLASSES:
        return False
    if _sql_like("vault/%", path) and not any(
        _sql_like(f"vault/{root}/%", path) for root in sorted(VAULT_ALLOWED_ROOTS)
    ):
        return False
    return True


def _public_ask_weight(path: str, server_question: bool) -> float:
    """The path boost subtracted from bm25 (lower is better), same order of WHEN branches as before."""
    # A question about the server/bot itself is answered by the systems notes, not by an event spec that happens
    # to mention "chaos tiers" in passing; curated vault knowledge answers questions, while plans/handoffs and
    # test baselines merely repeat project words and used to win on that alone.
    if server_question and _sql_like("vault/Systems/%", path):
        return 3.0
    if _sql_like("vault/%", path):
        return 3.0
    if _sql_like("qoder/%", path):
        return 1.5
    return 0.0


def _index_fingerprint(conn: sqlite3.Connection) -> tuple:
    """Changes whenever the indexed corpus does: a rebuild, a tooling refresh, any insert.

    Every writer (rebuild, tooling refresh) stamps `index_meta`, and ids are AUTOINCREMENT, so a new document
    always raises MAX(id) (an O(log n) lookup). A deletion that slipped past both would only leave an id in the map
    that FTS can no longer return, which is harmless.
    """
    meta = tuple(
        conn.execute(
            "SELECT key, value FROM index_meta WHERE key IN "
            "('commit_sha', 'indexed_at', 'doc_count', 'tooling_refreshed_at', 'schema_version') ORDER BY key"
        ).fetchall()
    )
    top = conn.execute("SELECT MAX(id) FROM source_docs").fetchone()[0]
    return (meta, top)


def _public_doc_map(conn: sqlite3.Connection, db_path: Path) -> _DocMap:
    """id -> (path, source_class) for every indexed document, rebuilt only when the index fingerprint moves.

    Read from the path and source-class indexes, which cover these columns: a few MB instead of one table page per
    document.
    """
    fingerprint = _index_fingerprint(conn)
    key = str(db_path)
    current = _DOC_MAPS.get(key)
    if current is not None and current.fingerprint == fingerprint:
        return current
    with _DOC_MAP_LOCK:
        current = _DOC_MAPS.get(key)
        if current is not None and current.fingerprint == fingerprint:
            return current
        interned: dict[str, str] = {}
        try:
            classes = {
                doc_id: interned.setdefault(source_class, source_class)
                for doc_id, source_class in conn.execute(
                    "SELECT id, source_class FROM source_docs INDEXED BY idx_source_docs_class"
                )
            }
            path_rows = conn.execute("SELECT id, path FROM source_docs INDEXED BY idx_source_docs_path ORDER BY id")
        except sqlite3.OperationalError:  # an index went missing: correct, only slower
            classes = {
                doc_id: interned.setdefault(source_class, source_class)
                for doc_id, source_class in conn.execute("SELECT id, source_class FROM source_docs")
            }
            path_rows = conn.execute("SELECT id, path FROM source_docs ORDER BY id")
        docs: dict[int, tuple[str, str]] = {}
        excluded: set[int] = set()
        for doc_id, path in path_rows:
            source_class = classes.get(doc_id)
            if source_class is None:
                continue
            docs[doc_id] = (path, source_class)
            if not _public_ask_allowed(path, source_class):
                excluded.add(doc_id)
        del classes
        current = _DocMap(fingerprint=fingerprint, docs=docs, excluded=frozenset(excluded))
        _DOC_MAPS[key] = current
        # Ranked rows cached for the previous corpus are no longer valid.
        for cache_key in [k for k in _FTS_ROWS_CACHE if k[0] == key]:
            _FTS_ROWS_CACHE.pop(cache_key, None)
        return current


def _fts_ranked_public_rows(
    conn: sqlite3.Connection, docs: _DocMap, safe_query: str, limit: int, server_question: bool
) -> list[tuple]:
    """The public-ask FTS stage: (path, source_class, snippet, rank), best first.

    Equivalent to the former single statement - the bm25-ordered window of ``max(limit * 6, 60)`` public matches,
    re-ordered by ``rank - path weight`` and cut to ``limit`` - but the window is taken from FTS rowids, so no
    document row and no document text is read. The snippet column is empty: answers are built from
    ``_excerpt_for_terms``, which reads the full text of the few rows that are kept.
    """
    window = max(limit * 6, 60)
    picked: list[tuple[str, str, float]] = []
    cursor = conn.execute(
        "SELECT rowid, bm25(source_docs_fts) FROM source_docs_fts WHERE source_docs_fts MATCH ? "
        "ORDER BY bm25(source_docs_fts)",
        (safe_query,),
    )
    for rowid, rank in cursor:
        if rowid in docs.excluded:
            continue
        doc = docs.docs.get(rowid)
        if doc is None:  # an FTS row without a document: the old JOIN dropped it too
            continue
        path, source_class = doc
        picked.append((path, source_class, rank))
        if len(picked) >= window:
            break
    cursor.close()
    picked.sort(key=lambda row: row[2] - _public_ask_weight(row[0], server_question))
    return [(path, source_class, "", rank) for path, source_class, rank in picked[:limit]]


def _fts_query(query: str) -> str:
    # Same hyphen/quoting treatment as _fts_and_query; see its docstring.
    tokens = [token for token in re.findall(r"[A-Za-z0-9_]+", query)]
    content = [token for token in tokens if token.lower() not in _QUERY_STOPWORDS]
    chosen = content or tokens
    return " OR ".join(f'"{t}"' for t in chosen[:10]) or '""'


def _fts_and_query(query: str) -> str:
    # Hyphens are separators to the FTS5 tokenizer, but a bare hyphen-joined
    # token in MATCH (e.g. `event-5`, `mod-code`) is misparsed as a column
    # filter ("no such column: 5"/"no such column: code"). Split on hyphens
    # and quote each term so MATCH always treats them as literal terms.
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    return " AND ".join(f'"{t}"' for t in tokens[:8]) or '""'


def _trim_words(text: str, limit: int) -> str:
    """Trim to a whole word at or before `limit` so bullets never end mid-word."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}…"


def _clean_snippet(value: str) -> str:
    value = re.sub(r"\s+", " ", value or "").strip()
    value = re.sub(r"(?i)docs/[A-Za-z0-9_./-]+", "", value)
    value = re.sub(r"(?i)[A-Za-z]:[/\\][^\s`]+", "", value)
    value = re.sub(r"`[^`]*(?:docs/|/mnt/|/home/)[^`]*`", "", value)
    return value[:500].strip(" -—:;,.`")


def _parse_lines(lines: str, total: int) -> tuple[int, int]:
    if not lines:
        return 0, min(total, 80)
    m = re.match(r"(\d+)(?:-(\d+))?$", lines.strip())
    if not m:
        return 0, min(total, 80)
    start = max(1, int(m.group(1)))
    end = int(m.group(2) or start + 79)
    end = min(total, end)
    return start - 1, max(start, end)


def _redact(line: str) -> str:
    line = re.sub(r"(?i)(token|secret|password|api[_-]?key)\s*=\s*[^\s]+", r"\1=<redacted>", line)
    line = re.sub(r"[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{20,}", "<discord-token-redacted>", line)
    return line
