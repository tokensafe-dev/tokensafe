"""A running panel must be discoverable and stoppable by a desktop shell.

`tokensafe panel` used to only print its URL. A shell could not reuse an
already-running panel, could not stop it, and a leftover record looked exactly
like a live one (pids get reused). The state file plus the unauthenticated
`/healthz` probe are the contract; these tests pin it.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import panel  # noqa: E402


def _spawn(state_file):
    """Run the real CLI path, so the flags a desktop shell passes are covered."""
    env = dict(os.environ)
    env["PYTHONPATH"] = PROJECT_ROOT
    env["TOKENSAFE_PANEL_STATE"] = state_file
    code = (
        "import sys; sys.argv=['tokensafe','panel','--no-open','--port','0','--print-port'];"
        "from tokensafe.cli import main; main()"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code], cwd=PROJECT_ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )


def _wait_for(predicate, timeout=45.0):
    # 45 s, not 20: the panel is a real subprocess importing tokensafe.cli, and
    # on a box shared with another session's suite it once missed the 20 s
    # budget and aborted a release mid-bump. A healthy spawn still answers in
    # well under a second, so the larger budget costs nothing.
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class StatePathTest(unittest.TestCase):
    def test_explicit_path_wins(self):
        self.assertEqual(panel.state_path("/tmp/ts/panel.json"), "/tmp/ts/panel.json")

    def test_environment_path_is_used(self):
        previous = os.environ.get("TOKENSAFE_PANEL_STATE")
        try:
            os.environ["TOKENSAFE_PANEL_STATE"] = "/tmp/ts-env/panel.json"
            self.assertEqual(panel.state_path(), "/tmp/ts-env/panel.json")
        finally:
            if previous is None:
                os.environ.pop("TOKENSAFE_PANEL_STATE", None)
            else:
                os.environ["TOKENSAFE_PANEL_STATE"] = previous

    def test_default_lives_in_the_tokensafe_home(self):
        self.assertTrue(panel.state_path().endswith(os.path.join("data", "panel.json")))


class LivePanelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts-panel-state-")
        self.state = os.path.join(self.tmp, "panel.json")
        self.proc = _spawn(self.state)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass

    def test_panel_advertises_itself_and_stops_on_request(self):
        self.assertTrue(_wait_for(lambda: os.path.exists(self.state)),
                        "the panel never wrote its state file")
        # The state file appears before the HTTP listener answers, and the probe
        # budget is 0.4 s: under a loaded full suite the first check raced the
        # bind and failed three releases in a row.
        self.assertTrue(_wait_for(lambda: panel.status(self.state).get("running")),
                        "the panel never answered /healthz")
        record = panel.read_state(self.state)
        self.assertEqual(record["kind"], "tokensafe-panel")
        self.assertEqual(record["pid"], self.proc.pid)
        self.assertEqual(record["port"], int(record["url"].rstrip("/").rsplit(":", 1)[1]))

        status = panel.status(self.state)
        self.assertTrue(status["running"])
        self.assertEqual(status["url"], record["url"])

        # A reused pid must not make a dead panel look alive.
        tampered = dict(record, pid=record["pid"] + 1)
        with open(self.state, "w", encoding="utf-8") as handle:
            json.dump(tampered, handle)
        self.assertEqual(panel.live_state(self.state), {})
        with open(self.state, "w", encoding="utf-8") as handle:
            json.dump(record, handle)

        stopped, message = panel.stop(self.state)
        self.assertTrue(stopped, message)
        self.assertEqual(self.proc.wait(timeout=10), 0)
        self.assertFalse(os.path.exists(self.state), "stop left a stale record behind")


class StaleStateTest(unittest.TestCase):
    def test_dead_url_is_not_reported_as_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "panel.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"schema": 1, "kind": "tokensafe-panel", "pid": 1,
                           "port": 9, "url": "http://127.0.0.1:9/"}, handle)
            self.assertFalse(panel.status(path)["running"])
            stopped, message = panel.stop(path)
            self.assertFalse(stopped)
            self.assertIn("no panel", message)
            self.assertFalse(os.path.exists(path), "a dead record must not survive")

    def test_clear_state_never_removes_another_process_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "panel.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"schema": 1, "kind": "tokensafe-panel",
                           "pid": os.getpid() + 1, "url": "http://127.0.0.1:9/"}, handle)
            panel.clear_state(path)
            self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
