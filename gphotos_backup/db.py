"""SQLite index. One media record per Google media key, plus album membership and link names."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

UNSET = object()

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    media_key TEXT PRIMARY KEY,
    filename TEXT,
    description TEXT,
    taken_ts INTEGER,
    tz_offset INTEGER,
    upload_ts INTEGER,
    is_video INTEGER NOT NULL DEFAULT 0,
    is_live INTEGER NOT NULL DEFAULT 0,
    video_duration_ms INTEGER,
    size_bytes INTEGER,
    context_album_key TEXT,
    context_auth_key TEXT,
    local_path TEXT,
    companion_path TEXT,
    extra_paths TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    bytes_written INTEGER,
    first_seen_at TEXT,
    downloaded_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS paths (
    path_key TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL,
    media_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS albums (
    album_key TEXT PRIMARY KEY,
    title TEXT,
    safe_name TEXT UNIQUE,
    auth_key TEXT,
    is_shared INTEGER NOT NULL DEFAULT 0,
    item_count INTEGER,
    remote_modified_ts INTEGER,
    membership_pass INTEGER,
    last_scan_at TEXT,
    first_seen_pass INTEGER,
    seen_pass INTEGER
);
CREATE TABLE IF NOT EXISTS album_items (
    album_key TEXT NOT NULL REFERENCES albums(album_key) ON DELETE CASCADE,
    media_key TEXT NOT NULL,
    link_names TEXT,
    link_methods TEXT,
    first_seen_pass INTEGER,
    last_seen_pass INTEGER,
    PRIMARY KEY (album_key, media_key)
);
CREATE INDEX IF NOT EXISTS idx_album_items_media ON album_items(media_key);
CREATE INDEX IF NOT EXISTS idx_media_status ON media(status);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

_MEDIA_FIELDS = (
    "filename",
    "description",
    "taken_ts",
    "tz_offset",
    "upload_ts",
    "is_video",
    "is_live",
    "video_duration_ms",
    "size_bytes",
    "context_album_key",
    "context_auth_key",
    "local_path",
    "companion_path",
    "extra_paths",
    "status",
    "error",
    "bytes_written",
    "downloaded_at",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), timeout=60, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=60000")
            self._conn.executescript(SCHEMA)
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2):
                raise RuntimeError(f"Index schema version {version} is newer than this tool supports (2).")
            if version < 2:
                columns = {row[1] for row in self._conn.execute("PRAGMA table_info(album_items)").fetchall()}
                if "link_methods" not in columns:
                    self._conn.execute("ALTER TABLE album_items ADD COLUMN link_methods TEXT")
            self._conn.execute("PRAGMA user_version=2")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- meta / passes -------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def all_meta(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM meta").fetchall()
        return {row["key"]: row["value"] for row in rows if row["value"] is not None}

    def set_meta(self, key: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._conn.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )
            self._conn.commit()

    def next_pass_id(self) -> int:
        with self._lock:
            value = int(self.get_meta("pass_counter", "0") or 0) + 1
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES('pass_counter', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(value),),
            )
            self._conn.commit()
        return value

    # ---- media ---------------------------------------------------------
    def upsert_media(self, media_key: str, **fields) -> None:
        """Insert or fill metadata. None means 'unknown'; existing values are kept."""
        unknown = set(fields) - set(_MEDIA_FIELDS) - {"first_seen_at"}
        if unknown:
            raise ValueError(f"Unknown media fields: {sorted(unknown)}")
        with self._lock:
            row = self._conn.execute("SELECT * FROM media WHERE media_key=?", (media_key,)).fetchone()
            now = _now()
            if row is None:
                self._conn.execute(
                    "INSERT INTO media(media_key, first_seen_at, updated_at) VALUES(?, ?, ?)",
                    (media_key, now, now),
                )
                current: dict = {}
            else:
                current = dict(row)
            changes: dict = {}
            for key, value in fields.items():
                if value is None:
                    continue
                if key == "description" and value == "":
                    continue
                if key in {"is_video", "is_live"}:
                    if bool(value):
                        changes[key] = 1
                    continue
                if key in {"context_album_key", "context_auth_key"}:
                    if current.get(key):
                        continue
                if key == "extra_paths" and not isinstance(value, str):
                    value = json.dumps(value)
                if current.get(key) == value:
                    continue
                changes[key] = value
            if changes:
                changes["updated_at"] = now
                assignments = ", ".join(f"{key}=?" for key in changes)
                self._conn.execute(
                    f"UPDATE media SET {assignments} WHERE media_key=?",
                    (*changes.values(), media_key),
                )
            self._conn.commit()

    def get_media(self, media_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM media WHERE media_key=?", (media_key,)).fetchone()
        return dict(row) if row else None

    def pending_media(self, limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM media WHERE status != 'downloaded' ORDER BY first_seen_at, media_key"
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (int(limit),)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def downloaded_media(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM media WHERE status='downloaded'").fetchall()
        return [dict(row) for row in rows]

    def all_media(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM media").fetchall()
        return [dict(row) for row in rows]

    def set_media_paths(
        self,
        media_key: str,
        *,
        local_path=UNSET,
        companion_path=UNSET,
        extra_paths=UNSET,
        status=UNSET,
        error=UNSET,
    ) -> None:
        """Reserve or update the files owned by one media key and rebuild its path ownership rows."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM media WHERE media_key=?", (media_key,)).fetchone()
            if row is None:
                raise KeyError(media_key)
            current = dict(row)
            local = current["local_path"] if local_path is UNSET else local_path
            companion = current["companion_path"] if companion_path is UNSET else companion_path
            extras = current["extra_paths"] if extra_paths is UNSET else extra_paths
            if extras is not None and not isinstance(extras, str):
                extras = json.dumps(extras)
            new_status = current["status"] if status is UNSET else status
            new_error = current["error"] if error is UNSET else error
            now = _now()
            with self._conn:
                self._conn.execute(
                    "UPDATE media SET local_path=?, companion_path=?, extra_paths=?, status=?, error=?, updated_at=? "
                    "WHERE media_key=?",
                    (local, companion, extras, new_status, new_error, now, media_key),
                )
                self._conn.execute("DELETE FROM paths WHERE media_key=?", (media_key,))
                for rel in [local, companion, *(json.loads(extras) if extras else [])]:
                    if rel:
                        self._conn.execute(
                            "INSERT INTO paths(path_key, rel_path, media_key) VALUES(?, ?, ?) "
                            "ON CONFLICT(path_key) DO UPDATE SET rel_path=excluded.rel_path, media_key=excluded.media_key",
                            (rel.casefold(), rel, media_key),
                        )

    def path_owner(self, rel_path: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT media_key FROM paths WHERE path_key=?", (rel_path.casefold(),)).fetchone()
        return row["media_key"] if row else None

    def mark_downloaded(self, media_key: str, bytes_written: int | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE media SET status='downloaded', error=NULL, downloaded_at=?, updated_at=?, "
                "bytes_written=COALESCE(?, bytes_written) WHERE media_key=?",
                (_now(), _now(), bytes_written, media_key),
            )
            self._conn.commit()

    def mark_failed(self, media_key: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE media SET status='failed', error=?, updated_at=? WHERE media_key=?",
                (error[:1000], _now(), media_key),
            )
            self._conn.commit()

    # ---- albums --------------------------------------------------------
    def upsert_album(
        self,
        album_key: str,
        *,
        title: str | None,
        auth_key: str | None,
        is_shared: bool,
        item_count: int | None,
        remote_modified_ts: int | None,
        seen_pass: int | None,
        first_seen_pass: int,
    ) -> None:
        with self._lock:
            existing = self._conn.execute("SELECT * FROM albums WHERE album_key=?", (album_key,)).fetchone()
            now = _now()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO albums(album_key, title, auth_key, is_shared, item_count, remote_modified_ts, "
                    "last_scan_at, first_seen_pass, seen_pass) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        album_key,
                        title,
                        auth_key,
                        int(is_shared),
                        item_count,
                        remote_modified_ts,
                        now,
                        first_seen_pass,
                        seen_pass,
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE albums SET title=?, auth_key=COALESCE(?, auth_key), is_shared=?, "
                    "item_count=COALESCE(?, item_count), remote_modified_ts=COALESCE(?, remote_modified_ts), "
                    "last_scan_at=?, seen_pass=COALESCE(?, seen_pass) WHERE album_key=?",
                    (
                        title,
                        auth_key,
                        int(is_shared),
                        item_count,
                        remote_modified_ts,
                        now,
                        seen_pass,
                        album_key,
                    ),
                )
            self._conn.commit()

    def assign_album_safe_name(self, album_key: str, safe_name: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE albums SET safe_name=? WHERE album_key=?", (safe_name, album_key))
            self._conn.commit()

    def get_album(self, album_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM albums WHERE album_key=?", (album_key,)).fetchone()
        return dict(row) if row else None

    def list_albums(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM albums ORDER BY title COLLATE NOCASE, album_key").fetchall()
        return [dict(row) for row in rows]

    def delete_stale_albums(self, pass_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM albums WHERE seen_pass IS NULL OR seen_pass != ?", (pass_id,)
            ).fetchall()
            stale = [dict(row) for row in rows]
            if stale:
                with self._conn:
                    self._conn.executemany("DELETE FROM albums WHERE album_key=?", [(a["album_key"],) for a in stale])
        return stale

    def upsert_album_item(self, album_key: str, media_key: str, pass_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO album_items(album_key, media_key, first_seen_pass, last_seen_pass) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(album_key, media_key) DO UPDATE SET last_seen_pass=excluded.last_seen_pass",
                (album_key, media_key, pass_id, pass_id),
            )
            self._conn.commit()

    def set_album_membership_pass(self, album_key: str, pass_id: int) -> None:
        """Mark the last complete membership scan. Rows with another pass are removals awaiting link cleanup."""
        with self._lock:
            self._conn.execute("UPDATE albums SET membership_pass=? WHERE album_key=?", (pass_id, album_key))
            self._conn.commit()

    def delete_inactive_album_items(self, album_key: str, membership_pass: int) -> int:
        """Delete removed memberships only after their old links have been cleaned up."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM album_items WHERE album_key=? AND (last_seen_pass IS NULL OR last_seen_pass != ?)",
                (album_key, membership_pass),
            )
            self._conn.commit()
        return cursor.rowcount

    def album_media(self, album_key: str) -> list[dict]:
        """All rows for an album, including removed memberships awaiting link cleanup (active=0)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ai.link_names AS link_names, ai.link_methods AS link_methods, "
                "CASE WHEN a.membership_pass IS NOT NULL AND ai.last_seen_pass = a.membership_pass "
                "THEN 1 ELSE 0 END AS active, m.* "
                "FROM album_items ai JOIN albums a ON a.album_key = ai.album_key "
                "JOIN media m ON m.media_key = ai.media_key WHERE ai.album_key=? "
                "ORDER BY COALESCE(m.taken_ts, 0), m.media_key",
                (album_key,),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_link_names(
        self,
        album_key: str,
        media_key: str,
        names: list[str] | None,
        methods: dict[str, str] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE album_items SET link_names=?, link_methods=? WHERE album_key=? AND media_key=?",
                (
                    json.dumps(names) if names else None,
                    json.dumps(methods) if names and methods else None,
                    album_key,
                    media_key,
                ),
            )
            self._conn.commit()

    def link_method_counts(self) -> dict[str, int]:
        """Count active album links by recorded method (hardlink, symlink, copy)."""
        counts = {"hardlink": 0, "symlink": 0, "copy": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT ai.link_methods AS link_methods FROM album_items ai "
                "JOIN albums a ON a.album_key = ai.album_key "
                "WHERE a.membership_pass IS NOT NULL AND ai.last_seen_pass = a.membership_pass"
            ).fetchall()
        for row in rows:
            try:
                methods = json.loads(row["link_methods"]) if row["link_methods"] else {}
            except (TypeError, ValueError):
                continue
            if not isinstance(methods, dict):
                continue
            for value in methods.values():
                if value in counts:
                    counts[value] += 1
        return counts

    def size_info(self) -> dict[str, int]:
        """Known media size totals from Google metadata and downloaded original bytes."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS total_items, "
                "COALESCE(SUM(CASE WHEN size_bytes IS NOT NULL AND size_bytes > 0 THEN 1 ELSE 0 END), 0) AS sized_items, "
                "COALESCE(SUM(CASE WHEN size_bytes IS NOT NULL AND size_bytes > 0 THEN size_bytes ELSE 0 END), 0) AS known_bytes, "
                "COALESCE(SUM(CASE WHEN status='downloaded' THEN bytes_written ELSE 0 END), 0) AS downloaded_bytes "
                "FROM media"
            ).fetchone()
        return {key: int(row[key] or 0) for key in ("total_items", "sized_items", "known_bytes", "downloaded_bytes")}

    def stats(self) -> dict:
        with self._lock:
            media = {
                row["status"]: row["count"]
                for row in self._conn.execute("SELECT status, COUNT(*) AS count FROM media GROUP BY status")
            }
            bytes_written = self._conn.execute(
                "SELECT COALESCE(SUM(bytes_written), 0) FROM media WHERE status='downloaded'"
            ).fetchone()[0]
            albums = self._conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
            memberships = self._conn.execute("SELECT COUNT(*) FROM album_items").fetchone()[0]
            linked = self._conn.execute("SELECT COUNT(*) FROM album_items WHERE link_names IS NOT NULL").fetchone()[0]
        return {
            "downloaded": media.get("downloaded", 0),
            "pending": media.get("pending", 0),
            "downloading": media.get("downloading", 0),
            "failed": media.get("failed", 0),
            "total": sum(media.values()),
            "bytes_written": bytes_written,
            "albums": albums,
            "memberships": memberships,
            "linked_items": linked,
        }
