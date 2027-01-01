"""The runtime dependency set is written in four places; keep them identical.

`pyproject.toml` is canonical: it is what `pip install tokensafe` resolves.
The same set is repeated for requirements.txt (Windows bootstrap),
bin/python-runtime.json (the npm launcher's pinned runtime) and the
OPTIONAL_DEPS fallback in bin/tokensafe.js.

They drifted once. Pillow kept its ``python_version >= "3.11"`` marker in three
of the four lists but not in the manifest, and the launcher installs that
manifest list in a single `pip install`, so on a system Python 3.10 the batch
failed and the tree-sitter grammars listed after it were skipped too. This test
is the thing that fails next time instead of a user's install.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import ast
import json
import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = PROJECT_ROOT / "pyproject.toml"
REQUIREMENTS_PATH = PROJECT_ROOT / "requirements.txt"
MANIFEST_PATH = PROJECT_ROOT / "bin" / "python-runtime.json"
LAUNCHER_PATH = PROJECT_ROOT / "bin" / "tokensafe.js"

# Installed unconditionally, so the launcher keeps it out of the optional list.
REQUIRED_NAMES = {"cryptography"}


def _package_name(spec):
    return re.split(r"[\[<>=!~; ]", spec.strip(), maxsplit=1)[0].lower()


def _is_required(spec):
    return _package_name(spec) in REQUIRED_NAMES


def _pyproject_dependencies():
    """The [project] dependencies array, with markers and escapes resolved."""
    source = PYPROJECT_PATH.read_text(encoding="utf-8")
    match = re.search(r"^dependencies\s*=\s*\[(.*?)^\]", source, re.S | re.M)
    if not match:
        raise AssertionError("pyproject.toml has no [project].dependencies array")
    return list(ast.literal_eval("[" + match.group(1) + "]"))


def _requirements_dependencies():
    lines = REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def _manifest_optional_deps():
    return list(json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["optional_deps"])


def _launcher_fallback_deps():
    source = LAUNCHER_PATH.read_text(encoding="utf-8")
    match = re.search(r"const OPTIONAL_DEPS = \[(.*?)\n\];", source, re.S)
    if not match:
        raise AssertionError("bin/tokensafe.js has no OPTIONAL_DEPS array")
    return re.findall(r"'([^']*)'", match.group(1))


class RuntimeDependencySyncTest(unittest.TestCase):
    def assertSameDeps(self, expected, actual, where):
        problems = []
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        if missing:
            problems.append("missing in %s: %s" % (where, missing))
        if extra:
            problems.append("only in %s: %s" % (where, extra))
        if len(actual) != len(set(actual)):
            duplicates = sorted({spec for spec in actual if actual.count(spec) > 1})
            problems.append("duplicated in %s: %s" % (where, duplicates))
        if problems:
            self.fail(
                "runtime dependency lists disagree; edit %s and re-sync the copies\n  %s"
                % (PYPROJECT_PATH.name, "\n  ".join(problems))
            )

    def test_requirements_match_pyproject(self):
        self.assertSameDeps(
            _pyproject_dependencies(), _requirements_dependencies(), "requirements.txt"
        )

    def test_manifest_matches_pyproject(self):
        expected = [spec for spec in _pyproject_dependencies() if not _is_required(spec)]
        self.assertSameDeps(expected, _manifest_optional_deps(), "bin/python-runtime.json")

    def test_launcher_fallback_matches_manifest(self):
        self.assertSameDeps(_manifest_optional_deps(), _launcher_fallback_deps(), "bin/tokensafe.js")

    def test_markers_survive_in_every_copy(self):
        """A spec with a marker must carry it everywhere it appears."""
        for spec in _pyproject_dependencies():
            if ";" not in spec:
                continue
            for where, deps in (
                ("requirements.txt", _requirements_dependencies()),
                ("bin/python-runtime.json", _manifest_optional_deps()),
                ("bin/tokensafe.js", _launcher_fallback_deps()),
            ):
                if _is_required(spec):
                    continue
                self.assertIn(
                    spec,
                    deps,
                    "%r lost its environment marker in %s — pip would install it on "
                    "interpreters it does not support" % (spec, where),
                )


if __name__ == "__main__":
    unittest.main()
