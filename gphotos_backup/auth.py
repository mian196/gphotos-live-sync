"""Session handling: normal Chrome sign-in over localhost CDP, headless Playwright profile reads."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from .api import AuthError, PhotosClient
from .chrome import (
    ChromeCDPError,
    ChromeProfileBusy,
    ChromeUnavailable,
    NormalChrome,
    find_chrome,
    has_google_session_cookies,
)

PHOTOS_URL = "https://photos.google.com/"
_FALLBACK_WARNED = False

LOGIN_METHOD_NORMAL_CHROME = "normal-chrome-cdp"
LOGIN_METHOD_PLAYWRIGHT = "playwright-fallback"
LOGIN_METHOD_COOKIES_TXT = "cookies-txt-import"
COOKIE_READ_ROUTE = "Playwright headless profile (Chrome decrypts its own cookies from browser-profile)"
IMPORTED_COOKIES_NAME = "cookies.json"


@dataclass
class LoginResult:
    email: str
    method: str


class BrowserError(RuntimeError):
    """The browser itself could not start (not a Google sign-in problem)."""


def _import_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - depends on the local install
        raise RuntimeError(
            "Playwright is not installed. Run run.bat (Windows) or install requirements.txt, then run "
            "'python -m playwright install chromium'."
        ) from exc
    return sync_playwright


def _launch_context(playwright, profile_dir: Path, *, headless: bool, logger: logging.Logger):
    """Start Chrome with the dedicated profile. Fall back to Playwright's Chromium if Chrome is missing."""
    global _FALLBACK_WARNED
    profile_dir.mkdir(parents=True, exist_ok=True)
    preferred = os.environ.get("GPB_BROWSER_CHANNEL", "chrome").strip()
    channels: list[str | None] = []
    if preferred and preferred.lower() not in {"chromium", "bundled", "none"}:
        channels.append(preferred)
    channels.append(None)

    last_error: Exception | None = None
    for index, channel in enumerate(channels):
        try:
            options = dict(
                user_data_dir=str(profile_dir),
                headless=headless,
                channel=channel,
                args=["--no-first-run", "--no-default-browser-check"],
            )
            if headless:
                options["viewport"] = {"width": 1280, "height": 900}
            return playwright.chromium.launch_persistent_context(**options)
        except Exception as exc:  # Playwright raises several Error subclasses
            last_error = exc
            if index + 1 < len(channels) and not _FALLBACK_WARNED:
                _FALLBACK_WARNED = True
                message = (
                    "Could not start installed Google Chrome with the backup profile. "
                    "Trying Playwright's bundled Chromium instead."
                )
                logger.warning(message)
                print(message)
    raise BrowserError(
        "Could not start a browser for the Google sign-in profile. "
        "Run 'python -m playwright install chromium' in the tool folder. "
        f"Last browser error: {last_error}"
    )


def saved_cookies_file(profile_dir: Path) -> Path:
    """File that holds cookies imported from a cookies.txt export (next to the browser profile)."""
    return Path(profile_dir).parent / IMPORTED_COOKIES_NAME


def has_saved_session(profile_dir: Path) -> bool:
    """True if a browser profile or an imported cookies file exists."""
    profile_dir = Path(profile_dir)
    return saved_cookies_file(profile_dir).is_file() or (profile_dir.is_dir() and any(profile_dir.iterdir()))


def _save_imported_cookies(profile_dir: Path, cookies: list[dict]) -> None:
    path = saved_cookies_file(profile_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cookies, indent=0), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _clear_imported_cookies(profile_dir: Path) -> None:
    try:
        saved_cookies_file(profile_dir).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logging.getLogger("gphotos_backup").warning("Could not remove the old imported cookies file: %s", exc)


def parse_netscape_cookies(text: str) -> list[dict]:
    """Parse a Netscape cookies.txt export (for example from the Get cookies.txt LOCALLY extension)."""
    cookies: list[dict] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t", 6)
        if len(parts) != 7:
            continue
        domain, _flag, path, _secure, _expiry, name, value = parts
        domain = domain.strip()
        name = name.strip()
        if not domain or not name or value == "":
            continue
        cookies.append({"name": name, "value": value, "domain": domain, "path": path.strip() or "/"})
    return cookies


def read_cookies(profile_dir: Path, logger: logging.Logger | None = None) -> list[dict]:
    """Return saved Google cookies: an imported cookies.json first, else the headless browser profile."""
    logger = logger or logging.getLogger("gphotos_backup")
    imported = saved_cookies_file(profile_dir)
    if imported.is_file():
        try:
            cookies = json.loads(imported.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AuthError(f"Could not read the imported cookies file ({exc}). Run login --cookies again.") from exc
        if not isinstance(cookies, list) or not has_google_session_cookies(cookies):
            raise AuthError(
                "The imported cookies file has no valid Google sign-in cookies. "
                "Export a fresh cookies.txt and run login --cookies again."
            )
        return cookies
    if not profile_dir.is_dir() or not any(profile_dir.iterdir()):
        raise AuthError("No saved Google session yet. Run the login command first and sign in in the Chrome window.")
    sync_playwright = _import_playwright()
    with sync_playwright() as playwright:
        context = _launch_context(playwright, profile_dir, headless=True, logger=logger)
        try:
            cookies = context.cookies()
        finally:
            context.close()
    if not has_google_session_cookies(cookies):
        raise AuthError(
            "The browser profile has no saved Google sign-in cookies. "
            "Run the login command and sign in in the Chrome window."
        )
    return cookies


def _verify_saved_profile(profile_dir: Path, *, delay: float, logger: logging.Logger) -> str:
    """Read the profile the same way later headless runs do, and validate the session."""
    try:
        cookies = read_cookies(profile_dir, logger=logger)
        client = PhotosClient(cookies, delay=delay, max_retries=0)
    except AuthError as exc:
        raise AuthError(
            f"Chrome sign-in worked, but the saved profile could not be reused for later runs ({exc}). Run login again."
        ) from exc
    except Exception as exc:
        raise AuthError(
            "Chrome sign-in worked, but the saved profile could not be read for later runs "
            f"({exc}). Run doctor to check the headless browser, then run login again."
        ) from exc
    return client.whoami()


def _login_normal_chrome(
    profile_dir: Path,
    *,
    delay: float,
    logger: logging.Logger,
    input_func,
    print_func,
) -> LoginResult:
    """Open normal Chrome (no Playwright) and read cookies from the live browser over localhost CDP."""
    chrome_path = find_chrome()
    if chrome_path is None:
        raise ChromeUnavailable(
            "Google Chrome was not found. Install Google Chrome or set GPB_CHROME_PATH to chrome.exe."
        )
    chrome = NormalChrome.launch(profile_dir, url=PHOTOS_URL, chrome_path=chrome_path)
    try:
        print_func("")
        print_func("Google Chrome is open with the backup browser profile. This tool does not control that window.")
        print_func("Sign in by hand at photos.google.com. Complete any 2FA prompt or captcha in Chrome.")
        print_func("Wait until your Google Photos library is visible, then return here and press Enter.")
        print_func("")
        while True:
            try:
                input_func("Press Enter here when Google Photos is open in Chrome... ")
            except (EOFError, KeyboardInterrupt) as exc:
                raise AuthError("Login cancelled before the session was saved.") from exc
            if not chrome.is_running():
                raise AuthError("Chrome was closed before sign-in finished. Run login again.")
            try:
                cookies = chrome.cookies()
            except ChromeCDPError as exc:
                raise ChromeUnavailable(
                    f"could not read cookies from Chrome over the localhost CDP port: {exc}"
                ) from exc
            try:
                client = PhotosClient(cookies, delay=delay, max_retries=0)
            except AuthError as exc:
                print_func(f"Google Photos is not ready yet: {exc}")
                print_func("Finish any prompt in Chrome, make sure the library loads, then press Enter again.")
                continue
            validated_email = client.whoami()
            break
    finally:
        try:
            chrome.close()
        except Exception as exc:
            logger.warning("Could not close Chrome cleanly after sign-in: %s", exc)

    # Verify that the closed profile can be read headlessly, exactly as sync and watch will read it.
    email = _verify_saved_profile(profile_dir, delay=delay, logger=logger) or validated_email
    print_func(f"Signed in as: {email}")
    print_func("The session is saved in the backup folder. Later runs read this profile without a browser window.")
    return LoginResult(email=email, method=LOGIN_METHOD_NORMAL_CHROME)


def _login_playwright(
    profile_dir: Path,
    *,
    delay: float,
    logger: logging.Logger,
    input_func,
    print_func,
) -> LoginResult:
    """Last-resort Playwright-controlled persistent context login (documented fallback)."""
    sync_playwright = _import_playwright()
    print_func("")
    print_func("A Playwright-controlled browser window will open at photos.google.com.")
    print_func("Sign in by hand. Complete any 2FA prompt or captcha in that window.")
    print_func("Wait until your Google Photos library is visible, then come back here and press Enter.")
    print_func("")
    with sync_playwright() as playwright:
        context = _launch_context(playwright, profile_dir, headless=False, logger=logger)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(PHOTOS_URL, wait_until="domcontentloaded", timeout=90_000)
            except Exception as exc:
                print_func(f"Could not load photos.google.com yet ({exc}). You can reload it in the browser window.")

            while True:
                try:
                    input_func("Press Enter here when Google Photos is open in the browser... ")
                except (EOFError, KeyboardInterrupt) as exc:
                    raise AuthError("Login cancelled before the session was saved.") from exc
                page.wait_for_timeout(1200)
                url = page.url or ""
                if "photos.google.com" not in url or "accounts.google." in url:
                    print_func(
                        "The browser is not on your Google Photos library yet. Finish sign-in, 2FA, or the captcha, then press Enter again."
                    )
                    continue
                cookies = context.cookies()
                try:
                    client = PhotosClient(cookies, delay=delay, max_retries=0)
                except AuthError as exc:
                    print_func(f"Google Photos is not ready yet: {exc}")
                    print_func(
                        "Finish any prompt in the browser window, make sure the library loads, then press Enter again."
                    )
                    continue
                email = client.whoami()
                print_func(f"Signed in as: {email}")
                print_func(
                    "The session is saved in the backup folder. Later runs read this profile without a browser window."
                )
                return LoginResult(email=email, method=LOGIN_METHOD_PLAYWRIGHT)
        finally:
            try:
                context.close()
            except Exception:
                pass


def _login_cookies_txt(
    profile_dir: Path,
    cookies_file: Path,
    *,
    delay: float,
    logger: logging.Logger,
    print_func,
) -> LoginResult:
    """Import a Netscape cookies.txt exported from a normal browser session where you are signed in."""
    source = Path(os.path.expandvars(str(cookies_file))).expanduser()
    try:
        text = source.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise AuthError(f"Could not read the cookies file {source}: {exc}") from exc
    cookies = parse_netscape_cookies(text)
    if not has_google_session_cookies(cookies):
        raise AuthError(
            "The cookies file has no Google sign-in cookies. Sign in at photos.google.com in your normal browser, "
            "export all cookies, then run login --cookies again."
        )
    try:
        client = PhotosClient(cookies, delay=delay, max_retries=0)
        email = client.whoami()
    except AuthError as exc:
        raise AuthError(f"The cookies file is not a valid Google Photos session: {exc}") from exc
    _save_imported_cookies(profile_dir, cookies)
    logger.info("login imported %d cookie(s) from cookies.txt", len(cookies))
    print_func(f"Signed in as: {email}")
    print_func(
        "The session is saved in the backup folder. Later runs use the imported cookies without a browser window."
    )
    return LoginResult(email=email, method=LOGIN_METHOD_COOKIES_TXT)


def login(
    profile_dir: Path,
    *,
    delay: float,
    logger: logging.Logger | None = None,
    input_func=input,
    print_func=print,
    cookies_file: Path | None = None,
) -> LoginResult:
    """Sign in once.

    1. Preferred: normal Google Chrome (not Playwright-controlled) with the dedicated backup profile,
       cookies read from the live browser through a localhost CDP port.
    2. Alternative: ``cookies_file`` imports a Netscape cookies.txt exported from your normal browser.
    3. Last resort: Playwright persistent context, only when normal Chrome/CDP is unavailable.
    """
    logger = logger or logging.getLogger("gphotos_backup")
    print_func("")
    if cookies_file is not None:
        return _login_cookies_txt(profile_dir, cookies_file, delay=delay, logger=logger, print_func=print_func)
    try:
        result = _login_normal_chrome(
            profile_dir, delay=delay, logger=logger, input_func=input_func, print_func=print_func
        )
    except ChromeProfileBusy as exc:
        raise AuthError(f"{exc} Close that Chrome window, then run login again.") from exc
    except ChromeUnavailable as exc:
        message = (
            f"Normal Chrome with a localhost CDP port is not available: {exc} "
            "Falling back to the Playwright browser window as a last resort."
        )
        logger.warning(message)
        print_func(message)
        result = _login_playwright(
            profile_dir, delay=delay, logger=logger, input_func=input_func, print_func=print_func
        )
    _clear_imported_cookies(profile_dir)
    return result
