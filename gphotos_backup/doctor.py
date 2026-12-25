"""Read-only doctor checks: browser, cookie route, session, API shape, write access, disk, links.

Doctor never downloads media and never creates, changes, or removes files in Library/ or Albums/.
Its only writes are a temporary file in the backup folder root for the write test, a temporary
folder there for the link test (both removed before returning), Chrome's own profile files, and
the normal single-instance lock file in .gphotos-backup/.
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from .api import AuthError, PhotosApiError, PhotosClient, RateLimitError
from .auth import (
    LOGIN_METHOD_COOKIES_TXT,
    LOGIN_METHOD_NORMAL_CHROME,
    LOGIN_METHOD_PLAYWRIGHT,
    has_saved_session,
    read_cookies,
)
from .chrome import ChromeProfileBusy, NormalChrome, find_chrome
from .db import Database
from .paths import human_size
from .sync import DEFAULT_LOW_SPACE_GB, STATE_DIR_NAME, InstanceLock

log = logging.getLogger("gphotos_backup.doctor")

MIN_FREE_BYTES = 5 * 1024**3
LOW_FREE_RATIO = 0.10
_MISSING = object()


@dataclass
class Check:
    name: str
    status: str  # PASS, WARN, FAIL
    message: str
    fix: str | None = None


def _one_line(value: object) -> str:
    return " ".join(str(value).split())


def format_check(check: Check) -> str:
    line = f"{check.status:<4} {check.name} - {_one_line(check.message)}"
    if check.fix and check.status != "PASS":
        line += f" Fix: {_one_line(check.fix)}"
    return line


def _read_meta(db_path: Path) -> dict[str, str]:
    if not db_path.is_file():
        return {}
    try:
        with Database(db_path) as db:
            return db.all_meta()
    except Exception:
        return {}


def _read_size_info(db_path: Path) -> dict[str, int] | None:
    if not db_path.is_file():
        return None
    try:
        with Database(db_path) as db:
            return db.size_info()
    except Exception:
        return None


# --------------------------------------------------------------------------- checks


def check_browser_launch(profile_dir: Path, *, lock_ok: bool) -> Check:
    name = "browser launch"
    if not lock_ok:
        return Check(
            name,
            "WARN",
            "Skipped because another backup process is using this profile.",
            "Stop the watcher or sync, then run doctor again to test browser launch.",
        )
    chrome_path = find_chrome()
    if chrome_path is None:
        return Check(
            name,
            "FAIL",
            "Google Chrome was not found.",
            "Install Google Chrome, then run doctor again. Until then, login uses the Playwright fallback.",
        )
    chrome = None
    try:
        chrome = NormalChrome.launch(profile_dir, url="about:blank", chrome_path=chrome_path, startup_timeout=20.0)
        version = chrome.version or "unknown version"
        return Check(name, "PASS", f"Google Chrome {version} opened a normal window with the dedicated backup profile.")
    except ChromeProfileBusy as exc:
        return Check(
            name,
            "FAIL",
            str(exc),
            "Close the Chrome window that uses the backup profile, then run doctor again.",
        )
    except Exception as exc:
        return Check(
            name,
            "FAIL",
            f"Could not start Google Chrome: {exc}",
            "Close other Chrome windows that use the backup profile. If it still fails, reinstall Google Chrome or set GPB_CHROME_PATH to chrome.exe.",
        )
    finally:
        if chrome is not None:
            try:
                chrome.close()
            except Exception as exc:
                log.warning("Could not close Chrome after the doctor browser check: %s", exc)


def check_cookie_route(meta: dict[str, str] | None) -> Check:
    name = "cookie route"
    method = (meta or {}).get("login_method")
    if method == LOGIN_METHOD_NORMAL_CHROME:
        return Check(
            name,
            "PASS",
            "Login route: normal Chrome with a localhost CDP port. Saved-cookie reads: Playwright headless profile.",
        )
    if method == LOGIN_METHOD_PLAYWRIGHT:
        return Check(
            name,
            "WARN",
            "Login route: Playwright fallback (normal Chrome with localhost CDP was not used). Saved-cookie reads: Playwright headless profile.",
            "Install Google Chrome if needed, then run login again to use the normal Chrome route.",
        )
    if method == LOGIN_METHOD_COOKIES_TXT:
        return Check(
            name,
            "PASS",
            "Login route: imported cookies.txt from your normal browser. Saved-cookie reads: cookies.json in the backup folder.",
        )
    return Check(
        name,
        "WARN",
        "Login route is not recorded yet. Saved-cookie reads: Playwright headless profile.",
        "Run login to record the route. The normal route is normal Chrome with a localhost CDP port.",
    )


def _is_google_domain(domain: object) -> bool:
    host = str(domain or "").lstrip(".").lower()
    return host == "google.com" or host.endswith(".google.com")


def check_saved_session(
    profile_dir: Path, *, delay: float, logger: logging.Logger | None = None
) -> tuple[Check, object | None]:
    name = "saved session"
    logger = logger or log
    if not has_saved_session(profile_dir):
        return Check(
            name,
            "FAIL",
            "No backup browser profile exists yet.",
            "Run login and sign in in the Chrome window.",
        ), None
    try:
        cookies = read_cookies(profile_dir, logger=logger)
    except AuthError as exc:
        return Check(name, "FAIL", str(exc), "Run login and sign in again."), None
    except Exception as exc:
        return Check(
            name,
            "FAIL",
            f"Could not read the saved profile: {exc}",
            "Run login again. If the headless browser cannot start, run run.bat so it installs the browser files, then run doctor again.",
        ), None
    google_cookies = [cookie for cookie in cookies if _is_google_domain(cookie.get("domain"))]
    if not google_cookies:
        return Check(
            name,
            "FAIL",
            "The saved profile has no Google cookies.",
            "Run login and sign in in the Chrome window.",
        ), None
    try:
        client = PhotosClient(cookies, delay=delay, max_retries=0)
    except AuthError as exc:
        return Check(name, "FAIL", f"Saved session is not valid: {exc}", "Run login and sign in again."), None
    except RateLimitError as exc:
        return Check(
            name,
            "FAIL",
            f"Google Photos session check was rate-limited: {exc}",
            "Wait a few minutes, then run doctor again.",
        ), None
    except PhotosApiError as exc:
        return Check(
            name,
            "FAIL",
            f"Google Photos session check failed: {exc}",
            "Check the internet connection, then run doctor again. If it repeats, run login.",
        ), None
    return Check(
        name,
        "PASS",
        f"{len(google_cookies)} Google cookie(s) found; signed in as {client.whoami()}; light session check passed.",
    ), client


def check_api_shape(api) -> Check:
    name = "Google Photos API shape"
    errors: list[str] = []
    warnings: list[str] = []
    details: list[str] = []

    def attempt(label: str, func):
        try:
            return func()
        except AuthError:
            raise
        except Exception as exc:
            errors.append(f"{label}: {_one_line(exc)}")
            return _MISSING

    try:
        albums_page = attempt("Z5xsfc (album list)", lambda: next(iter(api.iter_albums()), None))
        if albums_page is not _MISSING:
            if albums_page is None:
                errors.append("Z5xsfc (album list): returned no page")
            else:
                details.append(f"Z5xsfc album list OK ({len(albums_page.albums)} album(s))")

        timeline_page = attempt(
            "lcxiM (library timeline)", lambda: next(iter(api.iter_library(source=3, max_pages=1)), None)
        )
        if timeline_page is not _MISSING:
            if timeline_page is None:
                errors.append("lcxiM (library timeline): returned no page")
            else:
                details.append(f"lcxiM timeline first page OK ({len(timeline_page.items)} item(s))")

        sample_key = None
        if timeline_page not in (_MISSING, None) and timeline_page.items:
            sample_key = timeline_page.items[0].media_key

        if sample_key is None:
            warnings.append("Media info not tested because the first timeline page has no items")
        else:
            infos = attempt("EWgK9e (media info)", lambda: api.get_batch_media_info([sample_key]))
            if infos is not _MISSING:
                if infos:
                    details.append(f"EWgK9e media info OK ({len(infos)} row(s))")
                else:
                    warnings.append("EWgK9e media info returned no row for the sample item")

            info = attempt("VrseUb (item info)", lambda: api.get_item_info(sample_key))
            if info is not _MISSING:
                details.append("VrseUb item info OK")
                if not info.is_live and not info.primary_urls():
                    warnings.append("VrseUb item info returned no original download URL for the sample item")
    except AuthError as exc:
        return Check(
            name,
            "FAIL",
            f"Session expired during the API shape check: {_one_line(exc)}",
            "Run login and sign in again, then run doctor again.",
        )

    if errors:
        return Check(
            name,
            "FAIL",
            "Broken call(s): " + "; ".join(errors),
            "Fix the call errors above. If Google changed its web API, update the tool. The page-UI download fallback may still work for downloads.",
        )
    if warnings:
        return Check(
            name,
            "WARN",
            "; ".join([*details, *warnings]) + ".",
            "Run doctor again later. If a call keeps returning an unexpected shape, update the tool.",
        )
    return Check(name, "PASS", "; ".join(details) + ".")


def check_write_access(target: Path) -> Check:
    name = "write access"
    test_file = target / f".gphotos-doctor-{uuid.uuid4().hex}.tmp"
    data = b"gphotos doctor write test\n" * 64
    try:
        target.mkdir(parents=True, exist_ok=True)
        with open(test_file, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        with open(test_file, "rb") as handle:
            actual = handle.read()
        if actual != data:
            return Check(
                name,
                "FAIL",
                "The test file did not read back with the same bytes.",
                "Check the drive and folder for errors, then run doctor again.",
            )
        test_file.unlink()
        if test_file.exists():
            return Check(
                name,
                "FAIL",
                "The test file could not be deleted.",
                "Close programs that may hold files in the backup folder, then run doctor again.",
            )
        return Check(name, "PASS", "Created, wrote, read back, and removed a test file in the backup folder.")
    except OSError as exc:
        return Check(
            name,
            "FAIL",
            f"Could not create, write, or delete a test file: {exc}",
            "Choose a backup folder where your user can write, or pass a different --target.",
        )
    finally:
        try:
            test_file.unlink(missing_ok=True)
        except OSError:
            pass


def check_disk_space(target: Path, size_info: dict[str, int] | None) -> Check:
    name = "disk space"
    try:
        usage = shutil.disk_usage(target)
    except OSError as exc:
        return Check(
            name,
            "FAIL",
            f"Could not read free space: {exc}",
            "Check that the backup folder exists and its drive is connected, then run doctor again.",
        )
    total = int(usage.total or 0)
    free = int(usage.free or 0)
    percent = (free / total * 100.0) if total else 0.0
    message = f"{human_size(free)} free of {human_size(total)} ({percent:.0f}% free)"
    low_reasons: list[str] = []
    if free < MIN_FREE_BYTES:
        low_reasons.append(f"under {human_size(MIN_FREE_BYTES)} free")
    if total and (free / total) < LOW_FREE_RATIO:
        low_reasons.append("under 10% of the drive is free")

    if size_info and size_info.get("sized_items", 0) > 0:
        known = int(size_info.get("known_bytes") or 0)
        downloaded = int(size_info.get("downloaded_bytes") or 0)
        sized = int(size_info.get("sized_items") or 0)
        total_items = int(size_info.get("total_items") or 0)
        remaining = max(0, known - downloaded)
        message += (
            f"; library estimate about {human_size(known)} from listed sizes for {sized} indexed item(s), "
            f"{human_size(downloaded)} downloaded, about {human_size(remaining)} still to fetch "
            f"(rough estimate; {max(0, total_items - sized)} item(s) have no listed size yet)"
        )
        if remaining > free:
            low_reasons.append("estimated remaining download is larger than free space")
    else:
        remaining = None
        message += "; library size unknown (no indexed size data yet)"

    if low_reasons:
        return Check(
            name,
            "WARN",
            f"Low disk space: {message}; " + "; ".join(low_reasons) + ".",
            f"Free space on the backup drive or use a larger drive. Below --low-space-gb (default {DEFAULT_LOW_SPACE_GB:g} GB), album entries prefer relative symlinks.",
        )
    return Check(name, "PASS", message + ".")


def check_link_support(target: Path) -> Check:
    name = "link support"
    filesystem = filesystem_type(target)
    base = target / f".gphotos-doctor-links-{uuid.uuid4().hex}"
    hard_ok = False
    sym_ok = False
    hard_error = ""
    sym_error = ""
    try:
        try:
            base.mkdir(parents=True)
            source = base / "source.bin"
            data = b"gphotos doctor link test\n"
            source.write_bytes(data)

            hard = base / "hardlink.bin"
            try:
                os.link(source, hard)
                hard_ok = hard.is_file() and os.path.samefile(source, hard) and hard.read_bytes() == data
                if not hard_ok:
                    hard_error = "hard link did not point to the same file"
            except OSError as exc:
                hard_error = _one_line(exc) or "hard link failed"

            subdir = base / "sub"
            subdir.mkdir()
            symlink = subdir / "relative-symlink.bin"
            try:
                os.symlink(os.path.join("..", "source.bin"), symlink)
                relative = not os.path.isabs(os.readlink(symlink))
                sym_ok = symlink.is_symlink() and relative and symlink.read_bytes() == data
                if not sym_ok:
                    sym_error = "symlink was created but did not read the source through a relative path"
            except OSError as exc:
                sym_error = _describe_symlink_error(exc)
        except OSError as exc:
            return Check(
                name,
                "FAIL",
                f"Could not run link tests in the backup folder: {_one_line(exc)}",
                "Check write permission on the backup folder, then run doctor again.",
            )
    finally:
        shutil.rmtree(base, ignore_errors=True)
    leftover = base.exists()

    hard_text = "yes" if hard_ok else f"no ({hard_error or 'failed'})"
    sym_text = "yes" if sym_ok else f"no ({sym_error or 'failed'})"
    permission_note = (
        "yes" if sym_ok else "no (Developer Mode is off or the process is not elevated)" if os.name == "nt" else "no"
    )
    message = (
        f"Hard links: {hard_text}; relative symlinks: {sym_text}; filesystem: {filesystem}; "
        f"symlink permission: {permission_note}"
    )
    if leftover:
        message += "; link test files could not be removed"

    if hard_ok and sym_ok and not leftover:
        return Check(name, "PASS", message + ".")
    if hard_ok and sym_ok and leftover:
        fix = "Delete the .gphotos-doctor-links-* folder in the backup folder."
    elif os.name == "nt" and not hard_ok and not sym_ok:
        fix = "Use an NTFS backup folder for hard links. Enable Windows Developer Mode (Settings > System > For developers) or run doctor as administrator for symlinks; until then, album entries are full copies."
    elif os.name == "nt" and hard_ok and not sym_ok:
        fix = "Enable Windows Developer Mode (Settings > System > For developers) or run doctor as administrator to allow symlinks. Hard links already work for normal-space album entries."
    elif os.name == "nt":
        fix = "Use an NTFS backup folder for hard links. Relative symlinks work, so albums still save space."
    elif not hard_ok and not sym_ok:
        fix = "Use a filesystem that allows hard links or symlinks. Until then, album entries are full copies."
    elif not hard_ok:
        fix = (
            "Use a filesystem that allows hard links if you want hard links; relative symlinks still save album space."
        )
    else:
        fix = "Check filesystem permissions for symlinks; hard links already work."
    return Check(name, "WARN", message + ".", fix)


def _describe_symlink_error(exc: OSError) -> str:
    text = _one_line(exc) or "symlink failed"
    low = text.lower()
    if getattr(exc, "winerror", None) == 1314 or "required privilege" in low or "privilege is not held" in low:
        return "Windows symlink permission is missing (Developer Mode is off and the process is not elevated)"
    return text


def filesystem_type(path: Path) -> str:
    """Best-effort filesystem name for the volume that contains path."""
    if os.name == "nt":
        try:
            root = os.path.splitdrive(os.path.abspath(str(path)))[0] + "\\"
            buffer = ctypes.create_unicode_buffer(261)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root), None, 0, None, None, None, buffer, len(buffer)
            )
            if ok and buffer.value:
                return buffer.value
        except Exception:
            pass
        return "unknown"
    try:
        real = os.path.realpath(str(path))
        best_mount = ""
        best_fs = ""
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                left, separator, right = line.partition(" - ")
                if not separator:
                    continue
                left_fields = left.split()
                right_fields = right.split()
                if len(left_fields) < 5 or not right_fields:
                    continue
                mount = _unescape_mount(left_fields[4])
                if real == mount or (mount == "/" and real.startswith("/")) or real.startswith(mount.rstrip("/") + "/"):
                    if len(mount) >= len(best_mount):
                        best_mount = mount
                        best_fs = right_fields[0]
        return best_fs or "unknown"
    except OSError:
        return "unknown"


def _unescape_mount(text: str) -> str:
    return text.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


# --------------------------------------------------------------------------- runner


def run_doctor(target: Path, *, delay: float = 0.8, print_func=print) -> int:
    target = Path(target)
    directory = target / STATE_DIR_NAME
    profile = directory / "browser-profile"
    db_path = directory / "index.sqlite3"
    lock = InstanceLock(directory / "sync.lock")
    lock_ok = lock.acquire()
    checks: list[Check] = []

    def report(check: Check) -> None:
        checks.append(check)
        print_func(format_check(check))

    try:
        report(check_browser_launch(profile, lock_ok=lock_ok))
        meta = _read_meta(db_path)
        report(check_cookie_route(meta))
        session_check, api = check_saved_session(profile, delay=delay)
        report(session_check)
        if api is not None:
            report(check_api_shape(api))
        else:
            report(
                Check(
                    "Google Photos API shape",
                    "WARN",
                    "Skipped because the saved session is not valid.",
                    "Fix the saved session first (run login), then run doctor again.",
                )
            )
        report(check_write_access(target))
        report(check_disk_space(target, _read_size_info(db_path)))
        report(check_link_support(target))
    finally:
        if lock_ok:
            lock.release()

    passed = sum(1 for check in checks if check.status == "PASS")
    warnings = sum(1 for check in checks if check.status == "WARN")
    failed = sum(1 for check in checks if check.status == "FAIL")
    print_func("")
    print_func(f"Summary: {passed} passed, {warnings} warning(s), {failed} failed.")
    if failed:
        print_func("Result: FAIL - fix the FAIL items above.")
        return 1
    if warnings:
        print_func("Result: PASS with warnings - review the WARN items above.")
        return 0
    print_func("Result: PASS - all checks passed.")
    return 0
