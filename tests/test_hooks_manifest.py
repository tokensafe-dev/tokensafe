"""Manifest and hook-output contracts for Antigravity.

Two failures on 2026-12-13 made this file worth writing:

1. ``~/.gemini/config/hooks.json`` (a foreign plugin) used ``{"hooks": [...]}``
   for a flat event, the host rejected the *whole file* and TokenSafe's own
   hooks never ran: ``hooks.go:375 invalid hook "iai-pme": PreInvocation[0]:
   command hook must specify 'command'``.
2. Every ``PreInvocation`` result carried ``systemMessage.metadata`` as a
   non-empty ``map<string,string>``. Antigravity 2.40.0 walks map values as
   proto messages (``utils.scrubMessage`` -> ``mapReflect.Range`` ->
   ``protoreflect.Value.Message``) and panicked with "type mismatch: cannot
   convert string to message"; PreInvocation fails open, so the banner, the
   guard reminder and the footer nudge were all dropped on every call.

The manifest shape and the absence of a non-empty ``metadata`` map are now
asserted, not remembered.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import os
import re
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

AGY_MANIFEST = os.path.join(PROJECT_ROOT, "hooks.json")
FLAT_EVENTS = ("SessionStart", "PreInvocation", "UserPromptSubmit", "Stop")
TOOL_EVENTS = ("PreToolUse", "PostToolUse")


def _load_manifest():
    with open(AGY_MANIFEST, encoding="utf-8") as handle:
        return json.load(handle)


class TestAntigravityHookManifest(unittest.TestCase):
    def setUp(self):
        self.manifest = _load_manifest()["token-optimizer"]

    def test_flat_events_declare_command_at_the_element_level(self):
        """A command hook is `{"type", "command", "timeout"}`, never nested."""
        for event in FLAT_EVENTS:
            self.assertIn(event, self.manifest, event)
            for index, entry in enumerate(self.manifest[event]):
                self.assertNotIn("hooks", entry, f"{event}[{index}] must not nest hooks")
                self.assertEqual(entry.get("type"), "command", f"{event}[{index}]")
                self.assertTrue(entry.get("command"), f"{event}[{index}] has no command")

    def test_tool_events_group_commands_under_a_matcher(self):
        for event in TOOL_EVENTS:
            self.assertIn(event, self.manifest, event)
            for index, entry in enumerate(self.manifest[event]):
                self.assertIn("matcher", entry, f"{event}[{index}]")
                self.assertIsInstance(entry.get("hooks"), list, f"{event}[{index}]")
                for hook in entry["hooks"]:
                    self.assertEqual(hook.get("type"), "command")
                    self.assertTrue(hook.get("command"))

    def test_pretool_matcher_covers_every_advertised_tool(self):
        """A tool missing from the matcher is a tool whose calls are unaccounted."""
        from tokensafe.mcp_server import TOOLS

        matcher = self.manifest["PreToolUse"][0]["matcher"]
        missing = [t["name"] for t in TOOLS if t["name"] not in matcher]
        self.assertEqual(missing, [], "PreToolUse matcher does not match: " + ", ".join(missing))

    def test_every_command_points_at_a_file_in_the_plugin(self):
        for event in FLAT_EVENTS + TOOL_EVENTS:
            entries = self.manifest[event]
            for entry in entries:
                commands = [entry] if "command" in entry else entry.get("hooks", [])
                for hook in commands:
                    command = hook["command"]
                    script = command.split()[-1]
                    if not script.endswith(".py"):
                        continue
                    self.assertTrue(
                        os.path.isfile(os.path.join(PROJECT_ROOT, script)),
                        f"{event}: {script} does not exist",
                    )


class TestHookOutputStaysScrubSafe(unittest.TestCase):
    """The host must be able to scrub our hook results without panicking."""

    def test_no_hook_emits_a_nonempty_metadata_map(self):
        hooks_dir = os.path.join(PROJECT_ROOT, "hooks")
        offenders = []
        for name in sorted(os.listdir(hooks_dir)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(hooks_dir, name), encoding="utf-8") as handle:
                text = handle.read()
            for match in re.finditer(r'"metadata"\s*:\s*\{([^{}]*)\}', text, re.S):
                if match.group(1).strip():
                    line = text[: match.start()].count("\n") + 1
                    offenders.append(f"{name}:{line}")
        self.assertEqual(
            offenders,
            [],
            "non-empty metadata maps panic Antigravity's scrubber; use "
            "render_info.markdown instead: " + ", ".join(offenders),
        )

    def test_hooks_do_not_use_user_markdown(self):
        hooks_dir = os.path.join(PROJECT_ROOT, "hooks")
        for name in sorted(os.listdir(hooks_dir)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(hooks_dir, name), encoding="utf-8") as handle:
                self.assertNotIn(
                    "user_markdown",
                    handle.read(),
                    f"{name} still writes metadata.user_markdown",
                )

    def test_pre_invocation_steps_are_scrub_safe_at_runtime(self):
        from hooks.pre_invocation import _handle

        result = _handle({
            "conversationId": "scrub-safe",
            "cwd": PROJECT_ROOT,
            "lastUserInput": "Refactor the schema loader",
            "injectSteps": [],
        })
        for step in result.get("injectSteps", []):
            message = step.get("systemMessage") or {}
            self.assertEqual(message.get("metadata", {}), {}, step)


class TestForeignHookManifests(unittest.TestCase):
    """The auditor's shape check, not just this repo's own manifest.

    A foreign plugin's file is what broke 2026-12-13, and it lives outside the
    repository, so the assertion has to run against a fake HOME.
    """

    def _audit(self, payload=None, raw=None):
        import tempfile
        from unittest import mock

        from tokensafe.environment_auditor import EnvironmentAuditor

        with tempfile.TemporaryDirectory(prefix="ts_hooks_") as home:
            path = os.path.join(home, ".gemini", "config", "hooks.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(raw if raw is not None else json.dumps(payload))
            with mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", home, 1)):
                return EnvironmentAuditor.audit_hook_manifests()

    def test_flat_event_with_a_command_passes(self):
        issues = self._audit({"iai-pme": {"PreInvocation": [
            {"type": "command", "command": "bash x.sh", "timeout": 30}]}})
        self.assertEqual(issues, [])

    def test_nested_hooks_on_a_flat_event_is_reported(self):
        issues = self._audit({"iai-pme": {"PreInvocation": [
            {"hooks": [{"type": "command", "command": "bash x.sh"}]}]}})
        self.assertEqual([i["type"] for i in issues], ["INVALID_HOOKS_MANIFEST"])
        self.assertIn("must not nest", issues[0]["description"])
        self.assertIn("hook 'iai-pme' PreInvocation[0]", issues[0]["description"])

    def test_a_command_hook_without_command_is_reported(self):
        issues = self._audit({"iai-pme": {"Stop": [{"type": "command", "timeout": 35}]}})
        self.assertEqual(len(issues), 1)
        self.assertIn("must specify 'command'", issues[0]["description"])

    def test_unparseable_file_is_reported_once(self):
        issues = self._audit(raw="{ not json")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "INVALID_HOOKS_MANIFEST")
        self.assertIn("not valid JSON", issues[0]["description"])


class TestOversizedToolSchemas(unittest.TestCase):
    """A schema over the host cap is an unregistered tool, and the audit says so."""

    def test_cached_schemas_over_the_cap_are_named(self):
        import tempfile
        from unittest import mock

        from tokensafe.environment_auditor import (
            HOST_TOOL_SCHEMA_CAP_BYTES, EnvironmentAuditor,
        )

        with tempfile.TemporaryDirectory(prefix="ts_schemas_") as schemas_dir:
            entry = os.path.join(schemas_dir, "tokensafe_tokensafe")
            os.makedirs(entry, exist_ok=True)
            for name, size in (("fat", HOST_TOOL_SCHEMA_CAP_BYTES + 500), ("fit", 800)):
                with open(os.path.join(entry, f"{name}.json"), "w", encoding="utf-8") as handle:
                    handle.write("x" * size)
            with mock.patch.object(EnvironmentAuditor, "get_mcp_schemas_dir",
                                   return_value=schemas_dir), \
                    mock.patch.object(EnvironmentAuditor, "get_configured_mcp_servers",
                                      return_value={"tokensafe_tokensafe"}):
                report = EnvironmentAuditor.audit()
        named = {item["tool"] for item in report["oversized_tool_schemas"]}
        self.assertEqual(named, {"fat"})
        issue = next(i for i in report["config_issues"]
                     if i["type"] == "TOOL_SCHEMA_OVER_HOST_CAP")
        self.assertIn("fat", issue["description"])

    def test_the_remedy_is_an_upgrade_not_a_fix(self):
        """`doctor --fix` cannot shrink a schema: the bytes live in the server."""
        import tempfile
        from unittest import mock

        from tokensafe.environment_auditor import (
            HOST_TOOL_SCHEMA_CAP_BYTES, EnvironmentAuditor,
        )

        with tempfile.TemporaryDirectory(prefix="ts_schemas_") as schemas_dir:
            for server in ("tokensafe_tokensafe", "blender"):
                entry = os.path.join(schemas_dir, server)
                os.makedirs(entry, exist_ok=True)
                with open(os.path.join(entry, "fat.json"), "w", encoding="utf-8") as handle:
                    handle.write("x" * (HOST_TOOL_SCHEMA_CAP_BYTES + 500))
            with mock.patch.object(EnvironmentAuditor, "get_mcp_schemas_dir",
                                   return_value=schemas_dir), \
                    mock.patch.object(EnvironmentAuditor, "get_configured_mcp_servers",
                                      return_value={"tokensafe_tokensafe", "blender"}):
                report = EnvironmentAuditor.audit()

        by_server = {
            i["description"].split(":", 1)[0]: i["description"]
            for i in report["config_issues"]
            if i["type"] == "TOOL_SCHEMA_OVER_HOST_CAP"
        }
        # Both servers are told the actionable remedy ...
        for server in ("tokensafe_tokensafe", "blender"):
            self.assertIn("restart the host so it re-caches", by_server[server])
        # ... and only TokenSafe's own server can name the upgrade.
        self.assertIn("npm i -g tokensafe@latest", by_server["tokensafe_tokensafe"])
        self.assertNotIn("npm i -g", by_server["blender"])

    def test_schema_cap_issues_do_not_point_at_doctor_fix(self):
        """The 2026-12-14 report: a 5.14.x user ran --fix and nothing changed."""
        import tempfile
        from unittest import mock

        from tokensafe.environment_auditor import (
            HOST_TOOL_SCHEMA_CAP_BYTES, EnvironmentAuditor,
        )

        with tempfile.TemporaryDirectory(prefix="ts_schemas_") as tmp:
            schemas_dir = os.path.join(tmp, "schemas")
            root = os.path.join(tmp, "root")
            entry = os.path.join(schemas_dir, "tokensafe_tokensafe")
            os.makedirs(entry)
            os.makedirs(root)
            with open(os.path.join(entry, "fat.json"), "w", encoding="utf-8") as handle:
                handle.write("x" * (HOST_TOOL_SCHEMA_CAP_BYTES + 500))
            with mock.patch.object(EnvironmentAuditor, "get_mcp_schemas_dir",
                                   return_value=schemas_dir), \
                    mock.patch.object(EnvironmentAuditor, "get_configured_mcp_servers",
                                      return_value={"tokensafe_tokensafe"}), \
                    mock.patch.object(EnvironmentAuditor, "get_config_paths",
                                      return_value=[]), \
                    mock.patch.object(EnvironmentAuditor, "get_skills_dirs",
                                      return_value=[]), \
                    mock.patch.object(EnvironmentAuditor, "get_plugins_dir",
                                      return_value=os.path.join(tmp, "no_plugins")), \
                    mock.patch.object(EnvironmentAuditor, "audit_wiring",
                                      return_value=[]), \
                    mock.patch.object(EnvironmentAuditor, "audit_hook_manifests",
                                      return_value=[]), \
                    mock.patch.object(EnvironmentAuditor, "audit_stale_rules",
                                      return_value=[]):
                rep = EnvironmentAuditor.format_cli_report(workspace_root=root)

        self.assertIn("upgrade the server advertising it", rep)
        self.assertNotIn("tokensafe doctor --fix", rep)


if __name__ == "__main__":
    unittest.main()
