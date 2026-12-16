"""The help screen, `--help` and the dispatcher must not drift apart.

`tokensafe help` used to be a hand-maintained list inside `tokensafe/cli.py`: commands
shipped without it (`search`, `index`, `mistakes`, `burn`), the unknown-command
message advertised `digest` (which never existed), and almost no command
honoured `--help`. The registry in `tokensafe/command_registry.py` is now the
only owner of that data; these tests pin both halves of the contract.
"""

import ast
import contextlib
import io
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tokensafe import command_registry  # noqa: E402
from tokensafe.cli import main  # noqa: E402

CLI_PATH = PROJECT_ROOT / "tokensafe" / "cli.py"


def _dispatch_names():
    """Command names dispatched by main() (via COMMAND_HANDLERS plus inline fast paths)."""
    from tokensafe.commands import COMMAND_HANDLERS

    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    names = {k for k in COMMAND_HANDLERS if not k.startswith("-")}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        if not (isinstance(node.left, ast.Name) and node.left.id == "command"):
            continue
        for comparator in node.comparators:
            values = comparator.elts if isinstance(comparator, (ast.Tuple, ast.List)) else [comparator]
            for value in values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    if not value.value.startswith("-"):
                        names.add(value.value)
    return names


def _run(argv):
    buf = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, buf.getvalue()


class RegistryParityTest(unittest.TestCase):
    def test_every_dispatched_name_is_in_the_registry(self):
        missing = sorted(name for name in _dispatch_names() if command_registry.lookup(name) is None)
        self.assertEqual(missing, [], f"dispatcher accepts names the help never mentions: {missing}")

    def test_every_registry_name_is_dispatched(self):
        dispatched = _dispatch_names()
        dead = sorted(name for name in command_registry._BY_NAME if name not in dispatched)
        self.assertEqual(dead, [], f"help advertises commands the dispatcher does not handle: {dead}")

    def test_no_alias_is_shared(self):
        seen = {}
        for command in command_registry.COMMANDS:
            for name in command.all_names:
                self.assertNotIn(name, seen, f"alias {name!r} claimed twice")
                seen[name] = command.name

    def test_help_lines_fit_a_terminal(self):
        text = command_registry.render_help("v0.0.0")
        too_wide = [line for line in text.splitlines() if len(line) > 110]
        self.assertEqual(too_wide, [])

    def test_every_command_has_a_summary(self):
        for command in command_registry.COMMANDS:
            with self.subTest(command=command.name):
                self.assertTrue(command.summary.strip())
                self.assertIn(command.group, {title for title, _ in command_registry.GROUPS})


class CommandHelpTest(unittest.TestCase):
    def test_help_renders_groups_and_the_full_surface(self):
        code, out = _run(["help"])
        self.assertEqual(code, 0)
        self.assertIn("TokenSafe CLI — usage: tokensafe <command>", out)
        for group, _description in command_registry.GROUPS:
            self.assertIn(group, out)
        self.assertIn("tokensafe search", out)
        self.assertIn("tokensafe index", out)
        self.assertIn("tokensafe mistakes", out)
        self.assertIn("tokensafe burn", out)

    def test_help_with_a_command_prints_only_that_command(self):
        code, out = _run(["help", "dict"])
        self.assertEqual(code, 0)
        self.assertIn("tokensafe dict —", out)
        self.assertIn("Aliases: i18n", out)
        self.assertNotIn("tokensafe install", out)

    def test_help_with_a_command_accepts_aliases(self):
        code, out = _run(["help", "fold"])
        self.assertEqual(code, 0)
        self.assertIn("tokensafe compact —", out)

    def test_every_command_honours_dash_dash_help(self):
        """`mcp --help` used to start a stdio server, `agent --help` spent a
        model call, and `reset --help` asked to delete the metrics database."""
        for command in command_registry.COMMANDS:
            with self.subTest(command=command.name):
                code, out = _run([command.name, "--help"])
                self.assertEqual(code, 0, out)
                self.assertIn(command.name, out)
                self.assertTrue("Usage:" in out or command.name in out)

    def test_unknown_command_suggests_the_nearest_name(self):
        code, out = _run(["stat"])
        self.assertEqual(code, 1)
        self.assertIn("Unknown command: stat", out)
        self.assertIn("tokensafe stats", out)

    def test_unknown_command_stops_advertising_digest(self):
        code, out = _run(["definitely-not-a-command"])
        self.assertEqual(code, 1)
        self.assertNotIn("digest", out)
        self.assertIn("tokensafe help", out)


class ResetSafetyTest(unittest.TestCase):
    def test_reset_refuses_in_a_non_interactive_shell(self):
        stdin = io.StringIO("")
        original = sys.stdin
        sys.stdin = stdin
        try:
            code, out = _run(["reset"])
        finally:
            sys.stdin = original
        self.assertEqual(code, 2)
        self.assertIn("--yes", out)


if __name__ == "__main__":
    unittest.main()
