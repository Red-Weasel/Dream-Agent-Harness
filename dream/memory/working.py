"""Working memory: per-session short-term scratch + a durable transcript log.

Bound to one session. Notes are quick things the agent jots while thinking; the
transcript is the full episodic record, written both to the DB (for recall) and to a
``data/sessions/<id>.jsonl`` file (for grepping and replay).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..core import elided_archive
from .store import MemoryStore


class WorkingMemory:
    def __init__(self, store: MemoryStore, session_id: str, *, log_dir: Path | None = None):
        self.store = store
        self.session_id = session_id
        directory = config.SESSIONS_DIR if log_dir is None else Path(log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.log_path = directory / f"{session_id}.jsonl"
        # DREAM-599: the whole of each tool result compaction removed, one file per note, beside the transcript.
        self.elided_dir = elided_archive.folder(directory, session_id)

    def note(self, text: str) -> int:
        """Jot a short-term working note (survives only as scratch until consolidation)."""
        return self.store.add_note(self.session_id, text)

    def keep_elided(self, note_id: int, body: str) -> bool:
        """DREAM-599: keep the whole of a tool result compaction removed, under the id of its note. False
        when it could not be written; never raises."""
        return elided_archive.write(self.elided_dir, note_id, body)

    def read_elided(self, note_id: int) -> str | None:
        """DREAM-599: the whole result kept for one of this session's notes, or None when nothing is kept."""
        return elided_archive.read(self.elided_dir, note_id)

    def reword_note(self, note_id: int, text: str) -> None:
        """DREAM-599: replace the text of one of this session's notes. Compaction writes a note first, to learn
        its id, and has it say where the whole result is only once that is on disk."""
        store = self.store
        with store._lock:
            try:
                store._conn.execute("UPDATE working_notes SET note=? WHERE id=? AND session_id=?",
                                    (text, note_id, self.session_id))
                store._conn.commit()
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.rollback()
                raise

    def sweep_elided(self) -> None:
        """DREAM-599: remove, in the background, the kept results of sessions that added none for
        elided_archive.ARCHIVE_KEEP_DAYS. Never raises."""
        elided_archive.sweep_in_background(self.log_path.parent)

    def search(self, query: str, limit: int = 10) -> list[dict]:
        return self.store.search_notes(self.session_id, query, limit)

    def log_turn(
        self, role: str, content: str, tool_name: str | None = None, *,
        on_commit: Callable[[int], None] | None = None,
    ) -> None:
        """Record a turn; notify internal capture after DB commit, before JSONL."""
        turn_id = self.store.add_turn(self.session_id, role, content, tool_name)
        if on_commit is not None:
            if type(turn_id) is not int or turn_id <= 0:
                raise RuntimeError("Turn commit did not provide a valid receipt")
            on_commit(turn_id)
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "role": role,
            "tool": tool_name,
            "content": content,
        }
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def notes(self, only_unconsolidated: bool = True) -> list[dict]:
        return self.store.session_notes(self.session_id, only_unconsolidated)
