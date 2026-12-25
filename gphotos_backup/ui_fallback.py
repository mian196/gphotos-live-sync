"""Last-resort download through the Google Photos web page (Shift+D), for when download RPCs change."""

from __future__ import annotations

import logging
import threading
import uuid
from pathlib import Path

from .api import AuthError, PhotosApiError
from .auth import _import_playwright, _launch_context
from .paths import sanitize_filename

log = logging.getLogger("gphotos_backup.ui")


class UIFetcher:
    """Open one item in a headless browser and use the page's native Download action.

    The normal path is direct HTTP with URLs from VrseUb. This class is only called when
    those URLs are missing or fail. Browser calls are serialized because the persistent
    profile can be open in only one browser at a time.
    """

    def __init__(
        self,
        profile_dir: Path,
        tmp_dir: Path,
        *,
        logger: logging.Logger | None = None,
        timeout_ms: int = 90_000,
    ):
        self.profile_dir = Path(profile_dir)
        self.tmp_dir = Path(tmp_dir)
        self.logger = logger or logging.getLogger("gphotos_backup")
        self.timeout_ms = int(timeout_ms)
        self._lock = threading.Lock()

    def fetch(self, media_key: str) -> tuple[Path, dict]:
        with self._lock:
            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.tmp_dir / f"ui-{sanitize_filename(media_key, 'item', 40)}-{uuid.uuid4().hex}.part"
            sync_playwright = _import_playwright()
            with sync_playwright() as playwright:
                context = _launch_context(playwright, self.profile_dir, headless=True, logger=self.logger)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    url = f"https://photos.google.com/photo/{media_key}"
                    try:
                        page.goto(url, wait_until="load", timeout=60_000)
                        current = page.url or ""
                        if not current.startswith("https://photos.google.com/"):
                            raise AuthError(
                                "UI download fallback was redirected away from Google Photos. Run login again."
                            )
                        try:
                            page.wait_for_load_state("networkidle", timeout=10_000)
                        except Exception:
                            pass  # the Photos page often keeps connections open; load + a short pause is enough
                        page.wait_for_timeout(700)
                        with page.expect_download(timeout=self.timeout_ms) as download_context:
                            page.keyboard.press("Shift+KeyD")
                        download = download_context.value
                        download.save_as(str(tmp))
                        suggested = download.suggested_filename or None
                        try:
                            download.delete()
                        except Exception:
                            pass
                    except AuthError:
                        tmp.unlink(missing_ok=True)
                        raise
                    except Exception as exc:
                        tmp.unlink(missing_ok=True)
                        raise PhotosApiError(
                            f"UI download fallback failed for {media_key}: {exc}. "
                            "The page layout, the Shift+D shortcut, or the photo URL may have changed."
                        ) from exc
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
            if not tmp.is_file() or tmp.stat().st_size == 0:
                tmp.unlink(missing_ok=True)
                raise PhotosApiError(f"UI download fallback produced no file for {media_key}.")
            headers = {"content-type": ""}
            if suggested:
                safe = suggested.replace('"', "_").replace("\r", "").replace("\n", "")
                headers["content-disposition"] = f'attachment; filename="{safe}"'
            log.info("UI fallback downloaded the original for %s (suggested filename: %s)", media_key, suggested)
            return tmp, headers
