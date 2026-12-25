"""Session handling: normal Chrome sign-in over localhost CDP, headless Playwright profile reads."""

from __future__ import annotations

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
COOKIE_READ_ROUTE = "Playwright headless profile (Chrome decrypts its own cookies from browser-profile)"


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


def read_cookies(profile_dir: Path, logger: logging.Logger | None = None) -> list[dict]:
    """Open the saved profile headlessly (no window), read its Google cookies, and close it."""
    logger = logger or logging.getLogger("gphotos_backup")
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


def login(
    profile_dir: Path, *, delay: float, logger: logging.Logger | None = None, input_func=input, print_func=print
) -> LoginResult:
    """Sign in once.

    1. Preferred: normal Google Chrome (not Playwright-controlled) with the dedicated backup profile,
       cookies read from the live browser through a localhost CDP port.
    2. Last resort: Playwright persistent context, only when normal Chrome/CDP is unavailable.
    """
    logger = logger or logging.getLogger("gphotos_backup")
    print_func("")
    try:
        return _login_normal_chrome(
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
        return _login_playwright(profile_dir, delay=delay, logger=logger, input_func=input_func, print_func=print_func)
