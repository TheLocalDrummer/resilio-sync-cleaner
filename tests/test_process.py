"""Stopping and starting Resilio, against a simulated process: quits promptly, quits late, never quits, dies on start."""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_scan import rc  # noqa: E402


class Clock:
    """Stands in for time.time and time.sleep, so waiting takes no real time."""

    def __init__(self):
        self.now = 1_000_000.0
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class FakeResilio(rc.Resilio):
    """A Resilio whose process list is scripted: running until `quits_after` seconds have passed since the request."""

    def __init__(self, clock, running=True, uptime=3600, quits_after=2):
        super().__init__()
        self.clock, self.running, self.up, self.quits_after = clock, running, uptime, quits_after
        self.asked_at = None

    def ask(self):
        if self.asked_at is None:
            self.asked_at = self.clock.now

    def pids(self):
        if self.running and self.asked_at is not None and self.quits_after is not None \
                and self.clock.now - self.asked_at >= self.quits_after:
            self.running = False
        return [4242] if self.running else []

    def uptime(self, pid):
        return self.up


class ProcessTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.out = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(mock.patch.object(rc.time, "time", self.clock.time))
        self.stack.enter_context(mock.patch.object(rc.time, "sleep", self.clock.sleep))
        self.stack.enter_context(contextlib.redirect_stdout(self.out))
        self.addCleanup(self.stack.close)

    def commands(self, r, replies=None):
        """Patch run_cmd: record every command, treat a quit request as received, answer from `replies`."""
        calls = []

        def run_cmd(cmd, timeout=None):
            calls.append(cmd)
            if cmd[0] in ("osascript", "systemctl") and "is-active" not in cmd or cmd[0] == "taskkill":
                r.ask()
            for key, reply in (replies or {}).items():
                if key in " ".join(cmd):
                    return reply
            return 0, "", ""

        self.stack.enter_context(mock.patch.object(rc, "run_cmd", run_cmd))
        return calls

    def test_nothing_to_stop(self):
        r = FakeResilio(self.clock, running=False)
        self.commands(r)
        self.assertFalse(r.stop())

    def test_mac_quit_request_and_how_to_start_it_again(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Darwin"))
        r = FakeResilio(self.clock)
        calls = self.commands(r, {"comm=": (0, "/Applications/Resilio Sync.app/Contents/MacOS/Resilio Sync", "")})
        self.assertTrue(r.stop())
        self.assertIn(["osascript", "-e", 'tell application "Resilio Sync" to quit'], calls)
        self.assertEqual(r.restart, ["open", "/Applications/Resilio Sync.app"])
        self.assertIsNotNone(r.stop_requested)

    def test_waits_for_a_freshly_started_resilio_before_asking(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Darwin"))
        r = FakeResilio(self.clock, uptime=20)
        self.commands(r)
        self.assertTrue(r.stop())
        self.assertEqual(self.clock.slept[0], rc.MIN_UPTIME - 20)
        self.assertIn("so it finishes loading", self.out.getvalue())

    def test_gives_up_when_resilio_never_quits_and_never_forces_it(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Darwin"))
        r = FakeResilio(self.clock, quits_after=None)
        calls = self.commands(r)
        with self.assertRaises(rc.Abort) as ctx:
            r.stop(wait=30)
        self.assertIn("did not quit", str(ctx.exception))
        self.assertFalse(any("kill" in " ".join(c).lower() and "-9" in c for c in calls))
        self.assertFalse(any("/F" in c for c in calls))

    def test_mac_falls_back_to_a_plain_termination_request_when_the_quit_request_fails(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Darwin"))
        r = FakeResilio(self.clock)
        self.commands(r, {"osascript": (1, "", "not allowed to send Apple events")})
        with mock.patch.object(rc.os, "kill") as kill:
            self.assertTrue(r.stop())
        kill.assert_called_once_with(4242, rc.signal.SIGTERM)

    def test_windows_shuts_resilio_down_the_way_sign_out_does(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Windows"))
        r = FakeResilio(self.clock)
        calls = self.commands(r, {"Get-Process": (0, r"C:\Sync\Resilio Sync.exe", "")})

        def end_session(pids):
            r.ask()
            return 3

        with mock.patch.object(rc, "windows_end_session", end_session):
            self.assertTrue(r.stop())
        self.assertEqual(r.restart, [r"C:\Sync\Resilio Sync.exe", "/MINIMIZED"])
        self.assertFalse(any(c[0] == "taskkill" for c in calls))
        self.assertNotIn("Please exit Resilio Sync yourself", self.out.getvalue())

    def test_windows_asks_the_person_when_it_cannot_reach_resilio(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Windows"))
        r = FakeResilio(self.clock, quits_after=120)   # the person exits it two minutes later
        calls = self.commands(r)
        with mock.patch.object(rc, "windows_end_session", lambda pids: 0):   # another session: no windows reached
            self.assertTrue(r.stop())
        self.assertIn("Please exit Resilio Sync yourself", self.out.getvalue())
        self.assertIn(["taskkill", "/IM", "Resilio Sync.exe"], calls)        # a polite request only, no /F

    def test_start_reports_a_resilio_that_does_not_stay_up(self):
        r = FakeResilio(self.clock, running=False)
        self.assertFalse(r.start())                                # it never learned how to start it
        self.assertIn("Please start it yourself", self.out.getvalue())
        r.restart = ["open", "-a", "Resilio Sync"]

        def launch(cmd, **kw):
            r.running, r.asked_at = True, None

        with mock.patch.object(rc.subprocess, "Popen", launch):
            self.assertTrue(r.start())                             # appears and is still there 30 s later
            r.running = False

            def launch_and_die(cmd, **kw):
                r.running, r.asked_at, r.quits_after = True, self.clock.now, 10

            with mock.patch.object(rc.subprocess, "Popen", launch_and_die):
                self.assertFalse(r.start())
        self.assertIn("exited within 30 s", self.out.getvalue())

    def test_stop_waits_for_a_quiet_index_when_it_knows_the_storage_folder(self):
        self.stack.enter_context(mock.patch.object(rc, "SYS", "Darwin"))
        r = FakeResilio(self.clock)
        r.storage = "/some/storage"
        self.commands(r)
        with mock.patch.object(rc, "wait_until_idle", return_value=True) as idle:
            self.assertTrue(r.stop())
        idle.assert_called_once_with("/some/storage")
        self.assertTrue(r.was_idle)


if __name__ == "__main__":
    unittest.main()
