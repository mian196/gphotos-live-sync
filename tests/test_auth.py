import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gphotos_backup import auth
from gphotos_backup.api import AuthError
from gphotos_backup.auth import LoginResult
from gphotos_backup.chrome import ChromeCDPError, ChromeProfileBusy

SID_COOKIE = {"name": "SID", "value": "session-value", "domain": ".google.com", "path": "/"}


class FakePhotosClient:
    instances = []
    fail_times = 0

    def __init__(self, cookies, **kwargs):
        self.cookies = list(cookies)
        self.kwargs = kwargs
        FakePhotosClient.instances.append(self)
        if FakePhotosClient.fail_times > 0:
            FakePhotosClient.fail_times -= 1
            raise AuthError("not signed in yet")

    def whoami(self):
        return "me@example.com"


class FakeChrome:
    def __init__(self, cookies=None, cookie_error=None):
        self._cookies = list(cookies or [SID_COOKIE])
        self.cookie_error = cookie_error
        self.closed = False
        self.cookie_calls = 0

    def cookies(self):
        self.cookie_calls += 1
        if self.cookie_error:
            raise self.cookie_error
        return list(self._cookies)

    def is_running(self):
        return not self.closed

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, cookies):
        self._cookies = cookies
        self.closed = False

    def cookies(self):
        return list(self._cookies)

    def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self, context):
        self.context = context
        self.chromium = self
        self.options = None

    def launch_persistent_context(self, **kwargs):
        self.options = kwargs
        return self.context


class FakePlaywrightCM:
    def __init__(self, context):
        self.playwright = FakePlaywright(context)

    def __enter__(self):
        return self.playwright

    def __exit__(self, *exc):
        return False


class NormalChromeLoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = Path(self.tmp.name) / "browser-profile"
        self.profile.mkdir()
        (self.profile / "Local State").write_text("{}", encoding="utf-8")
        FakePhotosClient.instances = []
        FakePhotosClient.fail_times = 0

    def _login(self, fake_chrome, input_func=lambda prompt: "", read_cookies=None):
        prints = []
        logger = mock.Mock()
        launch = mock.patch.object(auth.NormalChrome, "launch", return_value=fake_chrome)
        find = mock.patch.object(auth, "find_chrome", return_value=Path("chrome"))
        client = mock.patch.object(auth, "PhotosClient", FakePhotosClient)
        cookies = mock.patch.object(
            auth, "read_cookies", return_value=[SID_COOKIE] if read_cookies is None else read_cookies
        )
        with launch as launch_mock, find, client, cookies as read_mock:
            result = auth.login(self.profile, delay=0, logger=logger, input_func=input_func, print_func=prints.append)
        return result, prints, logger, launch_mock, read_mock

    def test_normal_chrome_login_reads_live_cookies_and_verifies_saved_profile(self):
        fake = FakeChrome()
        result, prints, logger, launch_mock, read_mock = self._login(fake)
        self.assertEqual(result, LoginResult(email="me@example.com", method="normal-chrome-cdp"))
        self.assertTrue(fake.closed)
        self.assertEqual(fake.cookie_calls, 1)
        launch_mock.assert_called_once()
        self.assertEqual(launch_mock.call_args.kwargs["url"], auth.PHOTOS_URL)
        # One PhotosClient validated the live CDP cookies; another validated the saved profile.
        self.assertEqual(len(FakePhotosClient.instances), 2)
        self.assertEqual(FakePhotosClient.instances[0].cookies, [SID_COOKIE])
        read_mock.assert_called_once_with(self.profile, logger=logger)
        text = "\n".join(prints)
        self.assertIn("does not control that window", text)
        self.assertIn("Signed in as: me@example.com", text)
        self.assertNotIn("Playwright-controlled", text)

    def test_not_ready_message_retries_until_session_works(self):
        fake = FakeChrome()
        FakePhotosClient.fail_times = 1
        prompts = []
        result, prints, _, _, _ = self._login(fake, input_func=lambda prompt: prompts.append(prompt) or "")
        self.assertEqual(result.method, "normal-chrome-cdp")
        self.assertEqual(len(prompts), 2)
        self.assertTrue(any("not ready yet" in line for line in prints))

    def test_missing_chrome_falls_back_to_playwright(self):
        fallback = LoginResult(email="fallback@example.com", method="playwright-fallback")
        prints = []
        logger = mock.Mock()
        with (
            mock.patch.object(auth, "find_chrome", return_value=None),
            mock.patch.object(auth, "_login_playwright", return_value=fallback) as fallback_mock,
        ):
            result = auth.login(self.profile, delay=0, logger=logger, print_func=prints.append)
        self.assertEqual(result, fallback)
        fallback_mock.assert_called_once()
        self.assertTrue(logger.warning.called)
        self.assertIn("Falling back to the Playwright browser window", "\n".join(prints))

    def test_cdp_cookie_read_failure_closes_chrome_and_falls_back(self):
        fake = FakeChrome(cookie_error=ChromeCDPError("port closed"))
        fallback = LoginResult(email="fallback@example.com", method="playwright-fallback")
        prints = []
        with (
            mock.patch.object(auth, "find_chrome", return_value=Path("chrome")),
            mock.patch.object(auth.NormalChrome, "launch", return_value=fake),
            mock.patch.object(auth, "_login_playwright", return_value=fallback) as fallback_mock,
        ):
            result = auth.login(
                self.profile,
                delay=0,
                logger=mock.Mock(),
                input_func=lambda prompt: "",
                print_func=prints.append,
            )
        self.assertEqual(result, fallback)
        self.assertTrue(fake.closed)
        fallback_mock.assert_called_once()
        self.assertIn("could not read cookies", "\n".join(prints))

    def test_busy_profile_is_an_error_not_a_playwright_fallback(self):
        prints = []
        with (
            mock.patch.object(auth, "find_chrome", return_value=Path("chrome")),
            mock.patch.object(auth.NormalChrome, "launch", side_effect=ChromeProfileBusy("profile is busy")),
            mock.patch.object(auth, "_login_playwright") as fallback_mock,
        ):
            with self.assertRaises(AuthError) as ctx:
                auth.login(self.profile, delay=0, logger=mock.Mock(), print_func=prints.append)
        self.assertIn("profile is busy", str(ctx.exception))
        fallback_mock.assert_not_called()

    def test_cancel_closes_normal_chrome_without_fallback(self):
        fake = FakeChrome()

        def cancel(prompt):
            raise KeyboardInterrupt

        launch = mock.patch.object(auth.NormalChrome, "launch", return_value=fake)
        with (
            launch,
            mock.patch.object(auth, "find_chrome", return_value=Path("chrome")),
            mock.patch.object(auth, "_login_playwright") as fallback_mock,
        ):
            with self.assertRaises(AuthError):
                auth.login(self.profile, delay=0, logger=mock.Mock(), input_func=cancel, print_func=lambda text: None)
        self.assertTrue(fake.closed)
        fallback_mock.assert_not_called()


class ReadCookiesTests(unittest.TestCase):
    def _read(self, cookies):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "browser-profile"
            profile.mkdir()
            (profile / "Local State").write_text("{}", encoding="utf-8")
            context = FakeContext(cookies)
            cm = FakePlaywrightCM(context)
            with mock.patch.object(auth, "_import_playwright", return_value=lambda: cm):
                result = auth.read_cookies(profile)
            self.assertTrue(context.closed)
            options = cm.playwright.options
            self.assertTrue(options["headless"])
            self.assertEqual(Path(options["user_data_dir"]), profile)
            return result

    def test_read_cookies_uses_headless_profile(self):
        result = self._read([SID_COOKIE])
        self.assertEqual(result, [SID_COOKIE])

    def test_read_cookies_rejects_profile_without_google_sign_in_cookie(self):
        with self.assertRaises(AuthError) as ctx:
            self._read([{"name": "NID", "value": "x", "domain": ".google.com", "path": "/"}])
        self.assertIn("no saved Google sign-in cookies", str(ctx.exception))


COOKIES_TXT = (
    "# Netscape HTTP Cookie File\n"
    "#HttpOnly_.google.com\tTRUE\t/\tTRUE\t0\tSID\tsession-value\n"
    "#HttpOnly_.google.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tsecure-value\n"
    ".example.com\tTRUE\t/\tFALSE\t0\tOTHER\tignore-me\n"
)


class CookiesTxtImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.profile = self.root / "browser-profile"
        self.cookies_txt = self.root / "cookies.txt"
        self.cookies_txt.write_text(COOKIES_TXT, encoding="utf-8")
        FakePhotosClient.instances = []
        FakePhotosClient.fail_times = 0

    def test_parse_netscape_cookies_keeps_google_cookies_and_skips_comments(self):
        parsed = auth.parse_netscape_cookies(COOKIES_TXT)
        names = [cookie["name"] for cookie in parsed]
        self.assertEqual(names, ["SID", "__Secure-1PSID", "OTHER"])
        self.assertEqual(parsed[0]["domain"], ".google.com")
        self.assertEqual(parsed[0]["path"], "/")
        self.assertEqual(parsed[0]["value"], "session-value")

    def test_login_with_cookies_file_saves_session_and_reads_it_without_browser(self):
        prints = []
        with (
            mock.patch.object(auth, "PhotosClient", FakePhotosClient),
            mock.patch.object(auth, "_import_playwright", side_effect=AssertionError("no browser launch")),
        ):
            result = auth.login(
                self.profile, delay=0, logger=mock.Mock(), print_func=prints.append, cookies_file=self.cookies_txt
            )
            cookies = auth.read_cookies(self.profile)
        self.assertEqual(result, LoginResult(email="me@example.com", method="cookies-txt-import"))
        self.assertEqual([cookie["name"] for cookie in cookies], ["SID", "__Secure-1PSID", "OTHER"])
        self.assertTrue(auth.saved_cookies_file(self.profile).is_file())
        self.assertIn("Signed in as: me@example.com", "\n".join(prints))

    def test_login_with_cookies_file_rejects_file_without_google_sign_in(self):
        self.cookies_txt.write_text(
            "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\tOTHER\tx\n", encoding="utf-8"
        )
        with mock.patch.object(auth, "PhotosClient", FakePhotosClient):
            with self.assertRaises(AuthError) as ctx:
                auth.login(self.profile, delay=0, logger=mock.Mock(), cookies_file=self.cookies_txt)
        self.assertIn("no Google sign-in cookies", str(ctx.exception))
        self.assertFalse(auth.saved_cookies_file(self.profile).is_file())

    def test_login_with_missing_cookies_file_raises_auth_error(self):
        with self.assertRaises(AuthError) as ctx:
            auth.login(self.profile, delay=0, logger=mock.Mock(), cookies_file=self.root / "missing.txt")
        self.assertIn("Could not read the cookies file", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
