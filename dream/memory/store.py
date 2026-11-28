"""SQLite-backed memory store with an FTS5 full-text index.

One store, four tables:

- ``sessions`` / ``turns``  — the raw record of what happened, in order.
- ``memories``              — long-term memory: semantic (facts), procedural
                              (playbooks), episodic (events, time-searchable).
- ``working_notes``         — short-term scratch, cleared/consolidated per session.

The store is synchronous and guarded by a lock so it is safe to call both from the
asyncio event-loop thread and from worker threads. Callers that care about not
blocking the loop should wrap calls in ``anyio.to_thread.run_sync``.
"""

from __future__ import annotations

import math
import hashlib
import json
import re
import sqlite3
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import config
from .project import UNASSIGNED, USER


STARTUP_BUSY_SECONDS = 0.25
MEM_TYPES = ("user", "feedback", "project", "reference")
MAX_RECALL_QUERY_CHARS = 256
MAX_RECALL_RESULTS = 20
MAX_ALTERNATIVE_QUERIES = 3
# Provisional retrieval admission threshold; not a calibrated confidence score.
ACTIVE_MEMORY_MIN_COSINE = 0.5

# A read that names no scope looks where the store's own session is: its project plus
# user-wide items (DREAM-108). ``scope=None`` is every project, for maintenance and for an
# explicit all_projects request.
_DEFAULT: Any = object()


class MemoryIndexError(RuntimeError):
    """The authoritative file was replaced, but SQLite could not commit its index."""


class ScopeError(ValueError):
    """A write named an item that another project owns (DREAM-108)."""

    def __init__(self, what: str, owner: str):
        self.owner = owner or UNASSIGNED
        where = ("an unassigned item" if self.owner == UNASSIGNED
                 else f"project {self.owner}")
        super().__init__(f"{what} belongs to {where}, not this project")


def default_type(kind: str, title: str = "", body: str = "") -> str:
    """The taxonomy value for a memory that did not name one. Derived, never
    guessed silently: an episodic memory is something that happened on the work
    (project), a playbook is reference, and a semantic fact is about the user (user)
    or about the world (reference) by the same cues curation already uses."""
    if kind == "episodic":
        return "project"
    if kind == "procedural":
        return "reference"
    from . import curation

    return "user" if curation.classify_facet(title, body) == curation.PERSONAL else "reference"


# DREAM-558: active recall ranks this many candidates and reads at most this many bytes of rows.
_ACTIVE_CANDIDATES = 256
_ACTIVE_READ_BYTES = 4 * 262144
# DREAM-560: what must be unchanged since a merge read a memory for the merge to touch it.
_MERGE_FIELDS = ("kind", "title", "body", "tags", "project", "lifecycle", "lifecycle_error")


@dataclass
class MergeResult:
    """Outcome of merge_duplicates: how many were dropped, which survivors changed, and
    which slugs were deleted — enough for the caller to reconcile the markdown mirror."""

    count: int
    updated: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    # DREAM-560: clusters left alone because a member changed after it was read, and the error that stopped the
    # pass early, if one did. `updated` and `deleted` are what WAS applied, error or not.
    skipped: int = 0
    error: str = ""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    title       TEXT,
    summary     TEXT,
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    turn_count  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at);

CREATE TABLE IF NOT EXISTS turns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    tool_name   TEXT,
    ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, id);

CREATE TABLE IF NOT EXISTS memories (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    slug           TEXT UNIQUE NOT NULL,
    kind           TEXT NOT NULL,               -- semantic | procedural
    title          TEXT NOT NULL,
    body           TEXT NOT NULL,
    tags           TEXT NOT NULL DEFAULT '',
    salience       REAL NOT NULL DEFAULT 1.0,
    source_session TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    access_count   INTEGER NOT NULL DEFAULT 0,
    last_accessed  TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(kind);

CREATE TABLE IF NOT EXISTS working_notes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL,
    note         TEXT NOT NULL,
    ts           TEXT NOT NULL,
    consolidated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notes_session ON working_notes(session_id, id);

CREATE TABLE IF NOT EXISTS memory_links (
    from_slug TEXT NOT NULL,
    to_slug   TEXT NOT NULL,
    PRIMARY KEY (from_slug, to_slug)
);
CREATE INDEX IF NOT EXISTS idx_links_to ON memory_links(to_slug);

CREATE TABLE IF NOT EXISTS reconciled_pairs (
    slug_a TEXT NOT NULL,
    slug_b TEXT NOT NULL,
    ts     TEXT NOT NULL,
    PRIMARY KEY (slug_a, slug_b)
);
-- slug_a is covered by the primary key; slug_b needs its own index or the
-- "slug_a=? OR slug_b=?" cleanups scan the table.
CREATE INDEX IF NOT EXISTS idx_reconciled_b ON reconciled_pairs(slug_b);

CREATE TABLE IF NOT EXISTS tool_stats (
    name       TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    last_used  TEXT,
    use_count  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS memory_chunks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id  INTEGER NOT NULL,
    chunk_idx  INTEGER NOT NULL,
    embedding  BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_memory ON memory_chunks(memory_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    title, body, tags, content='memories', content_rowid='id',
    tokenize='porter unicode61'
);

-- Phase 9b: past sessions are searchable by topic. Derived from ``turns``
-- the same way memories_fts is derived from memories.
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    content, content='turns', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, title, body, tags)
    VALUES (new.id, new.title, new.body, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, title, body, tags)
    VALUES ('delete', old.id, old.title, old.body, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, title, body, tags)
    VALUES ('delete', old.id, old.title, old.body, old.tags);
    INSERT INTO memories_fts(rowid, title, body, tags)
    VALUES (new.id, new.title, new.body, new.tags);
END;
"""


# How long an un-ended session must be silent before stray_notes assumes it crashed
# rather than that a second Dream instance is still using it. See stray_notes.
_CRASHED_SESSION_HOURS = 12


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> bool:
    """ALTER TABLE ... ADD COLUMN, idempotent under a race: two Dream starts on one old
    database both see the column missing and both add it, and the second ALTER fails with
    "duplicate column name" (DREAM-108 gate). That error means the column is there, which
    is all either start wanted. Returns whether this call added it."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        return True
    except sqlite3.OperationalError as exc:
        if "duplicate column name" in str(exc).lower():
            return False
        raise


# PRAGMA user_version: 1 = turns_fts built (Phase 9b); 2 = the DREAM-108 one-time project
# migration has run, so a memory file without a project line is no longer legacy: it is
# one the owner wrote by hand, and it joins the project of the session that starts.
SCOPE_MIGRATED_VERSION = 2


def slugify(text: str, maxlen: int = 60) -> str:
    """kebab-case slug from arbitrary text."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:maxlen].rstrip("-")) or "note"


# Common words that shouldn't drive keyword matches (they pollute ranking, and the
# semantic layer handles meaning anyway).
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "for", "from", "he",
    "her", "his", "i", "if", "in", "is", "it", "its", "me", "my", "no", "not", "of",
    "on", "or", "our", "so", "the", "to", "up", "us", "was", "we", "with", "you", "your",
    "this", "that", "these", "those", "then", "than", "will", "can", "has", "had", "have",
}


_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def parse_links(body: str) -> list[str]:
    """Extract [[wiki-links]] from a memory body as target slugs."""
    return [slugify(m.strip()) for m in _LINK_RE.findall(body)]


def _chunk_text(text: str, size: int) -> list[str]:
    """Split text into ~size-char chunks on word boundaries."""
    words = text.split()
    chunks: list[str] = []
    cur: list[str] = []
    n = 0
    for w in words:
        cur.append(w)
        n += len(w) + 1
        if n >= size:
            chunks.append(" ".join(cur))
            cur, n = [], 0
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def _fts_query(raw: str) -> str | None:
    """Turn free text into a safe FTS5 MATCH expression (prefix-OR of content tokens)."""
    tokens = [
        t
        for t in re.findall(r"\w+", raw.lower())
        if len(t) > 2 and t not in _STOPWORDS
    ]
    if not tokens:
        return None
    # Prefix-match each token; OR them so any term can hit.
    return " OR ".join(f"{t}*" for t in tokens)


def _bounded_alternative_queries(query: str, alternatives: list[str]) -> list[str]:
    """Canonical caller-provided alternatives for bounded multi-query recall."""
    if type(query) is not str or not query.strip() or len(query) > MAX_RECALL_QUERY_CHARS:
        raise ValueError(f"query must be a non-empty string up to {MAX_RECALL_QUERY_CHARS} characters")
    if not isinstance(alternatives, list) or len(alternatives) > MAX_ALTERNATIVE_QUERIES:
        raise ValueError(f"alternative_queries must contain at most {MAX_ALTERNATIVE_QUERIES} strings")
    seen = {query.strip().casefold()}
    canonical: list[str] = []
    for value in alternatives:
        if type(value) is not str:
            raise ValueError("alternative_queries must contain only strings")
        alternative = value.strip()
        if not alternative or len(alternative) > MAX_RECALL_QUERY_CHARS:
            raise ValueError(
                f"alternative_queries must contain non-empty strings up to {MAX_RECALL_QUERY_CHARS} characters"
            )
        key = alternative.casefold()
        if key not in seen:
            canonical.append(alternative)
            seen.add(key)
    return canonical


# DREAM-603: with a project given (twice, as parameters), the record must be that project's or nobody's; with
# none given the condition is always true and the update is by id alone, as before.
_OWNED = " AND (?='' OR project IS NULL OR project='' OR project=?)"


class MemoryStore:
    def __init__(
        self, db_path: str | Path, embedder=None, reranker=None, readonly: bool = False,
        *, timeout: float = 5.0
    ):
        self.db_path = str(db_path)
        self.embedder = embedder  # optional; enables semantic (vector) recall
        self.reranker = reranker  # optional; cross-encoder precision rerank
        self.readonly = readonly
        # The project key of the session this store serves (DREAM-108), set by the Engine:
        # the default owner of what is written and the default scope of what is read.
        # None (tests, eval, maintenance) keeps the unscoped behaviour.
        self.project: str | None = None
        self._lock = threading.RLock()
        # Lazy HNSW ANN index state (built from stored vectors above ANN_THRESHOLD).
        self._ann = None
        self._ann_labels: list[int] = []
        self._ann_dirty = True
        self._ann_key = None
        if readonly:
            # A measurement must not disturb the thing measured: no directory
            # creation, no schema, no migrations, no WAL flip. SQLite enforces it.
            self._conn = sqlite3.connect(
                f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False, timeout=timeout
            )
            self._conn.row_factory = sqlite3.Row
            self._mem_cols = self._memory_columns()
            self._provenance_columns()
            return
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=timeout)
        try:
            self._initialize_schema()
        except BaseException:
            self._conn.close()
            raise

    def _initialize_schema(self):
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # WAL already survives a process crash without fsyncing every commit; FULL
        # only adds durability across an OS/power failure, and costs ~2.8ms of fsync
        # per commit — paid on every turn logged. NORMAL is the standard WAL pairing.
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Migration: the embedding column was added after v0.1.
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(memories)")}
            if "embedding" not in cols:
                add_column(self._conn, "memories", "embedding", "BLOB")
            # Derived vectors are usable only in the model/prompt/chunk space that
            # produced them. NULL deliberately means unknown legacy provenance.
            for table in ("memories", "memory_chunks", "memory_links"):
                add_column(self._conn, table, "embedding_fingerprint", "TEXT")
            # Migration: curation tags each memory's facet — 'personal' (about the user,
            # always in the room) vs 'reference' (world/tech, looked up on demand);
            # '' until classified.
            if "facet" not in cols:
                add_column(self._conn, "memories", "facet", "TEXT NOT NULL DEFAULT ''")
            # Migration: Phase 9 — markdown became the source of truth, so a row
            # carries the two fields the file's frontmatter needs and the database
            # did not have: the one-line ``description`` the MEMORY.md index shows,
            # and ``mem_type`` (user|feedback|project|reference), the taxonomy the
            # user asked for. ``kind`` stays beside it: episodic time-scoped recall
            # filters on it, and dropping it would lose what it means.
            if "description" not in cols:
                add_column(self._conn, "memories", "description", "TEXT NOT NULL DEFAULT ''")
            if "mem_type" not in cols:
                add_column(self._conn, "memories", "mem_type", "TEXT NOT NULL DEFAULT ''")
            # Additive lifecycle metadata; absent metadata on old rows remains eligible.
            for column, default in (("lifecycle", "{}"), ("lifecycle_error", "")):
                if column not in cols:
                    add_column(self._conn, "memories", column, f"TEXT NOT NULL DEFAULT '{default}'")
            if "source_from_file" not in cols:
                add_column(self._conn, "memories", "source_from_file", "INTEGER NOT NULL DEFAULT 0")
            # Migration: links gained an ``auto`` flag (0 = written as [[link]] in the
            # body, 1 = discovered by embedding similarity).
            lcols = {r[1] for r in self._conn.execute("PRAGMA table_info(memory_links)")}
            if "auto" not in lcols:
                add_column(self._conn, "memory_links", "auto", "INTEGER NOT NULL DEFAULT 0")
            # Migration: the FTS index gained porter stemming ("concentrating"
            # now matches "concentration" — golden-set recall@1 0.75 → 0.80).
            # A tokenizer is baked in at CREATE time, and the index is derived
            # data (content='memories'), so an old-tokenizer table is dropped
            # and rebuilt from the rows it mirrors — nothing to lose.
            fts_sql = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='memories_fts'"
            ).fetchone()
            if fts_sql and "porter" not in (fts_sql[0] or ""):
                self._conn.execute("DROP TABLE memories_fts")
                self._conn.executescript(_SCHEMA)  # recreates with the current tokenizer
                self._conn.execute(
                    "INSERT INTO memories_fts(memories_fts) VALUES('rebuild')"
                )
            # Migration: Phase 9b added turns_fts. A database from before has
            # turns the triggers never saw, so the index is rebuilt from the
            # table once. An external-content FTS table answers a plain scan
            # from the content table even when its index is empty, so
            # "is it empty?" cannot be asked of it; the database's user_version
            # records that the rebuild ran (1 = turns_fts built).
            if self._conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                self._conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('rebuild')")
                self._conn.execute("PRAGMA user_version = 1")
            # Migration: DREAM-108 -- every session, memory and working note names its
            # project: a workspace key (dream.memory.project), 'user' (user-wide) or
            # 'unassigned'. '' is a legacy row the startup migration has not placed yet;
            # it is never shown to a scoped read.
            for table in ("sessions", "memories", "working_notes"):
                tcols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if "project" not in tcols:
                    add_column(self._conn, table, "project", "TEXT NOT NULL DEFAULT ''")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project, started_at)")
            self._conn.commit()
        self._mem_cols = self._memory_columns()
        self._provenance_columns()

    # --- scope (DREAM-108) ---------------------------------------------------------------

    def scope_migrated(self) -> bool:
        """Whether the DREAM-108 one-time project migration has run on this database."""
        with self._lock:
            return self._conn.execute("PRAGMA user_version").fetchone()[0] >= SCOPE_MIGRATED_VERSION

    def mark_scope_migrated(self) -> None:
        with self._lock:
            if self._conn.execute("PRAGMA user_version").fetchone()[0] < SCOPE_MIGRATED_VERSION:
                self._conn.execute(f"PRAGMA user_version = {SCOPE_MIGRATED_VERSION}")
                self._conn.commit()

    def default_scope(self) -> tuple[str, ...] | None:
        """Where a read looks when its caller names no scope: this store's project plus
        user-wide items, or everything for a store opened without a project."""
        return (self.project, USER) if self.project else None

    def _scope(self, scope: Any) -> tuple[str, ...] | None:
        if scope is _DEFAULT:
            return self.default_scope()
        return None if scope is None else tuple(scope)

    @staticmethod
    def _scope_sql(column: str, scope: tuple[str, ...] | None) -> tuple[str, list[Any]]:
        """`` AND <column> IN (...)`` for a scope; nothing for None (every project)."""
        if scope is None:
            return "", []
        if not scope:
            return " AND 0", []
        return f" AND COALESCE({column}, '') IN ({','.join('?' * len(scope))})", list(scope)

    def known_owners(self) -> set[str]:
        """Every project value the database holds, tasks included when that table exists."""
        tables = ["sessions", "memories", "working_notes"]
        with self._lock:
            if self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone():
                tables.append("tasks")
            out: set[str] = set()
            for table in tables:
                try:
                    out.update(r[0] for r in self._conn.execute(
                        f"SELECT DISTINCT project FROM {table}") if r[0])
                except sqlite3.OperationalError:
                    continue
            return out

    def _memory_columns(self) -> str:
        """Every ``memories`` column except the embedding BLOB (~1.5KB/row), which no
        caller outside the vector code reads. Read from the live table so a column
        added later can't silently drop out of recall results."""
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(memories)")]
        return ", ".join(c for c in cols if c not in {"embedding", "embedding_fingerprint"})

    def _embed_available(self) -> bool:
        return self.embedder is not None and self.embedder.available()

    def _provenance_columns(self) -> None:
        self._index_columns = {
            table: {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            for table in ("memories", "memory_chunks", "memory_links")
        }
        self._has_provenance = {
            table: "embedding_fingerprint" in columns
            for table, columns in self._index_columns.items()
        }

    def _embedding_fingerprint(self, embedder=None) -> str | None:
        """None is the explicit compatibility path for old duck-typed embedders.
        Real embedders supply their pinned model, prompts and output dimensions.
        Chunk policy participates so a configuration change rebuilds all chunks.
        """
        embedder = self.embedder if embedder is None else embedder
        identity = getattr(embedder, "fingerprint", None)
        if not isinstance(identity, str) or not identity:
            return None
        policy = ["dream-memory-v1", identity, "word-chunks-v1",
                  config.CHUNK_THRESHOLD, config.CHUNK_SIZE]
        return hashlib.sha256(json.dumps(policy).encode()).hexdigest()

    def _vector_where(self, table: str = "memories", alias: str = "") -> tuple[str, list]:
        fingerprint = self._embedding_fingerprint()
        if not self._has_provenance[table]:
            return ("1=1", []) if fingerprint is None else ("0=1", [])
        column = f"{alias + '.' if alias else ''}embedding_fingerprint"
        return f"{column} IS ?", [fingerprint]

    @staticmethod
    def _document_vector(embedder, text: str, title: str, *, chunk=False):
        method = getattr(embedder, "embed_document", None)
        if callable(method):
            return method(text, title=title)
        return embedder.embed(text if chunk else f"{title}\n{text}")

    @staticmethod
    def _valid_vector(vector, dimension=None):
        import numpy as np

        if vector is None:
            return None
        try:
            value = np.asarray(vector, dtype="float32")
            if (value.ndim == 1 and value.size
                    and (dimension is None or value.size == dimension)
                    and np.isfinite(value).all() and 0 < np.linalg.norm(value) < float("inf")):
                return value
        except (TypeError, ValueError):
            pass
        return None

    def _embedding_dimension(self):
        dimension = getattr(self.embedder, "dim", None)
        return dimension if type(dimension) is int and dimension > 0 else None

    def _blob_vector(self, blob, dimension=None):
        import numpy as np

        try:
            return self._valid_vector(np.frombuffer(blob, dtype="float32"),
                                      dimension or self._embedding_dimension())
        except (TypeError, ValueError):
            return None

    def _store_embedding(
        self, slug: str, title: str, body: str, body_changed: bool = True
    ) -> bool:
        """Install a complete provenanced vector set, conditional on unchanged source.
        Inference runs outside the lock. Partial/malformed output installs nothing,
        leaving the source searchable by keywords and eligible for another backfill.
        """
        if self.readonly:
            return False
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            original = self._conn.execute(
                "SELECT id, title, body FROM memories WHERE slug=?", (slug,)
            ).fetchone()
            if original is None or (original["title"], original["body"]) != (title, body):
                return False
            self._store_links(slug, body, clear_auto=body_changed, commit=False)
        embedder = self.embedder
        if embedder is None or not embedder.available():
            return False
        fingerprint = self._embedding_fingerprint(embedder)
        threshold, size = config.CHUNK_THRESHOLD, config.CHUNK_SIZE
        vec = self._valid_vector(self._document_vector(embedder, body, title), self._embedding_dimension())
        if vec is None:
            return False
        chunk_vecs: list[tuple[int, bytes]] = []
        if len(body) > threshold:
            for i, chunk in enumerate(_chunk_text(body, size)):
                cv = self._valid_vector(self._document_vector(embedder, chunk, title, chunk=True))
                if cv is None or cv.shape != vec.shape:
                    return False
                chunk_vecs.append((i, cv.tobytes()))
        with self._lock, self._conn:
            # Take the SQLite writer lock before checking the source. Another store
            # cannot edit/delete between this check and installation.
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._conn.execute(
                "SELECT id, title, body FROM memories WHERE slug=?", (slug,)
            ).fetchone()
            if (current is None or tuple(current) != tuple(original)
                    or self.embedder is not embedder
                    or self._embedding_fingerprint(embedder) != fingerprint):
                return False
            self._conn.execute(
                "UPDATE memories SET embedding=?, embedding_fingerprint=? WHERE id=?",
                (vec.tobytes(), fingerprint, current["id"]),
            )
            self._conn.execute("DELETE FROM memory_chunks WHERE memory_id=?", (current["id"],))
            self._conn.executemany(
                "INSERT INTO memory_chunks(memory_id, chunk_idx, embedding, embedding_fingerprint) "
                "VALUES (?,?,?,?)",
                [(current["id"], idx, blob, fingerprint) for idx, blob in chunk_vecs],
            )
            self._conn.execute(
                "DELETE FROM memory_links WHERE (from_slug=? OR to_slug=?) AND auto=1", (slug, slug)
            )
            self._auto_link(slug, vec)
            self._ann_dirty = True
        return True

    def _store_links(
        self, from_slug: str, body: str, clear_auto: bool = False, *, commit: bool = True
    ) -> None:
        """Sync manual [[links]] from the body. When the body changed, stale auto
        links (both directions) are cleared HERE — before any fallible embedding
        work — so a transient embedding failure can't leave old-topic associations
        pointing at new-topic content. _auto_link re-inserts fresh ones on success."""
        targets = set(parse_links(body))
        with self._lock:
            self._conn.execute(
                "DELETE FROM memory_links WHERE from_slug=? AND auto=0", (from_slug,)
            )
            if clear_auto:
                self._conn.execute(
                    "DELETE FROM memory_links WHERE (from_slug=? OR to_slug=?) AND auto=1",
                    (from_slug, from_slug),
                )
            self._conn.executemany(
                "INSERT OR REPLACE INTO memory_links(from_slug, to_slug, auto) VALUES (?,?,0)",
                [(from_slug, t) for t in targets if t != from_slug],
            )
            if commit:
                self._conn.commit()

    def _auto_link(self, slug: str, vec) -> None:
        """Link a memory to its nearest semantic neighbors (cosine ≥ AUTOLINK_THRESHOLD)
        so the association graph grows without manual [[links]]. Refreshed on every
        upsert; never downgrades a manual link to auto."""
        import numpy as np

        compatible, params = self._vector_where()
        with self._lock:
            rows = self._conn.execute(
                "SELECT slug, embedding FROM memories "
                "WHERE embedding IS NOT NULL AND slug != ? AND " + compatible,
                (slug, *params),
            ).fetchall()
        candidates = [(row, self._blob_vector(row["embedding"], len(vec))) for row in rows]
        candidates = [(row, vector) for row, vector in candidates if vector is not None]
        if not candidates:
            return
        rows, vectors = zip(*candidates)
        try:
            mat = np.vstack(vectors)
            sims = mat @ np.asarray(vec, dtype="float32")
        except Exception:
            return
        order = sims.argsort()[::-1][: config.AUTOLINK_K]
        neighbors = [rows[int(i)]["slug"] for i in order if float(sims[int(i)]) >= config.AUTOLINK_THRESHOLD]
        with self._lock:
            # Stale-edge cleanup already happened in _store_links (pre-embedding, both
            # directions); this only installs the fresh neighbor set.
            self._conn.executemany(
                "INSERT OR IGNORE INTO memory_links(from_slug, to_slug, auto, embedding_fingerprint) VALUES (?,?,1,?)",
                [(slug, n, self._embedding_fingerprint()) for n in neighbors],
            )

    def backfill_embeddings(self) -> int:
        """Rebuild missing, incompatible or incomplete derived vector sets.
        Returns installed sets, excluding failed or concurrently changed sources.
        """
        if self.readonly or self.embedder is None:
            return 0
        # DREAM-595: decide from what is stored before touching the model. `available()` loads it, and every
        # engine start comes through here; with nothing to rebuild the model stays unloaded.
        size_known = self._embedding_dimension() is not None
        rows = self._rows_needing_vectors()
        if not rows and (size_known or not self._vector_sizes_differ()):
            return 0
        if not self._embed_available():
            return 0
        if not size_known and self._embedding_dimension() is not None:
            # DREAM-595: only the loaded model knows its vector size; look again so a stored vector of
            # another size is rebuilt, as it was when the model was loaded first.
            rows = self._rows_needing_vectors()
        return sum(
            self._store_embedding(r["slug"], r["title"], r["body"])
            for r in rows
        )

    def _rows_needing_vectors(self) -> list:
        """Rows whose stored vector set is missing, from another embedding policy, damaged or incomplete.
        Reads the database only; never calls the embedder's model."""
        compatible, params = self._vector_where()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, slug, title, body, embedding, " + compatible + " AS compatible FROM memories", params
            ).fetchall()
            return [r for r in rows if not r["compatible"]
                    or self._blob_vector(r["embedding"]) is None or not self._chunks_complete(r)]

    def _vector_sizes_differ(self) -> bool:
        """DREAM-595: stored vectors of the current policy that differ in size mean one of them is damaged.
        Which one, only the model's own size tells, so the model is loaded to find out."""
        compatible, params = self._vector_where()
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(DISTINCT length(embedding)) FROM memories "
                "WHERE embedding IS NOT NULL AND " + compatible, params
            ).fetchone()[0] > 1

    def _chunks_complete(self, row) -> bool:
        expected = len(_chunk_text(row["body"], config.CHUNK_SIZE)) if len(row["body"]) > config.CHUNK_THRESHOLD else 0
        compatible, params = self._vector_where("memory_chunks")
        chunks = self._conn.execute(
            "SELECT chunk_idx, embedding FROM memory_chunks WHERE memory_id=? AND " + compatible + " ORDER BY chunk_idx",
            [row["id"], *params],
        ).fetchall()
        main = self._blob_vector(row["embedding"])
        vectors = [self._blob_vector(r[1]) for r in chunks]
        return ([r[0] for r in chunks] == list(range(expected)) and main is not None
                and all(v is not None and v.shape == main.shape for v in vectors))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- episodic: sessions & turns -----------------------------------------

    def start_session(
        self, session_id: str, title: str | None = None, project: str | None = None
    ) -> None:
        owner = project if project is not None else (self.project or "")
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(id, title, started_at, project) VALUES (?,?,?,?)",
                (session_id, title, _now(), owner),
            )
            self._conn.commit()
        # Memory files the owner wrote by hand since the last start belong to the project
        # of the session that starts now (DREAM-108; a no-op before the one-time migration).
        if owner:
            from . import longterm
            longterm.adopt_orphans(self, owner)

    def move_session(self, session_id: str, project: str) -> int | None:
        """Give a session, and the working notes it wrote, to another project. Returns how
        many notes moved, or None when there is no such session."""
        with self._lock:
            cur = self._conn.execute("UPDATE sessions SET project=? WHERE id=?", (project, session_id))
            if cur.rowcount == 0:
                self._conn.rollback()
                return None
            notes = self._conn.execute(
                "UPDATE working_notes SET project=? WHERE session_id=?", (project, session_id)).rowcount
            self._conn.commit()
            return notes

    def import_session(self, session_id: str, *, title: str, project: str, started_at: str, ended_at: str,
                       summary: str | None, turns: list[tuple[str, str, str | None, str]]) -> dict[str, Any]:
        """DREAM-788: save a conversation that was held in another tool, with its own times. `turns` is the WHOLE
        conversation, oldest first, as (role, content, tool_name, ts). Rows this session already holds are skipped,
        so bringing the same conversation in again adds only what is new; nothing is deleted or rewritten. A
        session that belongs to another project, or that holds more than `turns` now does, is left untouched and
        refused. One transaction: all of it is saved or none. -> {'added', 'total', 'created'}"""
        if not isinstance(project, str) or not project or not isinstance(session_id, str) or not session_id:
            raise ValueError("An imported conversation needs its session and its project.")
        with self._lock:
            if self._conn.in_transaction:
                raise RuntimeError("Cannot import a conversation while a transaction is already active")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT project FROM sessions WHERE id=?", (session_id,)).fetchone()
                created = row is None
                if created:
                    self._conn.execute(
                        "INSERT INTO sessions(id, title, summary, started_at, ended_at, turn_count, project) "
                        "VALUES (?,?,?,?,?,0,?)", (session_id, title, summary, started_at, ended_at, project))
                elif (row[0] or "") != project:
                    raise ValueError("That conversation was brought in for another project; nothing was changed.")
                have = self._conn.execute("SELECT COUNT(*) FROM turns WHERE session_id=?", (session_id,)).fetchone()[0]
                if have > len(turns):
                    raise ValueError("Dream's copy of that conversation holds more than the source does now; "
                                     "nothing was changed.")
                new = turns[have:]
                self._conn.executemany(
                    "INSERT INTO turns(session_id, role, content, tool_name, ts) VALUES (?,?,?,?,?)",
                    [(session_id, role, content, tool, ts) for role, content, tool, ts in new])
                self._conn.execute(
                    "UPDATE sessions SET turn_count=?, ended_at=?, summary=COALESCE(?, summary) WHERE id=?",
                    (len(turns), ended_at, summary, session_id))
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            return {"added": len(new), "total": len(turns), "created": created}

    def end_session(self, session_id: str, summary: str | None = None, project: str | None = None) -> None:
        """`project` (DREAM-603): when given, only a record that belongs to it, or to no project, is changed.
        A session id two sessions were given by chance names the first one's record."""
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET ended_at=?, summary=COALESCE(?, summary) WHERE id=?" + _OWNED,
                (_now(), summary, session_id, project or "", project or ""),
            )
            self._conn.commit()

    def set_session_title(self, session_id: str, title: str, project: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET title=? WHERE id=?" + _OWNED,
                (title, session_id, project or "", project or ""),
            )
            self._conn.commit()

    def add_turn(
        self, session_id: str, role: str, content: str, tool_name: str | None = None
    ) -> int:
        """Return this INSERT's ID only after its owned transaction commits."""
        with self._lock:
            if self._conn.in_transaction:
                raise RuntimeError("Cannot add a turn while a transaction is already active")
            self._conn.execute("BEGIN")
            try:
                cursor = self._conn.execute(
                    "INSERT INTO turns(session_id, role, content, tool_name, ts) "
                    "VALUES (?,?,?,?,?)",
                    (session_id, role, content, tool_name, _now()),
                )
                turn_id = cursor.lastrowid
                self._conn.execute(
                    "UPDATE sessions SET turn_count=turn_count+1 WHERE id=?", (session_id,)
                )
                self._conn.commit()
            except BaseException as exc:
                try:
                    self._conn.rollback()
                except BaseException as rollback_error:
                    exc.add_note(f"Turn transaction rollback failed: {rollback_error}")
                raise
            return turn_id

    def search_turns(
        self, query: str, limit: int = 10, *, exclude_session_id: str | None = None,
        scope: Any = _DEFAULT,
    ) -> list[dict[str, Any]]:
        """Topic search over the sessions in scope: the matching turn (id, session,
        role, time, an excerpt) with the session's title and project. Newest first
        among equal ranks, so a topic that recurs leads with the latest time."""
        q = _fts_query(query)
        if not q:
            return []
        where, params = self._scope_sql("s.project", self._scope(scope))
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.id, t.session_id, t.role, t.ts, t.tool_name, "
                "snippet(turns_fts, 0, '', '', '…', 24) AS excerpt, "
                "s.title AS session_title, s.started_at, s.project AS project, "
                "bm25(turns_fts) AS rank "
                "FROM turns_fts JOIN turns t ON t.id = turns_fts.rowid "
                "LEFT JOIN sessions s ON s.id = t.session_id "
                "WHERE turns_fts MATCH ? AND (? IS NULL OR t.session_id != ?)" + where
                + " ORDER BY rank, t.id DESC LIMIT ?",
                (q, exclude_session_id, exclude_session_id, *params, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def turns_window(
        self, session_id: str, at: int | None = None, window: int = 6,
        *, through_turn: int | None = None,
    ) -> list[dict[str, Any]]:
        """The turns of one session around turn ``at`` (``window`` each side), or
        its first ``2*window+1`` turns when ``at`` is None.
        ``through_turn`` bounds every branch to an inclusive snapshot ceiling."""
        ceiling = through_turn if through_turn is not None else 9223372036854775807
        with self._lock:
            if at is None:
                rows = self._conn.execute(
                    "SELECT id, role, content, tool_name, ts FROM turns WHERE session_id=? "
                    "AND id <= ? ORDER BY id LIMIT ?", (session_id, ceiling, 2 * window + 1),
                ).fetchall()
            else:
                before = self._conn.execute(
                    "SELECT id, role, content, tool_name, ts FROM turns WHERE session_id=? "
                    "AND id <= ? AND id < ? ORDER BY id DESC LIMIT ?",
                    (session_id, ceiling, at, window),
                ).fetchall()[::-1]
                here = self._conn.execute(
                    "SELECT id, role, content, tool_name, ts FROM turns WHERE session_id=? "
                    "AND id <= ? AND id >= ? ORDER BY id LIMIT ?",
                    (session_id, ceiling, at, window + 1),
                ).fetchall()
                rows = [*before, *here]
            return [dict(r) for r in rows]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            return dict(row) if row else None

    def latest_user_turn_id(self, session_id: str) -> int:
        """Latest durable request boundary, or zero before any user request."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM turns WHERE session_id=? AND role='user'",
                (session_id,),
            ).fetchone()
            return row[0]

    def recent_user_turns(self, session_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """The session's last `limit` user-role turns, newest first: the owner's and the ones Dream
        wrote (core/turn_origin.py tells them apart)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content, tool_name, ts FROM turns WHERE session_id=? AND role='user' "
                "ORDER BY id DESC LIMIT ?", (session_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def recent_sessions(
        self, limit: int = 10, *, exclude_session_id: str | None = None, scope: Any = _DEFAULT,
    ) -> list[dict[str, Any]]:
        where, params = self._scope_sql("project", self._scope(scope))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE (? IS NULL OR id != ?)" + where
                + " ORDER BY started_at DESC LIMIT ?",
                (exclude_session_id, exclude_session_id, *params, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def previous_session(self, current_id: str, scope: Any = _DEFAULT) -> dict[str, Any] | None:
        where, params = self._scope_sql("project", self._scope(scope))
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id!=? AND ended_at IS NOT NULL" + where
                + " ORDER BY started_at DESC LIMIT 1",
                (current_id, *params),
            ).fetchone()
            return dict(row) if row else None

    def recovery_sessions(self, project: str, current_id: str, limit: int = 200, *, background: bool = False) -> list[dict[str, Any]]:
        """Repository-scoped nonempty chats, most recently used first, including interrupted chats."""
        if (not isinstance(project, str) or not project or type(limit) is not int
                or not 1 <= limit <= 500 or type(background) is not bool):
            raise ValueError('A repository and a bounded session limit are required.')
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.id, s.title, s.started_at, s.ended_at, s.turn_count, "
                "COALESCE(MAX(t.ts), s.started_at) AS updated_at, MAX(t.id) AS updated_order, "
                "SUM(CASE WHEN t.role='user' AND (t.tool_name IS NULL OR t.tool_name NOT LIKE 'dream:%' "
                "OR t.tool_name IN ('dream:guided', 'dream:council') OR t.tool_name LIKE 'dream:invoked:%') "
                "THEN 1 ELSE 0 END) AS owner_turns "
                "FROM sessions s JOIN turns t ON t.session_id=s.id "
                "WHERE s.project=? AND s.id!=? GROUP BY s.id HAVING (owner_turns=0)=? "
                "ORDER BY updated_at DESC, updated_order DESC, s.started_at DESC, s.id DESC LIMIT ?",
                (project, current_id, background, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def recovery_dialogue(self, session_id: str, *, project: str, limit: int = 200) -> dict[str, Any]:
        """Bound retained prose after origin filtering, preserving the latest real owner.

        Iterate newest first without loading the full transcript. A long generated
        tail can require scanning many rows; retained memory is at most `limit`
        prose rows plus the latest owner and the current cursor row. The lock and
        cursor cover one consistent read, and the project fence is part of SQL.
        """
        from ..core import turn_origin

        if (not isinstance(project, str) or not project or type(limit) is not int
                or not 1 <= limit <= 200):
            raise ValueError('A repository and a bounded dialogue limit are required.')
        turns = []
        latest_owner = None
        trimmed = False
        with self._lock:
            cursor = self._conn.execute(
                "SELECT t.role, t.content, t.tool_name, t.ts FROM turns t "
                "JOIN sessions s ON s.id=t.session_id WHERE t.session_id=? AND s.project=? "
                "AND t.role IN ('user', 'assistant') ORDER BY t.id DESC",
                (session_id, project),
            )
            try:
                for row in cursor:
                    turn = dict(row)
                    marker, content = turn['tool_name'], turn['content']
                    owner = (turn_origin.owner_words(marker, content)
                             if turn['role'] == 'user' else None)
                    generated = turn_origin.is_generated(marker, content)
                    if owner is not None:
                        turn = {**turn, 'content': owner, 'tool_name': None}
                    elif generated and marker != turn_origin.RESUME:
                        continue
                    if (latest_owner is None and turn['role'] == 'user'
                            and (owner is not None or not generated)):
                        latest_owner = turn
                    if len(turns) < limit:
                        turns.append(turn)
                    else:
                        trimmed = True
                    if trimmed and latest_owner is not None:
                        break
            finally:
                cursor.close()
        turns.reverse()
        return {'turns': turns, 'latest_owner': latest_owner, 'trimmed': trimmed}

    def session_dialogue(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Latest dialogue rows, excluding tool traffic before applying the limit."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('Dialogue limit must be between 1 and 200.')
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content, tool_name, ts FROM ("
                "SELECT id, role, content, tool_name, ts FROM turns WHERE session_id=? "
                "AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?) ORDER BY id",
                (session_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def session_turns(
        self, session_id: str, limit: int = 200, *, latest: bool = False
    ) -> list[dict[str, Any]]:
        """The session's turns, oldest first: its first `limit` rows, or with `latest` its LAST `limit` rows
        (DREAM-120: /resume shows where a long session ended, not where it began; the default keeps the session's
        opening for engine._transcript_digest)."""
        sql = ("SELECT role, content, tool_name, ts FROM turns "
               "WHERE session_id=? ORDER BY id LIMIT ?")
        if latest:   # the last rows, then back in order
            sql = ("SELECT role, content, tool_name, ts FROM (SELECT id, role, content, tool_name, ts FROM turns "
                   "WHERE session_id=? ORDER BY id DESC LIMIT ?) ORDER BY id")
        with self._lock:
            rows = self._conn.execute(sql, (session_id, limit)).fetchall()
            return [dict(r) for r in rows]

    # --- long-term memory ----------------------------------------------------

    def _free_slug(self, kind: str, title: str, owner: str | None = None) -> str:
        """Slug for an upsert that didn't name one. A derived slug is not an identity
        claim — unrelated memories can share a title, and any two titles that agree in
        their first 60 characters slugify identically — so only a row with the same
        kind AND title (AND project, when the write has one: DREAM-108) is the memory
        this call means to update. Anything else takes the next free ``-N`` suffix
        instead of being silently overwritten. An explicitly passed slug still means
        "update that memory": consolidation depends on it. Call with the lock held."""
        base = config.free_memory_name(slugify(title))
        slug, n = base, 1
        while True:
            row = self._conn.execute(
                "SELECT kind, title, project FROM memories WHERE slug=?", (slug,)
            ).fetchone()
            if row is None or (row["kind"] == kind and row["title"] == title
                               and (owner is None or (row["project"] or "") == owner)):
                return slug
            n += 1
            slug = f"{base}-{n}"

    def upsert_memory(
        self,
        kind: str,
        title: str,
        body: str,
        slug: str | None = None,
        tags: str = "",
        salience: float = 1.0,
        source_session: Any = _DEFAULT,
        description: str = "",
        mem_type: str = "",
        *,
        persist_markdown: bool = False,
        embed: bool = True,
        created_at: str | None = None,
        project: str | None = None,
        reassign: bool = False,
        lifecycle: Any = _DEFAULT,
        lifecycle_error: str = "",
        updated_at: str | None = None,
        source_from_file: bool = False,
        max_file_chars: int | None = None,
        allowed_existing_owners: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Upsert a searchable memory; optionally persist its file before commit.

        ``embed=False`` leaves semantic indexing to ``backfill_embeddings`` and
        never calls the embedder. Markdown persistence excludes the derived index.
        Omitted source_session retains existing provenance; explicit None clears
        it, allowing authoritative file sync to remove a deleted source field.
        ``max_file_chars`` optionally limits tool-authored Markdown using the
        final row, including retained metadata. Refusal rolls back the row before
        any file write; imports and file synchronization remain uncapped.

        DREAM-108: a new memory belongs to ``project`` (default: this store's project;
        '' for a store without one). An update keeps the memory's project and is refused
        with ScopeError when that project is neither the write's nor user-wide, unless
        ``reassign`` -- then the memory moves to ``project`` (the file sync and a
        deliberate scope change do that).
        """
        if kind not in ("semantic", "procedural", "episodic"):
            raise ValueError(f"kind must be semantic|procedural|episodic, got {kind!r}")
        if mem_type and mem_type not in MEM_TYPES:
            raise ValueError(f"type must be one of {', '.join(MEM_TYPES)}, got {mem_type!r}")
        from .curation import lifecycle_json
        if lifecycle is not _DEFAULT:
            lifecycle = lifecycle_json(lifecycle)
        owner = project if project is not None else self.project
        now = updated_at or _now()
        from .longterm import memory_edit_lock
        with (memory_edit_lock() if (persist_markdown or allowed_existing_owners is not None)
              else nullcontext()) as directory, self._lock, self._conn:
            # remember authorizes the current row and its update in one SQLite writer
            # transaction, including moves by connections that do not take the file lock.
            if allowed_existing_owners is not None and not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            if not slug:  # the remember tool forwards the model's empty string as-is
                slug = self._free_slug(kind, title, owner)
            else:
                # A caller-supplied slug is model-supplied: normalize it here so a
                # traversal slug can never reach the markdown mirror or an index.
                # slugify is idempotent, so an already-clean slug still updates in
                # place — which consolidation depends on. A reserved stem (Gate 9a:
                # remember(title="Identity") wrote identity.md, which the index
                # excludes, and the next boot dropped it) is suffixed here, once,
                # so the row, the file, and the index all agree on the name.
                slug = config.free_memory_name(slugify(slug))
            existing = self._conn.execute(
                "SELECT id, title, body, project FROM memories WHERE slug=?", (slug,)
            ).fetchone()
            if allowed_existing_owners is not None:
                from . import longterm
                target = longterm.path_for({"slug": slug})
                try:
                    raw, _info = longterm.read_memory_entry(directory, target.name)
                except FileNotFoundError:
                    pass
                else:
                    # Do not use read_file's legacy-owner fallback: a missing
                    # project line is not permission to replace a file.
                    metadata, _body = longterm.parse_markdown(raw.decode("utf-8"))
                    file_owner = metadata.get("project", "").strip()
                    if not file_owner or file_owner not in allowed_existing_owners:
                        raise ScopeError(f"memory {slug!r}", file_owner)
            if (existing is not None and allowed_existing_owners is not None
                    and (existing["project"] or "") not in allowed_existing_owners):
                raise ScopeError(f"memory {slug!r}", existing["project"] or "")
            if (existing is not None and owner is not None and not reassign
                    and (existing["project"] or "") not in (owner, USER)):
                raise ScopeError(f"memory {slug!r}", existing["project"] or "")
            body_changed = existing is None or existing["body"] != body
            content_changed = body_changed or existing["title"] != title
            if existing:
                self._conn.execute(
                    "UPDATE memories SET kind=?, title=?, body=?, tags=?, salience=?, "
                    "source_session=CASE WHEN ? THEN source_session ELSE ? END, updated_at=?, "
                    "description=COALESCE(NULLIF(?, ''), description), "
                    "mem_type=COALESCE(NULLIF(?, ''), mem_type), project=? WHERE slug=?",
                    (kind, title, body, tags, salience, source_session is _DEFAULT,
                     None if source_session is _DEFAULT else source_session, now,
                     description, mem_type,
                     owner if reassign and owner is not None else existing["project"], slug),
                )
                if existing["body"] != body:
                    # The content changed, so past conflict adjudications involving
                    # this memory no longer apply — let find_conflicts re-surface them.
                    self._conn.execute(
                        "DELETE FROM reconciled_pairs WHERE slug_a=? OR slug_b=?",
                        (slug, slug),
                    )
            else:
                self._conn.execute(
                    "INSERT INTO memories(slug, kind, title, body, tags, salience, "
                    "source_session, created_at, updated_at, description, mem_type, project) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (slug, kind, title, body, tags, salience,
                     None if source_session is _DEFAULT else source_session, now, now,
                     description, mem_type or default_type(kind, title, body), owner or ""),
                )
            if content_changed and existing:
                self._conn.execute("UPDATE memories SET embedding=NULL, embedding_fingerprint=NULL WHERE slug=?", (slug,))
                self._conn.execute("DELETE FROM memory_chunks WHERE memory_id=?", (existing["id"],))
                self._ann_dirty = True
            if created_at:
                self._conn.execute(
                    "UPDATE memories SET created_at=? WHERE slug=?", (created_at, slug)
                )
            if source_from_file or persist_markdown:
                self._conn.execute("UPDATE memories SET source_from_file=1 WHERE slug=?", (slug,))
            if lifecycle is not _DEFAULT:
                self._conn.execute(
                    "UPDATE memories SET lifecycle=?, lifecycle_error=? WHERE slug=?",
                    (lifecycle, lifecycle_error, slug),
                )
            row = dict(
                self._conn.execute(
                    f"SELECT {self._mem_cols} FROM memories WHERE slug=?", (slug,)
                ).fetchone()
            )
            # Include cheap manual-link indexing in the same transaction.
            self._store_links(slug, body, clear_auto=content_changed, commit=False)
            path = None
            durability_error = None
            if persist_markdown:
                from . import longterm

                if max_file_chars is not None:
                    rendered = longterm._render(row)
                    if len(rendered) > max_file_chars:
                        raise ValueError(
                            f"{slug}: refused — this memory is {len(rendered):,} characters, "
                            f"over the {max_file_chars:,} cap — consolidate it into fewer, "
                            "sharper facts (or split it in two), don't shave words. Nothing was written."
                        )
                try:
                    path = longterm.write_markdown(row, index=False)
                except longterm.MemoryDurabilityError as exc:
                    # The authoritative file now contains this row. Keep its
                    # keyword index and vector invalidation aligned even though
                    # directory durability must still be reported as uncertain.
                    path = exc.path
                    durability_error = exc
            try:
                self._conn.commit()
            except sqlite3.Error as exc:
                if durability_error is not None:
                    raise MemoryIndexError(
                        f"{durability_error} The search index failed: {exc}. "
                        "Restart Dream to synchronize the current file."
                    ) from exc
                if path is not None:
                    raise MemoryIndexError(
                        f"Memory saved to {path}, but the search index failed: {exc}. "
                        "Restart Dream to synchronize the saved file."
                    ) from exc
                raise
        # Raise outside the transaction context so it cannot undo the index
        # commit for a file whose replacement already happened.
        if durability_error is not None:
            raise durability_error
        # Existing callers retain synchronous embedding; remember opts out.
        if embed:
            self._store_embedding(slug, title, body, body_changed=False)
        return row

    def get_memory(self, slug: str) -> dict[str, Any] | None:
        """One memory by its exact slug, whatever its project: the caller checks the
        ``project`` field before it shows or changes another project's memory."""
        with self._lock:
            row = self._conn.execute(
                f"SELECT {self._mem_cols} FROM memories WHERE slug=?", (slug,)
            ).fetchone()
            return dict(row) if row else None

    def move_memory(self, slug: str, project: str) -> dict[str, Any] | None:
        """Give a memory to another project (or user-wide); its content is unchanged. The
        caller rewrites the file so the move survives the next boot's sync."""
        with self._lock:
            cur = self._conn.execute("UPDATE memories SET project=? WHERE slug=?", (project, slug))
            self._conn.commit()
        return self.get_memory(slug) if cur.rowcount else None

    def delete_memory(self, slug: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT id FROM memories WHERE slug=?", (slug,)).fetchone()
            if row is None:
                return False
            self._delete_row(row[0], slug)
            self._conn.commit()
        self._ann_dirty = True
        return True

    def _delete_row(self, mid: int, slug: str) -> None:
        """One memory's rows, inside the caller's transaction: nothing is committed here (DREAM-563)."""
        self._conn.execute("DELETE FROM memory_chunks WHERE memory_id=?", (mid,))
        self._conn.execute(
            "DELETE FROM memory_links WHERE from_slug=? OR to_slug=?", (slug, slug)
        )
        # Adjudications die with the memory — a future slug reuse must not
        # inherit this memory's reconciliation history.
        self._conn.execute(
            "DELETE FROM reconciled_pairs WHERE slug_a=? OR slug_b=?", (slug, slug)
        )
        self._conn.execute("DELETE FROM memories WHERE id=?", (mid,))

    # --- links (associative graph) ------------------------------------------

    def linked_slugs(self, slug: str) -> list[str]:
        """Neighbors of a memory in the [[link]] graph (both directions)."""
        with self._lock:
            link_ok, link_params = self._vector_where("memory_links", "l")
            left_ok, left_params = self._vector_where(alias="a")
            right_ok, right_params = self._vector_where(alias="b")
            auto_ok = (f"{link_ok} AND {left_ok} AND {right_ok} "
                       "AND a.embedding IS NOT NULL AND b.embedding IS NOT NULL")
            rows = self._conn.execute(
                "SELECT CASE WHEN l.from_slug=? THEN l.to_slug ELSE l.from_slug END AS s "
                "FROM memory_links l LEFT JOIN memories a ON a.slug=l.from_slug "
                "LEFT JOIN memories b ON b.slug=l.to_slug "
                f"WHERE (l.from_slug=? OR l.to_slug=?) AND (l.auto=0 OR ({auto_ok})) ORDER BY s",
                [slug, slug, slug, *link_params, *left_params, *right_params],
            ).fetchall()
            return sorted({r[0] for r in rows})

    def _fts_ids(
        self,
        query: str,
        kind: str | None,
        limit: int,
        since: str | None = None,
        until: str | None = None,
        scope: tuple[str, ...] | None = None,
    ) -> list[int]:
        match = _fts_query(query)
        if match is None:
            return []
        sql = (
            "SELECT m.id FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid "
            "WHERE memories_fts MATCH ?"
        )
        params: list[Any] = [match]
        if kind:
            sql += " AND m.kind=?"
            params.append(kind)
        # Constraints must precede LIMIT: filtering after truncation lets strong
        # out-of-window matches crowd the real in-window answer out of the pool.
        # The project scope is one of them (DREAM-108).
        if since:
            sql += " AND m.created_at >= ?"
            params.append(since)
        if until:
            sql += " AND m.created_at <= ?"
            params.append(until)
        where, extra = self._scope_sql("m.project", scope)
        sql += where
        params.extend(extra)
        # bm25() is NEGATIVE for matches (more-negative = better), sorted ASC.
        # MULTIPLY by (0.5 + salience) so a higher-salience match pushes MORE
        # negative → ranks earlier. Dividing (the old bug) did the opposite,
        # burying the most-salient memories — the live keyword-recall order
        # since the vector/rerank stack was sidelined.
        sql += " ORDER BY bm25(memories_fts) * (0.5 + m.salience) ASC LIMIT ?"
        params.append(limit)
        try:
            return [r[0] for r in self._conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            return []

    def _load_vectors(
        self, kind: str | None, since: str | None = None, until: str | None = None,
        scope: tuple[str, ...] | None = None, dimension: int | None = None,
    ):
        """(labels=memory_ids, matrix) over main + chunk embeddings. One memory may
        contribute several rows (its chunks); callers aggregate by max score."""
        import numpy as np

        if "embedding" not in self._index_columns["memories"]:
            return [], None
        compatible, provenance_params = self._vector_where(alias="m")
        conds, params = ["m.embedding IS NOT NULL", compatible], list(provenance_params)
        if kind:
            conds.append("m.kind=?")
            params.append(kind)
        if since:
            conds.append("m.created_at >= ?")
            params.append(since)
        if until:
            conds.append("m.created_at <= ?")
            params.append(until)
        scoped, extra = self._scope_sql("m.project", scope)
        if scoped:
            conds.append(scoped[len(" AND "):])
            params.extend(extra)
        where = " AND ".join(conds)
        main = self._conn.execute(
            f"SELECT m.id, m.embedding FROM memories m WHERE {where}", params
        ).fetchall()
        chunk_where = where.replace("m.embedding IS NOT NULL", "1=1")
        chunk_compatible, chunk_params = self._vector_where("memory_chunks", "c")
        chunks = self._conn.execute(
            "SELECT c.memory_id, c.embedding FROM memory_chunks c "
            f"JOIN memories m ON m.id=c.memory_id WHERE {chunk_where} AND {chunk_compatible}",
            [*params, *chunk_params],
        ).fetchall() if self._index_columns["memory_chunks"] else []
        ids: list[int] = []
        vecs = []
        for mid, emb in list(main) + list(chunks):
            vector = self._blob_vector(emb, dimension)
            if vector is not None:
                ids.append(mid)
                vecs.append(vector)
        if not ids:
            return [], None
        try:
            return ids, np.vstack(vecs)
        except Exception:
            return [], None

    def _ensure_ann(self, ids: list[int], mat):
        """Build/reuse a true HNSW ANN index once there are enough vectors. Below the
        threshold, exact brute-force is used instead (and is faster). Kindless only."""
        if len(ids) <= config.ANN_THRESHOLD:
            return None
        key = (tuple(ids), hashlib.sha256(mat.tobytes()).digest(), self._embedding_fingerprint())
        if self._ann is not None and not self._ann_dirty and self._ann_key == key:
            return self._ann
        try:
            import hnswlib
            import numpy as np

            idx = hnswlib.Index(space="cosine", dim=mat.shape[1])
            idx.init_index(max_elements=len(ids), ef_construction=200, M=16)
            idx.add_items(mat, np.arange(len(ids)))
            idx.set_ef(min(len(ids), 128))
            self._ann = idx
            self._ann_labels = list(ids)
            self._ann_key = key
            self._ann_dirty = False
            return idx
        except Exception:
            return None

    def _vector_ids(
        self,
        query_vec,
        kind: str | None,
        limit: int,
        since: str | None = None,
        until: str | None = None,
        scope: tuple[str, ...] | None = None,
    ) -> list[int]:
        if query_vec is None:
            return []
        ids, mat = self._load_vectors(kind, since, until, scope, dimension=len(query_vec))
        if not ids:
            return []
        try:
            import numpy as np

            qv = np.asarray(query_vec, dtype="float32")
            best: dict[int, float] = {}
            # The shared ANN index is unfiltered; any constraint means brute force
            # over the (already filtered) candidate set. A project scope is one.
            ann = (self._ensure_ann(ids, mat)
                   if not (kind or since or until or scope is not None) else None)
            if ann is not None:
                # Map labels through the ids captured at index-build time — a reused
                # index must not depend on this call's row order matching that one's.
                built_ids = self._ann_labels
                labels, dists = ann.knn_query(qv, k=min(len(built_ids), limit * 4))
                for lbl, dist in zip(labels[0], dists[0]):
                    mid = built_ids[int(lbl)]
                    score = 1.0 - float(dist)  # hnswlib cosine distance = 1 - cosine
                    best[mid] = max(best.get(mid, -1e9), score)
            else:
                sims = mat @ qv
                for i, mid in enumerate(ids):
                    best[mid] = max(best.get(mid, -1e9), float(sims[i]))
            return sorted(best, key=lambda m: -best[m])[:limit]
        except Exception:
            return []

    @staticmethod
    def _rrf(*rankings: list[int], k: int = 60) -> list[int]:
        """Reciprocal Rank Fusion — blends multiple ranked id lists into one."""
        scores: dict[int, float] = {}
        for ranking in rankings:
            for rank, mid in enumerate(ranking):
                scores[mid] = scores.get(mid, 0.0) + 1.0 / (k + rank + 1)
        return sorted(scores, key=lambda m: -scores[m])

    def _rows_by_ids(self, ids: list[int]) -> list[dict[str, Any]]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        by_id = {
            r["id"]: dict(r)
            for r in self._conn.execute(
                f"SELECT {self._mem_cols} FROM memories WHERE id IN ({marks})", ids
            )
        }
        return [by_id[i] for i in ids if i in by_id]

    def _augment_with_links(
        self, ranked: list[dict[str, Any]], kind: str | None, limit: int,
        scope: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Blend 1-hop [[linked]] memories into the result set. Links hold up to
        LINK_RESERVE slots even when ranked hits could fill ``limit`` — associations
        surface alongside similarity, not only when recall comes up short. Never
        exceeds ``limit``, never violates the ``kind`` filter or the project scope (a
        link, even an auto-link, is no way into another project), and always keeps at
        least the top ranked hit."""
        primary = ranked[:limit]
        if not primary:
            return primary
        free = max(limit - len(primary), 0)
        cap = min(free + config.LINK_RESERVE, max(limit - 1, 0))
        if cap <= 0:
            return primary
        present = {r["slug"] for r in primary}
        extras: list[dict[str, Any]] = []
        for r in primary:
            if len(extras) >= cap:
                break
            for slug in self.linked_slugs(r["slug"]):
                if slug in present:
                    continue
                m = self.get_memory(slug)
                if m is None or (kind and m["kind"] != kind):
                    continue
                if scope is not None and (m.get("project") or "") not in scope:
                    continue
                m["via_link"] = True
                extras.append(m)
                present.add(slug)
                if len(extras) >= cap:
                    break
        if not extras:
            return primary
        keep = max(limit - len(extras), 1)
        return primary[:keep] + extras

    @staticmethod
    def _normalize_until(until: str | None) -> str | None:
        """A bare YYYY-MM-DD ``until`` means 'through that whole day'. Timestamps are
        ISO-8601 UTC strings, so plain string comparison orders them."""
        if until and len(until) == 10:
            return until + "T23:59:59"
        return until

    def search_memories(
        self,
        query: str,
        kind: str | None = None,
        limit: int = 8,
        since: str | None = None,
        until: str | None = None,
        bump: bool = True,
        scope: Any = _DEFAULT,
    ) -> list[dict[str, Any]]:
        """Hybrid recall: keyword (FTS5/BM25) fused with semantic (vector cosine, HNSW
        ANN at scale) via Reciprocal Rank Fusion, then re-scored by a cross-encoder
        reranker, then augmented with linked memories. Degrades gracefully at each stage.
        ``since``/``until`` (ISO dates) restrict results to a creation window — the way
        into episodic memory ("what happened last week"). Time-scoped recall skips link
        augmentation: an association isn't evidence something happened in the window.
        When nothing matches, the recency fallback is labeled ``via_recency`` so callers
        can present it as browsing, not as an answer to the query. ``scope`` is the
        projects searched (DREAM-108): default this store's project plus user-wide.
        """
        scope = self._scope(scope)
        until = self._normalize_until(until)
        time_scoped = bool(since or until)
        embedder = self.embedder
        fingerprint = self._embedding_fingerprint()
        query_method = getattr(embedder, "embed_query", None) or getattr(embedder, "embed", None)
        query_vec = self._valid_vector(query_method(query)) if self._embed_available() else None
        rerank_on = self.reranker is not None and self.reranker.available()
        pool = max(config.RERANK_CANDIDATES, limit) if rerank_on else limit * 3
        with self._lock:
            fts_ids = self._fts_ids(query, kind, pool, since, until, scope)
            vec_ids = (self._vector_ids(query_vec, kind, pool, since, until, scope)
                       if self.embedder is embedder and self._embedding_fingerprint() == fingerprint else [])
            if fts_ids and vec_ids:
                ordered = self._rrf(fts_ids, vec_ids)
            else:
                ordered = fts_ids or vec_ids
            if not ordered:
                fallback = self.recent_memories(
                    limit=limit, kind=kind, since=since, until=until, scope=scope
                )
                for r in fallback:
                    r["via_recency"] = True
                return fallback
            cand_rows = self._rows_by_ids(ordered[:pool])

        # Cross-encoder rerank outside the lock (model inference).
        if rerank_on and len(cand_rows) > 1:
            docs = [f"{r['title']}. {r['body']}" for r in cand_rows]
            scores = self.reranker.rerank(query, docs)
            if scores is not None and len(scores) == len(cand_rows):
                cand_rows = [cand_rows[i] for i in sorted(range(len(cand_rows)), key=lambda i: -scores[i])]

        if time_scoped:
            top = cand_rows[:limit]
        else:
            top = self._augment_with_links(cand_rows, kind, limit, scope)
        # Reads must not perturb what they measure: the eval harness and read-only
        # stores skip the access bump.
        if bump and not self.readonly:
            with self._lock:
                self._bump_access([r["id"] for r in top])
        return top

    def _memory_size_sql(self, alias="", columns=None):
        """Raw byte preflight over every projected field, before Python decoding.

        Include nullable provenance and future schema columns as well as body.
        Separate length(CAST(... AS BLOB)) calls avoid concatenating large values.
        Numeric columns are included too because SQLite permits text storage.
        """
        names = columns or [name.strip() for name in self._mem_cols.split(",")]
        prefix = alias + "." if alias else ""
        return "(" + "+".join(
            f'COALESCE(length(CAST({prefix}"{name}" AS BLOB)),0)' for name in names
        ) + ")"

    def lifecycle_target(self, slug):
        """Metadata-only lookup keeps supersession checks within the byte bound."""
        with self._lock:
            row = self._conn.execute(
                "SELECT slug, project, lifecycle, lifecycle_error FROM memories WHERE slug=? AND "
                + self._memory_size_sql(columns=("slug", "project", "lifecycle", "lifecycle_error"))
                + "<=?", (slug, 65536)
            ).fetchone()
            return dict(row) if row else None

    def active_memory_page(self, *, scope=_DEFAULT, limit=64, max_bytes=262144, after_id=0):
        """Bounded index page for advisory curation; oversized rows stay untouched."""
        from .curation import MAX_ACTIVE_ROWS, MAX_ACTIVE_BYTES, MAX_MEMORY_BYTES
        if type(limit) is not int or not 1 <= limit <= MAX_ACTIVE_ROWS:
            raise ValueError("active page limit must be between 1 and 64")
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_ACTIVE_BYTES:
            raise ValueError("active byte budget must be between 1 and 262144")
        if type(after_id) is not int or after_id < 0:
            raise ValueError("after_id must be nonnegative")
        where, params = self._scope_sql("project", self._scope(scope))
        with self._lock:
            steps = 0
            def budget():
                nonlocal steps
                steps += 1
                return int(steps > 2000)
            self._conn.set_progress_handler(budget, 1000)
            try:
                cursor = self._conn.execute(
                    f"SELECT {self._mem_cols} FROM memories WHERE id>? "
                    "AND " + self._memory_size_sql() + "<=?"
                    + where + " ORDER BY id LIMIT ?",
                    (after_id, min(MAX_MEMORY_BYTES, max_bytes), *params, limit),
                )
                rows, used = [], 0
                for row in cursor:
                    item = dict(row)
                    size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
                    if used + size > max_bytes:
                        break
                    rows.append(item)
                    used += size
                return rows
            finally:
                self._conn.set_progress_handler(None, 0)

    def _active_vector_ids(self, filters: str, params: list, query_vec) -> list[int]:
        """Bounded SQL-ranked candidates; caller owns the lock and VM budget.
        Only exact-sized compatible blobs enter Python. No source text is decoded
        before the shared 64-row/256-KiB result preflight.
        """
        import numpy as np

        compatible, provenance = self._vector_where(alias="m")
        chunk_compatible, chunk_provenance = self._vector_where("memory_chunks", "c")
        byte_size = query_vec.size * 4
        if not 0 < byte_size <= 65536:
            return []
        query_norm = float(np.linalg.norm(query_vec))

        def cosine(blob):
            value = self._blob_vector(blob, query_vec.size)
            if value is None:
                return -1.0
            return float(np.dot(value, query_vec) / (np.linalg.norm(value) * query_norm))

        self._conn.create_function("dream_memory_cosine", 1, cosine)
        try:
            union = ("SELECT m.id, dream_memory_cosine(m.embedding) AS score FROM memories m "
                     f"WHERE {filters} AND {compatible} AND length(m.embedding)=?")
            values = [*params, *provenance, byte_size]
            if self._index_columns["memory_chunks"]:
                union += (" UNION ALL SELECT m.id, dream_memory_cosine(c.embedding) AS score "
                          "FROM memory_chunks c JOIN memories m ON m.id=c.memory_id "
                          f"WHERE {filters} AND {compatible} AND {chunk_compatible} "
                          "AND length(c.embedding)=?")
                values += [*params, *provenance, *chunk_provenance, byte_size]
            return [r[0] for r in self._conn.execute(
                "SELECT id FROM (" + union + ") WHERE score>=? GROUP BY id "
                f"ORDER BY MAX(score) DESC, id LIMIT {_ACTIVE_CANDIDATES}", [*values, ACTIVE_MEMORY_MIN_COSINE],
            )]
        finally:
            self._conn.create_function("dream_memory_cosine", 1, None)

    def search_active_memories(self, query: str, kind=None, limit=8, since=None,
                               until=None, scope=_DEFAULT, max_bytes=262144):
        """Bounded hybrid evidence with lifecycle checks and no recency fallback.

        Rank at most 256 candidates and read them in order until ``limit`` are eligible;
        return at most ``max_bytes`` and read at most 1 MiB of rows in all (DREAM-558:
        64 ineligible records ranked first used to hide every eligible one, and records
        that were not returned used up the byte allowance). Optional query inference occurs
        outside the DB lock, only with compatible stored vectors. Semantic cosine
        >=0.5 is a provisional admission threshold, not calibrated confidence.
        No reranker, link expansion, access writes or automatic embedding backfill.
        SQLite work is capped at two million VM steps; exhaustion raises.
        """
        from .curation import active_status, lifecycle_json, MAX_MEMORY_BYTES
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_RECALL_QUERY_CHARS:
            raise ValueError("query must be a nonempty string of at most 256 characters")
        if type(limit) is not int or not 1 <= limit <= MAX_RECALL_RESULTS:
            raise ValueError("limit must be between 1 and 20")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 262144:
            raise ValueError("invalid active byte budget")
        match = _fts_query(query)
        where, scoped_params = self._scope_sql("m.project", self._scope(scope))
        filters = self._memory_size_sql("m") + "<=?" + where
        params = [min(MAX_MEMORY_BYTES, max_bytes), *scoped_params]
        for field, value, op in (("kind", kind, "="), ("created_at", since, ">="),
                                 ("created_at", self._normalize_until(until), "<=")):
            if value:
                filters += f" AND m.{field}{op}?"
                params.append(value)
        embedder = self.embedder
        fingerprint = self._embedding_fingerprint()
        query_vec = None
        steps = 0
        def budget():
            nonlocal steps
            steps += 1
            return int(steps > 2000)
        # An empty/unbuilt index must remain a keyword-only read; this also avoids
        # loading an optional model just to discover there is nothing to compare.
        if embedder is not None and "embedding" in self._index_columns["memories"]:
            compatible, provenance = self._vector_where(alias="m")
            with self._lock:
                self._conn.set_progress_handler(budget, 1000)
                try:
                    indexed = self._conn.execute(
                        f"SELECT 1 FROM memories m WHERE {filters} AND {compatible} "
                        "AND m.embedding IS NOT NULL LIMIT 1", [*params, *provenance],
                    ).fetchone()
                finally:
                    self._conn.set_progress_handler(None, 0)
            if indexed:
                try:
                    if embedder.available():
                        method = getattr(embedder, "embed_query", None) or embedder.embed
                        query_vec = self._valid_vector(method(query), self._embedding_dimension())
                except Exception:
                    # Optional model failure leaves the established keyword path.
                    query_vec = None
        if match is None and query_vec is None:
            return []
        with self._lock:
            self._conn.set_progress_handler(budget, 1000)
            try:
                ids = []
                if match:
                    sql = ("SELECT m.id FROM memories_fts JOIN memories m ON m.id=memories_fts.rowid "
                           f"WHERE memories_fts MATCH ? AND {filters} "
                           f"ORDER BY bm25(memories_fts)*(0.5+m.salience), m.id LIMIT {_ACTIVE_CANDIDATES}")
                    ids = [r[0] for r in self._conn.execute(sql, [match, *params])]
                if (query_vec is not None and self.embedder is embedder
                        and self._embedding_fingerprint() == fingerprint):
                    semantic_ids = self._active_vector_ids(filters, params, query_vec)
                    ids = self._rrf(ids, semantic_ids)[:_ACTIVE_CANDIDATES]
                out, used, read = [], 0, 0
                for mid in ids:
                    selected = self._conn.execute(
                        f"SELECT {self._mem_cols} FROM memories m WHERE id=? AND {filters} AND "
                        + self._memory_size_sql("m") + "<=?",
                        (mid, *params, min(MAX_MEMORY_BYTES, max_bytes - used)),
                    ).fetchone()
                    if selected is None:
                        continue
                    row = dict(selected)
                    size = len(json.dumps(row, ensure_ascii=False).encode('utf-8'))
                    read += size
                    if read > _ACTIVE_READ_BYTES:
                        break                    # the bound on the work, returned or not
                    try:
                        target_slug = json.loads(lifecycle_json(row.get('lifecycle'))).get('superseded_by')
                    except ValueError:
                        target_slug = None
                    target = self.lifecycle_target(target_slug) if target_slug else None
                    status = active_status(row, target=target)
                    if status not in ('eligible', 'conflict'):
                        continue                 # DREAM-558: not returned, so not charged to the allowance
                    if used + size > max_bytes:
                        break
                    used += size
                    if status == 'conflict':
                        row['lifecycle_conflict'] = True
                    out.append(row)
                    if len(out) == limit:
                        break
                return out
            finally:
                self._conn.set_progress_handler(None, 0)

    def search_memories_with_alternatives(
        self,
        query: str,
        alternative_queries: list[str],
        kind: str | None = None,
        limit: int = 8,
        since: str | None = None,
        until: str | None = None,
        bump: bool = True,
        scope: Any = _DEFAULT,
        active: bool = False,
    ) -> list[dict[str, Any]]:
        """Run caller-supplied query alternatives in one bounded recall operation.

        The primary query keeps the first result position. Alternatives contribute
        only direct candidates, never the recency browse fallback, and each
        alternative-only row records the query that found it.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_RECALL_RESULTS:
            raise ValueError(f"limit must be an integer from 1 to {MAX_RECALL_RESULTS}")
        alternative_queries = _bounded_alternative_queries(query, alternative_queries)
        scope = self._scope(scope)
        # Active recall shares a fixed byte allowance across
        # primary/alternative searches. Legacy browsing keeps its existing API.
        def search(q):
            if active:
                return self.search_active_memories(
                    q, kind=kind, limit=limit, since=since, until=until, scope=scope,
                    max_bytes=262144 // (1 + len(alternative_queries)),
                )
            return self.search_memories(
                q, kind=kind, limit=limit, since=since, until=until, bump=False, scope=scope,
            )
        primary = search(query)
        primary_direct = [row for row in primary if not row.get("via_recency")]
        alternative_hits: list[dict[str, Any]] = []
        seen = {row["id"] for row in primary_direct}
        for alternative in alternative_queries:
            hits = search(alternative)
            for row in hits:
                if row.get("via_recency") or row["id"] in seen:
                    continue
                row["matched_query"] = alternative
                alternative_hits.append(row)
                seen.add(row["id"])

        if primary_direct or alternative_hits:
            # Protect the primary top result, then expose alternative evidence before
            # broader primary matches consume the result budget.
            top = (primary_direct[:1] + alternative_hits + primary_direct[1:])[:limit]
        else:
            # Preserve the established primary-query browse fallback. Alternatives
            # never turn recent, unrelated rows into matches.
            top = primary[:limit]
        if bump and not self.readonly:
            with self._lock:
                self._bump_access([row["id"] for row in top])
        return top

    def recent_memories(
        self,
        limit: int = 8,
        kind: str | None = None,
        since: str | None = None,
        until: str | None = None,
        scope: Any = _DEFAULT,
    ) -> list[dict[str, Any]]:
        with self._lock:
            sql = f"SELECT {self._mem_cols} FROM memories WHERE 1=1"
            params: list[Any] = []
            if kind:
                sql += " AND kind=?"
                params.append(kind)
            if since:
                sql += " AND created_at >= ?"
                params.append(since)
            if until:
                sql += " AND created_at <= ?"
                params.append(self._normalize_until(until))
            where, extra = self._scope_sql("project", self._scope(scope))
            sql += where + " ORDER BY updated_at DESC LIMIT ?"
            params.extend(extra)
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def top_memories(
        self, limit: int = 8, prefer_facet: str | None = "personal", scope: Any = _DEFAULT,
        *, active: bool = False,
    ) -> list[dict[str, Any]]:
        """The wake-up set: salience blended with recency decay, so memories that haven't
        been touched in a while fade and fresh/frequently-used ones surface. ``prefer_facet``
        (default 'personal') is a *tie-breaker only*: at equal salience-decay score, that
        facet sorts ahead of the rest, so waking up leads with who the user is — without
        disturbing the primary salience ordering. Pass ``None`` to disable the bias.
        ``scope``: the projects it draws from (DREAM-108), default this store's."""
        where, params = self._scope_sql("project", self._scope(scope))
        with self._lock:
            if active:
                if type(limit) is not int or not 1 <= limit <= 64:
                    raise ValueError("active wake limit must be between 1 and 64")
                steps = 0
                def budget():
                    nonlocal steps
                    steps += 1
                    return int(steps > 2000)
                self._conn.set_progress_handler(budget, 1000)
                try:
                    # Candidate ranking is deliberately bounded. The final decay
                    # score below applies within these 64 salient/recent rows.
                    cursor = self._conn.execute(
                        f"SELECT {self._mem_cols} FROM memories WHERE "
                        + self._memory_size_sql() + "<=65536" + where
                        + " ORDER BY salience DESC, COALESCE(last_accessed,updated_at,created_at) DESC, id LIMIT 64",
                        params,
                    )
                    from .curation import active_status, lifecycle_json
                    rows, used = [], 0
                    for item in cursor:
                        row = dict(item)
                        size = len(json.dumps(row, ensure_ascii=False).encode('utf-8'))
                        if used + size > 262144:
                            break
                        used += size
                        try:
                            target_slug = json.loads(lifecycle_json(row.get('lifecycle'))).get('superseded_by')
                        except ValueError:
                            target_slug = None
                        target = self.lifecycle_target(target_slug) if target_slug else None
                        status = active_status(row, target=target)
                        if status in ('eligible', 'conflict'):
                            if status == 'conflict':
                                row['lifecycle_conflict'] = True
                            rows.append(row)
                finally:
                    self._conn.set_progress_handler(None, 0)
            else:
                rows = [dict(r) for r in self._conn.execute(
                    f"SELECT {self._mem_cols} FROM memories WHERE 1=1" + where, params
                ).fetchall()]
        if not rows:
            return []
        now = datetime.now(timezone.utc)
        hl = max(config.SALIENCE_HALFLIFE_DAYS, 0.1)

        def score(m: dict[str, Any]) -> float:
            ts = m.get("last_accessed") or m.get("updated_at") or m.get("created_at")
            age_days = 0.0
            try:
                dt = datetime.fromisoformat(ts)
                age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
            except Exception:
                pass
            decay = 0.5 ** (age_days / hl)
            return m.get("salience", 1.0) * decay + 0.15 * math.log(1 + m.get("access_count", 0))

        if prefer_facet:
            # Facet rank leads with the preferred facet, then unknown, then the rest —
            # but only as the second element of the sort key, so score still dominates.
            def facet_rank(m: dict[str, Any]) -> int:
                f = m.get("facet") or ""
                if f == prefer_facet:
                    return 2
                return 1 if f == "" else 0

            rows.sort(key=lambda m: (score(m), facet_rank(m)), reverse=True)
        else:
            rows.sort(key=score, reverse=True)
        return rows[:limit]

    def set_facet(self, slug: str, facet: str) -> None:
        """Tag a memory's curation facet ('personal' | 'reference' | ''). Cheap; set by
        ``curation.curate`` during consolidation, not by the agent."""
        with self._lock:
            self._conn.execute(
                "UPDATE memories SET facet=? WHERE slug=?", (facet, slug)
            )
            self._conn.commit()

    def merge_duplicates(self, threshold: float | None = None, scope: Any = _DEFAULT, *,
                         persist_markdown: bool = False) -> "MergeResult":
        """Merge near-duplicate memories of the same kind (cosine ≥ threshold).
        Duplicates are grouped into connected-component clusters; each cluster collapses ONCE into its highest-salience
        survivor, combining every member's unique body and unioning tags, and the rest are
        deleted. Cluster-then-collapse avoids the stale-snapshot corruption of pairwise
        merging. Returns which survivors changed and which slugs were dropped so the caller
        can keep the markdown mirror in sync. Only memories of ONE project merge with each
        other (DREAM-108): a duplicate in another project is that project's.

        DREAM-560: only memories in ``scope`` are considered (default: this store's project and
        user-wide ones; another project's wait for its own session). A memory with any lifecycle
        entry -- invalidated, expiring, superseded, unreadable -- or that another memory names as
        its replacement never merges: merging one hid a valid fact or brought an invalidated one
        back. And each cluster is applied only if none of its members changed since it was read
        (``_apply_merge``); a changed cluster waits for the next pass.

        DREAM-685: with ``persist_markdown`` each cluster's rows and Markdown files change together under the
        memory edit lock, and the caller has nothing left to mirror. Without it this is database-only, as before."""
        from .curation import lifecycle_json
        empty = MergeResult(0, [], [])
        if self.readonly or not self._embed_available():
            return empty
        threshold = config.MERGE_THRESHOLD if threshold is None else threshold
        # Episodic memories are excluded: two sessions can read near-identically and
        # still be distinct events — time individuates them, similarity doesn't.
        compatible, params = self._vector_where()
        where, scoped = self._scope_sql("project", self._scope(scope))
        with self._lock:
            rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, slug, kind, title, body, tags, salience, embedding, project, lifecycle, "
                    "lifecycle_error FROM memories WHERE embedding IS NOT NULL AND kind != 'episodic' AND "
                    + compatible + where, [*params, *scoped]
                ).fetchall()
            ]
            replacements: set[str] = set()
            for r in self._conn.execute("SELECT lifecycle FROM memories WHERE lifecycle LIKE '%superseded_by%'"):
                try:
                    target = json.loads(lifecycle_json(r[0])).get("superseded_by")
                except ValueError:
                    continue
                if target:
                    replacements.add(target)

        def plain(r: dict[str, Any]) -> bool:
            if r.get("lifecycle_error") or r["slug"] in replacements:
                return False
            try:
                return set(json.loads(lifecycle_json(r.get("lifecycle")))) <= {"version", "reason"}
            except ValueError:
                return False

        rows = [r for r in rows if self._blob_vector(r["embedding"]) is not None and plain(r)]
        if len(rows) < 2:
            return empty
        clusters = self._similarity_clusters(rows, threshold)
        if clusters is None:
            return empty

        updated: list[str] = []
        deleted: list[str] = []
        to_embed: list[tuple[str, str, str]] = []
        skipped, error = 0, ""
        for members in clusters:
            group = [rows[i] for i in members]
            survivor = max(group, key=lambda m: m["salience"])
            # Combine bodies (survivor first, then any member text not already present).
            body = survivor["body"]
            for m in group:
                if m["id"] == survivor["id"]:
                    continue
                piece = m["body"].strip()
                if piece and piece not in body:
                    body = body.rstrip() + "\n\n" + piece
            # Union tags, order-preserving.
            tag_order: list[str] = []
            for m in group:
                for t in (m.get("tags") or "").split(","):
                    t = t.strip()
                    if t and t not in tag_order:
                        tag_order.append(t)
            problems: list[str] = []
            try:
                removed = self._apply_merge(group, survivor, body, ",".join(tag_order), persist_markdown, problems)
            except (sqlite3.Error, ValueError, OSError) as exc:
                # What was applied so far is still returned: a database-only caller must mirror it to the Markdown
                # files, or the next start would bring a dropped memory back.
                error = f"{type(exc).__name__}: {exc}"[:300]
                break
            if removed is None:
                skipped += 1
                continue
            updated.append(survivor["slug"])
            deleted.extend(removed)
            if body != survivor["body"]:
                to_embed.append((survivor["slug"], survivor["title"], body))
            if problems:                        # DREAM-685: applied, but a file's durability is unconfirmed
                error = problems[0]
                break
        for slug, title, body in to_embed:      # inference, outside every lock
            try:
                self._store_embedding(slug, title, body, body_changed=False)
            except Exception:
                pass                            # keyword search still finds it; the next backfill embeds it
        return MergeResult(len(deleted), updated, deleted, skipped, error)

    def _apply_merge(self, group: list[dict[str, Any]], survivor: dict[str, Any], body: str,
                     tags: str, persist_markdown: bool = False,
                     problems: list[str] | None = None) -> list[str] | None:
        """Write one cluster's merge, unless a member changed since ``group`` was read (DREAM-560, DREAM-563).

        ONE transaction under SQLite's writer lock (BEGIN IMMEDIATE), which another Dream process cannot hold at
        the same time: the members are checked against what was read, the survivor is written and the others are
        removed, then it commits -- or none of it happens. A cluster in which a member changed, or which another
        memory has meanwhile named as its replacement, is left alone (None). Returns the slugs removed.

        DREAM-685, ``persist_markdown``: the whole of it runs under the memory edit lock (file lock, then store
        lock, as every persisted write). Every member must have exactly one file that says what its row says
        (``longterm.merge_member_files``, ``file_agrees``); otherwise the cluster is left alone. The merged file
        is staged and synced before the transaction and put in the survivor's place inside it, before the
        commit, only while that file is still the bytes that were read; the merged-away files are removed after
        the commit, each only if it is still the bytes that were read. Stopping at any point leaves either the
        old state or files the next start reads back: never a lost memory."""
        from .curation import lifecycle_json
        from . import longterm

        def unchanged(m: dict[str, Any]) -> bool:
            now = self._conn.execute(
                "SELECT " + ", ".join(_MERGE_FIELDS) + " FROM memories WHERE id=? AND slug=?", (m["id"], m["slug"])
            ).fetchone()
            return now is not None and all((now[k] or "") == (m.get(k) or "") for k in _MERGE_FIELDS)

        def named_as_replacement() -> bool:
            slugs = {m["slug"] for m in group}
            for row in self._conn.execute("SELECT lifecycle FROM memories WHERE lifecycle LIKE '%superseded_by%'"):
                try:
                    if json.loads(lifecycle_json(row[0])).get("superseded_by") in slugs:
                        return True
                except ValueError:
                    continue
            return False

        def written(row_id: int) -> tuple[dict[str, Any] | None, Any]:
            """A member's whole row, and what it would write to its file (with the two provenance fields the file
            does not show): what must not have changed between the reads below and the transaction."""
            row = self._conn.execute(f"SELECT {self._mem_cols} FROM memories WHERE id=?", (row_id,)).fetchone()
            if row is None:
                return None, None
            row = dict(row)
            try:
                return row, (longterm._render(row), row.get("source_from_file"), row.get("source_session"))
            except ValueError:
                return None, None                    # a lifecycle error: not a row to merge

        with (longterm.memory_edit_lock() if persist_markdown else nullcontext()), self._lock:
            stamp, staged, unconfirmed = _now(), None, None
            on_disk: dict[str, Any] = {}
            before: dict[int, Any] = {}
            if persist_markdown:
                # DREAM-688: everything slow is done here, before the transaction: the directory scan, one read of
                # each member's file, the comparison with its row, and the merged file staged and synced.
                on_disk = longterm.merge_member_files([m["slug"] for m in group])
                if on_disk is None:
                    return None
                for m in group:
                    row, shown = written(m["id"])
                    if row is None or not longterm.file_agrees(row, on_disk[m["slug"]][2]):
                        return None                  # edited by hand since the last sync: the file wins
                    before[m["id"]] = (row, shown)
                merged = {**before[survivor["id"]][0], "body": body, "tags": tags, "updated_at": stamp}
                if not merged.get("description"):
                    # DREAM-693: a description line the file has of its own (it equals the derived one, or the
                    # file would not agree with its row) is written back as it was.
                    merged["description"] = on_disk[survivor["slug"]][2].get("description") or ""
                staged = longterm.stage_markdown(on_disk[survivor["slug"]][0], longterm._render(merged))
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                longterm.discard_staged(staged)
                raise
            try:
                if (not all(unchanged(m) for m in group) or named_as_replacement()
                        or any(written(row_id)[1] != shown for row_id, (_, shown) in before.items())):
                    self._conn.rollback()
                    longterm.discard_staged(staged)
                    return None
                changed = body != survivor["body"]
                self._conn.execute("UPDATE memories SET body=?, tags=?, updated_at=? WHERE id=?",
                                   (body, tags, stamp, survivor["id"]))
                if changed:
                    # As upsert_memory does for a changed body: the old vector and past adjudications no longer
                    # describe it.
                    self._conn.execute("UPDATE memories SET embedding=NULL, embedding_fingerprint=NULL WHERE id=?",
                                       (survivor["id"],))
                    self._conn.execute("DELETE FROM memory_chunks WHERE memory_id=?", (survivor["id"],))
                    self._conn.execute("DELETE FROM reconciled_pairs WHERE slug_a=? OR slug_b=?",
                                       (survivor["slug"], survivor["slug"]))
                self._store_links(survivor["slug"], body, clear_auto=changed, commit=False)
                removed: list[str] = []
                for m in group:
                    if m["id"] != survivor["id"]:
                        self._delete_row(m["id"], m["slug"])
                        removed.append(m["slug"])
                if persist_markdown:
                    self._conn.execute("UPDATE memories SET source_from_file=1 WHERE id=?", (survivor["id"],))
                    path, digest = on_disk[survivor["slug"]][:2]
                    try:
                        # In place (a hand-given name stays the memory's one file), and only while the file is
                        # still the bytes that were merged: a save that landed meanwhile is never overwritten.
                        longterm.publish_staged(staged, path, digest)
                    except longterm.MemoryVersionError:
                        self._conn.rollback()
                        longterm.discard_staged(staged)
                        return None
                    except longterm.MemoryDurabilityError as exc:
                        unconfirmed = exc            # the file holds the merge; keep the rows in step
                    staged = None
                self._conn.commit()
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.rollback()
                longterm.discard_staged(staged)
                raise
            if persist_markdown:
                if unconfirmed is None:
                    longterm.remove_merged_files([on_disk[slug][:2] for slug in removed if slug in on_disk])
                elif problems is not None:
                    # The merged-away files stay: if the merged file did not survive a power cut, the next
                    # start still has every fact, and merges them again.
                    problems.append(str(unconfirmed)[:300])
        self._ann_dirty = True
        return removed

    @staticmethod
    def _similarity_clusters(
        rows: list[dict[str, Any]],
        low: float,
        high: float | None = None,
        skip_pairs: set[tuple[str, str]] | None = None,
    ) -> list[list[int]] | None:
        """Union-find over the same-kind, same-project similarity graph: an edge where
        ``low <= cosine`` (``< high`` if given) and the slug pair isn't in
        ``skip_pairs``. Returns clusters of row indexes with ≥2 members, or None if
        the embeddings can't be stacked. Rows must carry kind/slug/embedding; rows
        with a ``project`` never join another project's (DREAM-108)."""
        import numpy as np

        try:
            mat = np.vstack([np.frombuffer(r["embedding"], dtype="float32") for r in rows])
        except Exception:
            return None
        sims = mat @ mat.T
        n = len(rows)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        # Only pairs inside the band can form an edge, and at these thresholds there
        # are very few — let numpy find them instead of walking all N^2 pairs in
        # Python (this runs twice per consolidation). The mask is widened by an
        # epsilon well above float32 resolution so it stays a superset of the exact
        # float64 test below, which still decides every candidate.
        eps = 1e-6
        mask = sims >= low - eps
        if high is not None:
            mask &= sims < high + eps
        for pair in np.argwhere(np.triu(mask, k=1)):
            i, j = int(pair[0]), int(pair[1])
            if rows[i]["kind"] != rows[j]["kind"]:
                continue
            if (rows[i].get("project") or "") != (rows[j].get("project") or ""):
                continue
            s = float(sims[i][j])
            if s < low or (high is not None and s >= high):
                continue
            if skip_pairs and tuple(sorted((rows[i]["slug"], rows[j]["slug"]))) in skip_pairs:
                continue
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[ri] = rj

        groups: dict[int, list[int]] = {}
        for i in range(n):
            groups.setdefault(find(i), []).append(i)
        return [g for g in groups.values() if len(g) >= 2]

    def find_conflicts(self, scope: Any = _DEFAULT) -> list[list[dict[str, Any]]]:
        """Same-kind memory clusters in the 'suspiciously similar' band
        [RECONCILE_THRESHOLD, MERGE_THRESHOLD) — similar enough to overlap or
        contradict, not similar enough to auto-merge. Pairs already adjudicated
        (see mark_reconciled) are skipped, so each pair is surfaced at most once.
        Episodic memories are exempt for the same reason they're exempt from merging.
        Only memories in ``scope`` (default this store's project and user-wide) are
        compared, and only within one project (DREAM-108)."""
        if not self._embed_available():
            return []
        where, params = self._scope_sql("project", self._scope(scope))
        compatible, provenance_params = self._vector_where()
        with self._lock:
            rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, slug, kind, title, body, tags, salience, updated_at, "
                    "embedding, project FROM memories "
                    "WHERE embedding IS NOT NULL AND kind != 'episodic'" + where + " AND " + compatible,
                    [*params, *provenance_params]
                ).fetchall()
            ]
            seen = {
                (r[0], r[1])
                for r in self._conn.execute("SELECT slug_a, slug_b FROM reconciled_pairs")
            }
        rows = [r for r in rows if self._blob_vector(r["embedding"]) is not None]
        if len(rows) < 2:
            return []
        clusters = self._similarity_clusters(
            rows, config.RECONCILE_THRESHOLD, config.MERGE_THRESHOLD, skip_pairs=seen
        )
        if not clusters:
            return []
        out: list[list[dict[str, Any]]] = []
        for members in clusters:
            group = [{k: v for k, v in rows[i].items() if k != "embedding"} for i in members]
            group.sort(key=lambda m: m["updated_at"], reverse=True)
            out.append(group)
        return out

    def mark_reconciled(self, slugs: list[str]) -> None:
        """Record that every pair among ``slugs`` has been adjudicated, so
        find_conflicts never surfaces those pairs again. Pairs are only recorded
        between memories that still exist — a slug deleted during adjudication must
        not leave a record that a future slug reuse would inherit."""
        now = _now()
        with self._lock:
            alive = [
                s
                for s in dict.fromkeys(slugs)
                if self._conn.execute(
                    "SELECT 1 FROM memories WHERE slug=?", (s,)
                ).fetchone()
            ]
            pairs = [(a, b) for i, a in enumerate(alive) for b in alive[i + 1 :]]
            self._conn.executemany(
                "INSERT OR IGNORE INTO reconciled_pairs(slug_a, slug_b, ts) VALUES (?,?,?)",
                [(*sorted(p), now) for p in pairs],
            )
            self._conn.commit()

    def set_created_at(self, slug: str, created_at: str) -> None:
        """Override a memory's creation time — used when importing markdown that
        carries its original timestamp, and by the eval harness to build fixtures."""
        with self._lock:
            self._conn.execute(
                "UPDATE memories SET created_at=? WHERE slug=?", (created_at, slug)
            )
            self._conn.commit()

    def all_memories(self, kind: str | None = None, scope: Any = _DEFAULT) -> list[dict[str, Any]]:
        """Every memory in ``scope`` (default this store's project and user-wide; None for
        every project -- the file sync and curation pass that)."""
        where, params = self._scope_sql("project", self._scope(scope))
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    f"SELECT {self._mem_cols} FROM memories WHERE kind=?" + where
                    + " ORDER BY updated_at DESC",
                    (kind, *params),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT {self._mem_cols} FROM memories WHERE 1=1" + where
                    + " ORDER BY updated_at DESC", params
                ).fetchall()
            return [dict(r) for r in rows]

    def _bump_access(self, ids: list[int]) -> None:
        if not ids:
            return
        now = _now()
        self._conn.executemany(
            "UPDATE memories SET access_count=access_count+1, last_accessed=? WHERE id=?",
            [(now, i) for i in ids],
        )
        self._conn.commit()

    # --- working memory (short-term) ----------------------------------------

    def add_note(self, session_id: str, note: str) -> int:
        """Returns the note's id: a compaction stub names it so the model can
        ask for exactly that note back. A note belongs to its session's project
        (DREAM-108); without a session row, to this store's."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO working_notes(session_id, note, ts, project) VALUES (?,?,?, "
                "COALESCE((SELECT NULLIF(project, '') FROM sessions WHERE id=?), ?))",
                (session_id, note, _now(), session_id, self.project or ""),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def project_notes(
        self, query: str, scope: tuple[str, ...] | None, limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Notes of every session in ``scope`` (None: all projects), newest first,
        with each note's session and project -- the explicit cross-session read."""
        q = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where, params = self._scope_sql("project", scope)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, session_id, note, ts, project FROM working_notes "
                "WHERE note LIKE ? ESCAPE '\\'" + where + " ORDER BY id DESC LIMIT ?",
                (f"%{q}%", *params, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def search_notes(self, session_id: str, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Case-insensitive substring match over this session's notes, newest
        first — the way an elided tool result is brought back."""
        # A query is model text: its % and _ are characters to find, not wildcards.
        q = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, note, ts, consolidated FROM working_notes WHERE session_id=? "
                "AND note LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT ?", (session_id, f"%{q}%", limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def session_notes(
        self, session_id: str, only_unconsolidated: bool = False
    ) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT id, note, ts, consolidated FROM working_notes WHERE session_id=?"
            if only_unconsolidated:
                sql += " AND consolidated=0"
            sql += " ORDER BY id"
            rows = self._conn.execute(sql, (session_id,)).fetchall()
            return [dict(r) for r in rows]

    def mark_notes_consolidated(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE working_notes SET consolidated=1 WHERE session_id=?",
                (session_id,),
            )
            self._conn.commit()

    def stray_notes(
        self, exclude_session: str, limit: int = 20, scope: Any = _DEFAULT,
    ) -> list[dict[str, Any]]:
        """Unconsolidated notes left behind by *earlier* sessions — the residue of a
        consolidation that failed, or of a session that died before one ran. The next
        session's dreaming picks these up so durable info is never silently stranded.
        Excludes the current session (its own notes go through the normal read_notes
        path) and any session that still looks alive. Only sessions in ``scope``
        (default this store's project): another project's notes wait for its own
        next dream (DREAM-108).

        An open session (ended_at IS NULL) either crashed or belongs to a second Dream
        instance running right now; nothing on disk distinguishes them but time. A live
        instance touches the DB every turn, so a session whose whole activity trail —
        last turn, last note, else its start — is older than _CRASHED_SESSION_HOURS is
        treated as dead. The threshold is deliberately generous: being early would
        promote a live instance's notes behind its back, while being late costs
        nothing but a delay."""
        cutoff = (
            datetime.now(timezone.utc) - timedelta(hours=_CRASHED_SESSION_HOURS)
        ).isoformat(timespec="seconds")
        where, params = self._scope_sql("s.project", self._scope(scope))
        with self._lock:
            rows = self._conn.execute(
                "SELECT wn.id, wn.note, wn.ts, wn.session_id "
                "FROM working_notes wn JOIN sessions s ON wn.session_id = s.id "
                "WHERE wn.consolidated = 0 AND wn.session_id != ? "
                "AND (s.ended_at IS NOT NULL OR MAX("
                "  COALESCE((SELECT MAX(ts) FROM turns WHERE session_id = s.id), ''), "
                "  COALESCE((SELECT MAX(ts) FROM working_notes WHERE session_id = s.id), ''), "
                "  s.started_at) < ?)" + where
                + " ORDER BY wn.ts LIMIT ?",
                (exclude_session, cutoff, *params, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def split_note(self, note_id: int, size: int) -> int:
        """Replace one unconsolidated working note longer than ``size`` by parts that fit, each a note of its
        own in the same session (DREAM-566). Returns how many parts it became; 0 when there was nothing to do.
        One transaction: the note is there whole, or its parts are."""
        room = max(200, size - 40)        # the '[part k of n] ' label rides inside the size
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT session_id, note, ts, project, consolidated FROM working_notes WHERE id=?", (note_id,)
                ).fetchone()
                if row is None or row["consolidated"] or len(row["note"]) <= size:
                    self._conn.rollback()
                    return 0
                text = row["note"]
                parts = [text[i:i + room] for i in range(0, len(text), room)]
                self._conn.execute("DELETE FROM working_notes WHERE id=?", (note_id,))
                self._conn.executemany(
                    "INSERT INTO working_notes(session_id, note, ts, project) VALUES (?,?,?,?)",
                    [(row["session_id"], f"[part {k} of {len(parts)}] {part}", row["ts"], row["project"])
                     for k, part in enumerate(parts, 1)])
                self._conn.commit()
                return len(parts)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def mark_notes_consolidated_ids(self, ids: list[int]) -> None:
        """Mark exactly these note rows consolidated — used to retire only the
        stray notes actually shown to (and folded by) a completed consolidation."""
        if not ids:
            return
        with self._lock:
            ids = list(ids)
            try:
                for start in range(0, len(ids), 500):      # a long session's compaction notes can be many
                    chunk = ids[start:start + 500]
                    placeholders = ",".join("?" * len(chunk))
                    self._conn.execute(
                        f"UPDATE working_notes SET consolidated=1 WHERE id IN ({placeholders})", chunk)
                self._conn.commit()
            except BaseException:
                # DREAM-582: all of them or none. An earlier batch left pending here was committed later by
                # whatever used the connection next.
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    # --- self-built tool provenance -------------------------------------------

    def note_tool_seen(self, name: str, refreshed_at: str | None = None) -> None:
        """Register a self-built tool at boot. If the tool's file is newer than the
        recorded first_seen, it was rewritten — its age resets, because a refreshed
        tool embodies current judgment, not six-months-ago judgment."""
        with self._lock:
            row = self._conn.execute(
                "SELECT first_seen FROM tool_stats WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO tool_stats(name, first_seen) VALUES (?,?)",
                    (name, refreshed_at or _now()),
                )
            elif refreshed_at and refreshed_at > row[0]:
                self._conn.execute(
                    "UPDATE tool_stats SET first_seen=? WHERE name=?", (refreshed_at, name)
                )
            self._conn.commit()

    def bump_tool_use(self, name: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO tool_stats(name, first_seen) VALUES (?,?)",
                (name, _now()),
            )
            self._conn.execute(
                "UPDATE tool_stats SET use_count=use_count+1, last_used=? WHERE name=?",
                (_now(), name),
            )
            self._conn.commit()

    def tool_stat(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tool_stats WHERE name=?", (name,)
            ).fetchone()
            return dict(row) if row else None

    # --- stats ---------------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            def one(sql: str) -> int:
                return int(self._conn.execute(sql).fetchone()[0])

            return {
                "sessions": one("SELECT COUNT(*) FROM sessions"),
                "memories": one("SELECT COUNT(*) FROM memories"),
                "semantic": one("SELECT COUNT(*) FROM memories WHERE kind='semantic'"),
                "procedural": one(
                    "SELECT COUNT(*) FROM memories WHERE kind='procedural'"
                ),
                "episodic": one("SELECT COUNT(*) FROM memories WHERE kind='episodic'"),
            }
