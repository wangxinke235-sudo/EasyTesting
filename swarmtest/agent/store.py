"""SQLite store for agent runs, case outcomes, diagnosis and reasoning timeline.

Tables:
  agent_runs(run_id PK, started_at, finished_at, status, verdict, final_analysis, meta)
  agent_cases(run_id, case_name, seq, status, duration_s, error, checks, diagnosis, logs, PK(run_id, case_name))
  agent_events(id PK, run_id, seq, ts, kind, title, detail, data)
  agent_patches(patch_id PK, run_id, case_name, kind, created_at, files, binary_files,
                additions, deletions, file_count, truncated, restored, restore_error, patch_file)
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_run_prefix(prefix: str | None, default: str = "agent") -> str:
    """Sanitize a custom run-id prefix: keep alnum . _ -; empty falls back to default."""
    raw = str(prefix or "").strip().strip("_-")
    if not raw:
        return default
    out = "".join(c if (c.isalnum() or c in "._-") else "-" for c in raw).strip("._-")
    return out or default


def new_agent_run_id(prefix: str | None = None) -> str:
    """Run id: `<prefix>_<UTC yyyymmddTHHMMSS>_<6位hex>` (single underscore separators)."""
    clean = _clean_run_prefix(prefix)
    return f"{clean}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class AgentStore:
    def __init__(self, database: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.database, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    def _execute(self, sql: str, params: tuple = ()):
        with self._lock:
            return self._conn.execute(sql, params)

    def _executemany(self, sql: str, rows):
        with self._lock:
            return self._conn.executemany(sql, rows)

    def _exec_script(self, script: str):
        with self._lock:
            return self._conn.executescript(script)

    def _migrate(self) -> None:
        self._exec_script(
            """
            CREATE TABLE IF NOT EXISTS agent_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                verdict TEXT,
                final_analysis TEXT,
                meta TEXT,
                note TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS agent_cases (
                run_id TEXT NOT NULL,
                case_name TEXT NOT NULL,
                seq INTEGER NOT NULL,
                status TEXT NOT NULL,
                duration_s REAL,
                error TEXT,
                checks TEXT,
                diagnosis TEXT,
                logs TEXT,
                PRIMARY KEY (run_id, case_name)
            );
            CREATE TABLE IF NOT EXISTS agent_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                ts TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                detail TEXT DEFAULT '',
                data TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_agent_events_run ON agent_events(run_id, seq);
            CREATE TABLE IF NOT EXISTS agent_patches (
                patch_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                case_name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                files TEXT,
                binary_files TEXT,
                additions INTEGER NOT NULL DEFAULT 0,
                deletions INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                truncated INTEGER NOT NULL DEFAULT 0,
                restored INTEGER NOT NULL DEFAULT 1,
                restore_error TEXT NOT NULL DEFAULT '',
                patch_file TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL DEFAULT '',
                applied_by TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_agent_patches_run ON agent_patches(run_id, created_at);
            CREATE TABLE IF NOT EXISTS chat_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                run_id TEXT,
                topic TEXT DEFAULT '',
                conversation_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # migrate older databases that predate per-case log capture
        cols = {row[1] for row in self._execute("PRAGMA table_info(agent_cases)")}
        if "logs" not in cols:
            self._execute("ALTER TABLE agent_cases ADD COLUMN logs TEXT")
        run_cols = {row[1] for row in self._execute("PRAGMA table_info(agent_runs)")}
        if "note" not in run_cols:
            self._execute("ALTER TABLE agent_runs ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if "tags" not in run_cols:
            self._execute("ALTER TABLE agent_runs ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'")
        patch_cols = {row[1] for row in self._execute("PRAGMA table_info(agent_patches)")}
        if "applied_at" not in patch_cols:
            self._execute("ALTER TABLE agent_patches ADD COLUMN applied_at TEXT NOT NULL DEFAULT ''")
        if "applied_by" not in patch_cols:
            self._execute("ALTER TABLE agent_patches ADD COLUMN applied_by TEXT NOT NULL DEFAULT ''")
        chat_cols = {row[1] for row in self._execute("PRAGMA table_info(chat_messages)")}
        if "topic" not in chat_cols:
            self._execute("ALTER TABLE chat_messages ADD COLUMN topic TEXT DEFAULT ''")
        if "conversation_id" not in chat_cols:
            self._execute("ALTER TABLE chat_messages ADD COLUMN conversation_id INTEGER")
        self._conn.commit()
        self._ensure_default_conversation()

    # ---- runs -----------------------------------------------------------
    def create_run(self, run_id: str, meta: dict[str, Any] | None = None) -> None:
        with self._lock, self._conn:
            self._execute(
                "INSERT INTO agent_runs(run_id, started_at, status, meta) VALUES (?, ?, 'running', ?) "
                "ON CONFLICT(run_id) DO UPDATE SET status='running', meta=excluded.meta",
                (run_id, _now(), _dumps(meta or {})),
            )

    def finish_run(self, run_id: str, status: str, verdict: str,
                   final_analysis: str) -> None:
        with self._lock, self._conn:
            self._execute(
                "UPDATE agent_runs SET finished_at=?, status=?, verdict=?, final_analysis=? WHERE run_id=?",
                (_now(), status, verdict, final_analysis, run_id),
            )

    @staticmethod
    def _run_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["meta"] = json.loads(d.get("meta") or "{}")
        try:
            tags = json.loads(d.get("tags") or "[]")
        except (json.JSONDecodeError, TypeError):
            tags = []
        d["tags"] = [str(t) for t in tags] if isinstance(tags, list) else []
        d["note"] = d.get("note") or ""
        return d

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._execute("SELECT * FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        return self._run_row(row)

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT * FROM agent_runs ORDER BY started_at DESC, rowid DESC"
        ).fetchall()
        return [self._run_row(row) for row in rows]

    def update_run_notes(self, run_id: str, *, note: str | None = None,
                         tags: list[str] | None = None) -> dict[str, Any] | None:
        """Update run note and/or tags (tags stored as JSON array)."""
        row = self.get_run(run_id)
        if row is None:
            return None
        cur_note = row.get("note") or ""
        cur_tags = row.get("tags") or []
        new_note = cur_note if note is None else str(note)
        new_tags = cur_tags if tags is None else list(tags)
        with self._lock, self._conn:
            self._execute(
                "UPDATE agent_runs SET note=?, tags=? WHERE run_id=?",
                (new_note, _dumps(new_tags), run_id),
            )
        return self.get_run(run_id)

    def latest_case_status(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Latest execution outcome per case across the given runs (ordered newest first)."""
        out: dict[str, dict[str, Any]] = {}
        for run_id in run_ids:
            rows = self._execute(
                "SELECT case_name, status FROM agent_cases WHERE run_id=?", (run_id,)
            ).fetchall()
            for row in rows:
                name = row["case_name"]
                if name not in out:
                    out[name] = {"status": row["status"], "run_id": run_id}
        return out

    # ---- cases ----------------------------------------------------------
    def upsert_case(self, run_id: str, case_name: str, seq: int, status: str,
                    duration_s: float = 0.0, error: str | None = None,
                    checks: dict[str, Any] | None = None,
                    diagnosis: dict[str, Any] | None = None,
                    logs: list[dict[str, Any]] | None = None) -> None:
        with self._lock, self._conn:
            self._execute(
                "INSERT INTO agent_cases(run_id, case_name, seq, status, duration_s, error, checks, diagnosis, logs) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, case_name) DO UPDATE SET status=excluded.status, "
                "duration_s=excluded.duration_s, error=excluded.error, checks=excluded.checks, "
                "diagnosis=excluded.diagnosis, logs=excluded.logs",
                (run_id, case_name, seq, status, duration_s, error,
                 _dumps(checks or {}), _dumps(diagnosis) if diagnosis is not None else None,
                 _dumps(logs or [])),
            )

    def get_case_logs(self, run_id: str, case_name: str) -> list[dict[str, Any]] | None:
        row = self._execute(
            "SELECT logs FROM agent_cases WHERE run_id=? AND case_name=?", (run_id, case_name)
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["logs"] or "[]")

    def get_cases(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT * FROM agent_cases WHERE run_id=? ORDER BY seq", (run_id,)
        ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["checks"] = json.loads(d.get("checks") or "{}")
            d["diagnosis"] = json.loads(d["diagnosis"]) if d.get("diagnosis") else None
            d["logs"] = json.loads(d.get("logs") or "[]")
            out.append(d)
        return out

    # ---- patches --------------------------------------------------------
    @staticmethod
    def _patch_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["files"] = json.loads(d.get("files") or "[]")
        d["binary_files"] = json.loads(d.get("binary_files") or "[]")
        d["truncated"] = bool(d.get("truncated"))
        d["restored"] = bool(d.get("restored"))
        return d

    def record_patch(self, run_id: str, patch: dict[str, Any]) -> None:
        """Persist patch metadata (the unified diff lives in a .patch file)."""
        with self._lock, self._conn:
            self._execute(
                "INSERT INTO agent_patches(patch_id, run_id, case_name, kind, created_at, "
                "files, binary_files, additions, deletions, file_count, truncated, restored, "
                "restore_error, patch_file) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(patch_id) DO UPDATE SET run_id=excluded.run_id, "
                "case_name=excluded.case_name, kind=excluded.kind, created_at=excluded.created_at, "
                "files=excluded.files, binary_files=excluded.binary_files, "
                "additions=excluded.additions, deletions=excluded.deletions, "
                "file_count=excluded.file_count, truncated=excluded.truncated, "
                "restored=excluded.restored, restore_error=excluded.restore_error, "
                "patch_file=excluded.patch_file",
                (
                    patch.get("patch_id", ""),
                    run_id,
                    patch.get("case_name", "run"),
                    patch.get("kind", ""),
                    patch.get("created_at") or _now(),
                    _dumps(patch.get("files") or []),
                    _dumps(patch.get("binary_files") or []),
                    int(patch.get("additions") or 0),
                    int(patch.get("deletions") or 0),
                    int(patch.get("file_count") or len(patch.get("files") or [])),
                    1 if patch.get("truncated") else 0,
                    1 if patch.get("restored", True) else 0,
                    str(patch.get("restore_error") or ""),
                    str(patch.get("patch_file") or ""),
                ),
            )

    def get_patches(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT patch_id, run_id, case_name, kind, created_at, files, binary_files, "
            "additions, deletions, file_count, truncated, restored, restore_error, patch_file, "
            "applied_at, applied_by "
            "FROM agent_patches WHERE run_id=? ORDER BY created_at, patch_id",
            (run_id,),
        ).fetchall()
        return [self._patch_row(r) for r in rows]

    def get_patch(self, run_id: str, patch_id: str) -> dict[str, Any] | None:
        row = self._execute(
            "SELECT patch_id, run_id, case_name, kind, created_at, files, binary_files, "
            "additions, deletions, file_count, truncated, restored, restore_error, patch_file, "
            "applied_at, applied_by "
            "FROM agent_patches WHERE run_id=? AND patch_id=?",
            (run_id, patch_id),
        ).fetchone()
        return self._patch_row(row) if row is not None else None

    def mark_patch_applied(self, run_id: str, patch_id: str, *, applied_by: str = "") -> None:
        with self._lock, self._conn:
            self._execute(
                "UPDATE agent_patches SET applied_at=?, applied_by=? "
                "WHERE run_id=? AND patch_id=?",
                (_now(), applied_by or "", run_id, patch_id),
            )

    # ---- events ---------------------------------------------------------
    def add_event(self, run_id: str, seq: int, kind: str, title: str,
                  detail: str = "", data: dict[str, Any] | None = None) -> None:
        with self._lock, self._conn:
            self._execute(
                "INSERT INTO agent_events(run_id, seq, ts, kind, title, detail, data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, seq, _now(), kind, title, detail, _dumps(data) if data is not None else None),
            )

    def next_seq(self, run_id: str) -> int:
        row = self._execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM agent_events WHERE run_id=?", (run_id,)
        ).fetchone()
        return int(row["m"]) + 1

    # ---- chat conversations --------------------------------------------
    def _ensure_default_conversation(self) -> int:
        row = self._execute(
            "SELECT id FROM chat_conversations ORDER BY id LIMIT 1").fetchone()
        if row is not None:
            conv_id = int(row["id"])
        else:
            now = _now()
            cur = self._execute(
                "INSERT INTO chat_conversations(title, created_at, updated_at) VALUES (?, ?, ?)",
                ("新对话", now, now),
            )
            conv_id = int(cur.lastrowid)
            self._conn.commit()
        # adopt legacy messages that have no conversation id
        self._execute(
            "UPDATE chat_messages SET conversation_id=? WHERE conversation_id IS NULL",
            (conv_id,),
        )
        self._conn.commit()
        return conv_id

    def list_conversations(self) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT c.id, c.title, c.created_at, c.updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.conversation_id=c.id) AS message_count "
            "FROM chat_conversations c ORDER BY c.updated_at DESC, c.id DESC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            last = self._execute(
                "SELECT content FROM chat_messages WHERE conversation_id=? "
                "ORDER BY id DESC LIMIT 1", (d["id"],)
            ).fetchone()
            d["preview"] = (last["content"][:80] if last else "")
            out.append(d)
        return out

    def create_conversation(self, title: str = "") -> dict[str, Any]:
        now = _now()
        with self._lock, self._conn:
            cur = self._execute(
                "INSERT INTO chat_conversations(title, created_at, updated_at) VALUES (?, ?, ?)",
                (title or "新对话", now, now),
            )
            conv_id = int(cur.lastrowid)
        return {"id": conv_id, "title": title or "新对话",
                "created_at": now, "updated_at": now, "message_count": 0, "preview": ""}

    def get_conversation(self, conv_id: int) -> dict[str, Any] | None:
        row = self._execute(
            "SELECT id, title, created_at, updated_at FROM chat_conversations WHERE id=?",
            (conv_id,),
        ).fetchone()
        return dict(row) if row else None

    def latest_conversation_id(self) -> int:
        row = self._execute(
            "SELECT id FROM chat_conversations ORDER BY updated_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return self._ensure_default_conversation()
        return int(row["id"])

    def touch_conversation(self, conv_id: int, title: str | None = None) -> None:
        now = _now()
        with self._lock, self._conn:
            if title is not None:
                self._execute(
                    "UPDATE chat_conversations SET title=?, updated_at=? WHERE id=?",
                    (title, now, conv_id),
                )
            else:
                self._execute(
                    "UPDATE chat_conversations SET updated_at=? WHERE id=?",
                    (now, conv_id),
                )

    def delete_conversation(self, conv_id: int) -> bool:
        with self._lock, self._conn:
            self._execute("DELETE FROM chat_messages WHERE conversation_id=?", (conv_id,))
            cur = self._execute("DELETE FROM chat_conversations WHERE id=?", (conv_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self._ensure_default_conversation()
        return deleted

    # ---- chat messages -------------------------------------------------
    def add_chat(self, role: str, content: str, run_id: str | None = None,
                 topic: str = "", conversation_id: int | None = None) -> dict[str, Any]:
        ts = _now()
        if conversation_id is None:
            conversation_id = self.latest_conversation_id()
        with self._lock, self._conn:
            cur = self._execute(
                "INSERT INTO chat_messages(ts, role, content, run_id, topic, conversation_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts, role, content, run_id, topic or "", conversation_id),
            )
            msg_id = cur.lastrowid
            self._execute("UPDATE chat_conversations SET updated_at=? WHERE id=?",
                          (ts, conversation_id))
        return {"id": msg_id, "ts": ts, "role": role, "content": content,
                "run_id": run_id, "topic": topic or "", "conversation_id": conversation_id}

    def chat_history(self, limit: int = 200, conversation_id: int | None = None) -> list[dict[str, Any]]:
        if conversation_id is None:
            rows = self._execute(
                "SELECT id, ts, role, content, run_id, COALESCE(topic, '') AS topic, "
                "conversation_id FROM chat_messages ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self._execute(
                "SELECT id, ts, role, content, run_id, COALESCE(topic, '') AS topic, "
                "conversation_id FROM chat_messages WHERE conversation_id=? "
                "ORDER BY id DESC LIMIT ?",
                (conversation_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def set_chat_topic(self, msg_id: int, topic: str) -> None:
        with self._lock, self._conn:
            self._execute("UPDATE chat_messages SET topic=? WHERE id=?", (topic or "", msg_id))

    def clear_chat(self, conversation_id: int | None = None) -> None:
        with self._lock, self._conn:
            if conversation_id is None:
                self._execute("DELETE FROM chat_messages")
            else:
                self._execute("DELETE FROM chat_messages WHERE conversation_id=?",
                              (conversation_id,))

    # ---- settings -------------------------------------------------------
    def mark_interrupted_runs(self, reason: str = "服务重启，运行中断") -> int:
        """Runs that were still 'running' when the server stopped cannot resume."""
        now = _now()
        with self._lock, self._conn:
            cur = self._execute(
                "UPDATE agent_runs SET status='interrupted', finished_at=?, "
                "final_analysis=COALESCE(final_analysis, ?) WHERE status='running'",
                (now, reason),
            )
            return cur.rowcount

    def get_setting(self, key: str) -> Any | None:
        row = self._execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def delete_setting(self, key: str) -> None:
        with self._lock, self._conn:
            self._execute("DELETE FROM settings WHERE key=?", (key,))

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock, self._conn:
            self._execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def get_events(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT * FROM agent_events WHERE run_id=? ORDER BY seq", (run_id,)
        ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            if d.get("data"):
                try:
                    d["data"] = json.loads(d["data"])
                except json.JSONDecodeError:
                    pass
            out.append(d)
        return out
