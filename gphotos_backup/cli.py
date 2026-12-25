"""Command line interface for the Google Photos backup tool."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from . import auth
from . import doctor as doctor_module
from .api import AuthError, DEFAULT_DELAY, DEFAULT_WORKERS, PhotosApiError, PhotosClient, RateLimitError
from .db import Database
from .paths import human_size
from .sync import (
    ALBUMS_ROOT,
    DEFAULT_LOW_SPACE_GB,
    LIBRARY_ROOT,
    STATE_DIR_NAME,
    InstanceLock,
    PassResult,
    SyncEngine,
)
from .ui_fallback import UIFetcher

APP_DIR = Path(__file__).resolve().parent.parent
TARGET_POINTER = APP_DIR / ".gphotos_backup_target"
log = logging.getLogger("gphotos_backup")


def state_dir(target: Path) -> Path:
    return target / STATE_DIR_NAME


def print_summary(result: PassResult) -> None:
    kind = "full" if result.full else "recent/changed only"
    methods = result.link_methods
    print(
        f"Scan ({kind}): {result.new_media} new item(s); {result.total_media} item(s) in the index; {result.albums} album(s)."
    )
    print(
        f"Downloads: {result.downloaded} new, {result.already_present} already complete on disk, "
        f"{result.failed} failed; {result.pending_left} item(s) not fully backed up yet."
    )
    print(
        f"Album links: {result.link_new} new (hard links: {methods['hardlink']}, symlinks: {methods['symlink']}, "
        f"copies: {methods['copy']}), {result.link_removed} removed."
    )
    if methods.get("copy", 0):
        print(
            f"Warning: {methods['copy']} new album file(s) are full copies because links were unavailable "
            f"or the drive is almost full. They use extra disk space. Run relink after fixing link support."
        )
    print_problems(result)


def print_problems(result: PassResult) -> None:
    if result.errors:
        print(f"Problems ({len(result.errors)}):")
        for message in result.errors[:20]:
            print(f"  - {message}")
        if len(result.errors) > 20:
            print(f"  ... and {len(result.errors) - 20} more. See {STATE_DIR_NAME}/sync.log.")


def setup_logging(target: Path, verbose: bool = False) -> None:
    directory = state_dir(target)
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("gphotos_backup")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        directory / "sync.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8", delay=True
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    console = logging.StreamHandler()
    console.setLevel(logging.INFO if verbose else logging.WARNING)
    console.setFormatter(formatter)
    logger.addHandler(console)


def resolve_target(value: str | None, *, prompt: bool = True, save: bool = True) -> Path:
    stored: str | None = None
    try:
        if TARGET_POINTER.is_file():
            stored = TARGET_POINTER.read_text(encoding="utf-8").strip() or None
    except OSError:
        stored = None
    raw = value or stored
    if not raw:
        if not prompt:
            raise ValueError("No backup folder is set. Pass --target FOLDER.")
        try:
            raw = input("Backup folder (for example D:\\GooglePhotosBackup): ").strip().strip('"')
        except EOFError as exc:
            raise ValueError("No backup folder was given.") from exc
    if not raw:
        raise ValueError("No backup folder was given.")
    target = Path(os.path.expandvars(raw)).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    if save:
        try:
            TARGET_POINTER.write_text(str(target) + "\n", encoding="utf-8")
        except OSError:
            pass
    return target


def make_api(target: Path, delay: float) -> PhotosClient:
    cookies = auth.read_cookies(state_dir(target) / "browser-profile", logger=log)
    client = PhotosClient(cookies, delay=delay, jitter=0.2)
    log.info("Signed in as %s", client.whoami())
    return client


def make_ui_fetcher(target: Path) -> UIFetcher:
    return UIFetcher(state_dir(target) / "browser-profile", state_dir(target) / "tmp", logger=log)


def _error(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)


def cmd_login(args: argparse.Namespace) -> int:
    try:
        target = resolve_target(args.target)
    except ValueError as exc:
        _error(str(exc))
        return 2
    setup_logging(target, args.verbose)
    directory = state_dir(target)
    profile = directory / "browser-profile"
    lock = InstanceLock(directory / "sync.lock")
    if not lock.acquire():
        _error("Another backup process is already running for this folder. Stop the watcher or sync before login.")
        return 3
    try:
        print(f"Backup folder: {target}")
        try:
            outcome = auth.login(profile, delay=args.delay, logger=log, cookies_file=getattr(args, "cookies", None))
        except AuthError as exc:
            log.error("Login failed: %s", exc)
            _error(str(exc))
            return 2
        except Exception as exc:
            log.exception("Login could not start: %s", exc)
            _error(f"Login could not start: {exc}")
            return 2
        email = getattr(outcome, "email", None) or str(outcome)
        method = getattr(outcome, "method", "unknown")
        with Database(directory / "index.sqlite3") as db:
            db.set_meta("account_email", email)
            db.set_meta("login_method", method)
            db.set_meta("login_at", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        log.info("login saved: method=%s email=%s", method, email)
        print("Login saved. Next step: run doctor or sync-once.")
        return 0
    finally:
        lock.release()


def cmd_sync_once(args: argparse.Namespace) -> int:
    try:
        target = resolve_target(args.target)
    except ValueError as exc:
        _error(str(exc))
        return 2
    setup_logging(target, args.verbose)
    directory = state_dir(target)
    lock = InstanceLock(directory / "sync.lock")
    if not lock.acquire():
        _error("Another backup process is already running for this folder. Wait for it to finish.")
        return 3
    try:
        with Database(directory / "index.sqlite3") as db:
            try:
                api = make_api(target, args.delay)
            except AuthError as exc:
                log.error("%s", exc)
                _error(str(exc))
                return 2
            except (RateLimitError, PhotosApiError, RuntimeError) as exc:
                log.error("Could not start: %s", exc)
                _error(f"Could not start: {exc}")
                return 1
            sidecars = args.sidecars or db.get_meta("sidecars", "0") == "1"
            if args.sidecars:
                db.set_meta("sidecars", "1")
            engine = SyncEngine(
                target,
                db,
                api,
                workers=args.workers,
                limit=args.limit,
                sidecars=sidecars,
                low_space_gb=args.low_space_gb,
                ui_fetcher=make_ui_fetcher(target),
            )
            if args.dry_run:
                try:
                    report = engine.dry_run()
                except AuthError as exc:
                    _error(str(exc))
                    return 2
                except (RateLimitError, PhotosApiError) as exc:
                    _error(f"Dry run failed: {exc}")
                    return 1
                print("Dry run: no files were downloaded and no index rows were changed.")
                print(f"  Timeline items visible: {report.remote_library_items}")
                print(f"  Albums visible: {report.remote_albums} ({report.new_albums} new)")
                print(f"  Media new to this backup: {report.new_media}")
                print(
                    f"  Items that would be downloaded: {report.would_download} (already complete: {report.already_downloaded})"
                )
                print(
                    f"  Album links that would be added: {report.memberships_to_add}; removed: {report.memberships_to_remove}"
                )
                return 0
            try:
                result = engine.run(full=not args.light)
            except AuthError as exc:
                log.error("%s", exc)
                _error(str(exc))
                return 2
            except (RateLimitError, PhotosApiError) as exc:
                log.error("Sync failed: %s", exc)
                _error(f"Sync failed: {exc}")
                return 1
            print_summary(result)
            return 0 if not result.errors and result.failed == 0 else 1
    finally:
        lock.release()


def cmd_watch(args: argparse.Namespace) -> int:
    try:
        target = resolve_target(args.target)
    except ValueError as exc:
        _error(str(exc))
        return 2
    setup_logging(target, args.verbose)
    directory = state_dir(target)
    lock = InstanceLock(directory / "sync.lock")
    if not lock.acquire():
        _error("Another backup process is already running for this folder. Stop it before starting the watcher.")
        return 3
    interval = max(5.0, float(args.interval))
    full_every = max(0.0, float(args.full_every_hours))
    auth_failures = 0
    try:
        with Database(directory / "index.sqlite3") as db:
            sidecars = args.sidecars or db.get_meta("sidecars", "0") == "1"
            if args.sidecars:
                db.set_meta("sidecars", "1")
            last_full: float | None = None
            print(
                f"Watcher started. Poll every {interval:.0f} s; full scan every "
                f"{'pass' if full_every == 0 else f'{full_every:g} h'}. Press Ctrl+C to stop."
            )
            log.info("watcher started: interval=%s full_every_hours=%s", interval, full_every)
            try:
                while True:
                    full = last_full is None or full_every == 0 or (time.monotonic() - last_full) >= full_every * 3600
                    try:
                        api = make_api(target, args.delay)
                        engine = SyncEngine(
                            target,
                            db,
                            api,
                            workers=args.workers,
                            limit=None,
                            sidecars=sidecars,
                            recent_pages=args.recent_pages,
                            low_space_gb=args.low_space_gb,
                            ui_fetcher=make_ui_fetcher(target),
                        )
                        result = engine.run(full=full)
                        auth_failures = 0
                        if full:
                            last_full = time.monotonic()
                        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {'Full' if full else 'Quick'} pass finished.")
                        print_summary(result)
                        log.info(
                            "watch pass done: full=%s new=%s downloaded=%s failed=%s errors=%s",
                            full,
                            result.new_media,
                            result.downloaded,
                            result.failed,
                            len(result.errors),
                        )
                    except AuthError as exc:
                        auth_failures += 1
                        log.error("Google sign-in failed in watcher (%d/3): %s", auth_failures, exc)
                        print(
                            f"Google sign-in failed ({auth_failures}/3). "
                            "Run the login command to sign in again in the Chrome window.",
                            file=sys.stderr,
                        )
                        if auth_failures >= 3:
                            message = "Watcher stopped: Google sign-in failed 3 times. Run login, then start the watcher again."
                            log.error(message)
                            _error(message)
                            return 2
                        time.sleep(5)
                        continue
                    except (RateLimitError, PhotosApiError) as exc:
                        log.error("Watch pass failed: %s", exc)
                        print(f"Watch pass failed: {exc}. It will try again after the poll interval.", file=sys.stderr)
                    except RuntimeError as exc:
                        message = f"Watcher cannot start: {exc}"
                        log.error(message)
                        _error(message)
                        return 2
                    except Exception as exc:
                        log.exception("Watch pass failed: %s", exc)
                        print(f"Watch pass failed: {exc}. It will try again after the poll interval.", file=sys.stderr)
                    print(f"Next check in {interval:.0f} seconds. Press Ctrl+C to stop.")
                    log.info("watcher sleeping %s seconds", interval)
                    time.sleep(interval)
            except KeyboardInterrupt:
                print("\nWatcher stopped by user.")
                log.info("watcher stopped by user")
                return 130
    finally:
        lock.release()


def cmd_status(args: argparse.Namespace) -> int:
    try:
        target = resolve_target(args.target, prompt=False, save=False)
    except ValueError as exc:
        _error(str(exc))
        return 2
    directory = state_dir(target)
    db_path = directory / "index.sqlite3"
    profile = directory / "browser-profile"
    print(f"Backup folder: {target}")
    print(f"Files on disk: {LIBRARY_ROOT}/YYYY/MM/ (one original per item) and {ALBUMS_ROOT}/<album>/ (links).")
    print(f"Saved browser session: {'yes' if auth.has_saved_session(profile) else 'no (run login)'}")
    if not db_path.is_file():
        print("No index yet. Run sync-once after login.")
        return 0
    with Database(db_path) as db:
        stats = db.stats()
        print(
            f"Indexed items: {stats['total']} | downloaded: {stats['downloaded']} | pending: {stats['pending']} | failed: {stats['failed']}"
        )
        print(f"Original media bytes in Library: {human_size(stats['bytes_written'])}")
        print(
            f"Albums: {stats['albums']} | album items: {stats['memberships']} | items with links: {stats['linked_items']}"
        )
        counts = db.link_method_counts()
        print(
            f"Album entries by recorded link method: hard links {counts['hardlink']} | "
            f"symlinks {counts['symlink']} | copies {counts['copy']}"
        )
        print(f"Account: {db.get_meta('account_email') or 'unknown'}")
        print(f"Last login route: {db.get_meta('login_method') or 'unknown'}")
        print(f"Last full scan: {db.get_meta('last_full_pass_at') or 'never'}")
        print(f"Last pass: {db.get_meta('last_pass_at') or 'never'}")
    return 0


def cmd_relink(args: argparse.Namespace) -> int:
    try:
        target = resolve_target(args.target)
    except ValueError as exc:
        _error(str(exc))
        return 2
    setup_logging(target, args.verbose)
    directory = state_dir(target)
    lock = InstanceLock(directory / "sync.lock")
    if not lock.acquire():
        _error("Another backup process is already running for this folder. Stop it before relink.")
        return 3
    try:
        db_path = directory / "index.sqlite3"
        if not db_path.is_file():
            _error("No index yet. Run sync-once first, then relink.")
            return 1
        with Database(db_path) as db:
            engine = SyncEngine(
                target,
                db,
                api=None,
                workers=1,
                low_space_gb=args.low_space_gb,
                convert_existing_copies=True,
            )
            try:
                result = engine.relink()
            except Exception as exc:
                log.exception("Relink failed: %s", exc)
                _error(f"Relink failed: {exc}")
                return 1
            print(
                f"Relink album entries: {result.link_new} link(s) created "
                f"(hard links: {result.link_methods['hardlink']}, symlinks: {result.link_methods['symlink']}, "
                f"copies: {result.link_methods['copy']}), {result.link_removed} old entry(ies) removed."
            )
            counts = db.link_method_counts()
            print(
                f"Album entries now: hard links {counts['hardlink']} | symlinks {counts['symlink']} | "
                f"copies {counts['copy']} (recorded link method)."
            )
            print_problems(result)
            return 0 if not result.errors else 1
    finally:
        lock.release()


def cmd_doctor(args: argparse.Namespace) -> int:
    try:
        target = resolve_target(args.target)
    except ValueError as exc:
        _error(str(exc))
        return 2
    print(f"Backup folder: {target}")
    return doctor_module.run_doctor(target, delay=args.delay)


def _add_target(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target", metavar="FOLDER", help="backup folder (asked once if omitted)")


def _add_tuning(parser: argparse.ArgumentParser, *, workers: bool = True) -> None:
    parser.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY, help="seconds between request starts (default: 0.8)"
    )
    if workers:
        parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel downloads (default: 2)")
    parser.add_argument("--sidecars", action="store_true", help="also write <file>.gphotos.json with date and title")
    parser.add_argument(
        "--low-space-gb",
        type=float,
        default=DEFAULT_LOW_SPACE_GB,
        help="below this free space on the backup drive, prefer relative symlinks for new album entries "
        f"(default: {DEFAULT_LOW_SPACE_GB:g}; 0 disables the low-space switch)",
    )
    parser.add_argument("--verbose", action="store_true", help="show detailed progress on the console")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gphotos_backup",
        description="Personal Google Photos backup using your signed-in browser session and the Photos web RPCs.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="open normal Google Chrome once so you can sign in and save the session")
    _add_target(login)
    login.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY, help="seconds between requests during the session check"
    )
    login.add_argument(
        "--cookies",
        metavar="FILE",
        default=None,
        help="instead of opening Chrome, import a cookies.txt exported from a normal browser where you are signed in",
    )
    login.add_argument("--verbose", action="store_true", help="show detailed progress on the console")
    login.set_defaults(func=cmd_login)

    sync_once = sub.add_parser("sync-once", help="run one backup pass (full by default)")
    _add_target(sync_once)
    _add_tuning(sync_once)
    sync_once.add_argument(
        "--dry-run", action="store_true", help="scan and report what would be fetched; do not download or link"
    )
    sync_once.add_argument(
        "--light", action="store_true", help="only check recent timeline pages and new/changed albums"
    )
    sync_once.add_argument("--limit", type=int, default=None, help="download at most N new items this pass")
    sync_once.set_defaults(func=cmd_sync_once)

    watch = sub.add_parser("watch", help="keep checking and downloading until stopped")
    _add_target(watch)
    _add_tuning(watch)
    watch.add_argument(
        "--interval", type=float, default=900, help="seconds between quick checks (default: 900 = 15 minutes)"
    )
    watch.add_argument(
        "--full-every-hours", type=float, default=24, help="hours between full scans (default: 24; 0 = every pass)"
    )
    watch.add_argument(
        "--recent-pages", type=int, default=3, help="timeline/recent pages to check in a quick pass (default: 3)"
    )
    watch.set_defaults(func=cmd_watch)

    status = sub.add_parser("status", help="show what is in the local index")
    _add_target(status)
    status.set_defaults(func=cmd_status)

    relink = sub.add_parser("relink", help="convert existing album copies into hard links or symlinks (no downloads)")
    _add_target(relink)
    relink.add_argument(
        "--low-space-gb",
        type=float,
        default=DEFAULT_LOW_SPACE_GB,
        help="below this free space, convert copies to relative symlinks "
        f"(default: {DEFAULT_LOW_SPACE_GB:g}; 0 disables the low-space switch)",
    )
    relink.add_argument("--verbose", action="store_true", help="show detailed progress on the console")
    relink.set_defaults(func=cmd_relink)

    doctor = sub.add_parser(
        "doctor",
        help="check Chrome, cookie route, saved session, Google API shape, write access, disk, and links",
    )
    _add_target(doctor)
    doctor.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY, help="seconds between Google requests (default: 0.8)"
    )
    doctor.set_defaults(func=cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "workers", 1) < 1:
        _error("--workers must be at least 1.")
        return 2
    if getattr(args, "delay", 0) < 0:
        _error("--delay cannot be negative.")
        return 2
    if getattr(args, "limit", None) is not None and args.limit < 0:
        _error("--limit cannot be negative.")
        return 2
    if getattr(args, "recent_pages", 1) < 1:
        _error("--recent-pages must be at least 1.")
        return 2
    if getattr(args, "low_space_gb", 0) < 0:
        _error("--low-space-gb cannot be negative.")
        return 2
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
