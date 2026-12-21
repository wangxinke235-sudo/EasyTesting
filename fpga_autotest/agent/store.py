"""SQLite store for agent runs, case outcomes, diagnosis and reasoning timeline.

Tables:
  agent_runs(run_id PK, started_at, finished_at, status, verdict, final_analysis, meta)
  agent_cases(run_id, case_name, seq, status, duration_s, error, checks, diagnosis, logs, PK(run_id, case_name))
  agent_events(id PK, run_id, seq, ts, kind, title, detail, data)
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_agent_run_id() -> str:
    return "agent__" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "__" + uuid.uuid4().hex[:6]


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class AgentStore:
    def __init__(self, database: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.database, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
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
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                run_id TEXT
            );
            """
        )
        # migrate older databases that predate per-case log capture
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(agent_cases)")}
        if "logs" not in cols:
            self._conn.execute("ALTER TABLE agent_cases ADD COLUMN logs TEXT")
        self._conn.commit()

    # ---- runs -----------------------------------------------------------
    def create_run(self, run_id: str, meta: dict[str, Any] | None = None) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_runs(run_id, started_at, status, meta) VALUES (?, ?, 'running', ?)",
                (run_id, _now(), _dumps(meta or {})),
            )

    def finish_run(self, run_id: str, status: str, verdict: str,
                   final_analysis: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE agent_runs SET finished_at=?, status=?, verdict=?, final_analysis=? WHERE run_id=?",
                (_now(), status, verdict, final_analysis, run_id),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["meta"] = json.loads(d.get("meta") or "{}")
        return d

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM agent_runs ORDER BY started_at DESC").fetchall()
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
        with self._conn:
            self._conn.execute(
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
        row = self._conn.execute(
            "SELECT logs FROM agent_cases WHERE run_id=? AND case_name=?", (run_id, case_name)
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["logs"] or "[]")

    def get_cases(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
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
        with self._conn:
            self._conn.execute(
                "INSERT INTO agent_events(run_id, seq, ts, kind, title, detail, data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, seq, _now(), kind, title, detail, _dumps(data) if data is not None else None),
            )

    def next_seq(self, run_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM agent_events WHERE run_id=?", (run_id,)
        ).fetchone()
        return int(row["m"]) + 1

    # ---- chat -----------------------------------------------------------
    def add_chat(self, role: str, content: str, run_id: str | None = None) -> dict[str, Any]:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO chat_messages(ts, role, content, run_id) VALUES (?, ?, ?, ?)",
                (_now(), role, content, run_id),
            )
            msg_id = cur.lastrowid
        return {"id": msg_id, "ts": _now(), "role": role, "content": content, "run_id": run_id}

    def chat_history(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, ts, role, content, run_id FROM chat_messages ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear_chat(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM chat_messages")

    def get_events(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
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
