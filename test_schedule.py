"""The scheduler's due-time gate, on a simulated clock. Offline: no browser, no network.

Run:  .venv/bin/python -m unittest test_schedule
"""

import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import refresh_lab

START = datetime(2030, 1, 1, tzinfo=timezone.utc)
HOUR, TICK, SECOND = timedelta(hours=1), timedelta(minutes=15), timedelta(seconds=1)


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.now = START
        self.attempts = []  # simulated times at which real refresh work started
        self.fails = False

        def run_once(cfg, args):
            self.attempts.append(self.now)
            if self.fails:
                raise refresh_lab.Failure("Session expired. Run:  ./labrefresh --login")
            return "https://dbc-example.cloud.databricks.com", "synthetic-key"

        fakes = {
            "STAMP_PATH": folder / ".last-refresh",
            "ATTEMPT_PATH": folder / ".last-attempt",
            "utcnow": lambda: self.now,
            "run_once": run_once,
            "require_playwright": mock.Mock(),
            "load_config": mock.Mock(return_value={"model": "m", "lesson_url": ""}),
            "require_session": mock.Mock(),
            "clear_debug": mock.Mock(),
            "verify": mock.Mock(return_value=True),
            "patch_settings": mock.Mock(),
            "cmd_check": mock.Mock(return_value=0),
            "notify": mock.Mock(),
            "log": mock.Mock(),
        }
        for name, value in fakes.items():
            patcher = mock.patch.object(refresh_lab, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, *argv):
        with mock.patch("sys.argv", ["refresh_lab.py", *argv]), contextlib.redirect_stderr(io.StringIO()):
            return refresh_lab.main()

    def tick(self):
        return self.run_cli("--if-older-than", "3")

    def day_of_ticks(self):
        for _ in range(96):
            self.tick()
            self.now += TICK
        return [(at - START) / HOUR for at in self.attempts]

    def test_just_before_due_touches_nothing(self):
        self.tick()
        for mocked in (refresh_lab.require_playwright, refresh_lab.load_config):
            mocked.reset_mock()
        self.now = START + 3 * HOUR - SECOND
        self.assertEqual(self.tick(), 0)
        self.assertEqual(len(self.attempts), 1)
        refresh_lab.require_playwright.assert_not_called()
        refresh_lab.load_config.assert_not_called()

    def test_runs_when_due(self):
        self.tick()
        self.now = START + 3 * HOUR
        self.tick()
        self.assertEqual(self.attempts, [START, START + 3 * HOUR])

    def test_failure_waits_three_hours_not_fifteen_minutes(self):
        self.fails = True
        self.assertEqual(self.tick(), 1)
        for later in (TICK, 3 * HOUR - SECOND):
            self.now = START + later
            self.assertEqual(self.tick(), 0)
        self.assertEqual(len(self.attempts), 1)
        self.now = START + 3 * HOUR
        self.tick()
        self.assertEqual(len(self.attempts), 2)

    def test_a_day_of_success(self):
        self.assertEqual(self.day_of_ticks(), [0, 3, 6, 9, 12, 15, 18, 21])

    def test_a_day_of_failure(self):
        self.fails = True
        self.assertEqual(self.day_of_ticks(), [0, 3, 6, 9, 12, 15, 18, 21])
        self.assertEqual(refresh_lab.notify.call_count, 8)

    def test_broken_config_is_not_retried_every_check(self):
        refresh_lab.load_config.side_effect = refresh_lab.Failure("bad config")
        for _ in range(12):
            self.tick()
            self.now += TICK
        self.assertEqual(refresh_lab.load_config.call_count, 1)

    def test_a_manual_run_restarts_the_three_hours(self):
        self.tick()
        self.now = START + 2 * HOUR
        self.run_cli()  # a run by hand
        self.now = START + 3 * HOUR
        self.tick()
        self.assertEqual(len(self.attempts), 2)

    def test_manual_runs_ignore_both_times(self):
        self.fails = True
        self.run_cli()
        self.run_cli()
        self.assertEqual(len(self.attempts), 2)

    def test_check_and_dry_run_record_nothing(self):
        self.run_cli("--check")
        self.run_cli("--dry-run")
        self.assertFalse(refresh_lab.ATTEMPT_PATH.exists())
        self.assertFalse(refresh_lab.STAMP_PATH.exists())

    def test_times_far_in_the_future_do_not_block_forever(self):
        self.now = START + 48 * HOUR
        self.tick()
        self.now = START
        self.tick()
        self.assertEqual(len(self.attempts), 2)

    def test_no_work_when_the_attempt_cannot_be_recorded(self):
        with mock.patch.object(refresh_lab, "write_stamp", side_effect=OSError("read-only")):
            self.assertEqual(self.tick(), 1)
        self.assertEqual(self.attempts, [])


if __name__ == "__main__":
    unittest.main()
