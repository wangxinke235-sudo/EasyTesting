"""SQLite store for agent runs, case outcomes, diagnosis and reasoning timeline.

Tables:
  agent_runs(run_id PK, started_at, finished_at, status, verdict, final_analysis, meta)
  agent_cases(run_id, case_name, seq, status, duration_s, error, checks, diagnosis, logs, PK(run_id, case_name))
  agent_events(id PK, run_id, seq, ts, kind, title, detail, data)
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_agent_run_id() -> str:
    return "agent__" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "__" + uuid.uuid4().hex[:6]


def process_stamp():
    # Linux pid reuse is disambiguated by the boot ID and process start ticks.
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
        return f"{boot}/{os.getpid()}/{ticks}"
    except (OSError, IndexError):
        return ""


def alive(stamp):
    if not stamp:
        return False
    try:
        boot, pid, ticks = stamp.split("/")
        if not pid.isdecimal() or boot != Path("/proc/sys/kernel/random/boot_id").read_text().strip():
            return False
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return stat[0] != "Z" and stat[19] == ticks
    except FileNotFoundError:
        return False
    except (OSError, ValueError, IndexError):
        return True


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
            CREATE TABLE IF NOT EXISTS active_owners (run_id TEXT PRIMARY KEY, stamp TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS repair_baselines (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, info TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS repair_attempts (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, baseline_id TEXT NOT NULL,
                case_id TEXT NOT NULL, purpose TEXT NOT NULL, candidate TEXT NOT NULL,
                archive TEXT NOT NULL, verdict TEXT NOT NULL, evidence TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS repair_runs ON repair_attempts(run_id);
            CREATE TABLE IF NOT EXISTS repair_patches (
                id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, info TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS repair_jobs (
                run_id TEXT PRIMARY KEY, owner TEXT UNIQUE NOT NULL, resource TEXT NOT NULL,
                phase TEXT NOT NULL, resources TEXT NOT NULL, error TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS access_audit (
                ts TEXT, actor TEXT, project TEXT, source TEXT, task TEXT, action TEXT, result TEXT
            );
            CREATE TABLE IF NOT EXISTS agent_runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                verdict TEXT,
                final_analysis TEXT,
                meta TEXT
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
        chat_cols = {row[1] for row in self._execute("PRAGMA table_info(chat_messages)")}
        if "topic" not in chat_cols:
            self._execute("ALTER TABLE chat_messages ADD COLUMN topic TEXT DEFAULT ''")
        if "conversation_id" not in chat_cols:
            self._execute("ALTER TABLE chat_messages ADD COLUMN conversation_id INTEGER")
        self._conn.commit()
        self._ensure_default_conversation()

    def save_baseline(self, info):
        with self._lock, self._conn:
            self._execute("INSERT INTO repair_baselines VALUES (?,?,?)",
                          (info["id"], info["source_run_id"], _dumps(info)))

    def audit(self, access, action, result):
        with self._lock, self._conn:
            self._execute("INSERT INTO access_audit VALUES (?,?,?,?,?,?,?)",
                          (_now(), getattr(access, "actor", "-"), getattr(access, "project", "-"),
                           getattr(access, "source", "-"), getattr(access, "task", "-"), action, result))

    # ---- runs -----------------------------------------------------------
    def claim(self, run_id):
        with self._lock, self._conn:
            self._execute("INSERT OR REPLACE INTO active_owners VALUES (?,?)", (run_id, process_stamp()))

    def create_run(self, run_id: str, meta: dict[str, Any] | None = None) -> None:
        with self._lock, self._conn:
            self._execute(
                "INSERT INTO agent_runs(run_id, started_at, status, meta) VALUES (?, ?, 'running', ?)",
                (run_id, _now(), _dumps(meta or {})),
            )

    def finish_run(self, run_id: str, status: str, verdict: str,
                   final_analysis: str) -> None:
        with self._lock, self._conn:
            self._execute(
                "UPDATE agent_runs SET finished_at=?, status=?, verdict=?, final_analysis=? WHERE run_id=?",
                (_now(), status, verdict, final_analysis, run_id),
            )
            self._execute("DELETE FROM active_owners WHERE run_id=?", (run_id,))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._execute("SELECT * FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["meta"] = json.loads(d.get("meta") or "{}")
        return d

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self._execute("SELECT * FROM agent_runs ORDER BY started_at DESC").fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["meta"] = json.loads(d.get("meta") or "{}")
            out.append(d)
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
        count = 0
        with self._lock, self._conn:
            rows = self._execute(
                "SELECT r.run_id, o.stamp FROM agent_runs r LEFT JOIN active_owners o USING(run_id) "
                "WHERE r.status='running' AND r.run_id NOT IN (SELECT run_id FROM repair_jobs "
                "WHERE phase NOT IN ('done','conflict','review','quarantined'))"
            ).fetchall()
            for row in rows:
                if not alive(row["stamp"]):
                    count += self._execute(
                        "UPDATE agent_runs SET status='interrupted',finished_at=?,final_analysis=? "
                        "WHERE run_id=? AND status='running'", (_now(), reason, row["run_id"])).rowcount
                    self._execute("DELETE FROM active_owners WHERE run_id=?", (row["run_id"],))
        return count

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
