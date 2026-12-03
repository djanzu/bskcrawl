"""SQLite state store.

Tracks which accounts are watched and exactly which posts/images have
already been downloaded, so each cron run only fetches new material.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    handle         TEXT PRIMARY KEY,
    did            TEXT,
    added_at       TEXT NOT NULL,
    last_run_at    TEXT,
    last_post_uri  TEXT,
    last_indexed_at TEXT
);

CREATE TABLE IF NOT EXISTS posts (
    uri          TEXT PRIMARY KEY,
    account      TEXT NOT NULL,
    author_did   TEXT,
    cid          TEXT,
    created_at   TEXT,
    indexed_at   TEXT,
    text         TEXT,
    processed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_account ON posts (account);

CREATE TABLE IF NOT EXISTS media (
    post_uri      TEXT NOT NULL,
    account       TEXT NOT NULL,
    idx           INTEGER NOT NULL,
    url           TEXT NOT NULL,
    alt           TEXT,
    width         INTEGER,
    height        INTEGER,
    path          TEXT NOT NULL,
    bytes         INTEGER,
    sha256        TEXT,
    downloaded_at TEXT NOT NULL,
    PRIMARY KEY (post_uri, idx)
);

CREATE INDEX IF NOT EXISTS idx_media_account ON media (account);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_handle(handle: str) -> str:
    """Lowercase and strip a leading '@' — handles are case-insensitive."""
    return handle.strip().lstrip("@").lower()


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------------------------------------------------------- accounts

    def add_account(self, handle: str, did: str | None = None) -> None:
        handle = normalize_handle(handle)
        self.conn.execute(
            """
            INSERT INTO accounts (handle, did, added_at)
            VALUES (?, ?, ?)
            ON CONFLICT (handle) DO UPDATE SET did = COALESCE(excluded.did, did)
            """,
            (handle, did, utcnow_iso()),
        )
        self.conn.commit()

    def remove_account(self, handle: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM accounts WHERE handle = ?", (normalize_handle(handle),)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_account(self, handle: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM accounts WHERE handle = ?", (normalize_handle(handle),)
        ).fetchone()

    def list_accounts(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM accounts ORDER BY added_at, handle"
        ).fetchall()

    def set_last_run(self, handle: str) -> None:
        self.conn.execute(
            "UPDATE accounts SET last_run_at = ? WHERE handle = ?",
            (utcnow_iso(), normalize_handle(handle)),
        )
        self.conn.commit()

    def set_checkpoint(
        self, handle: str, last_post_uri: str | None, last_indexed_at: str | None
    ) -> None:
        self.conn.execute(
            "UPDATE accounts SET last_post_uri = ?, last_indexed_at = ? WHERE handle = ?",
            (last_post_uri, last_indexed_at, normalize_handle(handle)),
        )
        self.conn.commit()

    # ------------------------------------------------------------------- posts

    def is_post_processed(self, uri: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM posts WHERE uri = ?", (uri,)
        ).fetchone()
        return row is not None

    def mark_post_processed(
        self,
        *,
        uri: str,
        account: str,
        author_did: str | None,
        cid: str | None,
        created_at: str | None,
        indexed_at: str | None,
        text: str | None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO posts
                    (uri, account, author_did, cid, created_at, indexed_at, text, processed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uri,
                    normalize_handle(account),
                    author_did,
                    cid,
                    created_at,
                    indexed_at,
                    text,
                    utcnow_iso(),
                ),
            )

    def record_media(
        self,
        *,
        post_uri: str,
        account: str,
        idx: int,
        url: str,
        alt: str | None,
        width: int | None,
        height: int | None,
        path: str,
        size: int,
        sha256: str,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO media
                    (post_uri, account, idx, url, alt, width, height, path, bytes, sha256, downloaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_uri,
                    normalize_handle(account),
                    idx,
                    url,
                    alt,
                    width,
                    height,
                    path,
                    size,
                    sha256,
                    utcnow_iso(),
                ),
            )

    def counts(self, handle: str) -> tuple[int, int]:
        """Return (processed posts, downloaded images) for an account."""
        handle = normalize_handle(handle)
        posts = self.conn.execute(
            "SELECT COUNT(*) FROM posts WHERE account = ?", (handle,)
        ).fetchone()[0]
        images = self.conn.execute(
            "SELECT COUNT(*) FROM media WHERE account = ?", (handle,)
        ).fetchone()[0]
        return posts, images
