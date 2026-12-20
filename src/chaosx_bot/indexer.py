from __future__ import annotations

import csv
import hashlib
import os
import re
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from time import time
from zipfile import BadZipFile, ZipFile

TEXT_EXTENSIONS = {
    ".md", ".txt", ".csv", ".yml", ".yaml", ".json", ".toml", ".mod",
    ".gui", ".gfx", ".asset", ".lua",
}
TEXT_ROOTS = {
    ".agents", ".codex", "common", "docs", "events", "history", "interface",
    "localisation", "music", "sound", "paradox_wiki",
}
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", "tmp"}
VAULT_TEXT_EXTENSIONS = {".md", ".txt"}
VAULT_ALLOWED_ROOTS = {
    "Assets",
    "Content",
    "Events",
    "Planning",
    "Reference",
    "SlopX",
    "Systems",
    "Tooling",
    "concepts",
}
VAULT_SKIP_DIRS = {".git", ".obsidian", ".trash", "Archive", "Scratch", "raw", "__pycache__"}
VAULT_SKIP_FILES = {"important tokens.md", "index.md", "log.md", "SCHEMA.md", "Temp.md"}
QODER_TEXT_EXTENSIONS = {".md", ".txt"}
QODER_SKIP_DIRS = {".git", "__pycache__", ".obsidian"}
# Extra knowledge roots: agentic-modding toolchains (MCP servers, ComfyUI workflow
# packs, mod-setup kits). Indexed verbatim under `tooling/<name>/...` as public docs.
# Tooling repos are indexed for what they *do*, not only what they say: the app that detects Codex lives in
# Rust, and a docs-only index cannot explain why detection fails on macOS.
TOOLING_TEXT_EXTENSIONS = {
    ".md", ".txt", ".json", ".yml", ".yaml",
    ".rs", ".ts", ".tsx", ".js", ".mjs", ".py", ".toml", ".css", ".html",
}
TOOLING_SKIP_DIRS = {
    ".git", ".venv", "node_modules", "__pycache__", ".pytest_cache",
    "dist", "build", "coverage", "tmp",
}
EXTRA_ROOT_NAME_RE = re.compile(r"[^a-z0-9_-]+")
MAX_FILE_BYTES = 750_000
SECRET_ASSIGNMENT_RE = re.compile(r"(?i)\b(token|secret|password|api[_-]?key|authorization)\s*[:=]\s*[^\s`'\"]+")
DISCORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{20,}")
INDEX_SCHEMA_VERSION = "3"


class CatalogReadError(RuntimeError):
    """The authoritative XLSX catalog could not be read safely."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    source_class TEXT NOT NULL,
    file_type TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    mtime REAL NOT NULL,
    content_hash TEXT NOT NULL,
    indexed_at REAL NOT NULL,
    content TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_source_docs_path ON source_docs(path);
CREATE INDEX IF NOT EXISTS idx_source_docs_class ON source_docs(source_class);
CREATE VIRTUAL TABLE IF NOT EXISTS source_docs_fts USING fts5(
    path,
    source_class,
    content,
    content='source_docs',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS source_docs_ai AFTER INSERT ON source_docs BEGIN
    INSERT INTO source_docs_fts(rowid, path, source_class, content) VALUES (new.id, new.path, new.source_class, new.content);
END;
CREATE TRIGGER IF NOT EXISTS source_docs_ad AFTER DELETE ON source_docs BEGIN
    INSERT INTO source_docs_fts(source_docs_fts, rowid, path, source_class, content) VALUES('delete', old.id, old.path, old.source_class, old.content);
END;
CREATE TRIGGER IF NOT EXISTS source_docs_au AFTER UPDATE ON source_docs BEGIN
    INSERT INTO source_docs_fts(source_docs_fts, rowid, path, source_class, content) VALUES('delete', old.id, old.path, old.source_class, old.content);
    INSERT INTO source_docs_fts(rowid, path, source_class, content) VALUES (new.id, new.path, new.source_class, new.content);
END;

CREATE TABLE IF NOT EXISTS catalog_events (
    row_key TEXT PRIMARY KEY,
    event_id TEXT,
    name TEXT NOT NULL,
    details TEXT NOT NULL,
    evo_i TEXT,
    evo_ii TEXT,
    evo_iii TEXT,
    evo_iv TEXT,
    evo_v TEXT,
    world_end TEXT,
    type TEXT,
    cluster_id TEXT,
    member_severity TEXT,
    chaos_level TEXT,
    status TEXT,
    indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_scenarios (
    row_key TEXT PRIMARY KEY,
    scenario_id TEXT,
    name TEXT NOT NULL,
    details TEXT NOT NULL,
    type_options TEXT,
    intensity_scaling TEXT,
    status TEXT,
    indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_clusters (
    row_key TEXT PRIMARY KEY,
    cluster_id TEXT,
    name TEXT NOT NULL,
    details TEXT,
    members TEXT,
    type TEXT,
    chaos_level TEXT,
    status TEXT,
    indexed_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class IndexStats:
    docs: int
    events: int
    scenarios: int
    clusters: int
    commit_sha: str


def repo_commit(repo: Path) -> str:
    """HEAD sha for a repo, or "unknown" when it is not one.

    Deliberately quiet: a missing repo, a submodule, or a worktree pointer left over from another machine is
    tolerated, and git's error must not leak into test or CLI output. A stray "fatal: not a git repository" in the
    middle of a passing test run is exactly how a host move silently broke every git-derived fact (see the mod
    worktree note in the interim-host reference).
    """
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        return "unknown"


def index_commit(
    repo: Path,
    vault_path: Path | None = None,
    qoder_path: Path | None = None,
    extra_roots: list[tuple[str, Path]] | None = None,
) -> str:
    parts = [f"repo:{repo_commit(repo)}"]
    if vault_path and vault_path.exists():
        parts.append(f"vault:{repo_commit(vault_path)}")
    if qoder_path and qoder_path.exists():
        export_hash = qoder_path / ".export-hash"
        if export_hash.exists():
            try:
                parts.append("qoder:" + export_hash.read_text(encoding="utf-8", errors="replace").strip())
            except Exception:
                parts.append("qoder:mtime:" + f"{_qoder_latest_mtime(qoder_path):.3f}")
        else:
            parts.append("qoder:mtime:" + f"{_qoder_latest_mtime(qoder_path):.3f}")
    for name, root in extra_roots or []:
        parts.append(f"tooling:{name}:{_tooling_root_mtime(root):.3f}")
    return "|".join(parts)


# A tooling root's newest-mtime walk costs ~1 s per clone on the 1 GB host (~5 s for all of them), and the
# freshness check runs it every minute. For a git checkout the walk can only produce a new value after git state
# changes (a pull or reset rewrites the index, an edit shows in `git status`), so the last value is reused until
# the checkout's signature moves, and re-walked at least every TOOLING_MTIME_MAX_AGE_SECONDS as a safety net for
# ignored-but-indexable files.
TOOLING_MTIME_MAX_AGE_SECONDS = 3600.0
_TOOLING_MTIME_MEMO: dict[str, tuple[tuple, float, float]] = {}


def _git_checkout_signature(root: Path) -> tuple | None:
    """HEAD, index mtime and working-tree status of a git checkout; None when `root` is not one."""
    git_dir = root / ".git"
    if not git_dir.is_dir():
        return None
    try:
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30
        )
        status = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "status", "--porcelain", "-z", "--untracked-files=all"],
            capture_output=True,
            timeout=60,
        )
        index_mtime = (git_dir / "index").stat().st_mtime_ns
    except (OSError, subprocess.SubprocessError):
        return None
    if head.returncode != 0 or status.returncode != 0:
        return None
    # A file that is already modified or untracked keeps the same status line when edited again, so the
    # signature also carries the mtimes of the files git lists.
    changed_mtimes: list[int] = []
    for entry in status.stdout.split(b"\0"):
        name = entry[3:] if len(entry) > 3 and entry[2:3] == b" " else entry
        if not name:
            continue
        try:
            changed_mtimes.append((root / os.fsdecode(name)).stat().st_mtime_ns)
        except (OSError, ValueError):
            continue
    return (
        head.stdout.strip(),
        index_mtime,
        hashlib.sha256(status.stdout).hexdigest(),
        max(changed_mtimes, default=0),
    )


def _tooling_root_mtime(root: Path) -> float:
    """`_latest_tooling_mtime` for one root, memoised on the checkout's git signature."""
    root = Path(root)
    signature = _git_checkout_signature(root)
    if signature is None:
        return _latest_tooling_mtime([(root.name, root)])
    key = str(root.resolve())
    now = time()
    memo = _TOOLING_MTIME_MEMO.get(key)
    if memo is not None and memo[0] == signature and now - memo[2] < TOOLING_MTIME_MAX_AGE_SECONDS:
        return memo[1]
    value = _latest_tooling_mtime([(root.name, root)])
    _TOOLING_MTIME_MEMO[key] = (signature, value, now)
    return value


def _qoder_latest_mtime(qoder_path: Path) -> float:
    latest = 0.0
    for path in iter_qoder_indexable_files(qoder_path):
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def source_class_for(path: str) -> str:
    if path.startswith("docs/specs/"):
        return "accepted_source_specification"
    if path.startswith("docs/plans/"):
        return "working_plan_or_addendum"
    if path.startswith("localisation/"):
        return "player_facing_localisation"
    if path.startswith("docs/spreadsheets/"):
        return "catalog"
    if path.startswith("docs/events/") or path.startswith("docs/systems/") or path.startswith("CHAOS_REDUX_MECHANICS"):
        return "canonical_documentation"
    if path.startswith("docs/assets/") or path.startswith("docs/super_events/"):
        return "asset_or_super_event_documentation"
    if path.startswith(".agents/") or path == "AGENTS.md":
        return "agent_skill_or_contract"
    if path.startswith(("common/", "events/", "history/", "interface/", "gfx/")):
        return "current_implementation_evidence"
    return "repository_document"


def vault_source_class_for(path: str) -> str:
    if path.startswith("Events/Event Specs/Community Idea -"):
        return "vault_community_event_idea_unreviewed"
    if path.startswith("Events/Event Specs/"):
        return "vault_event_spec"
    if path.startswith("Events/"):
        return "vault_event_map"
    if path.startswith("concepts/"):
        return "vault_curated_concept"
    if path.startswith("Systems/"):
        return "vault_system_note"
    if path.startswith("Reference/Repo Docs Curated/"):
        return "vault_curated_reference"
    if path.startswith("Reference/"):
        return "vault_reference_note"
    if path.startswith("Planning/Community Suggestions/"):
        return "vault_community_suggestion_unreviewed"
    if path.startswith("Assets/"):
        return "vault_asset_note"
    return "vault_project_note"


def qoder_source_class_for(path: str) -> str:
    """Classify a Qoder document from its path inside the configured root.

    Segment-based, not prefix-based: the root may be a parent directory holding
    both the in-repo repowiki (``repowiki/en/content/...``) and the older Qoder
    IDE store (``chaos_redux/master__en-US/repo-knowledge/...``). Prefix checks
    silently downgraded every document to ``qoder_doc`` once the root moved up
    one level (2026-09-19).
    """
    segments = [part.lower() for part in path.replace("\\", "/").split("/") if part]
    if "repo-knowledge" in segments or "repowiki" in segments:
        return "qoder_repo_knowledge"
    if "codebase" in segments:
        return "qoder_codebase"
    return "qoder_doc"


def is_indexable(repo: Path, path: Path) -> bool:
    rel = path.relative_to(repo)
    parts = set(rel.parts)
    if parts & SKIP_DIRS:
        return False
    if path.is_dir():
        return False
    if path.stat().st_size > MAX_FILE_BYTES:
        return False
    if len(rel.parts) == 1:
        return path.suffix.lower() in TEXT_EXTENSIONS or path.name in {"AGENTS.md", "README.md", "CHAOS_REDUX_MECHANICS.md", "CONTRIBUTING.md"}
    if rel.parts[0] not in TEXT_ROOTS:
        return False
    return path.suffix.lower() in TEXT_EXTENSIONS


def is_vault_indexable(vault: Path, path: Path) -> bool:
    rel = path.relative_to(vault)
    if set(rel.parts) & VAULT_SKIP_DIRS:
        return False
    if path.is_dir():
        return False
    if path.name in VAULT_SKIP_FILES:
        return False
    if path.stat().st_size > MAX_FILE_BYTES:
        return False
    if path.suffix.lower() not in VAULT_TEXT_EXTENSIONS:
        return False
    if not rel.parts:
        return False
    if rel.parts[0] in VAULT_ALLOWED_ROOTS:
        return True
    return False


def iter_indexable_files(repo: Path):
    for root, dirs, files in os.walk(repo):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = root_path / name
            try:
                if is_indexable(repo, path):
                    yield path
            except OSError:
                continue


def iter_vault_indexable_files(vault: Path):
    if not vault.exists():
        return
    for root, dirs, files in os.walk(vault):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if d not in VAULT_SKIP_DIRS]
        for name in files:
            path = root_path / name
            try:
                if is_vault_indexable(vault, path):
                    yield path
            except OSError:
                continue


def is_qoder_indexable(qoder: Path, path: Path) -> bool:
    rel = path.relative_to(qoder)
    if set(rel.parts) & QODER_SKIP_DIRS:
        return False
    if path.is_dir():
        return False
    if path.suffix.lower() not in QODER_TEXT_EXTENSIONS:
        return False
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return False
    except OSError:
        return False
    return True


def iter_qoder_indexable_files(qoder: Path):
    if not qoder.exists():
        return
    for root, dirs, files in os.walk(qoder):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if d not in QODER_SKIP_DIRS]
        for name in files:
            path = root_path / name
            try:
                if is_qoder_indexable(qoder, path):
                    yield path
            except OSError:
                continue


def parse_extra_roots(spec: str | None) -> list[tuple[str, Path]]:
    """Parse ``name=/abs/path:name2=/abs/path2`` into ``[(name, Path), ...]``.

    Malformed or missing entries are skipped on purpose: a typo in the host ``.env``
    must not stop the bot from starting. ``index_meta.tooling_doc_count`` makes a
    silently missing root visible afterwards.
    """
    roots: list[tuple[str, Path]] = []
    for item in (spec or "").split(":"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        raw_name, _, raw_path = item.partition("=")
        name = EXTRA_ROOT_NAME_RE.sub("-", raw_name.strip().lower()).strip("-")
        path = Path(raw_path.strip()).expanduser()
        if not name or not raw_path.strip() or not path.exists():
            continue
        roots.append((name, path))
    return roots


CODE_SUFFIXES = {".rs", ".ts", ".tsx", ".js", ".mjs", ".py"}
CODE_CHUNK_CHARS = 1400
_FUNC_START_RE = re.compile(
    r"^\s*(pub(\([^)]*\))?\s+)?(async\s+)?(fn|def|function|class|impl|const|export|struct|enum|trait)\b"
)


def split_code_doc(rel: str, text: str, size: int = CODE_CHUNK_CHARS) -> list[tuple[str, str]]:
    """Break a source file into readable chunks, preferring function boundaries.

    A 2,000-line module indexed as one document dilutes its own best paragraph: the answer exists but ranks below
    a changelog line. Splitting keeps each doc about one function or block, and every chunk carries the file path
    so the answer can still say where it lives.
    """
    if len(text) <= size:
        return [(rel, text)]
    lines = text.splitlines()
    chunks: list[list[str]] = []
    current: list[str] = []
    length = 0
    for line in lines:
        starts_symbol = bool(_FUNC_START_RE.match(line))
        if current and (length + len(line) > size) and (starts_symbol or length > size // 2):
            chunks.append(current)
            # keep a one-line overlap so a function signature is not orphaned from its body
            current = current[-1:] if current[-1].strip() else []
            length = sum(len(item) + 1 for item in current)
        current.append(line)
        length += len(line) + 1
    if current:
        chunks.append(current)
    out: list[tuple[str, str]] = []
    for index, block in enumerate(chunks, start=1):
        body = "\n".join(block)
        out.append((f"{rel}#{index}", f"// {rel} (part {index} of {len(chunks)})\n{body}" if rel.endswith((".rs", ".ts", ".tsx", ".js", ".mjs")) else f"# {rel} (part {index} of {len(chunks)})\n{body}"))
    return out


def is_tooling_indexable(root: Path, path: Path) -> bool:
    rel = path.relative_to(root)
    if set(rel.parts) & TOOLING_SKIP_DIRS:
        return False
    if path.suffix.lower() not in TOOLING_TEXT_EXTENSIONS:
        return False
    try:
        return path.stat().st_size <= MAX_FILE_BYTES
    except OSError:
        return False


def iter_tooling_indexable_files(root: Path):
    if not root.exists():
        return
    for root_dir, dirs, files in os.walk(root):
        root_path = Path(root_dir)
        dirs[:] = [d for d in dirs if d not in TOOLING_SKIP_DIRS]
        for name in files:
            path = root_path / name
            try:
                if is_tooling_indexable(root, path):
                    yield path
            except OSError:
                continue


def _latest_tooling_mtime(roots: list[tuple[str, Path]]) -> float:
    latest = 0.0
    for _name, root in roots:
        for path in iter_tooling_indexable_files(root):
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
    return latest


def read_text(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        return None
    return sanitize_index_text(text)


FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.S)


def strip_frontmatter(text: str) -> str:
    """Drop a leading YAML frontmatter block: it is metadata, not note content."""
    return FRONTMATTER_RE.sub("", text, count=1)


def sanitize_index_text(text: str) -> str:
    text = strip_frontmatter(text)

    text = DISCORD_TOKEN_RE.sub("[REDACTED_DISCORD_TOKEN]", text)
    return SECRET_ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)

def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA wal_autocheckpoint=1000")
    conn.executescript(SCHEMA)
    return conn


def catalog_fingerprint(repo: Path) -> str:
    """Return a content fingerprint for the authoritative catalog source."""

    spreadsheets = repo / "docs/spreadsheets"
    workbook = spreadsheets / "chaos_redux_events_catalog.xlsx"
    paths = [workbook] if workbook.exists() else [
        spreadsheets / "chaos_redux_events_catalog.csv",
        spreadsheets / "chaos_redux_scenarios_catalog.csv",
        spreadsheets / "chaos_redux_clusters_catalog.csv",
    ]
    digest = hashlib.sha256()
    found = False
    for path in paths:
        if not path.exists():
            continue
        found = True
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest() if found else "missing"


_DOC_UPSERT = """
    INSERT INTO source_docs(path, source_class, file_type, commit_sha, mtime, content_hash, indexed_at, content)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(path) DO UPDATE SET
        source_class = excluded.source_class, file_type = excluded.file_type, commit_sha = excluded.commit_sha,
        mtime = excluded.mtime, content_hash = excluded.content_hash, indexed_at = excluded.indexed_at,
        content = excluded.content
"""


class _DocWriter:
    """Writes a full rebuild as upserts of new or changed documents only, committed in short batches.

    The rebuild used to DELETE every document and insert ~55k again inside ONE transaction. On the 1 GB host that
    held the write lock for ~25 minutes, so every bot write (audit rows, the guard, the activity rollup, votes, even
    startup) failed with ``database is locked`` (2026-11-29). Now unchanged documents are skipped, changed ones are
    upserted (the FTS triggers keep search in step), vanished ones are deleted, and the lock is released every
    ``BATCH`` rows. Search keeps serving the old rows until each is replaced, never an empty index.
    """

    BATCH = 200

    def __init__(self, conn: sqlite3.Connection, commit_sha: str, indexed_at: float) -> None:
        self.conn = conn
        self.commit_sha = commit_sha
        self.indexed_at = indexed_at
        self.existing = {
            str(path): (str(digest), str(source_class))
            for path, digest, source_class in conn.execute("SELECT path, content_hash, source_class FROM source_docs")
        }
        conn.commit()
        self.seen: set[str] = set()
        self.pending = 0
        self.written = 0

    def add(self, path: str, source_class: str, file_type: str, mtime: float, text: str) -> None:
        digest = hash_text(text)
        self.seen.add(path)
        if self.existing.get(path) == (digest, source_class):
            return
        self.conn.execute(
            _DOC_UPSERT, (path, source_class, file_type, self.commit_sha, mtime, digest, self.indexed_at, text)
        )
        self.written += 1
        self.pending += 1
        if self.pending >= self.BATCH:
            self.conn.commit()
            self.pending = 0

    def finish(self) -> int:
        self.conn.commit()
        gone = [path for path in self.existing if path not in self.seen]
        for start in range(0, len(gone), self.BATCH):
            self.conn.executemany("DELETE FROM source_docs WHERE path = ?", [(path,) for path in gone[start : start + self.BATCH]])
            self.conn.commit()
        self.pending = 0
        return len(gone)


def rebuild_index(
    repo: Path,
    db_path: Path,
    vault_path: Path | None = None,
    catalog_repo: Path | None = None,
    qoder_path: Path | None = None,
    extra_roots: list[tuple[str, Path]] | None = None,
) -> IndexStats:
    repo = repo.resolve()
    vault = vault_path.resolve() if vault_path and vault_path.exists() else None
    qoder = qoder_path.resolve() if qoder_path and qoder_path.exists() else None
    tooling = [(name, root.resolve()) for name, root in (extra_roots or []) if root.exists()]
    catalog_root = (
        catalog_repo.resolve()
        if catalog_repo and catalog_repo.exists()
        else repo
    )
    commit = index_commit(repo, vault, qoder, tooling)
    catalog_hash = catalog_fingerprint(catalog_root)
    indexed_at = time()
    conn = connect(db_path)
    with conn:
        writer = _DocWriter(conn, commit, indexed_at)
        docs = 0
        repo_docs = 0
        vault_docs = 0
        for path in iter_indexable_files(repo):
            text = read_text(path)
            if not text:
                continue
            rel = path.relative_to(repo).as_posix()
            writer.add(rel, source_class_for(rel), path.suffix.lower().lstrip("."), path.stat().st_mtime, text)
            docs += 1
            repo_docs += 1
        if vault:
            for path in iter_vault_indexable_files(vault):
                text = read_text(path)
                if not text:
                    continue
                rel = path.relative_to(vault).as_posix()
                public_path = f"vault/{rel}"
                writer.add(public_path, vault_source_class_for(rel), path.suffix.lower().lstrip("."), path.stat().st_mtime, text)
                docs += 1
                vault_docs += 1
        qoder_docs = 0
        if qoder:
            for path in iter_qoder_indexable_files(qoder):
                text = read_text(path)
                if not text:
                    continue
                rel = path.relative_to(qoder).as_posix()
                public_path = f"qoder/{rel}"
                writer.add(public_path, qoder_source_class_for(rel), path.suffix.lower().lstrip("."), path.stat().st_mtime, text)
                docs += 1
                qoder_docs += 1
        tooling_docs = 0
        for name, root in tooling:
            for path in iter_tooling_indexable_files(root):
                text = read_text(path)
                if not text:
                    continue
                rel = path.relative_to(root).as_posix()
                file_type = path.suffix.lower().lstrip(".")
                if path.suffix.lower() in CODE_SUFFIXES:
                    pieces = split_code_doc(rel, text)
                else:
                    pieces = [(rel, text)]
                for piece_rel, piece_text in pieces:
                    public_path = f"tooling/{name}/{piece_rel}"
                    writer.add(public_path, "tooling_doc", file_type, path.stat().st_mtime, piece_text)
                    docs += 1
                    tooling_docs += 1
        writer.finish()
        events = _load_events(conn, catalog_root, indexed_at)
        scenarios = _load_scenarios(conn, catalog_root, indexed_at)
        clusters = _load_clusters(conn, catalog_root, indexed_at)
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('schema_version', ?)", (INDEX_SCHEMA_VERSION,))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('commit_sha', ?)", (commit,))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('catalog_fingerprint', ?)", (catalog_hash,))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('indexed_at', ?)", (str(indexed_at),))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('doc_count', ?)", (str(docs),))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('repo_doc_count', ?)", (str(repo_docs),))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('vault_doc_count', ?)", (str(vault_docs),))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('qoder_doc_count', ?)", (str(qoder_docs),))
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('tooling_doc_count', ?)", (str(tooling_docs),))
    conn.close()
    return IndexStats(docs=docs, events=events, scenarios=scenarios, clusters=clusters, commit_sha=commit)


def _catalog_rows(repo: Path, *, csv_name: str, sheet_index: int, sheet_name: str = "") -> list[dict[str, str]]:
    """Read the maintained workbook first, with CSV as a compatibility fallback."""

    xlsx_path = repo / "docs/spreadsheets/chaos_redux_events_catalog.xlsx"
    if xlsx_path.exists():
        try:
            return _xlsx_sheet_rows(xlsx_path, sheet_index=sheet_index, sheet_name=sheet_name)
        except (BadZipFile, ET.ParseError, KeyError, OSError, ValueError) as exc:
            raise CatalogReadError(
                f"Could not read catalog workbook sheet {sheet_name or sheet_index}"
            ) from exc
    csv_path = repo / "docs/spreadsheets" / csv_name
    if csv_path.exists():
        with csv_path.open(newline="", encoding="utf-8-sig") as fp:
            return [dict(row) for row in csv.DictReader(fp)]
    return []


_WORKBOOK_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_SHEET_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _xlsx_sheet_member(zf: ZipFile, *, sheet_name: str, sheet_index: int) -> str:
    """Resolve the workbook member holding a named sheet.

    Sheets must be found by NAME: the catalog workbook gained a "Cluster
    Memberships" sheet between Clusters and Scenarios (2026-09-19), which shifted
    every later sheet's positional index and silently emptied the Scenarios
    catalog (0 rows while the sheet itself was fine). Positions are unstable;
    names are not. The positional member stays as a fallback for workbooks
    without the expected names.
    """
    members = set(zf.namelist())
    if sheet_name:
        try:
            workbook = ET.fromstring(zf.read("xl/workbook.xml"))
            relationships = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        except (KeyError, ET.ParseError):
            workbook = relationships = None
        if workbook is not None and relationships is not None:
            targets = {rel.get("Id"): (rel.get("Target") or "") for rel in relationships}
            for sheet in workbook.findall(f".//{{{_WORKBOOK_NS}}}sheets/{{{_WORKBOOK_NS}}}sheet"):
                if (sheet.get("name") or "").strip() != sheet_name:
                    continue
                target = (targets.get(sheet.get(f"{{{_SHEET_REL_NS}}}id")) or "").strip()
                if not target:
                    break
                leaf = target.split("/")[-1]
                for candidate in (f"xl/worksheets/{leaf}", f"xl/{leaf.lstrip('/')}", target.lstrip("/")):
                    if candidate in members:
                        return candidate
                break
    positional = f"xl/worksheets/sheet{sheet_index}.xml"
    if positional in members:
        return positional
    raise KeyError(f"catalog workbook sheet {sheet_name or sheet_index} not found")


def _xlsx_sheet_rows(path: Path, *, sheet_index: int, sheet_name: str = "") -> list[dict[str, str]]:
    if not path.exists():
        return []
    with ZipFile(path) as zf:
        shared = _xlsx_shared_strings(zf)
        sheet_xml = zf.read(_xlsx_sheet_member(zf, sheet_name=sheet_name, sheet_index=sheet_index))
    root = ET.fromstring(sheet_xml)
    ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    table: list[list[str]] = []
    for row in root.findall(".//a:sheetData/a:row", ns):
        values: dict[int, str] = {}
        for cell in row.findall("a:c", ns):
            ref = cell.attrib.get("r", "A1")
            col = _xlsx_col_index(ref)
            values[col] = _xlsx_cell_value(cell, shared, ns)
        if values:
            width = max(values) + 1
            table.append([values.get(i, "") for i in range(width)])
    if not table:
        return []
    headers = [h.strip() for h in table[0]]
    rows: list[dict[str, str]] = []
    for raw in table[1:]:
        if not any(str(v).strip() for v in raw):
            continue
        rows.append({headers[i]: (raw[i].strip() if i < len(raw) else "") for i in range(len(headers)) if headers[i]})
    return rows


def _xlsx_shared_strings(zf: ZipFile) -> list[str]:
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    strings: list[str] = []
    for si in root.findall("a:si", ns):
        strings.append("".join(t.text or "" for t in si.findall(".//a:t", ns)))
    return strings


def _xlsx_cell_value(cell: ET.Element, shared: list[str], ns: dict[str, str]) -> str:
    if cell.attrib.get("t") == "s":
        v = cell.find("a:v", ns)
        if v is not None and v.text and v.text.isdigit():
            idx = int(v.text)
            return shared[idx] if idx < len(shared) else ""
    if cell.attrib.get("t") == "inlineStr":
        return "".join(t.text or "" for t in cell.findall(".//a:t", ns))
    v = cell.find("a:v", ns)
    return v.text if v is not None and v.text is not None else ""


def _xlsx_col_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    value = 0
    for ch in letters:
        value = value * 26 + (ord(ch.upper()) - ord("A") + 1)
    return max(0, value - 1)


def _load_events(conn: sqlite3.Connection, repo: Path, indexed_at: float) -> int:
    conn.execute("DROP TABLE IF EXISTS catalog_events")
    conn.execute("""
    CREATE TABLE catalog_events (
        row_key TEXT PRIMARY KEY,
        event_id TEXT,
        name TEXT NOT NULL,
        details TEXT NOT NULL,
        evo_i TEXT,
        evo_ii TEXT,
        evo_iii TEXT,
        evo_iv TEXT,
        evo_v TEXT,
        world_end TEXT,
        type TEXT,
        cluster_id TEXT,
        member_severity TEXT,
        chaos_level TEXT,
        status TEXT,
        indexed_at REAL NOT NULL
    )
    """)
    count = 0
    for row_number, row in enumerate(_catalog_rows(repo, csv_name="chaos_redux_events_catalog.csv", sheet_index=1, sheet_name="Events"), 1):
        event_id = (row.get("ID") or "").strip()
        name = (row.get("Event Name") or "").strip()
        if not event_id and not name:
            continue
        row_key = event_id if event_id else f"unassigned:{row_number}:{name}"
        conn.execute(
            """
            INSERT OR REPLACE INTO catalog_events(row_key, event_id, name, details, evo_i, evo_ii, evo_iii, evo_iv, evo_v, world_end, type, cluster_id, member_severity, chaos_level, status, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row_key, event_id, name, row.get("Details") or "", row.get("Evo I") or "", row.get("Evo II") or "",
                row.get("Evo III") or "", row.get("Evo IV") or "", row.get("Evo V") or "",
                row.get("World-End Scenario") or "", row.get("Type") or "", row.get("Cluster ID") or "",
                row.get("Member Severity") or "", row.get("Chaos level") or "", row.get("Status") or "", indexed_at,
            ),
        )
        count += 1
    return count


def _load_scenarios(conn: sqlite3.Connection, repo: Path, indexed_at: float) -> int:
    conn.execute("DROP TABLE IF EXISTS catalog_scenarios")
    conn.execute("""
    CREATE TABLE catalog_scenarios (
        row_key TEXT PRIMARY KEY,
        scenario_id TEXT,
        name TEXT NOT NULL,
        details TEXT NOT NULL,
        type_options TEXT,
        intensity_scaling TEXT,
        status TEXT,
        indexed_at REAL NOT NULL
    )
    """)
    count = 0
    for row_number, row in enumerate(
        _catalog_rows(repo, csv_name="chaos_redux_scenarios_catalog.csv", sheet_index=3, sheet_name="Scenarios"),
        1,
    ):
        raw_id = (row.get("Scenario ID") or "").strip()
        id_match = re.fullmatch(r"(?:SCN-)?0*(\d+)", raw_id, re.IGNORECASE)
        scenario_id = str(int(id_match.group(1))) if id_match else ""
        name = (row.get("Scenario Name") or "").strip()
        if not scenario_id and not name:
            continue
        row_key = scenario_id if scenario_id else f"unassigned:{row_number}:{name}"
        conn.execute(
            """
            INSERT OR REPLACE INTO catalog_scenarios(
                row_key, scenario_id, name, details, type_options,
                intensity_scaling, status, indexed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row_key,
                scenario_id,
                name,
                row.get("Details") or "",
                row.get("Type Options") or "",
                row.get("Intensity Scaling") or "",
                row.get("Status") or "",
                indexed_at,
            ),
        )
        count += 1
    return count


def _load_clusters(conn: sqlite3.Connection, repo: Path, indexed_at: float) -> int:
    conn.execute("DROP TABLE IF EXISTS catalog_clusters")
    conn.execute("""
    CREATE TABLE catalog_clusters (
        row_key TEXT PRIMARY KEY,
        cluster_id TEXT,
        name TEXT NOT NULL,
        details TEXT,
        members TEXT,
        type TEXT,
        chaos_level TEXT,
        status TEXT,
        indexed_at REAL NOT NULL
    )
    """)
    count = 0
    for row_number, row in enumerate(_catalog_rows(repo, csv_name="chaos_redux_clusters_catalog.csv", sheet_index=2, sheet_name="Clusters"), 1):
        cluster_id = (row.get("Cluster ID") or "").strip()
        name = (row.get("Cluster Name") or "").strip()
        if not cluster_id and not name:
            continue
        row_key = cluster_id if cluster_id else f"planned:{row_number}:{name}"
        conn.execute(
            """
            INSERT OR REPLACE INTO catalog_clusters(row_key, cluster_id, name, details, members, type, chaos_level, status, indexed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (row_key, cluster_id, name, row.get("Details") or "", row.get("Members (ID)") or "", row.get("Type") or "", row.get("Chaos level") or "", row.get("Status") or "", indexed_at),
        )
        count += 1
    return count


def tooling_tokens(commit: str) -> dict[str, str]:
    """`tooling:<name>:<fingerprint>` parts of an index commit string, by root name."""
    out: dict[str, str] = {}
    for part in (commit or "").split("|"):
        if part.startswith("tooling:"):
            name = part.split(":", 2)[1]
            out[name] = part
    return out


TOOLING_REFRESH_BATCH = 200


def refresh_tooling_roots(db_path: Path, roots: list[tuple[str, Path]], *, old_commit: str, new_commit: str) -> int:
    """Re-index only the given tooling roots, leaving the mod, vault and Qoder rows exactly as they are.

    A host that serves an index built elsewhere (``CHAOSX_INDEX_AUTOREBUILD=0``) must never rebuild the whole
    corpus, but the tooling clones on that host *are* authoritative (they are GitHub clones), so their rows can be
    replaced safely. Returns the number of documents written (new or changed).

    Short transactions: this used to delete and re-insert a whole root (~6.7k docs plus their FTS rows, reading
    every file from disk) inside ONE write transaction, which held the database lock long enough for the guard,
    the activity rollup and panel writes to fail with ``database is locked``. Now only new/changed documents are
    upserted, in batches of ``TOOLING_REFRESH_BATCH`` with a commit after each, and vanished documents are deleted
    the same way, so the lock is released many times a second and the root never disappears from search.
    """
    new_tokens = tooling_tokens(new_commit)
    written = 0
    indexed_at = time()
    upsert = """
        INSERT INTO source_docs(path, source_class, file_type, commit_sha, mtime, content_hash, indexed_at, content)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            source_class = excluded.source_class, file_type = excluded.file_type, commit_sha = excluded.commit_sha,
            mtime = excluded.mtime, content_hash = excluded.content_hash, indexed_at = excluded.indexed_at,
            content = excluded.content
    """
    conn = connect(db_path)
    try:
        for name, root in roots:
            root = Path(root).resolve()
            low, high = f"tooling/{name}/", f"tooling/{name}0"
            existing = dict(
                conn.execute("SELECT path, content_hash FROM source_docs WHERE path >= ? AND path < ?", (low, high))
            )
            seen: set[str] = set()
            pending: list[tuple] = []

            def flush() -> None:
                if pending:
                    with conn:
                        conn.executemany(upsert, pending)
                    pending.clear()

            for path in iter_tooling_indexable_files(root):
                text = read_text(path)
                if not text:
                    continue
                rel = path.relative_to(root).as_posix()
                pieces = split_code_doc(rel, text) if path.suffix.lower() in CODE_SUFFIXES else [(rel, text)]
                for piece_rel, piece_text in pieces:
                    doc_path = f"tooling/{name}/{piece_rel}"
                    seen.add(doc_path)
                    digest = hash_text(piece_text)
                    if existing.get(doc_path) == digest:
                        continue  # unchanged: no write, no FTS churn
                    pending.append(
                        (doc_path, "tooling_doc", path.suffix.lower().lstrip("."), new_commit,
                         path.stat().st_mtime, digest, indexed_at, piece_text)
                    )
                    existing[doc_path] = digest
                    written += 1
                    if len(pending) >= TOOLING_REFRESH_BATCH:
                        flush()
            flush()
            gone = [doc_path for doc_path in existing if doc_path not in seen]
            for offset in range(0, len(gone), TOOLING_REFRESH_BATCH):
                with conn:
                    conn.executemany(
                        "DELETE FROM source_docs WHERE path = ?",
                        [(doc_path,) for doc_path in gone[offset : offset + TOOLING_REFRESH_BATCH]],
                    )
        refreshed = {name for name, _root in roots}
        parts = []
        for part in (old_commit or "").split("|"):
            if part.startswith("tooling:") and part.split(":", 2)[1] in refreshed:
                continue
            parts.append(part)
        parts += [new_tokens[name] for name in sorted(refreshed) if name in new_tokens]
        with conn:
            total = conn.execute("SELECT COUNT(*) FROM source_docs WHERE path >= 'tooling/' AND path < 'tooling0'").fetchone()[0]
            docs = conn.execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('commit_sha', ?)", ("|".join(p for p in parts if p),))
            conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('tooling_doc_count', ?)", (str(total),))
            conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('doc_count', ?)", (str(docs),))
            conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('tooling_refreshed_at', ?)", (str(indexed_at),))
    finally:
        conn.close()
    return written
