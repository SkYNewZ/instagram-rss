import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from instagram_rss.ai import Call, Summary
from instagram_rss.rsshub import Post

MAX_ATTEMPTS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    account TEXT NOT NULL,
    id TEXT NOT NULL,
    url TEXT NOT NULL,
    published TEXT NOT NULL,
    media_type TEXT NOT NULL,
    title TEXT,
    bullets TEXT,
    tags TEXT,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account, id)
);
CREATE TABLE IF NOT EXISTS ai_calls (
    ts TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    engine TEXT NOT NULL,
    status TEXT NOT NULL,
    units TEXT NOT NULL,
    rate_limits TEXT NOT NULL,
    account TEXT NOT NULL,
    post_id TEXT NOT NULL,
    cost_usd REAL,
    wasted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ai_calls_ts ON ai_calls (ts);
CREATE TABLE IF NOT EXISTS balances (
    ts TEXT NOT NULL,
    currency TEXT NOT NULL,
    total REAL NOT NULL,
    granted REAL NOT NULL,
    topped_up REAL NOT NULL,
    is_available INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class Entry:
    account: str
    id: str
    url: str
    published: datetime
    summary: Summary


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def settled_ids(db: sqlite3.Connection, account: str) -> set[str]:
    rows = db.execute(
        "SELECT id FROM posts WHERE account = ? AND status IN ('done', 'failed')",
        (account,),
    )
    return {row[0] for row in rows}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(post: Post) -> tuple[str, str, str, str, str, str]:
    return post.account, post.id, post.url, post.published.isoformat(), post.media_type, _now()


def save_done(db: sqlite3.Connection, post: Post, summary: Summary) -> None:
    with db:
        db.execute(
            """INSERT INTO posts (account, id, url, published, media_type, updated_at, title, bullets, tags, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'done')
               ON CONFLICT (account, id) DO UPDATE SET title = excluded.title, bullets = excluded.bullets,
                 tags = excluded.tags, status = 'done', updated_at = excluded.updated_at""",
            (*_row(post), summary.title, json.dumps(summary.bullets), json.dumps(summary.tags)),
        )


def record_failure(db: sqlite3.Connection, post: Post) -> int:
    with db:
        (attempts,) = db.execute(
            """INSERT INTO posts (account, id, url, published, media_type, updated_at, status, attempts)
               VALUES (?, ?, ?, ?, ?, ?, IIF(1 >= ?, 'failed', 'pending'), 1)
               ON CONFLICT (account, id) DO UPDATE SET attempts = attempts + 1, updated_at = excluded.updated_at,
                 status = IIF(attempts + 1 >= ?, 'failed', 'pending')
               RETURNING attempts""",
            (*_row(post), MAX_ATTEMPTS, MAX_ATTEMPTS),
        ).fetchone()
    return attempts


def latest_entries(db: sqlite3.Connection, accounts: tuple[str, ...], limit: int) -> list[Entry]:
    marks = ",".join("?" * len(accounts))
    rows = db.execute(
        f"SELECT account, id, url, published, title, bullets, tags FROM posts "  # noqa: S608 - only "?" placeholders are interpolated
        f"WHERE status = 'done' AND account IN ({marks}) ORDER BY published DESC LIMIT ?",
        (*accounts, limit),
    )
    return [
        Entry(account, id_, url, datetime.fromisoformat(published),
              Summary(title, tuple(json.loads(bullets)), tuple(json.loads(tags))))
        for account, id_, url, published, title, bullets, tags in rows
    ]  # fmt: skip


def save_call(
    db: sqlite3.Connection, ts: datetime, provider: str, account: str, post_id: str, call: Call, cost: float | None
) -> None:
    with db:
        db.execute(
            """INSERT INTO ai_calls (ts, provider, model, engine, status, units, rate_limits, account, post_id, cost_usd)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts.isoformat(), provider, call.model, call.engine, call.status, json.dumps(call.units),
             json.dumps(call.rate_limits), account, post_id, cost),
        )  # fmt: skip


def mark_wasted(db: sqlite3.Connection, account: str, post_id: str, since: datetime) -> None:
    with db:
        db.execute(
            "UPDATE ai_calls SET wasted = 1 WHERE account = ? AND post_id = ? AND ts >= ?",
            (account, post_id, since.isoformat()),
        )


def save_balance(db: sqlite3.Connection, ts: datetime, body: dict) -> None:
    with db:
        db.executemany(
            "INSERT INTO balances (ts, currency, total, granted, topped_up, is_available) VALUES (?, ?, ?, ?, ?, ?)",
            [(ts.isoformat(), b["currency"], float(b["total_balance"]), float(b["granted_balance"]),
              float(b["topped_up_balance"]), bool(body["is_available"])) for b in body["balance_infos"]],
        )  # fmt: skip
