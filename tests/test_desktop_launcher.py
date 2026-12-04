"""The desktop handoff must be discoverable, honest, and never start anything
that is not there.

`tokensafe desktop` is the only glue between the CLI and the Tauri shell: if it
guesses a wrong path, the user gets a silent no-op; if it invents an app that is
not installed, they get a mystery window. These tests pin the lookup order and
the refusal path.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe import desktop  # noqa: E402


class DesktopLookupTest(unittest.TestCase):
    def test_explicit_path_is_preferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "TokenSafe.app")
            os.makedirs(fake)
            with mock.patch.dict(os.environ, {desktop.APP_ENV: fake}):
                self.assertEqual(desktop.find(), fake)

    def test_missing_app_is_not_invented(self):
        with mock.patch("tokensafe.desktop.candidates", return_value=[]):
            self.assertEqual(desktop.find(), "")

    def test_launch_refuses_without_the_app(self):
        with mock.patch("tokensafe.desktop.find", return_value=""):
            started, message = desktop.launch()
        self.assertFalse(started)
        self.assertIn("not installed", message)
        self.assertIn(desktop.RELEASES_URL, message)

    def test_launch_reports_a_vanished_path(self):
        missing = os.path.join(tempfile.gettempdir(), "tokensafe-does-not-exist", "TokenSafe.app")
        started, message = desktop.launch(missing)
        self.assertFalse(started)
        self.assertIn("does not exist", message)

class DesktopCommandTest(unittest.TestCase):
    def test_where_prints_not_installed_when_absent(self):
        import contextlib
        import io

        from tokensafe.cli import main

        buffer = io.StringIO()
        with mock.patch("tokensafe.desktop.find", return_value=""):
            with contextlib.redirect_stdout(buffer):
                main(["desktop", "--where"])
        self.assertIn("not installed", buffer.getvalue())

    def test_where_prints_the_path_when_present(self):
        import contextlib
        import io

        from tokensafe.cli import main

        buffer = io.StringIO()
        with mock.patch("tokensafe.desktop.find", return_value="/Applications/TokenSafe.app"):
            with contextlib.redirect_stdout(buffer):
                main(["desktop", "--where"])
        self.assertIn("/Applications/TokenSafe.app", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
