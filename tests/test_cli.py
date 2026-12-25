import argparse
import io
import logging
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from gphotos_backup import cli
from gphotos_backup.api import AuthError
from gphotos_backup.auth import LoginResult
from gphotos_backup.db import Database
from gphotos_backup.sync import InstanceLock, STATE_DIR_NAME


def close_log_handlers():
    """Close CLI log files so TemporaryDirectory cleanup works on Windows."""
    logger = logging.getLogger("gphotos_backup")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


class CliWatchTests(unittest.TestCase):
    def test_watch_stops_after_three_auth_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pointer = root / "target_pointer"
            target = root / "backup"
            target.mkdir()
            args = argparse.Namespace(
                target=str(target),
                verbose=False,
                interval=5,
                full_every_hours=24,
                sidecars=False,
                delay=0.1,
                workers=1,
                recent_pages=1,
            )
            out = io.StringIO()
            err = io.StringIO()
            with (
                mock.patch.object(cli, "TARGET_POINTER", pointer),
                mock.patch.object(cli, "make_api", side_effect=AuthError("session expired")) as make_api,
                mock.patch.object(cli.time, "sleep", return_value=None) as sleeper,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli.cmd_watch(args)
            self.assertEqual(code, 2)
            self.assertEqual(make_api.call_count, 3)
            self.assertGreaterEqual(sleeper.call_count, 2)
            self.assertIn("sign-in failed (3/3)", err.getvalue())
            self.assertIn("Watcher stopped", err.getvalue())
            # The lock is released on exit, so the next login/sync/watch can start.
            from gphotos_backup.sync import InstanceLock

            lock = InstanceLock(target / cli.STATE_DIR_NAME / "sync.lock")
            self.assertTrue(lock.acquire())
            lock.release()
            close_log_handlers()


class CliCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(close_log_handlers)  # LIFO: close log files before deleting the temp folder
        self.root = Path(self.tmp.name)
        self.target = self.root / "backup"
        self.target.mkdir()
        self.pointer = self.root / "target_pointer"

    def test_parser_accepts_doctor_relink_and_low_space_option(self):
        parser = cli.build_parser()
        doctor_args = parser.parse_args(["doctor", "--target", "x", "--delay", "0"])
        self.assertEqual(doctor_args.func, cli.cmd_doctor)
        self.assertEqual(doctor_args.delay, 0)
        sync_args = parser.parse_args(["sync-once", "--target", "x"])
        self.assertEqual(sync_args.low_space_gb, cli.DEFAULT_LOW_SPACE_GB)
        self.assertEqual(parser.parse_args(["sync-once", "--target", "x", "--low-space-gb", "0"]).low_space_gb, 0)
        watch_args = parser.parse_args(["watch", "--target", "x", "--low-space-gb", "7.5"])
        self.assertEqual(watch_args.low_space_gb, 7.5)
        relink_args = parser.parse_args(["relink", "--target", "x", "--low-space-gb", "3"])
        self.assertEqual(relink_args.func, cli.cmd_relink)
        self.assertEqual(relink_args.low_space_gb, 3)

    def test_login_stores_email_and_route_and_releases_lock(self):
        args = argparse.Namespace(target=str(self.target), delay=0, verbose=False)
        out = io.StringIO()
        with (
            mock.patch.object(cli, "TARGET_POINTER", self.pointer),
            mock.patch.object(
                cli.auth, "login", return_value=LoginResult("me@example.com", "normal-chrome-cdp")
            ) as login,
            redirect_stdout(out),
        ):
            code = cli.cmd_login(args)
        self.assertEqual(code, 0)
        self.assertIn("Login saved", out.getvalue())
        self.assertEqual(login.call_args.kwargs["delay"], 0)
        with Database(self.target / STATE_DIR_NAME / "index.sqlite3") as db:
            self.assertEqual(db.get_meta("account_email"), "me@example.com")
            self.assertEqual(db.get_meta("login_method"), "normal-chrome-cdp")
        lock = InstanceLock(self.target / STATE_DIR_NAME / "sync.lock")
        self.assertTrue(lock.acquire())
        lock.release()

    def test_watch_normal_pass_reaches_sleep_without_error(self):
        args = argparse.Namespace(
            target=str(self.target),
            verbose=False,
            interval=5,
            full_every_hours=24,
            sidecars=False,
            delay=0,
            workers=1,
            recent_pages=1,
            low_space_gb=2.0,
        )
        out = io.StringIO()
        err = io.StringIO()
        fake_engine = mock.Mock()
        fake_engine.run.return_value = cli.PassResult(downloaded=0, total_media=0, albums=0)
        with (
            mock.patch.object(cli, "TARGET_POINTER", self.pointer),
            mock.patch.object(cli, "make_api", return_value=object()),
            mock.patch.object(cli, "make_ui_fetcher", return_value=None),
            mock.patch.object(cli, "SyncEngine", return_value=fake_engine) as engine_cls,
            mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.cmd_watch(args)
        self.assertEqual(code, 130)
        self.assertEqual(fake_engine.run.call_count, 1)
        self.assertTrue(fake_engine.run.call_args.kwargs["full"])
        self.assertEqual(engine_cls.call_args.kwargs["low_space_gb"], 2.0)
        self.assertIn("Full pass finished", out.getvalue())
        self.assertIn("Watcher stopped by user", out.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_login_with_cookies_option_passes_file_to_auth(self):
        parser = cli.build_parser()
        parsed = parser.parse_args(["login", "--target", "x", "--cookies", "cookies.txt"])
        self.assertEqual(parsed.cookies, "cookies.txt")
        args = argparse.Namespace(target=str(self.target), delay=0, verbose=False, cookies="cookies.txt")
        out = io.StringIO()
        with (
            mock.patch.object(cli, "TARGET_POINTER", self.pointer),
            mock.patch.object(
                cli.auth, "login", return_value=LoginResult("me@example.com", "cookies-txt-import")
            ) as login,
            redirect_stdout(out),
        ):
            code = cli.cmd_login(args)
        self.assertEqual(code, 0)
        self.assertEqual(login.call_args.kwargs["cookies_file"], "cookies.txt")
        with Database(self.target / STATE_DIR_NAME / "index.sqlite3") as db:
            self.assertEqual(db.get_meta("login_method"), "cookies-txt-import")
        lock = InstanceLock(self.target / STATE_DIR_NAME / "sync.lock")
        self.assertTrue(lock.acquire())
        lock.release()

    def test_login_refuses_while_watcher_lock_is_held(self):
        args = argparse.Namespace(target=str(self.target), delay=0, verbose=False)
        lock = InstanceLock(self.target / STATE_DIR_NAME / "sync.lock")
        self.assertTrue(lock.acquire())
        err = io.StringIO()
        try:
            with (
                mock.patch.object(cli, "TARGET_POINTER", self.pointer),
                mock.patch.object(cli.auth, "login") as login,
                redirect_stderr(err),
            ):
                code = cli.cmd_login(args)
        finally:
            lock.release()
        self.assertEqual(code, 3)
        login.assert_not_called()
        self.assertIn("Stop the watcher", err.getvalue())

    def test_relink_needs_an_index_and_calls_engine(self):
        args = argparse.Namespace(target=str(self.target), low_space_gb=2.0, verbose=False)
        err = io.StringIO()
        with mock.patch.object(cli, "TARGET_POINTER", self.pointer), redirect_stderr(err):
            code = cli.cmd_relink(args)
        self.assertEqual(code, 1)
        self.assertIn("No index yet", err.getvalue())
        lock = InstanceLock(self.target / STATE_DIR_NAME / "sync.lock")
        self.assertTrue(lock.acquire())
        lock.release()

    def test_relink_with_empty_index_succeeds_without_network(self):
        with Database(self.target / STATE_DIR_NAME / "index.sqlite3"):
            pass
        args = argparse.Namespace(target=str(self.target), low_space_gb=2.0, verbose=False)
        out = io.StringIO()
        with (
            mock.patch.object(cli, "TARGET_POINTER", self.pointer),
            mock.patch.object(cli, "make_api", side_effect=AssertionError("relink must not use the API")) as make_api,
            redirect_stdout(out),
        ):
            code = cli.cmd_relink(args)
        self.assertEqual(code, 0)
        make_api.assert_not_called()
        text = out.getvalue()
        self.assertIn("Relink album entries: 0 link(s) created", text)
        self.assertIn("Album entries now: hard links 0 | symlinks 0 | copies 0", text)
        lock = InstanceLock(self.target / STATE_DIR_NAME / "sync.lock")
        self.assertTrue(lock.acquire())
        lock.release()

    def test_doctor_command_passes_target_and_returns_its_exit_code(self):
        args = argparse.Namespace(target=str(self.target), delay=0.5)
        out = io.StringIO()
        with (
            mock.patch.object(cli, "TARGET_POINTER", self.pointer),
            mock.patch.object(cli.doctor_module, "run_doctor", return_value=1) as run,
            redirect_stdout(out),
        ):
            code = cli.cmd_doctor(args)
        self.assertEqual(code, 1)
        self.assertEqual(run.call_args.args[0], self.target.resolve())
        self.assertEqual(run.call_args.kwargs["delay"], 0.5)
        self.assertIn("Backup folder:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
