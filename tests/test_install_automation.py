"""Install/update automation: no project rules in the engine tree, bare CLI, restart default."""

import contextlib
import io
import unittest
from unittest.mock import patch

from tokensafe import installer


class InstallAutomationTest(unittest.TestCase):
    def test_install_all_skips_project_rules_in_the_engine_root(self):
        with patch("os.getcwd", return_value=installer.PROJECT_ROOT), \
             patch.object(installer.AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(installer.AgentInstaller, "_ensure_tokensafe_ui_global", return_value={}), \
             patch.object(installer.AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "current": [], "errors": {}, "version": "x"}), \
             patch.object(installer.AgentInstaller, "_write_wiring_state", return_value=None), \
             patch.object(installer.AgentInstaller, "_ensure_proxy_default"), \
             patch.object(installer.AgentInstaller, "install_project") as project:
            result = installer.AgentInstaller.install_all(force=False)
        project.assert_not_called()
        self.assertEqual(result["project_rules"], [])

    def test_install_all_asserts_the_proxy_for_every_entry_point(self):
        """`install --all`, `--all-detected` (the .exe bootstrapper's Provision)
        and a non-TTY install all funnel through install_all; the proxy assertion
        used to live only in run_interactive, so those paths wired the agents and
        left the daemon unwired and custom providers unrouted."""
        with patch("os.getcwd", return_value=installer.PROJECT_ROOT), \
             patch.object(installer.AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(installer.AgentInstaller, "_ensure_tokensafe_ui_global", return_value={}), \
             patch.object(installer.AgentInstaller, "_refresh_global_rules", return_value={"changed": [], "current": [], "errors": {}, "version": "x"}), \
             patch.object(installer.AgentInstaller, "_write_wiring_state", return_value=None), \
             patch.object(installer.AgentInstaller, "_ensure_proxy_default") as proxy:
            installer.AgentInstaller.install_all(force=True)
        proxy.assert_called_once_with("install")


class ProxyAssertionPlatformTest(unittest.TestCase):
    """`install_all` asserts the proxy on every path now, so the assertion has to
    stay honest on an OS where nothing can keep the daemon alive."""

    def test_an_os_without_a_daemon_backend_registers_routes_and_wires_nobody(self):
        with patch.object(installer.AgentInstaller, "_proxy_daemon_supported", return_value=False), \
             patch.object(installer.AgentInstaller, "proxy_opted_out", return_value=False), \
             patch.object(installer.AgentInstaller, "proxy_on") as proxy_on, \
             patch.object(installer.AgentInstaller, "wire_proxy_config") as wired, \
             patch.object(installer.AgentInstaller, "_wire_zcode_provider") as zcode, \
             patch.object(installer.AgentInstaller, "auto_model_routes",
                          return_value=(1, ["p: no base URL"])) as routes:
            installer.AgentInstaller._ensure_proxy_default("install")
        proxy_on.assert_not_called()
        wired.assert_not_called()
        zcode.assert_not_called()
        routes.assert_called_once()

    def test_a_supported_platform_installs_the_daemon_and_claims_the_agents(self):
        with patch.object(installer.AgentInstaller, "_proxy_daemon_supported", return_value=True), \
             patch.object(installer.AgentInstaller, "proxy_opted_out", return_value=False), \
             patch.object(installer.AgentInstaller, "proxy_on", return_value={}) as proxy_on, \
             patch.object(installer.AgentInstaller, "wire_proxy_config", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_wire_zcode_provider", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "auto_model_routes", return_value=(0, [])), \
             patch.object(installer.AgentInstaller, "_wait_proxy_health", return_value=True):
            installer.AgentInstaller._ensure_proxy_default("install")
        proxy_on.assert_called_once()


class ClaudeDesktopProxyNoteTest(unittest.TestCase):
    """Claude Desktop sets its own API address, so settings.json wiring misses it.

    Reporting "Claude Code wired" alone let a desktop user believe the proxy
    covered sessions that went straight to Anthropic.
    """

    def _proxy_on(self, desktop, wired=True):
        ok = (True, "ok")
        with patch.object(installer.AgentInstaller, "_is_real_agent_installed", return_value=desktop), \
             patch.object(installer.AgentInstaller, "install_proxy_daemon", return_value=ok), \
             patch.object(installer.AgentInstaller, "_wait_proxy_health", return_value=True), \
             patch.object(installer.AgentInstaller, "wire_proxy_config", return_value=(wired, "m")), \
             patch.object(installer.AgentInstaller, "_wire_zcode_provider", return_value=ok), \
             patch.object(installer.AgentInstaller, "_zcode_account_plans_wired", return_value=[]), \
             patch.object(installer.AgentInstaller, "_wire_zcode_account_plans", return_value=ok), \
             patch.object(installer.AgentInstaller, "_wire_codex_provider", return_value=ok), \
             patch.object(installer.AgentInstaller, "_wire_cursor_provider", return_value=ok), \
             patch.object(installer.AgentInstaller, "set_proxy_opt_out"):
            return installer.AgentInstaller.proxy_on()

    def _run_cli(self, sub, **patched):
        from tokensafe import cli
        from tokensafe.commands.proxy import handle_proxy
        out = io.StringIO()
        with patch.multiple(installer.AgentInstaller, **patched), contextlib.redirect_stdout(out):
            handle_proxy("proxy", ["proxy", sub], cli)
        return out.getvalue()

    def test_the_note_needs_the_desktop_app_and_a_successful_wire(self):
        self.assertIn("bypass the proxy", self._proxy_on(desktop=True)["claude_desktop_note"])
        self.assertEqual(self._proxy_on(desktop=False)["claude_desktop_note"], "")
        self.assertEqual(self._proxy_on(desktop=True, wired=False)["claude_desktop_note"], "")

    def test_proxy_on_prints_the_note_only_when_there_is_one(self):
        for desktop in (True, False):
            with self.subTest(desktop=desktop):
                report = self._proxy_on(desktop=desktop)
                text = self._run_cli(
                    "on",
                    proxy_on=classmethod(lambda cls, r=report: r),
                    auto_model_routes=classmethod(lambda cls: (0, [])),
                )
                self.assertEqual("bypass the proxy" in text, desktop)

    def test_proxy_status_prints_the_note_only_when_wired(self):
        note = "Claude Desktop sessions bypass the proxy"
        for wired in (True, False):
            with self.subTest(wired=wired):
                state = {"health": True, "claude_code_wired": wired,
                         "claude_code_env_value": "http://127.0.0.1:8765" if wired else None,
                         "claude_desktop_note": note if wired else ""}
                text = self._run_cli("status", proxy_status=classmethod(lambda cls, s=state: s))
                self.assertEqual(note in text, wired)


class ProxyDaemonWindowsTest(unittest.TestCase):
    """Windows keep-alive: a per-user logon task, started in the same command.

    There is no launchd/systemd equivalent, so `proxy on` used to give up on
    Windows and leave every agent unwired. The task starts `wscript` (no console
    window) which runs a `.cmd` that appends to the same proxy.log.
    """

    class _Res:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _install(self, schtasks_rc=0, health=False):
        import os
        import tempfile
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[0] == "schtasks" and "/Create" in cmd:
                return self._Res(schtasks_rc, stderr="" if schtasks_rc == 0 else "Access is denied.")
            return self._Res(0)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(installer, "HOME", tmp), \
             patch.object(installer.sys, "platform", "win32"), \
             patch.object(installer.AgentInstaller, "proxy_health", return_value=health), \
             patch.object(installer.subprocess, "run", side_effect=fake_run):
            ok, msg = installer.AgentInstaller.install_proxy_daemon()
            files = {}
            for name in ("proxy-daemon.cmd", "proxy-daemon.vbs"):
                path = os.path.join(tmp, ".tokensafe", "bin", name)
                files[name] = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        return ok, msg, calls, files

    def test_a_logon_task_is_installed_and_started_at_once(self):
        ok, msg, calls, files = self._install()
        self.assertTrue(ok, msg)
        self.assertIn("Task Scheduler", msg)
        created = [c for c in calls if c[0] == "schtasks" and "/Create" in c]
        self.assertEqual(len(created), 1)
        create = created[0]
        self.assertIn("ONLOGON", create)
        self.assertIn("/RL", create)
        self.assertIn("LIMITED", create)
        self.assertTrue(any("proxy-daemon.vbs" in a for a in create))
        # ONLOGON alone would wait for the next logon; the wiring step needs a
        # live port in this very run.
        self.assertTrue(any(c[0] == "schtasks" and "/Run" in c for c in calls))
        self.assertIn("-m tokensafe.proxy 8765", files["proxy-daemon.cmd"])
        self.assertIn("proxy.log", files["proxy-daemon.cmd"])
        self.assertIn(", 0, False", files["proxy-daemon.vbs"])

    def test_a_live_proxy_is_not_started_twice(self):
        ok, msg, calls, _files = self._install(health=True)
        self.assertTrue(ok, msg)
        self.assertFalse(any(c[0] == "schtasks" and "/Run" in c for c in calls))

    def test_a_refused_task_still_starts_the_proxy_and_says_it_will_not_survive(self):
        ok, msg, calls, files = self._install(schtasks_rc=1)
        self.assertFalse(ok)
        self.assertIn("refused", msg)
        self.assertIn("logoff", msg)
        self.assertTrue(any(c[0].endswith("wscript.exe") or c[0] == "wscript" for c in calls))
        self.assertIn("tokensafe.proxy", files["proxy-daemon.cmd"])

    def test_proxy_off_removes_the_task_and_both_launchers(self):
        import os
        import tempfile

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return self._Res(0)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(installer, "HOME", tmp), \
             patch.object(installer.sys, "platform", "win32"), \
             patch.object(installer.subprocess, "run", side_effect=fake_run):
            cmd_path, vbs_path = installer.AgentInstaller._windows_daemon_paths()
            os.makedirs(os.path.dirname(cmd_path), exist_ok=True)
            for path in (cmd_path, vbs_path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write("x")
            ok, msg = installer.AgentInstaller.remove_proxy_daemon()
            self.assertTrue(ok, msg)
            self.assertIn("logon task", msg)
            self.assertFalse(os.path.exists(cmd_path))
            self.assertFalse(os.path.exists(vbs_path))
        deleted = [c for c in calls if c[0] == "schtasks" and "/Delete" in c]
        self.assertEqual(len(deleted), 1)
        self.assertIn("/F", deleted[0])

    def test_windows_counts_as_a_daemon_platform(self):
        with patch.object(installer.sys, "platform", "win32"):
            self.assertTrue(installer.AgentInstaller._proxy_daemon_supported())
        with patch.object(installer.sys, "platform", "aix"):
            self.assertFalse(installer.AgentInstaller._proxy_daemon_supported())


class DoctorFixProjectRulesTest(unittest.TestCase):
    def test_doctor_fix_writes_project_rules_only_with_the_flag(self):
        from tokensafe import cli, install_hygiene
        from tokensafe.environment_auditor import EnvironmentAuditor
        calls = []

        def fake_repair(**kwargs):
            calls.append(kwargs.get("include_project"))
            return {"agents": {}, "rules": {"changed": []}, "failures": {},
                    "project_rules": [], "restarted_mcp": 0}

        with patch.object(EnvironmentAuditor, "auto_fix",
                          return_value={"fixed": [], "skipped": []}), \
             patch.object(EnvironmentAuditor, "format_cli_report", return_value=""), \
             patch.object(install_hygiene, "dedupe", return_value={"removed": []}), \
             patch.object(installer.AgentInstaller, "repair_all", side_effect=fake_repair):
            cli.main(["doctor", "--fix"])
            cli.main(["doctor", "--fix", "--project"])
        self.assertEqual(calls, [False, True])


class ProxyStartupWaitTest(unittest.TestCase):
    def test_wait_proxy_health_retries_until_ready(self):
        with patch.object(installer.AgentInstaller, "proxy_health", side_effect=[False, False, True]) as health, \
             patch("tokensafe.installer.time.sleep"):
            self.assertTrue(installer.AgentInstaller._wait_proxy_health(5.0))
        self.assertEqual(health.call_count, 3)

    def test_wait_proxy_health_gives_up(self):
        with patch.object(installer.AgentInstaller, "proxy_health", return_value=False), \
             patch("tokensafe.installer.time.sleep"), \
             patch("tokensafe.installer.time.time", side_effect=[0, 0, 1, 2, 6]):
            self.assertFalse(installer.AgentInstaller._wait_proxy_health(5.0))


class TolerantStdioTest(unittest.TestCase):
    def test_ascii_stream_replaces_unencodable_glyphs(self):
        import io
        import sys

        from tokensafe import cli

        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
        with patch.object(sys, "stdout", stream), patch.object(sys, "stderr", stream):
            cli._make_stdio_tolerant()
            stream.write("\u26a1")
            stream.flush()
        self.assertIn(b"?", raw.getvalue())


class BareCliTest(unittest.TestCase):
    def test_bare_tokensafe_on_a_fresh_install_configures_detected_agents(self):
        from tokensafe import cli

        with patch.object(installer.AgentInstaller, "any_agent_configured", return_value=False), \
             patch.object(installer.AgentInstaller, "install_all", return_value={"agents": {}}) as install, \
             patch("sys.stdin.isatty", return_value=False):
            cli.main([])
        install.assert_called_once_with(force=False)

    def test_update_restarts_mcp_by_default(self):
        from tokensafe import cli

        with patch.object(installer.AgentInstaller, "self_update") as update:
            cli.main(["update"])
        update.assert_called_once_with(yes=False, restart_mcp=True)

    def test_update_no_restart_flag(self):
        from tokensafe import cli

        with patch.object(installer.AgentInstaller, "self_update") as update:
            cli.main(["update", "--no-restart-mcp"])
        update.assert_called_once_with(yes=False, restart_mcp=False)


class PipSelfUpdateTest(unittest.TestCase):
    def test_pip_upgrade_bypasses_the_index_cache(self):
        from unittest.mock import MagicMock
        from tokensafe import installer

        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if list(cmd)[-1] == "list":
                return MagicMock(returncode=0, stdout="tokensafe 5.9.10", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch.object(installer.AgentInstaller, "_find_npm", return_value=None), \
             patch("tokensafe.installer.shutil.which", return_value=None), \
             patch.object(installer.AgentInstaller, "detect_available_agents", return_value={}), \
             patch.object(installer.AgentInstaller, "restart_mcp_daemons", return_value=0), \
             patch("tokensafe.installer.subprocess.run", side_effect=fake_run):
            installer.AgentInstaller.self_update()
        installs = [cmd for cmd in calls if "install" in cmd]
        self.assertTrue(installs, "pip upgrade was never attempted")
        self.assertIn("--no-cache-dir", installs[0])


class SyncResumeTest(unittest.TestCase):
    def _run(self, results):
        from tokensafe import cli
        from tokensafe.telemetry_sync import TelemetrySync

        calls = []
        outcomes = list(results)

        def fake_sync(**kwargs):
            calls.append(kwargs)
            return outcomes.pop(0)

        status = {"total_local_events": 100, "pending_events": 90, "total_synced_events": 10}
        with patch.object(TelemetrySync, "sync", side_effect=fake_sync), \
             patch.object(TelemetrySync, "get_sync_status", return_value=status):
            cli.main(["sync", "--force", "--timeout", "60", "--batch-size", "50"])
        return calls

    def test_sync_resumes_after_a_timed_out_batch(self):
        calls = self._run([
            {"success": False, "synced_events": 300, "error": "Network error during sync: timed out"},
            {"success": True, "synced_events": 50, "message": "ok"},
        ])
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["force"])
        # The retry must resume from the committed cursor, not rewind again.
        self.assertFalse(calls[1]["force"])

    def test_sync_does_not_retry_an_http_error(self):
        calls = self._run([
            {"success": False, "synced_events": 0, "error": "Cloud API error: 401 Unauthorized"},
        ])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()

class ProxyOptOutTest(unittest.TestCase):
    """`tokensafe proxy off` is the documented rollback, so the choice has to
    outlive the next install/update/repair (which otherwise re-enable the proxy)."""

    def setUp(self):
        import os
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self._env = patch.dict(os.environ, {"TOKENSAFE_HOME": ""})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._home = patch.object(installer, "HOME", self.tmp)
        self._home.start()
        self.addCleanup(self._home.stop)

    def test_proxy_off_saves_the_opt_out_and_proxy_on_clears_it(self):
        with patch.object(installer.AgentInstaller, "unwire_proxy_config", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_unwire_zcode_provider", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_unwire_codex_provider", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_unwire_cursor_provider", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "remove_proxy_daemon", return_value=(True, "ok")):
            installer.AgentInstaller.proxy_off()
        self.assertTrue(installer.AgentInstaller.proxy_opted_out())
        self.assertIn("proxy_opt_out.json", installer.AgentInstaller._proxy_opt_out_path())

        with patch.object(installer.AgentInstaller, "install_proxy_daemon", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_wait_proxy_health", return_value=True), \
             patch.object(installer.AgentInstaller, "wire_proxy_config", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_wire_zcode_provider", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_wire_codex_provider", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_wire_cursor_provider", return_value=(True, "ok")):
            installer.AgentInstaller.proxy_on()
        self.assertFalse(installer.AgentInstaller.proxy_opted_out())

    def test_a_failed_proxy_on_keeps_the_opt_out(self):
        with patch.object(installer.AgentInstaller, "install_proxy_daemon", return_value=(True, "ok")), \
             patch.object(installer.AgentInstaller, "_wait_proxy_health", return_value=False):
            installer.AgentInstaller.set_proxy_opt_out(True)
            installer.AgentInstaller.proxy_on()
        self.assertTrue(installer.AgentInstaller.proxy_opted_out())

    def test_install_respects_a_saved_opt_out(self):
        installer.AgentInstaller.set_proxy_opt_out(True)
        with patch.object(installer.AgentInstaller, "_proxy_daemon_supported", return_value=True), \
             patch.object(installer.AgentInstaller, "proxy_on") as proxy_on, \
             patch.object(installer.AgentInstaller, "wire_proxy_config") as wired:
            installer.AgentInstaller._ensure_proxy_default("update")
        proxy_on.assert_not_called()
        wired.assert_not_called()

    def test_status_reports_the_opt_out(self):
        installer.AgentInstaller.set_proxy_opt_out(True)
        with patch.object(installer.AgentInstaller, "proxy_health", return_value=False), \
             patch.object(installer.AgentInstaller, "_zcode_wired_providers", return_value=[]), \
             patch.object(installer.AgentInstaller, "_codex_wired", return_value=False), \
             patch.object(installer.AgentInstaller, "_cursor_wired", return_value=False), \
             patch.object(installer.AgentInstaller, "_read_cursor_state", return_value={}), \
             patch.object(installer.AgentInstaller, "list_model_routes", return_value={}):
            st = installer.AgentInstaller.proxy_status()
        self.assertTrue(st["opted_out"])
