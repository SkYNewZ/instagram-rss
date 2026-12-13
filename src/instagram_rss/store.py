import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from instagram_rss.ai import Summary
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
)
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
    db.execute(SCHEMA)
    return db


def settled_ids(db: sqlite3.Connection, account: str) -> set[str]:
    rows = db.execute(
        "SELECT id FROM posts WHERE account = ? AND status IN ('done', 'failed')",
        (account,),
    )
    return {row[0] for row in rows}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def save_done(db: sqlite3.Connection, post: Post, summary: Summary) -> None:
    with db:
        db.execute(
            """INSERT INTO posts (account, id, url, published, media_type, title, bullets, tags, status, attempts, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'done', 0, ?)
               ON CONFLICT (account, id) DO UPDATE SET title = excluded.title, bullets = excluded.bullets,
                 tags = excluded.tags, status = 'done', updated_at = excluded.updated_at""",
            (post.account, post.id, post.url, post.published.astimezone(UTC).isoformat(), post.media_type, summary.title,
             json.dumps(summary.bullets), json.dumps(summary.tags), _now()),
        )  # fmt: skip


def record_failure(db: sqlite3.Connection, post: Post) -> int:
    with db:
        db.execute(
            """INSERT INTO posts (account, id, url, published, media_type, status, attempts, updated_at)
               VALUES (?, ?, ?, ?, ?, 'pending', 1, ?)
               ON CONFLICT (account, id) DO UPDATE SET attempts = attempts + 1, updated_at = excluded.updated_at""",
            (
                post.account,
                post.id,
                post.url,
                post.published.astimezone(UTC).isoformat(),
                post.media_type,
                _now(),
            ),
        )
        db.execute(
            "UPDATE posts SET status = 'failed' WHERE account = ? AND id = ? AND attempts >= ?",
            (post.account, post.id, MAX_ATTEMPTS),
        )
    (attempts,) = db.execute(
        "SELECT attempts FROM posts WHERE account = ? AND id = ?",
        (post.account, post.id),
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
