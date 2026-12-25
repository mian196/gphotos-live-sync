import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gphotos_backup import doctor
from gphotos_backup.api import (
    AlbumListPage,
    AlbumRecord,
    AuthError,
    BatchInfo,
    ItemInfo,
    LibraryPage,
    MediaItem,
    PhotosApiError,
)
from gphotos_backup.chrome import ChromeProfileBusy
from gphotos_backup.doctor import Check, format_check
from gphotos_backup.sync import STATE_DIR_NAME, InstanceLock

Usage = namedtuple("Usage", "total used free")
GIB = 1024**3
SID_COOKIE = {"name": "SID", "value": "x", "domain": ".google.com", "path": "/"}


class FakeShapeAPI:
    def __init__(self):
        self.albums = [AlbumRecord(album_key="a1", title="Trip")]
        self.items = [MediaItem(media_key="P1")]
        self.albums_error = None
        self.timeline_error = None
        self.batch_error = None
        self.info_error = None
        self.batch_infos = [BatchInfo(media_key="P1", filename="IMG_1.jpg")]
        self.info = ItemInfo(media_key="P1", download_original_url="https://media.test/original")

    def iter_albums(self, page_size=100):
        if self.albums_error:
            raise self.albums_error
        yield AlbumListPage(albums=list(self.albums))

    def iter_library(self, *, source=3, page_size=500, max_pages=None):
        if self.timeline_error:
            raise self.timeline_error
        yield LibraryPage(items=list(self.items))

    def get_batch_media_info(self, keys):
        if self.batch_error:
            raise self.batch_error
        return list(self.batch_infos)

    def get_item_info(self, media_key, album_key=None, auth_key=None):
        if self.info_error:
            raise self.info_error
        return self.info

    def fetch_original(self, url, tmp_path):
        raise AssertionError("doctor must never download media")


class DoctorCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / "backup"

    def test_format_check_is_one_line_and_includes_fix_for_problems(self):
        self.assertEqual(
            format_check(Check("saved session", "FAIL", "expired\nnow", "Run login.")),
            "FAIL saved session - expired now Fix: Run login.",
        )
        self.assertEqual(format_check(Check("write access", "PASS", "ok")), "PASS write access - ok")

    def test_cookie_route_reports_login_and_saved_read_routes(self):
        normal = doctor.check_cookie_route({"login_method": "normal-chrome-cdp"})
        self.assertEqual(normal.status, "PASS")
        self.assertIn("normal Chrome", normal.message)
        self.assertIn("Playwright headless profile", normal.message)
        fallback = doctor.check_cookie_route({"login_method": "playwright-fallback"})
        self.assertEqual(fallback.status, "WARN")
        self.assertIn("Playwright fallback", fallback.message)
        self.assertIn("login", fallback.fix)
        unknown = doctor.check_cookie_route({})
        self.assertEqual(unknown.status, "WARN")
        self.assertIn("not recorded", unknown.message)
        imported = doctor.check_cookie_route({"login_method": "cookies-txt-import"})
        self.assertEqual(imported.status, "PASS")
        self.assertIn("cookies.txt", imported.message)
        self.assertIn("cookies.json", imported.message)

    def test_browser_launch_pass_fail_and_skip(self):
        profile = self.target / STATE_DIR_NAME / "browser-profile"
        skipped = doctor.check_browser_launch(profile, lock_ok=False)
        self.assertEqual(skipped.status, "WARN")
        self.assertIn("Skipped", skipped.message)

        with mock.patch.object(doctor, "find_chrome", return_value=None):
            missing = doctor.check_browser_launch(profile, lock_ok=True)
        self.assertEqual(missing.status, "FAIL")
        self.assertIn("not found", missing.message)
        self.assertTrue(missing.fix)

        class FakeBrowser:
            version = "131.0.6778.86"

            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        fake = FakeBrowser()
        with (
            mock.patch.object(doctor, "find_chrome", return_value=Path("chrome")),
            mock.patch.object(doctor.NormalChrome, "launch", return_value=fake) as launch,
        ):
            passed = doctor.check_browser_launch(profile, lock_ok=True)
        self.assertEqual(passed.status, "PASS")
        self.assertIn("131.0.6778.86", passed.message)
        self.assertTrue(fake.closed)
        self.assertEqual(launch.call_args.kwargs["url"], "about:blank")

        with (
            mock.patch.object(doctor, "find_chrome", return_value=Path("chrome")),
            mock.patch.object(doctor.NormalChrome, "launch", side_effect=ChromeProfileBusy("profile busy")),
        ):
            busy = doctor.check_browser_launch(profile, lock_ok=True)
        self.assertEqual(busy.status, "FAIL")
        self.assertIn("profile busy", busy.message)
        self.assertIn("Close", busy.fix)

    def test_saved_session_missing_invalid_and_valid(self):
        profile = self.target / STATE_DIR_NAME / "browser-profile"
        missing, api = doctor.check_saved_session(profile, delay=0)
        self.assertEqual(missing.status, "FAIL")
        self.assertIsNone(api)

        profile.mkdir(parents=True)
        (profile / "Cookies").write_bytes(b"fake")

        with mock.patch.object(doctor, "read_cookies", return_value=[]):
            no_cookies, api = doctor.check_saved_session(profile, delay=0)
        self.assertEqual(no_cookies.status, "FAIL")
        self.assertIn("no Google cookies", no_cookies.message)
        self.assertIsNone(api)

        with (
            mock.patch.object(doctor, "read_cookies", return_value=[SID_COOKIE]),
            mock.patch.object(doctor, "PhotosClient", side_effect=AuthError("expired session")),
        ):
            expired, api = doctor.check_saved_session(profile, delay=0)
        self.assertEqual(expired.status, "FAIL")
        self.assertIn("not valid", expired.message)
        self.assertIn("login", expired.fix)
        self.assertIsNone(api)

        fake_client = SimpleNamespace(whoami=lambda: "me@example.com")
        with (
            mock.patch.object(doctor, "read_cookies", return_value=[SID_COOKIE]),
            mock.patch.object(doctor, "PhotosClient", return_value=fake_client) as client_cls,
        ):
            valid, api = doctor.check_saved_session(profile, delay=0.5)
        self.assertEqual(valid.status, "PASS")
        self.assertIn("me@example.com", valid.message)
        self.assertIn("1 Google cookie", valid.message)
        self.assertIs(api, fake_client)
        self.assertEqual(client_cls.call_args.kwargs["max_retries"], 0)

    def test_api_shape_checks_calls_and_names_the_broken_one(self):
        api = FakeShapeAPI()
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "PASS")
        for token in ("Z5xsfc", "lcxiM", "EWgK9e", "VrseUb", "1 album", "1 item"):
            self.assertIn(token, result.message)
        self.assertIsNone(result.fix)

        api = FakeShapeAPI()
        api.albums_error = PhotosApiError("Z5xsfc (album list) returned an unexpected shape")
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("Z5xsfc (album list)", result.message)
        self.assertIn("unexpected shape", result.message)
        self.assertNotIn("lcxiM (library timeline):", result.message)

        api = FakeShapeAPI()
        api.timeline_error = PhotosApiError("lcxiM (library timeline) returned an unexpected shape")
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("lcxiM (library timeline)", result.message)

        api = FakeShapeAPI()
        api.batch_error = PhotosApiError("EWgK9e (batch media info) returned an unexpected shape")
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("EWgK9e (media info)", result.message)

        api = FakeShapeAPI()
        api.info_error = PhotosApiError("VrseUb (item info) returned no data")
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("VrseUb (item info)", result.message)

        api = FakeShapeAPI()
        api.items = []
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "WARN")
        self.assertIn("Media info not tested", result.message)

        api = FakeShapeAPI()
        api.info = ItemInfo(media_key="P1", download_original_url=None)
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "WARN")
        self.assertIn("no original download URL", result.message)

        api = FakeShapeAPI()
        api.albums_error = AuthError("session gone")
        result = doctor.check_api_shape(api)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("Session expired", result.message)
        self.assertIn("login", result.fix)

    def test_write_access_leaves_library_and_albums_alone_and_cleans_up(self):
        library = self.target / "Library"
        albums = self.target / "Albums"
        library.mkdir(parents=True)
        albums.mkdir()
        (library / "keep.txt").write_text("library", encoding="utf-8")
        (albums / "keep.txt").write_text("album", encoding="utf-8")

        result = doctor.check_write_access(self.target)
        self.assertEqual(result.status, "PASS")
        self.assertEqual(list(self.target.glob(".gphotos-doctor-*")), [])
        self.assertEqual((library / "keep.txt").read_text(encoding="utf-8"), "library")
        self.assertEqual((albums / "keep.txt").read_text(encoding="utf-8"), "album")

        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            denied = doctor.check_write_access(self.target)
        self.assertEqual(denied.status, "FAIL")
        self.assertIn("denied", denied.message)
        self.assertTrue(denied.fix)
        self.assertEqual(list(self.target.glob(".gphotos-doctor-*")), [])

    def test_disk_space_pass_and_warnings(self):
        with mock.patch.object(doctor.shutil, "disk_usage", return_value=Usage(500 * GIB, 400 * GIB, 100 * GIB)):
            unknown = doctor.check_disk_space(self.target, None)
        self.assertEqual(unknown.status, "PASS")
        self.assertIn("library size unknown", unknown.message)

        size_info = {"total_items": 10, "sized_items": 8, "known_bytes": 50 * GIB, "downloaded_bytes": 20 * GIB}
        with mock.patch.object(doctor.shutil, "disk_usage", return_value=Usage(500 * GIB, 400 * GIB, 100 * GIB)):
            enough = doctor.check_disk_space(self.target, size_info)
        self.assertEqual(enough.status, "PASS")
        self.assertIn("library estimate", enough.message)
        self.assertIn("30.0 GiB still to fetch", enough.message)
        self.assertIn("2 item(s) have no listed size", enough.message)

        with mock.patch.object(doctor.shutil, "disk_usage", return_value=Usage(500 * GIB, 499 * GIB, 1 * GIB)):
            low = doctor.check_disk_space(self.target, None)
        self.assertEqual(low.status, "WARN")
        self.assertIn("Low disk space", low.message)
        self.assertIn("under 10%", low.message)
        self.assertIn("--low-space-gb", low.fix)

        too_big = {"total_items": 10, "sized_items": 8, "known_bytes": 200 * GIB, "downloaded_bytes": 0}
        with mock.patch.object(doctor.shutil, "disk_usage", return_value=Usage(500 * GIB, 400 * GIB, 100 * GIB)):
            remaining_low = doctor.check_disk_space(self.target, too_big)
        self.assertEqual(remaining_low.status, "WARN")
        self.assertIn("remaining download is larger than free space", remaining_low.message)

        with mock.patch.object(doctor.shutil, "disk_usage", side_effect=OSError("drive missing")):
            failed = doctor.check_disk_space(self.target, None)
        self.assertEqual(failed.status, "FAIL")
        self.assertIn("drive missing", failed.message)

    def test_link_support_reports_policy_and_failure_reasons(self):
        self.target.mkdir(parents=True)
        library = self.target / "Library"
        library.mkdir()
        (library / "keep.txt").write_text("library", encoding="utf-8")

        real = doctor.check_link_support(self.target)
        self.assertIn(real.status, ("PASS", "WARN"))  # WARN only when the OS does not permit symlinks
        self.assertIn("Hard links:", real.message)
        self.assertIn("relative symlinks:", real.message)
        self.assertIn("filesystem:", real.message)
        self.assertIn("symlink permission:", real.message)
        self.assertEqual(list(self.target.glob(".gphotos-doctor-*")), [])
        self.assertEqual((library / "keep.txt").read_text(encoding="utf-8"), "library")

        with mock.patch.object(doctor.os, "link", side_effect=OSError("hard link denied")):
            result = doctor.check_link_support(self.target)
        self.assertEqual(result.status, "WARN")
        self.assertIn("Hard links: no (hard link denied)", result.message)
        self.assertTrue(result.fix)
        self.assertEqual(list(self.target.glob(".gphotos-doctor-*")), [])

        with (
            mock.patch.object(doctor.os, "link", side_effect=OSError("hard link denied")),
            mock.patch.object(
                doctor.os,
                "symlink",
                side_effect=OSError(13, "A required privilege is not held by the client"),
            ),
        ):
            result = doctor.check_link_support(self.target)
        self.assertEqual(result.status, "WARN")
        self.assertIn("Hard links: no", result.message)
        self.assertIn("relative symlinks: no", result.message)
        self.assertIn("Windows symlink permission is missing", result.message)
        self.assertIn("symlink permission: no", result.message)
        self.assertEqual(list(self.target.glob(".gphotos-doctor-*")), [])

    def test_run_doctor_output_summary_and_exit_codes(self):
        target = self.target
        target.mkdir(parents=True)
        state = target / STATE_DIR_NAME

        def patches(fail_link=False):
            return mock.patch.multiple(
                doctor,
                check_browser_launch=mock.Mock(return_value=Check("browser launch", "PASS", "Chrome 131 opened.")),
                _read_meta=mock.Mock(return_value={"login_method": "normal-chrome-cdp"}),
                check_cookie_route=mock.Mock(return_value=Check("cookie route", "PASS", "normal Chrome over CDP.")),
                check_saved_session=mock.Mock(
                    return_value=(Check("saved session", "PASS", "me@example.com"), object())
                ),
                check_api_shape=mock.Mock(return_value=Check("Google Photos API shape", "PASS", "all calls OK.")),
                check_write_access=mock.Mock(return_value=Check("write access", "PASS", "wrote a test file.")),
                _read_size_info=mock.Mock(return_value=None),
                check_disk_space=mock.Mock(return_value=Check("disk space", "PASS", "100 GiB free.")),
                check_link_support=mock.Mock(
                    return_value=Check(
                        "link support",
                        "FAIL" if fail_link else "PASS",
                        "no links." if fail_link else "links OK.",
                        "Fix link support." if fail_link else None,
                    )
                ),
            )

        out = []
        with patches():
            code = doctor.run_doctor(target, delay=0, print_func=out.append)
        self.assertEqual(code, 0)
        text = "\n".join(out)
        for name in (
            "browser launch",
            "cookie route",
            "saved session",
            "Google Photos API shape",
            "write access",
            "disk space",
            "link support",
        ):
            self.assertIn(" - ", text)
            self.assertRegex(text, rf"(?m)^(PASS|WARN|FAIL) {name} - ")
        self.assertIn("Summary: 7 passed, 0 warning(s), 0 failed.", text)
        self.assertIn("Result: PASS", text)
        self.assertFalse((target / "Library").exists())
        self.assertFalse((target / "Albums").exists())
        lock = InstanceLock(state / "sync.lock")
        self.assertTrue(lock.acquire())  # doctor released its lock
        lock.release()

        out = []
        with patches(fail_link=True):
            code = doctor.run_doctor(target, delay=0, print_func=out.append)
        self.assertEqual(code, 1)
        text = "\n".join(out)
        self.assertIn("FAIL link support - no links. Fix: Fix link support.", text)
        self.assertIn("Summary: 6 passed, 0 warning(s), 1 failed.", text)
        self.assertIn("Result: FAIL", text)

    def test_run_doctor_skips_api_shape_when_session_is_invalid(self):
        target = self.target
        target.mkdir(parents=True)
        out = []
        api_shape = mock.Mock()
        with mock.patch.multiple(
            doctor,
            check_browser_launch=mock.Mock(return_value=Check("browser launch", "PASS", "ok")),
            _read_meta=mock.Mock(return_value={}),
            check_cookie_route=mock.Mock(return_value=Check("cookie route", "WARN", "not recorded", "Run login.")),
            check_saved_session=mock.Mock(return_value=(Check("saved session", "FAIL", "expired", "Run login."), None)),
            check_api_shape=api_shape,
            check_write_access=mock.Mock(return_value=Check("write access", "PASS", "ok")),
            _read_size_info=mock.Mock(return_value=None),
            check_disk_space=mock.Mock(return_value=Check("disk space", "PASS", "ok")),
            check_link_support=mock.Mock(return_value=Check("link support", "PASS", "ok")),
        ):
            code = doctor.run_doctor(target, delay=0, print_func=out.append)
        self.assertEqual(code, 1)
        api_shape.assert_not_called()
        text = "\n".join(out)
        self.assertIn(
            "WARN Google Photos API shape - Skipped because the saved session is not valid. Fix: Fix the saved session first (run login), then run doctor again.",
            text,
        )
        self.assertIn("Summary: 4 passed, 2 warning(s), 1 failed.", text)


if __name__ == "__main__":
    unittest.main()
