"""SQLite: клиенты, абонементы, списания, возвраты, согласования, журнал, очередь сообщений."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    profile TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    name TEXT,
    email TEXT,
    UNIQUE (profile, chat_id)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    profile TEXT NOT NULL,
    tariff_id TEXT NOT NULL,
    price TEXT NOT NULL,
    lessons INTEGER,
    status TEXT NOT NULL,            -- pending, active, past_due, paused, cancelled
    autopay INTEGER NOT NULL DEFAULT 1,
    payment_method_id TEXT,
    period_start TEXT,
    next_charge_date TEXT,
    paused_until TEXT,
    lessons_used INTEGER NOT NULL DEFAULT 0,
    cancel_quote TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS charges (
    id INTEGER PRIMARY KEY,
    sub_id INTEGER NOT NULL REFERENCES subscriptions(id),
    period TEXT NOT NULL,            -- первый день оплаченного периода
    kind TEXT NOT NULL,              -- first, auto, link
    payment_id TEXT,
    amount TEXT NOT NULL,
    status TEXT NOT NULL,            -- pending, succeeded, canceled
    reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (sub_id, period, kind)
);
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY,
    sub_id INTEGER NOT NULL,
    payment_id TEXT NOT NULL,
    amount TEXT NOT NULL,
    refund_id TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    profile TEXT NOT NULL,
    sub_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    amount TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    sim_date TEXT NOT NULL,
    profile TEXT NOT NULL,
    sub_id INTEGER,
    actor TEXT NOT NULL,             -- client, agent, guard, owner, scheduler, kassa
    action TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    buttons TEXT,
    sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY,
    profile TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class DB:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._lock = threading.RLock()

    @contextmanager
    def tx(self):
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, args).fetchall()

    def run(self, sql: str, *args) -> int:
        with self._lock:
            return self.conn.execute(sql, args).lastrowid

    def update(self, sql: str, *args) -> int:
        """UPDATE/DELETE, возвращает число затронутых строк: на нём держатся атомарные переходы статусов."""
        with self._lock:
            return self.conn.execute(sql, args).rowcount

    def get(self, key: str) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key=?", key)
        return row["value"] if row else None

    def put(self, key: str, value: str | None) -> None:
        if value is None:
            self.run("DELETE FROM settings WHERE key=?", key)
        else:
            self.run("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", key, value)

    # Часы стенда: дату можно перематывать, чтобы показать месяц за минуту.
    def today(self) -> date:
        row = self.one("SELECT value FROM settings WHERE key='today'")
        return date.fromisoformat(row["value"]) if row else date.today()

    def set_today(self, day: date) -> None:
        self.run("INSERT OR REPLACE INTO settings(key, value) VALUES ('today', ?)", day.isoformat())

    def log(self, profile: str, actor: str, action: str, detail: str = "", sub_id: int | None = None) -> None:
        self.run(
            "INSERT INTO journal(ts, sim_date, profile, sub_id, actor, action, detail) VALUES (?,?,?,?,?,?,?)",
            datetime.now().isoformat(timespec="seconds"),
            self.today().isoformat(),
            profile,
            sub_id,
            actor,
            action,
            detail,
        )

    def send(self, chat_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> None:
        self.run(
            "INSERT INTO outbox(chat_id, text, buttons) VALUES (?,?,?)",
            chat_id,
            text,
            json.dumps(buttons, ensure_ascii=False) if buttons else None,
        )

    def reset(self) -> None:
        with self._lock:
            for table in (
                "clients",
                "subscriptions",
                "charges",
                "refunds",
                "approvals",
                "journal",
                "outbox",
                "history",
                "settings",
            ):
                self.conn.execute(f"DELETE FROM {table}")
