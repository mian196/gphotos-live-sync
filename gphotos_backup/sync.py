"""Backup engine: enumerate Google Photos, download originals, and mirror albums with links."""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .api import (
    DEFAULT_WORKERS,
    BATCH_INFO_CHUNK,
    AlbumRecord,
    AuthError,
    MediaItem,
    PhotosApiError,
    RateLimitError,
)
from .db import Database
from .paths import (
    capture_datetime,
    extension_for_content_type,
    filename_from_content_disposition,
    is_zip_file,
    library_folder,
    posix_join,
    rel_to_abs,
    sanitize_album_name,
    sanitize_filename,
    set_file_times,
    split_collision_name,
)

log = logging.getLogger("gphotos_backup.sync")

STATE_DIR_NAME = ".gphotos-backup"
DEFAULT_LOW_SPACE_GB = 2.0
LIBRARY_ROOT = "Library"
ALBUMS_ROOT = "Albums"
_MOTION_EXTENSIONS = {".mov", ".mp4", ".m4v", ".hevc"}
_GIB = 1024**3


@dataclass
class PassResult:
    full: bool = True
    new_media: int = 0
    total_media: int = 0
    albums: int = 0
    downloaded: int = 0
    already_present: int = 0
    failed: int = 0
    link_new: int = 0
    link_removed: int = 0
    link_methods: dict = field(default_factory=lambda: {"hardlink": 0, "symlink": 0, "copy": 0})
    errors: list[str] = field(default_factory=list)
    pending_left: int = 0


@dataclass
class DryRunReport:
    remote_library_items: int = 0
    remote_albums: int = 0
    new_media: int = 0
    new_albums: int = 0
    would_download: int = 0
    already_downloaded: int = 0
    memberships_to_add: int = 0
    memberships_to_remove: int = 0


class InstanceLock:
    """One backup process at a time for a target folder. Released automatically if the process dies."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()


def _parse_json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (ValueError, TypeError):
        return []
    return [item for item in data if isinstance(item, str)] if isinstance(data, list) else []


def _parse_json_dict(value: str | None) -> dict[str, str]:
    if not value:
        return {}
    try:
        data = json.loads(value)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: val for key, val in data.items() if isinstance(key, str) and val in {"hardlink", "symlink", "copy"}}


def _unique_album_name(base: str, reserved: set[str]) -> str:
    candidate = base
    number = 2
    while candidate.casefold() in reserved:
        candidate = f"{base} ({number})"[:80].rstrip(" .")
        number += 1
    return candidate


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


class SyncEngine:
    def __init__(
        self,
        target: Path,
        db: Database,
        api,
        *,
        workers: int = DEFAULT_WORKERS,
        limit: int | None = None,
        sidecars: bool = False,
        recent_pages: int = 3,
        low_space_gb: float = DEFAULT_LOW_SPACE_GB,
        convert_existing_copies: bool = False,
        api_factory=None,
        ui_fetcher=None,
        sleep=time.sleep,
    ):
        self.target = Path(target)
        self.db = db
        self.api = api
        self.api_factory = api_factory or (lambda: api.clone() if hasattr(api, "clone") else api)
        self.ui_fetcher = ui_fetcher
        self.workers = max(1, int(workers))
        self.limit = limit
        self.sidecars = bool(sidecars)
        self.recent_pages = max(1, int(recent_pages))
        self.low_space_gb = max(0.0, float(low_space_gb))
        self.convert_existing_copies = bool(convert_existing_copies)
        self.sleep = sleep
        self.state_dir = self.target / STATE_DIR_NAME
        self.tmp_dir = self.state_dir / "tmp"
        self._errors: list[str] = []
        self._error_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._pass_stats: dict = {}

    # ---- shared bookkeeping ---------------------------------------------
    def _add_error(self, message: str) -> None:
        with self._error_lock:
            if message not in self._errors:
                self._errors.append(message)
        log.error(message)

    def _error_snapshot(self) -> list[str]:
        with self._error_lock:
            return list(self._errors)

    def _reset_pass_state(self) -> None:
        self._errors = []
        self._pass_stats = {
            "new_media": 0,
            "downloaded": 0,
            "already_present": 0,
            "failed": 0,
            "link_new": 0,
            "link_removed": 0,
            "link_methods": {"hardlink": 0, "symlink": 0, "copy": 0},
        }

    # ---- metadata ingestion ---------------------------------------------
    @staticmethod
    def _item_fields(
        item: MediaItem, context_album_key: str | None = None, context_auth_key: str | None = None
    ) -> dict:
        return {
            "taken_ts": item.taken_ts,
            "tz_offset": item.tz_offset,
            "upload_ts": item.upload_ts,
            "is_video": item.is_video,
            "is_live": item.is_live,
            "video_duration_ms": item.video_duration_ms,
            "filename": item.filename,
            "description": item.description,
            "size_bytes": item.size_bytes,
            "context_album_key": context_album_key,
            "context_auth_key": context_auth_key,
        }

    def _ingest_items(
        self, items: list[MediaItem], *, context_album_key: str | None = None, context_auth_key: str | None = None
    ) -> int:
        new_count = 0
        for item in items:
            if self.db.get_media(item.media_key) is None:
                new_count += 1
            self.db.upsert_media(
                item.media_key,
                **self._item_fields(item, context_album_key, context_auth_key),
            )
        if items:
            self._apply_batch_info(self._unique_keys(item.media_key for item in items))
        return new_count

    @staticmethod
    def _unique_keys(keys) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for key in keys:
            if key and key not in seen:
                seen.add(key)
                result.append(key)
        return result

    def _apply_batch_info(self, keys: list[str]) -> None:
        for start in range(0, len(keys), BATCH_INFO_CHUNK):
            chunk = keys[start : start + BATCH_INFO_CHUNK]
            try:
                infos = self.api.get_batch_media_info(chunk)
            except (AuthError, RateLimitError):
                raise
            except Exception as exc:  # filenames are fetched per item during download as a fallback
                message = (
                    f"Batch filename lookup failed for {len(chunk)} item(s): {exc}. "
                    "Downloads will fetch filenames per item instead."
                )
                if message not in self._errors:
                    self._add_error(message)
                continue
            for info in infos:
                self.db.upsert_media(
                    info.media_key,
                    filename=info.filename,
                    description=info.description,
                    taken_ts=info.taken_ts,
                    tz_offset=info.tz_offset,
                    upload_ts=info.upload_ts,
                    size_bytes=info.size_bytes,
                )

    # ---- enumeration ----------------------------------------------------
    def _list_remote_albums(self) -> list[AlbumRecord]:
        albums: dict[str, AlbumRecord] = {}
        for page in self.api.iter_albums():
            for album in page.albums:
                albums[album.album_key] = album
        return list(albums.values())

    def _scan_album(self, album: AlbumRecord, pass_id: int, *, prune: bool, seen_pass: int | None) -> None:
        self.db.upsert_album(
            album.album_key,
            title=album.title,
            auth_key=album.auth_key,
            is_shared=album.is_shared,
            item_count=album.item_count,
            remote_modified_ts=album.modified_ts,
            seen_pass=seen_pass,
            first_seen_pass=pass_id,
        )
        title, auth_key, item_count = album.title, album.auth_key, album.item_count
        seen: set[str] = set()
        for page in self.api.iter_album_pages(album.album_key, album.auth_key):
            if page.title:
                title = page.title
            if page.auth_key:
                auth_key = page.auth_key
            if page.item_count is not None:
                item_count = page.item_count
            fresh = []
            for item in page.items:
                if item.media_key in seen:
                    continue
                seen.add(item.media_key)
                fresh.append(item)
            self._ingest_items(fresh, context_album_key=album.album_key, context_auth_key=auth_key)
            for item in fresh:
                self.db.upsert_album_item(album.album_key, item.media_key, pass_id)
        if prune:
            # Keep rows that vanished from this scan until their old album links are removed.
            self.db.set_album_membership_pass(album.album_key, pass_id)
        self.db.upsert_album(
            album.album_key,
            title=title or album.title,
            auth_key=auth_key,
            is_shared=album.is_shared,
            item_count=item_count,
            remote_modified_ts=album.modified_ts,
            seen_pass=seen_pass,
            first_seen_pass=pass_id,
        )

    def _assign_album_names(self, albums: list[AlbumRecord], only_keys: set[str] | None = None) -> dict[str, str]:
        """Give each targeted album a unique, Windows-safe folder name. Returns {album_key: old_name} for renames."""
        existing = {row["album_key"]: row for row in self.db.list_albums()}
        targeted = [a for a in albums if only_keys is None or a.album_key in only_keys]
        targeted_keys = {a.album_key for a in targeted}
        reserved: set[str] = set()
        for key, row in existing.items():
            if key not in targeted_keys and row.get("safe_name"):
                reserved.add(row["safe_name"].casefold())
        renamed: dict[str, str] = {}
        for album in targeted:
            row = existing.get(album.album_key) or {}
            old_name = row.get("safe_name")
            title = album.title or row.get("title") or album.album_key[:12]
            base = sanitize_album_name(title)
            if old_name and old_name.casefold() == base.casefold() and old_name.casefold() not in reserved:
                chosen = old_name
            else:
                chosen = _unique_album_name(base, reserved)
            reserved.add(chosen.casefold())
            if chosen != old_name:
                self.db.assign_album_safe_name(album.album_key, chosen)
                if old_name and old_name != chosen:
                    renamed[album.album_key] = old_name
                    log.info("album renamed: '%s' -> '%s' (album key %s)", old_name, chosen, album.album_key)
        return renamed

    def _enumerate_full(self, pass_id: int) -> dict[str, str]:
        albums = self._list_remote_albums()

        # Main timeline, library and archive together (source=3).
        for page in self.api.iter_library(source=3):
            count = self._ingest_items(page.items)
            with self._stats_lock:
                self._pass_stats["new_media"] += count

        for album in albums:
            self.db.upsert_album(
                album.album_key,
                title=album.title,
                auth_key=album.auth_key,
                is_shared=album.is_shared,
                item_count=album.item_count,
                remote_modified_ts=album.modified_ts,
                seen_pass=pass_id,
                first_seen_pass=pass_id,
            )
        for album in albums:
            self._scan_album(album, pass_id, prune=True, seen_pass=pass_id)

        current_keys = {album.album_key for album in albums}
        for old in self.db.list_albums():
            if old["album_key"] not in current_keys:
                self._cleanup_removed_album(old)
        stale = self.db.delete_stale_albums(pass_id)
        for old in stale:
            log.info(
                "album is no longer visible and was removed from the index: %s", old.get("title") or old["album_key"]
            )
        return self._assign_album_names(albums, only_keys=None)

    def _enumerate_light(self, pass_id: int) -> tuple[list[AlbumRecord], dict[str, str]]:
        # 1. "Recently added" view (upload order). It catches new uploads with old capture dates.
        try:
            for page in self.api.iter_recent_uploads(max_pages=self.recent_pages):
                count = self._ingest_items(page.items)
                with self._stats_lock:
                    self._pass_stats["new_media"] += count
        except (AuthError, RateLimitError):
            raise
        except Exception as exc:
            self._add_error(
                f"Recently added view failed: {exc}. New items with old capture dates may wait for the next full scan."
            )
        # 2. First pages of the normal timeline (taken-date order).
        for page in self.api.iter_library(source=3, max_pages=self.recent_pages):
            count = self._ingest_items(page.items)
            with self._stats_lock:
                self._pass_stats["new_media"] += count

        albums = self._list_remote_albums()
        scanned_keys: set[str] = set()
        for album in albums:
            existing = self.db.get_album(album.album_key)
            changed = existing is None
            if existing is not None:
                if (album.title or None) != (existing.get("title") or None):
                    changed = True
                if album.modified_ts is not None and album.modified_ts != existing.get("remote_modified_ts"):
                    changed = True
                if album.item_count is not None and album.item_count != existing.get("item_count"):
                    changed = True
            if not changed:
                continue
            log.info("scanning new or changed album: %s", album.title or album.album_key)
            # Keep the old full-pass marker so a later full scan can still detect removals.
            self._scan_album(album, pass_id, prune=True, seen_pass=None)
            scanned_keys.add(album.album_key)
        renamed = self._assign_album_names(albums, only_keys=scanned_keys) if scanned_keys else {}
        return albums, renamed

    # ---- album cleanup and linking --------------------------------------
    def _cleanup_removed_album(self, album: dict) -> None:
        safe_name = album.get("safe_name")
        if not safe_name:
            return
        old_names: set[str] = set()
        for row in self.db.album_media(album["album_key"]):
            old_names.update(_parse_json_list(row.get("link_names")))
        self._remove_old_links(safe_name, old_names, keep=set())

    def _remove_old_links(self, safe_name: str, old_names: set[str], *, keep: set[str]) -> int:
        """Remove only files this tool linked into an album folder. Unknown files are left alone."""
        album_dir = self.target / ALBUMS_ROOT / safe_name
        if not album_dir.is_dir():
            return 0
        removed = 0
        for name in old_names:
            if not name or name != Path(name).name or "/" in name or "\\" in name or name in {".", ".."}:
                continue
            if name.casefold() in keep:
                continue
            path = album_dir / name
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink()
                    removed += 1
                    with self._stats_lock:
                        self._pass_stats["link_removed"] = self._pass_stats.get("link_removed", 0) + 1
            except OSError as exc:
                self._add_error(f"Could not remove old album link Albums/{safe_name}/{name}: {exc}")
        try:
            album_dir.rmdir()
        except OSError:
            if album_dir.is_dir() and any(album_dir.iterdir()):
                log.warning(
                    "Album folder Albums/%s is not empty after cleanup; unknown files were left in place.", safe_name
                )
        return removed

    def _media_sources(self, row: dict) -> list[str]:
        """Return relative paths of all library files for one downloaded item, or [] and an error."""
        media_key = row["media_key"]
        primary = row.get("local_path")
        if not primary or not rel_to_abs(self.target, primary).is_file():
            self._add_error(
                f"Library file missing on disk for {media_key}: {primary or '(no path)'}. Run sync again to re-download it."
            )
            return []
        if row.get("is_live") and not row.get("companion_path"):
            self._add_error(f"Live photo {media_key} has no saved motion clip path. Run sync again.")
            return []
        sources = [primary]
        for rel in [row.get("companion_path"), *_parse_json_list(row.get("extra_paths"))]:
            if not rel:
                continue
            if rel_to_abs(self.target, rel).is_file():
                sources.append(rel)
            else:
                self._add_error(f"Companion file missing on disk for {media_key}: {rel}. Run sync again.")
                return []
        return sources

    # ---- link policy ----------------------------------------------------
    # Normal space: hard link -> relative symlink -> copy.
    # Low space (free bytes below --low-space-gb): relative symlink -> hard link -> copy.
    # Copies always produce a warning, because they use extra disk space. Existing valid links are
    # kept as-is. Existing copies can be converted with the relink command, or automatically while
    # low-space mode is active. Relative symlink targets keep working when the backup folder moves.
    def _free_disk_bytes(self) -> int | None:
        try:
            return int(shutil.disk_usage(self.target).free)
        except OSError as exc:
            log.warning("Could not read free disk space for %s: %s. Using the normal link order.", self.target, exc)
            return None

    @staticmethod
    def _link_candidates(prefer_symlink: bool) -> tuple[str, ...]:
        return ("symlink", "hardlink") if prefer_symlink else ("hardlink", "symlink")

    def _try_link(self, src_abs: Path, dest: Path, album_dir: Path, *, method: str) -> None:
        if method == "hardlink":
            os.link(src_abs, dest)
        else:
            os.symlink(os.path.relpath(src_abs, album_dir), dest)

    def _make_album_link(
        self, src_abs: Path, dest: Path, album_dir: Path, *, prefer_symlink: bool
    ) -> tuple[str | None, dict[str, Exception]]:
        errors: dict[str, Exception] = {}
        for method in self._link_candidates(prefer_symlink):
            try:
                self._try_link(src_abs, dest, album_dir, method=method)
                return method, errors
            except OSError as exc:
                errors[method] = exc
        try:
            shutil.copy2(src_abs, dest, follow_symlinks=True)
            return "copy", errors
        except OSError as exc:
            errors["copy"] = exc
            return None, errors

    def _replace_copy_with_link(
        self, src_abs: Path, dest: Path, album_dir: Path, *, prefer_symlink: bool
    ) -> tuple[str | None, dict[str, Exception]]:
        """Replace an existing full copy with a link, without losing the copy if linking fails."""
        errors: dict[str, Exception] = {}
        for method in self._link_candidates(prefer_symlink):
            temp = album_dir / f".gphotos-relink-{uuid.uuid4().hex}.tmp"
            try:
                self._try_link(src_abs, temp, album_dir, method=method)
                os.replace(temp, dest)
                return method, errors
            except OSError as exc:
                errors[method] = exc
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
        return None, errors

    @staticmethod
    def _link_error_text(method: str, errors: dict[str, Exception]) -> str:
        return f"{method} failed: {errors[method]}" if method in errors else f"{method} not available"

    def _log_new_link(
        self, method: str, safe_name: str, name: str, source: str, errors: dict[str, Exception], prefer_symlink: bool
    ) -> None:
        if method == "copy":
            context = (
                "low disk space, and both symlinks and hard links failed"
                if prefer_symlink
                else "hard links and symlinks are unavailable"
            )
            reason = f"{self._link_error_text('hardlink', errors)}; {self._link_error_text('symlink', errors)}"
            log.warning(
                "link copy: Albums/%s/%s <- %s (%s; %s). This copy uses extra disk space.",
                safe_name,
                name,
                source,
                context,
                reason,
            )
        else:
            log.info("link %s: Albums/%s/%s <- %s", method, safe_name, name, source)

    def _sync_album_links(self, albums: list[dict], renamed: dict[str, str], *, convert_copies: bool = False) -> None:
        free = self._free_disk_bytes()
        threshold = max(0.0, float(self.low_space_gb))
        prefer_symlink = threshold > 0 and free is not None and free < threshold * _GIB
        if prefer_symlink:
            log.warning(
                "Low disk space on the backup drive (%.2f GiB free, threshold %.2f GiB): "
                "new album entries prefer relative symlinks.",
                (free or 0) / _GIB,
                threshold,
            )
        convert = bool(convert_copies or self.convert_existing_copies or prefer_symlink)

        # Clean old folders of renamed albums first so a freed name can be reused safely.
        for album in albums:
            album_key = album["album_key"]
            old_name = renamed.get(album_key)
            if not old_name:
                continue
            old_names: set[str] = set()
            for row in self.db.album_media(album_key):
                old_names.update(_parse_json_list(row.get("link_names")))
            self._remove_old_links(old_name, old_names, keep=set())

        albums_root = self.target / ALBUMS_ROOT
        for album in albums:
            album_key = album["album_key"]
            safe_name = album.get("safe_name")
            if not safe_name:
                self._add_error(f"Album {album.get('title') or album_key} has no safe folder name.")
                continue
            rows = self.db.album_media(album_key)
            # Old names of removed members stay in the index until this pass so they are not mistaken
            # for unknown user files. Only active rows are planned; every old name may be replaced or removed.
            old_by_key = {row["media_key"]: _parse_json_list(row.get("link_names")) for row in rows}
            old_methods_by_key = {row["media_key"]: _parse_json_dict(row.get("link_methods")) for row in rows}
            old_all = {name for names in old_by_key.values() for name in names}
            old_all_cf = {name.casefold() for name in old_all}
            album_dir = albums_root / safe_name
            used: set[str] = set()
            plan: list[tuple[str, str, str]] = []  # media_key, source rel, destination name
            for row in rows:
                if not row.get("active") or row.get("status") != "downloaded":
                    continue
                names = []
                for source in self._media_sources(row):
                    base = source.rsplit("/", 1)[-1]
                    candidate = base
                    number = 2
                    while True:
                        candidate_cf = candidate.casefold()
                        candidate_path = album_dir / candidate
                        collides = candidate_cf in used
                        if not collides and os.path.lexists(candidate_path):
                            # An old link may be replaced. An unknown file must not be overwritten.
                            collides = candidate_cf not in old_all_cf
                        if not collides:
                            break
                        candidate = split_collision_name(base, number)
                        number += 1
                    used.add(candidate.casefold())
                    names.append(candidate)
                    plan.append((row["media_key"], source, candidate))

            desired_cf = {name.casefold() for _, _, name in plan}
            old_by_key_cf = {key: {name.casefold() for name in names} for key, names in old_by_key.items()}

            actual_by_key: dict[str, list[str]] = {}
            actual_methods_by_key: dict[str, dict[str, str]] = {}

            def record(media_key: str, name: str, method: str) -> None:
                actual_by_key.setdefault(media_key, []).append(name)
                actual_methods_by_key.setdefault(media_key, {})[name] = method

            if plan:
                try:
                    album_dir.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self._add_error(f"Could not create album folder Albums/{safe_name}: {exc}")
                    continue

            for media_key, source, name in plan:
                src_abs = rel_to_abs(self.target, source)
                dest = album_dir / name
                owned_before = name.casefold() in old_by_key_cf.get(media_key, set())
                if os.path.lexists(dest):
                    if _same_file(dest, src_abs):
                        # Existing valid links are kept. Record which kind it is for the index.
                        record(media_key, name, "symlink" if dest.is_symlink() else "hardlink")
                        continue
                    owned_copy = owned_before and dest.is_file() and not dest.is_symlink()
                    if owned_copy:
                        if convert:
                            method, errors = self._replace_copy_with_link(
                                src_abs, dest, album_dir, prefer_symlink=prefer_symlink
                            )
                            if method:
                                log.info(
                                    "link %s: Albums/%s/%s <- %s (converted an existing copy)",
                                    method,
                                    safe_name,
                                    name,
                                    source,
                                )
                                record(media_key, name, method)
                                with self._stats_lock:
                                    self._pass_stats["link_new"] += 1
                                    self._pass_stats["link_methods"][method] += 1
                                continue
                            log.debug(
                                "Could not convert album copy Albums/%s/%s to a link (%s); kept the copy.",
                                safe_name,
                                name,
                                "; ".join(self._link_error_text(key, errors) for key in ("hardlink", "symlink")),
                            )
                        record(media_key, name, "copy")
                        continue
                    try:
                        dest.unlink()
                    except OSError as exc:
                        self._add_error(f"Could not replace old album link Albums/{safe_name}/{name}: {exc}")
                        continue
                method, errors = self._make_album_link(src_abs, dest, album_dir, prefer_symlink=prefer_symlink)
                if method:
                    self._log_new_link(method, safe_name, name, source, errors, prefer_symlink)
                    record(media_key, name, method)
                    with self._stats_lock:
                        self._pass_stats["link_new"] += 1
                        self._pass_stats["link_methods"][method] += 1
                else:
                    self._add_error(
                        f"Could not link or copy {source} into Albums/{safe_name}/{name}: "
                        f"{errors.get('copy') or errors.get('hardlink') or errors.get('symlink')}"
                    )

            # Remove links that are no longer wanted in this folder.
            for name in old_all:
                if name.casefold() in desired_cf:
                    continue
                if not name or name != Path(name).name or "/" in name or "\\" in name or name in {".", ".."}:
                    continue
                path = album_dir / name
                try:
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                        with self._stats_lock:
                            self._pass_stats["link_removed"] += 1
                except OSError as exc:
                    self._add_error(f"Could not remove old album link Albums/{safe_name}/{name}: {exc}")

            for row in rows:
                if not row.get("active"):
                    continue
                media_key = row["media_key"]
                actual = actual_by_key.get(media_key) or []
                methods = actual_methods_by_key.get(media_key) or {}
                old_names = old_by_key.get(media_key, [])
                old_methods = old_methods_by_key.get(media_key, {})
                if actual == old_names and methods == {name: old_methods.get(name) for name in actual}:
                    continue
                self.db.set_link_names(album_key, media_key, actual or None, methods if actual else None)

            membership_pass = album.get("membership_pass")
            if membership_pass is not None:
                self.db.delete_inactive_album_items(album_key, membership_pass)

            if not plan:
                try:
                    album_dir.rmdir()
                except OSError:
                    pass
        self._albums_root_cleanup(albums_root)

    def _albums_root_cleanup(self, albums_root: Path) -> None:
        try:
            if albums_root.is_dir() and not any(albums_root.iterdir()):
                albums_root.rmdir()
        except OSError:
            pass

    # ---- downloads ------------------------------------------------------
    def _cleanup_tmp(self) -> None:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for path in self.tmp_dir.iterdir():
            if path.is_file() or path.is_symlink():
                try:
                    path.unlink()
                except OSError:
                    pass

    def _reset_missing_downloads(self) -> int:
        reset = 0
        for row in self.db.downloaded_media():
            rels = [row.get("local_path"), row.get("companion_path"), *_parse_json_list(row.get("extra_paths"))]
            missing = False
            for rel in rels:
                if rel and not rel_to_abs(self.target, rel).is_file():
                    missing = True
                    break
            if missing:
                self.db.set_media_paths(
                    row["media_key"], status="pending", error="a local file was missing; fetching again"
                )
                reset += 1
        if reset:
            log.warning(
                "%d item(s) were marked downloaded but a library file was missing. They will be fetched again.", reset
            )
        return reset

    def _download_pending(self) -> None:
        self._cleanup_tmp()
        self._reset_missing_downloads()
        pending = self.db.pending_media(limit=self.limit)
        if not pending:
            return
        log.info("downloading %d pending item(s) with %d worker(s)", len(pending), self.workers)
        work: queue.Queue = queue.Queue()
        for row in pending:
            work.put(row)
        stop = threading.Event()
        auth_errors: list[str] = []
        threads: list[threading.Thread] = []

        def worker() -> None:
            try:
                api = self.api_factory()
            except AuthError as exc:
                auth_errors.append(str(exc))
                stop.set()
                return
            except Exception as exc:
                self._add_error(f"Download worker could not start: {exc}")
                stop.set()
                return
            while not stop.is_set():
                try:
                    row = work.get_nowait()
                except queue.Empty:
                    return
                key = row["media_key"]
                try:
                    outcome = self._download_one(api, key)
                except AuthError as exc:
                    with self._stats_lock:
                        self._pass_stats["failed"] += 1
                    self._add_error(f"{key}: {exc}")
                    self.db.mark_failed(key, "Google sign-in expired; run login")
                    auth_errors.append(str(exc))
                    stop.set()
                    return
                except Exception as exc:
                    with self._stats_lock:
                        self._pass_stats["failed"] += 1
                    message = f"{key}: {exc}"
                    self.db.mark_failed(key, str(exc))
                    self._add_error(message)
                    log.error("download failed: %s", message)
                    continue
                with self._stats_lock:
                    if outcome == "present":
                        self._pass_stats["already_present"] += 1
                    else:
                        self._pass_stats["downloaded"] += 1

        for index in range(min(self.workers, len(pending))):
            thread = threading.Thread(target=worker, name=f"gpb-download-{index + 1}", daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
        if auth_errors:
            raise AuthError(auth_errors[0])
        if not work.empty() and not self._errors:
            self._add_error("Download workers stopped before the queue was empty.")

    def _fetch_first(self, api, urls: list[str], media_key: str) -> tuple[Path, dict]:
        errors: list[str] = []
        last_exc: Exception | None = None
        for url in urls:
            tmp = self.tmp_dir / f"{sanitize_filename(media_key, 'item', 40)}-{uuid.uuid4().hex}.part"
            try:
                headers = api.fetch_original(url, str(tmp))
                if not tmp.is_file() or tmp.stat().st_size == 0:
                    raise PhotosApiError("download produced an empty temp file")
                return tmp, headers
            except (AuthError, RateLimitError):
                tmp.unlink(missing_ok=True)
                raise
            except Exception as exc:
                tmp.unlink(missing_ok=True)
                last_exc = exc
                errors.append(str(exc))
        raise PhotosApiError("All original download URLs failed: " + "; ".join(errors)) from last_exc

    def _fetch_primary(self, api, urls: list[str], media_key: str) -> tuple[Path, dict]:
        """Direct original URL first. If that route is missing or fails, let the Photos web page download it."""
        errors: list[str] = []
        if urls:
            try:
                return self._fetch_first(api, urls, media_key)
            except (AuthError, RateLimitError):
                raise
            except Exception as exc:
                errors.append(str(exc))
        if self.ui_fetcher is not None:
            try:
                tmp, headers = self.ui_fetcher.fetch(media_key)
                if not tmp.is_file() or tmp.stat().st_size == 0:
                    raise PhotosApiError("UI fallback produced no file")
                log.info("Used page-UI download fallback for %s after the RPC download route failed.", media_key)
                return tmp, dict(headers or {})
            except (AuthError, RateLimitError):
                raise
            except Exception as exc:
                errors.append(f"UI fallback: {exc}")
        raise PhotosApiError("; ".join(errors) or f"No download route for item {media_key}.")

    def _new_library_rel(self, dt: datetime, filename: str, media_key: str) -> str:
        folder = f"{LIBRARY_ROOT}/{dt:%Y}/{dt:%m}"
        clean = sanitize_filename(filename, fallback=media_key)
        candidate = clean
        number = 2
        while True:
            rel = posix_join(folder, candidate)
            owner = self.db.path_owner(rel)
            if owner is None and not os.path.lexists(rel_to_abs(self.target, rel)):
                return rel
            candidate = split_collision_name(clean, number)
            number += 1

    def _new_extra_rel(self, folder: str, filename: str, media_key: str) -> str:
        clean = sanitize_filename(filename, fallback=media_key)
        candidate = clean
        number = 2
        while True:
            rel = posix_join(folder, candidate)
            owner = self.db.path_owner(rel)
            if owner is None and not os.path.lexists(rel_to_abs(self.target, rel)):
                return rel
            candidate = split_collision_name(clean, number)
            number += 1

    def _write_sidecar(self, row: dict, dt: datetime) -> None:
        if not row.get("local_path"):
            return
        payload = {
            "media_key": row["media_key"],
            "title": row.get("filename"),
            "filename": row["local_path"].rsplit("/", 1)[-1],
            "taken_time": dt.isoformat(),
            "taken_time_source": capture_datetime(row.get("taken_ts"), row.get("tz_offset"), row.get("upload_ts"))[1],
            "upload_time": datetime.fromtimestamp(row["upload_ts"] / 1000.0, tz=dt.tzinfo).isoformat()
            if isinstance(row.get("upload_ts"), (int, float)) and row["upload_ts"] > 0
            else None,
            "is_video": bool(row.get("is_video")),
            "is_live_photo": bool(row.get("is_live")),
            "description": row.get("description"),
            "motion_clip": row["companion_path"].rsplit("/", 1)[-1] if row.get("companion_path") else None,
        }
        sidecar = rel_to_abs(self.target, row["local_path"] + ".gphotos.json")
        tmp = self.tmp_dir / f"sidecar-{uuid.uuid4().hex}.part"
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, sidecar)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            log.warning("Could not write sidecar for %s: %s", row["media_key"], exc)

    def _download_one(self, api, media_key: str) -> str:
        row = self.db.get_media(media_key)
        if row is None:
            raise PhotosApiError("media record disappeared from the index")
        context_album = row.get("context_album_key")
        context_auth = row.get("context_auth_key")
        info = None
        info_error: Exception | None = None
        try:
            info = api.get_item_info(media_key, context_album, context_auth)
        except (AuthError, RateLimitError):
            raise
        except Exception as exc:
            if self.ui_fetcher is None:
                raise
            # Metadata from the list/batch calls is enough to place the file. Let the web page download it.
            info_error = exc
            log.warning("Item info RPC failed for %s: %s. Trying the page-UI download fallback.", media_key, exc)
        if info is not None:
            self.db.upsert_media(
                media_key,
                taken_ts=info.taken_ts,
                tz_offset=info.tz_offset,
                upload_ts=info.upload_ts,
                is_video=info.is_video,
                is_live=info.is_live,
                video_duration_ms=info.video_duration_ms,
            )
        row = self.db.get_media(media_key)
        if not row.get("filename") or not row.get("taken_ts") or row.get("size_bytes") is None:
            try:
                ext = api.get_item_info_ext(media_key, context_auth)
                self.db.upsert_media(
                    media_key,
                    filename=ext.filename,
                    description=ext.description,
                    taken_ts=ext.taken_ts,
                    tz_offset=ext.tz_offset,
                    size_bytes=ext.size_bytes,
                )
            except (AuthError, RateLimitError):
                raise
            except Exception as exc:
                log.warning("Item details lookup failed for %s: %s. Using listing metadata.", media_key, exc)
            row = self.db.get_media(media_key)

        urls = info.primary_urls() if info is not None else []
        fallback_error: Exception | None = None
        if not urls:
            try:
                fallback = api.get_fallback_download_url(media_key, context_auth)
            except (AuthError, RateLimitError):
                raise
            except Exception as exc:
                fallback = None
                fallback_error = exc
            if fallback:
                urls = [fallback]
            elif self.ui_fetcher is None:
                detail = f"; the pLFTfd fallback also failed: {fallback_error}" if fallback_error else ""
                if info_error is not None:
                    detail = f"; VrseUb failed: {info_error}{detail}"
                raise PhotosApiError(
                    f"No original download URL for item {media_key}{detail}. "
                    "Google may have changed the download RPC; nothing was saved."
                )

        dt, date_source = capture_datetime(row.get("taken_ts"), row.get("tz_offset"), row.get("upload_ts"))
        if date_source == "unknown":
            log.warning("Item %s has no capture or upload date; using 1970/01.", media_key)

        declared = (
            row.get("size_bytes") if isinstance(row.get("size_bytes"), int) and row.get("size_bytes") > 0 else None
        )
        local_rel = row.get("local_path")
        primary_abs = rel_to_abs(self.target, local_rel) if local_rel else None
        primary_ok = False
        if primary_abs and primary_abs.is_file():
            size = primary_abs.stat().st_size
            size_ok = declared is None or bool(row.get("is_video")) or size == declared
            companion_ready = not row.get("is_live") or bool(row.get("companion_path"))
            primary_ok = size > 0 and size_ok and companion_ready

        actual_method = "present"
        temps: list[Path] = []
        try:
            primary_tmp: Path | None = None
            primary_headers: dict = {}
            if not primary_ok:
                primary_tmp, primary_headers = self._fetch_primary(api, urls, media_key)
                temps.append(primary_tmp)

                if is_zip_file(primary_tmp):
                    return self._finish_zip(primary_tmp, row, info, dt, media_key, api)
                if primary_abs is None:
                    filename = row.get("filename")
                    if not filename:
                        filename = filename_from_content_disposition(primary_headers.get("content-disposition"))
                    if not filename:
                        filename = media_key + extension_for_content_type(primary_headers.get("content-type"))
                    local_rel = self._new_library_rel(dt, filename, media_key)
                    primary_abs = rel_to_abs(self.target, local_rel)
                    self.db.set_media_paths(media_key, local_path=local_rel, status="downloading", error=None)
                if row.get("is_live") and not row.get("companion_path"):
                    folder = library_folder(local_rel)
                    clip_name = Path(local_rel).stem + ".mov"
                    companion_rel = self._new_extra_rel(folder, clip_name, media_key)
                    self.db.set_media_paths(media_key, companion_path=companion_rel, status="downloading", error=None)
                row = self.db.get_media(media_key)

            companion_tmp: Path | None = None
            if row.get("is_live"):
                clip_url = info.live_clip_url if info is not None else None
                if not clip_url:
                    raise PhotosApiError(
                        f"Google reports a live photo for {media_key} but the motion clip URL is missing "
                        "and the download was not a ZIP. Refusing to save only the still silently."
                    )
                companion_abs = rel_to_abs(self.target, row["companion_path"])
                if not companion_abs.is_file() or companion_abs.stat().st_size == 0:
                    companion_tmp, _ = self._fetch_first(api, [clip_url], media_key)
                    temps.append(companion_tmp)
            else:
                companion_abs = rel_to_abs(self.target, row["companion_path"]) if row.get("companion_path") else None

            # Move completed temp files into place only after every needed part downloaded.
            if companion_tmp is not None:
                companion_abs.parent.mkdir(parents=True, exist_ok=True)
                os.replace(companion_tmp, companion_abs)
                temps.remove(companion_tmp)
                actual_method = "downloaded"
            if primary_tmp is not None:
                primary_abs.parent.mkdir(parents=True, exist_ok=True)
                os.replace(primary_tmp, primary_abs)
                temps.remove(primary_tmp)
                actual_method = "downloaded"
                set_file_times(primary_abs, dt)
                if companion_abs is not None and companion_abs.is_file():
                    set_file_times(companion_abs, dt)
            elif not primary_ok:
                raise PhotosApiError("No primary file was downloaded or found on disk.")
            elif row.get("is_live"):
                actual_method = "downloaded"  # companion was fetched, primary was already present

            row = self.db.get_media(media_key)
            row["bytes_written"] = self._item_disk_size(row)
            if self.sidecars:
                self._write_sidecar(row, dt)
            self.db.mark_downloaded(media_key, row["bytes_written"])
            return actual_method
        finally:
            for tmp in temps:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _item_disk_size(self, row: dict) -> int:
        total = 0
        for rel in [row.get("local_path"), row.get("companion_path"), *_parse_json_list(row.get("extra_paths"))]:
            if rel:
                try:
                    total += rel_to_abs(self.target, rel).stat().st_size
                except OSError:
                    pass
        return total

    def _finish_zip(self, zip_path: Path, row: dict, info, dt: datetime, media_key: str, api) -> str:
        """A Google download can be a ZIP (live photos and some motion items). Unpack without skipping files."""
        try:
            with zipfile.ZipFile(zip_path) as archive:
                entries = [entry for entry in archive.infolist() if not entry.is_dir()]
                files: list[tuple[str, zipfile.ZipInfo]] = []
                for entry in entries:
                    name = entry.filename.replace("\\", "/").rsplit("/", 1)[-1]
                    if not name or name.startswith("__MACOSX/") or name == ".DS_Store":
                        continue
                    files.append((name, entry))
                if not files:
                    raise PhotosApiError("Google returned a ZIP archive with no files.")

                local_rel = row.get("local_path")
                wanted = local_rel.rsplit("/", 1)[-1].casefold() if local_rel else None
                still_names = {name for name, _ in files if Path(name).suffix.lower() not in _MOTION_EXTENSIONS}
                primary_index = None
                if wanted:
                    primary_index = next((i for i, (name, _) in enumerate(files) if name.casefold() == wanted), None)
                if primary_index is None:
                    primary_index = next((i for i, (name, _) in enumerate(files) if name in still_names), 0)
                primary_name, primary_entry = files[primary_index]
                others = [pair for i, pair in enumerate(files) if i != primary_index]
                others.sort(
                    key=lambda pair: (Path(pair[0]).suffix.lower() not in _MOTION_EXTENSIONS, pair[0].casefold())
                )
                if not local_rel:
                    local_rel = self._new_library_rel(dt, primary_name, media_key)

                folder = library_folder(local_rel)
                companion_rel = row.get("companion_path")
                extras = _parse_json_list(row.get("extra_paths"))
                assignments: list[tuple[zipfile.ZipInfo, str]] = [(primary_entry, local_rel)]
                for index, (name, entry) in enumerate(others):
                    if index == 0 and companion_rel:
                        rel = companion_rel
                    elif index == 0:
                        rel = self._new_extra_rel(folder, Path(local_rel).stem + Path(name).suffix, media_key)
                        companion_rel = rel
                    else:
                        # Reuse extra names reserved by an interrupted earlier attempt for this ZIP.
                        if index - 1 < len(extras):
                            rel = extras[index - 1]
                        else:
                            rel = self._new_extra_rel(folder, name, media_key)
                            extras.append(rel)
                    assignments.append((entry, rel))
                self.db.set_media_paths(
                    media_key,
                    local_path=local_rel,
                    companion_path=companion_rel,
                    extra_paths=extras,
                    status="downloading",
                    error=None,
                )

                written: list[Path] = []
                for entry, rel in assignments:
                    dest = rel_to_abs(self.target, rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.tmp_dir / f"unzip-{uuid.uuid4().hex}.part"
                    try:
                        with archive.open(entry) as source, open(tmp, "wb") as sink:
                            shutil.copyfileobj(source, sink, length=1024 * 1024)
                        os.replace(tmp, dest)
                    finally:
                        tmp.unlink(missing_ok=True)
                    written.append(dest)
                for path in written:
                    set_file_times(path, dt)
                if self.sidecars:
                    self._write_sidecar(self.db.get_media(media_key), dt)
                self.db.mark_downloaded(media_key, self._item_disk_size(self.db.get_media(media_key)))
                log.info(
                    "Unpacked ZIP for %s into %d file(s): %s",
                    media_key,
                    len(written),
                    ", ".join(primary_name for primary_name, _ in files),
                )
                return "downloaded"
        finally:
            zip_path.unlink(missing_ok=True)

    # ---- public entry points --------------------------------------------
    def run(self, *, full: bool = True) -> PassResult:
        self._reset_pass_state()
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        pass_id = self.db.next_pass_id()
        if full:
            renamed = self._enumerate_full(pass_id)
            albums = self.db.list_albums()
        else:
            albums, renamed = self._enumerate_light(pass_id)
            # Use the DB view so album folders use the names just assigned.
            albums = self.db.list_albums()
        self._download_pending()
        self._sync_album_links(albums, renamed)
        stats = self.db.stats()
        with self._stats_lock:
            pass_stats = dict(self._pass_stats)
            pass_stats["link_methods"] = dict(self._pass_stats["link_methods"])
        if pass_stats["link_methods"]["copy"]:
            log.warning(
                "%d album file(s) were full copies because hard links and symlinks were unavailable "
                "(or the drive is almost full). All media still lives once under Library/. "
                "Run the relink command after fixing link support to convert copies into links.",
                pass_stats["link_methods"]["copy"],
            )
        known_keys = {row["media_key"] for row in self.db.all_media()}
        result = PassResult(
            full=full,
            new_media=pass_stats["new_media"],
            total_media=len(known_keys),
            albums=len(albums),
            downloaded=pass_stats["downloaded"],
            already_present=pass_stats["already_present"],
            failed=pass_stats["failed"],
            link_new=pass_stats["link_new"],
            link_removed=pass_stats["link_removed"],
            link_methods=pass_stats["link_methods"],
            errors=self._error_snapshot(),
            pending_left=stats["pending"] + stats["failed"] + stats["downloading"],
        )
        self.db.set_meta("last_pass_at", datetime.now().astimezone().isoformat(timespec="seconds"))
        if full:
            self.db.set_meta("last_full_pass_at", datetime.now().astimezone().isoformat(timespec="seconds"))
        methods = result.link_methods
        log.info(
            "pass complete: full=%s new=%s downloaded=%s already_present=%s failed=%s "
            "links_new=%s (hardlink=%s symlink=%s copy=%s) links_removed=%s errors=%s",
            full,
            result.new_media,
            result.downloaded,
            result.already_present,
            result.failed,
            result.link_new,
            methods.get("hardlink", 0),
            methods.get("symlink", 0),
            methods.get("copy", 0),
            result.link_removed,
            len(result.errors),
        )
        return result

    def relink(self) -> PassResult:
        """Convert recorded album copies into links using the current link policy. No downloads or scans."""
        self._reset_pass_state()
        albums = self.db.list_albums()
        self._sync_album_links(albums, {}, convert_copies=True)
        stats = self.db.stats()
        with self._stats_lock:
            pass_stats = dict(self._pass_stats)
            pass_stats["link_methods"] = dict(self._pass_stats["link_methods"])
        methods = pass_stats["link_methods"]
        result = PassResult(
            full=False,
            new_media=0,
            total_media=len(self.db.all_media()),
            albums=len(albums),
            downloaded=0,
            already_present=0,
            failed=0,
            link_new=pass_stats["link_new"],
            link_removed=pass_stats["link_removed"],
            link_methods=methods,
            errors=self._error_snapshot(),
            pending_left=stats["pending"] + stats["failed"] + stats["downloading"],
        )
        log.info(
            "relink complete: links_new=%s (hardlink=%s symlink=%s copy=%s) links_removed=%s errors=%s",
            result.link_new,
            methods.get("hardlink", 0),
            methods.get("symlink", 0),
            methods.get("copy", 0),
            result.link_removed,
            len(result.errors),
        )
        return result

    def dry_run(self) -> DryRunReport:
        """Scan remote state and compare with the index. Does not download, link, or change index rows."""
        existing = {row["media_key"]: row for row in self.db.all_media()}
        old_albums = {row["album_key"]: row for row in self.db.list_albums()}
        old_members: dict[str, set[str]] = {}
        old_linked: set[tuple[str, str]] = set()
        for album_key in old_albums:
            for row in self.db.album_media(album_key):
                if not row.get("active"):
                    continue
                old_members.setdefault(album_key, set()).add(row["media_key"])
                if row.get("link_names"):
                    old_linked.add((album_key, row["media_key"]))

        remote_keys: set[str] = set()
        library_items = 0
        for page in self.api.iter_library(source=3):
            library_items += len(page.items)
            remote_keys.update(item.media_key for item in page.items)

        albums = self._list_remote_albums()
        remote_members: dict[str, set[str]] = {}
        for album in albums:
            keys: set[str] = set()
            for page in self.api.iter_album_pages(album.album_key, album.auth_key):
                for item in page.items:
                    keys.add(item.media_key)
                    remote_keys.add(item.media_key)
            remote_members[album.album_key] = keys

        downloaded_ok: set[str] = set()
        for key in remote_keys:
            row = existing.get(key)
            if (
                row
                and row.get("status") == "downloaded"
                and row.get("local_path")
                and rel_to_abs(self.target, row["local_path"]).is_file()
            ):
                downloaded_ok.add(key)

        would_add = 0
        would_remove = 0
        for album_key, keys in remote_members.items():
            old = old_members.get(album_key, set())
            # New album members will be downloaded first if needed, then linked.
            would_add += len(keys - old)
            for key in old - keys:
                if key in downloaded_ok:
                    would_remove += 1
            # Downloaded items that are in the album but have no link recorded yet.
            for key in keys & old:
                if key in downloaded_ok and (album_key, key) not in old_linked:
                    would_add += 1
        for album_key, old in old_members.items():
            if album_key not in remote_members:
                for key in old:
                    if key in downloaded_ok:
                        would_remove += 1
        return DryRunReport(
            remote_library_items=library_items,
            remote_albums=len(albums),
            new_media=len(remote_keys - set(existing)),
            new_albums=len([a for a in albums if a.album_key not in old_albums]),
            would_download=len(remote_keys - downloaded_ok),
            already_downloaded=len(remote_keys & downloaded_ok),
            memberships_to_add=would_add,
            memberships_to_remove=would_remove,
        )
