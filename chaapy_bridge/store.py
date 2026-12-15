"""SQLite store: which Telegram message mirrors which Chaapar message, and a file_id cache.

Every relayed source message gets one row per message it produced on the other
side (an album or a long text can produce several). ``origin`` is the side the
message was written on (``"tg"`` or ``"ch"``). ``editable`` names how the copy
that carries the text can be edited (``"text"`` / ``"caption"``) and ``note`` is
the notice line that copy starts with (kept when an edit is mirrored).
"""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Optional

TELEGRAM = "tg"
CHAAPAR = "ch"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    origin   TEXT    NOT NULL,
    tg_chat  INTEGER NOT NULL,
    tg_msg   INTEGER NOT NULL,
    ch_chat  INTEGER NOT NULL,
    ch_msg   INTEGER NOT NULL,
    editable TEXT,
    note     TEXT,
    created  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS links_tg ON links (tg_chat, tg_msg);
CREATE INDEX IF NOT EXISTS links_ch ON links (ch_chat, ch_msg);
CREATE TABLE IF NOT EXISTS files (
    direction  TEXT NOT NULL,
    unique_id  TEXT NOT NULL,
    method     TEXT NOT NULL,
    file_id    TEXT NOT NULL,
    PRIMARY KEY (direction, unique_id, method)
);
"""


@dataclass(frozen=True)
class EditTarget:
    """The mirrored copy to edit when a source message is edited."""

    chat_id: int
    message_id: int
    editable: str  # "text" | "caption"
    note: Optional[str]


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            if path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- links --------------------------------------------------------------------
    def add_link(self, origin: str, tg_chat: int, tg_msg: int, ch_chat: int, ch_msg: int,
                 editable: Optional[str] = None, note: Optional[str] = None) -> None:
        if origin not in (TELEGRAM, CHAAPAR):
            raise ValueError(f"unknown origin {origin!r}")
        with self._lock:
            self._db.execute(
                "INSERT INTO links (origin, tg_chat, tg_msg, ch_chat, ch_msg, editable, note, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (origin, int(tg_chat), int(tg_msg), int(ch_chat), int(ch_msg), editable, note, int(time.time())),
            )

    def chaapar_for(self, tg_chat: int, tg_msg: int) -> Optional[int]:
        """The Chaapar counterpart of a Telegram message (original or mirror), if any."""
        with self._lock:
            row = self._db.execute(
                "SELECT ch_msg FROM links WHERE tg_chat = ? AND tg_msg = ? ORDER BY id LIMIT 1",
                (int(tg_chat), int(tg_msg)),
            ).fetchone()
        return None if row is None else int(row[0])

    def telegram_for(self, ch_chat: int, ch_msg: int) -> Optional[int]:
        """The Telegram counterpart of a Chaapar message (original or mirror), if any."""
        with self._lock:
            row = self._db.execute(
                "SELECT tg_msg FROM links WHERE ch_chat = ? AND ch_msg = ? ORDER BY id LIMIT 1",
                (int(ch_chat), int(ch_msg)),
            ).fetchone()
        return None if row is None else int(row[0])

    def _side(self, side: str) -> tuple:
        if side == TELEGRAM:
            return "tg_chat", "tg_msg", "ch_chat", "ch_msg"
        if side == CHAAPAR:
            return "ch_chat", "ch_msg", "tg_chat", "tg_msg"
        raise ValueError(f"unknown side {side!r}")

    def is_relayed(self, origin: str, chat: int, msg: int) -> bool:
        """``True`` when this source message (written on ``origin``) was already relayed."""
        chat_col, msg_col, _, _ = self._side(origin)
        with self._lock:
            row = self._db.execute(
                f"SELECT 1 FROM links WHERE origin = ? AND {chat_col} = ? AND {msg_col} = ? LIMIT 1",
                (origin, int(chat), int(msg)),
            ).fetchone()
        return row is not None

    def is_mirror(self, side: str, chat: int, msg: int) -> bool:
        """``True`` when this message on ``side`` is a copy the bridge made (loop guard)."""
        chat_col, msg_col, _, _ = self._side(side)
        with self._lock:
            row = self._db.execute(
                f"SELECT 1 FROM links WHERE origin <> ? AND {chat_col} = ? AND {msg_col} = ? LIMIT 1",
                (side, int(chat), int(msg)),
            ).fetchone()
        return row is not None

    def edit_target(self, origin: str, chat: int, msg: int) -> Optional[EditTarget]:
        """The editable copy of a source message written on ``origin``."""
        chat_col, msg_col, dst_chat, dst_msg = self._side(origin)
        with self._lock:
            row = self._db.execute(
                f"SELECT {dst_chat}, {dst_msg}, editable, note FROM links "
                f"WHERE origin = ? AND {chat_col} = ? AND {msg_col} = ? AND editable IS NOT NULL "
                "ORDER BY id LIMIT 1",
                (origin, int(chat), int(msg)),
            ).fetchone()
        if row is None:
            return None
        return EditTarget(int(row[0]), int(row[1]), str(row[2]), row[3])

    # --- file_id cache --------------------------------------------------------------
    def cached_file(self, direction: str, unique_id: Optional[str], method: str) -> Optional[str]:
        if not unique_id:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT file_id FROM files WHERE direction = ? AND unique_id = ? AND method = ?",
                (direction, unique_id, method),
            ).fetchone()
        return None if row is None else str(row[0])

    def cache_file(self, direction: str, unique_id: Optional[str], method: str, file_id: Optional[str]) -> None:
        if not unique_id or not file_id:
            return
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO files (direction, unique_id, method, file_id) VALUES (?, ?, ?, ?)",
                (direction, unique_id, method, file_id),
            )

    def forget_file(self, direction: str, unique_id: Optional[str], method: str) -> None:
        if not unique_id:
            return
        with self._lock:
            self._db.execute(
                "DELETE FROM files WHERE direction = ? AND unique_id = ? AND method = ?",
                (direction, unique_id, method),
            )
