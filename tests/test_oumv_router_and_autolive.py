"""Tests for deterministic OUMV routing, auto-live bootstrap, recipes, and adoption splits."""

import json
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import dev_supervisor, oumv_router
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.metrics import MetricsTracker
from tokensafe.retrofit import is_path_in_supported_oumv_scope


class TestOumvRouterAndAutoLive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_oumv_router_")
        self.home = os.path.join(self.tmp, ".home")
        os.makedirs(self.home, exist_ok=True)
        self._old_home = os.environ.get("TOKENSAFE_HOME")
        os.environ["TOKENSAFE_HOME"] = self.home
        self._old_auto = os.environ.pop("TOKENSAFE_OUMV_AUTO_LIVE", None)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("TOKENSAFE_HOME", None)
        else:
            os.environ["TOKENSAFE_HOME"] = self._old_home
        if self._old_auto is not None:
            os.environ["TOKENSAFE_OUMV_AUTO_LIVE"] = self._old_auto
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel, content):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def _make_react_repo(self, rel_root="."):
        base = os.path.join(self.tmp, rel_root) if rel_root != "." else self.tmp
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "fe", "dependencies": {"react": "^19.0.0"}, "devDependencies": {"vite": "^6.0.0"}}, fh)
        src = os.path.join(base, "src")
        os.makedirs(src, exist_ok=True)
        with open(os.path.join(src, "App.tsx"), "w", encoding="utf-8") as fh:
            fh.write("export function App() { return <div className=\"p-2\">hi</div>; }\n")
        with open(os.path.join(src, "App.css"), "w", encoding="utf-8") as fh:
            fh.write(".app { color: red; }\n")
        with open(os.path.join(src, "App.test.tsx"), "w", encoding="utf-8") as fh:
            fh.write("test('ok', () => {});\n")
        return base

    def test_classify_file_skips_non_code_and_routes_behavioral_code(self):
        repo = self._make_react_repo()
        self.assertEqual(oumv_router.classify_file(repo, os.path.join(repo, "src/App.css"))["route"], "skip")
        self.assertEqual(oumv_router.classify_file(repo, os.path.join(repo, "README.md"))["route"], "skip")
        self.assertEqual(oumv_router.classify_file(repo, os.path.join(repo, "package.json"))["route"], "skip")
        self.assertEqual(oumv_router.classify_file(repo, os.path.join(repo, "messages/en/common.ts"))["route"], "skip")
        self.assertEqual(oumv_router.classify_file(repo, os.path.join(repo, "src/types.d.ts"))["route"], "skip")
        self.assertEqual(oumv_router.classify_file(repo, os.path.join(repo, "src/App.test.tsx"))["route"], "static")
        v = oumv_router.classify_file(repo, os.path.join(repo, "src/App.tsx"))
        self.assertEqual(v["route"], "live_eligible")
        self.assertEqual(v["repo_root"], os.path.realpath(repo))

    def test_container_repo_resolves_child_root(self):
        container = self.tmp
        fe = self._make_react_repo("web-app")
        app_path = os.path.join(fe, "src/App.tsx")
        v = oumv_router.classify_file(container, app_path)
        self.assertEqual(v["route"], "live_eligible")
        self.assertEqual(v["repo_root"], os.path.realpath(fe))
        self.assertEqual(v["rel_path"], "src/App.tsx")

    def test_classify_edit_downgrades_style_and_comment_only_hunks(self):
        repo = self._make_react_repo()
        app_path = os.path.join(repo, "src/App.tsx")
        style_v = oumv_router.classify_edit(
            repo, app_path,
            hunks=[{"target": ['  className="p-2"'], "replacement": ['  className="p-4 text-sm"']}],
        )
        self.assertEqual(style_v["route"], "static")
        self.assertEqual(style_v["reason"], "style-only")

        comment_v = oumv_router.classify_edit(
            repo, app_path,
            hunks=[{"target": ["// old comment"], "replacement": ["// new comment"]}],
        )
        self.assertEqual(comment_v["route"], "static")
        self.assertEqual(comment_v["reason"], "comment-only")

        logic_v = oumv_router.classify_edit(
            repo, app_path,
            hunks=[{"target": ["const x = 1;"], "replacement": ["const x = count + 1;"]}],
        )
        self.assertEqual(logic_v["route"], "live_eligible")

    def test_retrofit_scope_includes_java_php_cs(self):
        java_dir = os.path.join(self.tmp, "spring-app")
        os.makedirs(os.path.join(java_dir, "src/main/java"), exist_ok=True)
        with open(os.path.join(java_dir, "pom.xml"), "w", encoding="utf-8") as fh:
            fh.write("<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>")
        ctrl = os.path.join(java_dir, "src/main/java/OrderController.java")
        with open(ctrl, "w", encoding="utf-8") as fh:
            fh.write("class OrderController {}\n")
        pkg = is_path_in_supported_oumv_scope(java_dir, ctrl, use_cache=False)
        self.assertIsNotNone(pkg)

        php_dir = os.path.join(self.tmp, "laravel-app")
        os.makedirs(os.path.join(php_dir, "app/Http"), exist_ok=True)
        with open(os.path.join(php_dir, "composer.json"), "w", encoding="utf-8") as fh:
            json.dump({"require": {"laravel/framework": "^11.0"}}, fh)
        with open(os.path.join(php_dir, "artisan"), "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env php\n")
        php_ctrl = os.path.join(php_dir, "app/Http/OrderController.php")
        with open(php_ctrl, "w", encoding="utf-8") as fh:
            fh.write("<?php class OrderController {}\n")
        self.assertIsNotNone(is_path_in_supported_oumv_scope(php_dir, php_ctrl, use_cache=False))

    def test_auto_live_mode_resolution(self):
        self.assertEqual(oumv_router.auto_live_mode(self.tmp), "auto")
        self._write(".tokensafe/oumv.json", json.dumps({"autoLive": "attach"}))
        self.assertEqual(oumv_router.auto_live_mode(self.tmp), "attach")
        os.environ["TOKENSAFE_OUMV_AUTO_LIVE"] = "off"
        self.assertEqual(oumv_router.auto_live_mode(self.tmp), "off")

    def test_recipes_round_trip_and_ensure_live_guards(self):
        repo = self._make_react_repo()
        dev_supervisor.save_recipe(repo, "backend", "tokensafe run-backend uvicorn app:app --port 8010", port=8010)
        rec = dev_supervisor.load_recipe(repo, "backend")
        self.assertEqual(rec["port"], 8010)
        self.assertIn("uvicorn", rec["command"])

        with patch.object(dev_supervisor, "_live_ports", return_value=[]):
            res_off = dev_supervisor.ensure_live_runtime(repo, mode="off")
            self.assertEqual(res_off["state"], "offline")
            self.assertEqual(res_off["reason"], "auto_live=off")

            res_attach = dev_supervisor.ensure_live_runtime(repo, mode="attach")
            self.assertEqual(res_attach["state"], "offline")
            self.assertEqual(res_attach["reason"], "auto_live=attach")

            # No node_modules -> must not auto-start Vite; falls back to backend recipe check
            with patch.object(dev_supervisor, "_is_port_busy", return_value=True):
                res_busy = dev_supervisor.ensure_live_runtime(repo, mode="auto")
                self.assertEqual(res_busy["reason"], "port_busy")

            # Create node_modules -> Vite becomes auto-launchable when port is free
            os.makedirs(os.path.join(repo, "node_modules"), exist_ok=True)
            with patch.object(dev_supervisor, "_is_port_busy", return_value=False), \
                 patch.object(dev_supervisor, "start", return_value={"running": True, "pid": 4242}) as mock_start, \
                 patch.object(dev_supervisor, "status", return_value={"running": False, "pid": 0}):
                res_start = dev_supervisor.ensure_live_runtime(repo, mode="auto", target_role="frontend")
                self.assertEqual(res_start["state"], "starting")
                self.assertEqual(res_start["reason"], "started_vite")
                mock_start.assert_called_once()
                self.assertEqual(mock_start.call_args.kwargs.get("origin"), "auto")

    def test_reap_idle_only_stops_auto_servers(self):
        repo = self._make_react_repo()
        fake_manual = {"pid": 100, "origin": "manual", "lastUsedAt": time.time() - 99999}
        fake_auto = {"pid": 101, "origin": "auto", "lastUsedAt": time.time() - 99999}
        with patch.object(dev_supervisor, "stop") as mock_stop:
            with patch.object(dev_supervisor, "_discovery") as mock_disc:
                mock_disc.return_value.get_dev_state.return_value = fake_manual
                self.assertFalse(dev_supervisor.reap_idle(repo))
                mock_stop.assert_not_called()

                mock_disc.return_value.get_dev_state.return_value = fake_auto
                self.assertTrue(dev_supervisor.reap_idle(repo))
                mock_stop.assert_called_once_with(os.path.realpath(repo))

    def test_command_sanitizer_wraps_backend_and_saves_recipes(self):
        php_dir = os.path.join(self.tmp, "laravel")
        os.makedirs(php_dir, exist_ok=True)
        with open(os.path.join(php_dir, "artisan"), "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env php\n")
        rewritten, saved, reason = CommandSanitizer.sanitize("php artisan serve --port=8005", cwd=php_dir)
        self.assertEqual(rewritten, "tokensafe run-backend php artisan serve --port=8005")
        self.assertGreater(saved, 0)
        self.assertEqual(CommandSanitizer.rule_name(reason), "backend-dev-oumv")
        rec = dev_supervisor.load_recipe(php_dir, "backend")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["port"], 8005)

    def test_oumv_adoption_splits_live_static_verified_and_skipped(self):
        db_path = os.path.join(self.tmp, "metrics.db")
        tracker = MetricsTracker(db_path=db_path)
        tracker.record_event("s1", "TOOL_CALL", 0, 0, details={"tool": "smart_read_file", "oumv_stack": True})
        tracker.record_event("s1", "OUMV_DELEGATED", 1000, 200, details={"action": "brief", "live": True, "provenance": "live"})
        tracker.record_event("s1", "OUMV_DELEGATED", 800, 200, details={"action": "brief", "live": False, "provenance": "static"})
        tracker.record_event("s1", "OUMV_VERIFIED", 0, 0, details={"target": "POST /orders", "passed": True, "live": True})
        tracker.record_event("s1", "BATCH_EDIT", 100, 50, details={"oumv_supported": False, "oumv_route": "skip"})
        tracker.record_event("s1", "BATCH_EDIT", 200, 100, details={"oumv_supported": True, "oumv_backed": True, "oumv_route": "live_eligible"})

        adoption = tracker.get_oumv_adoption()
        self.assertEqual(adoption["oumv_delegated"], 2)
        self.assertEqual(adoption["oumv_delegated_live"], 1)
        self.assertEqual(adoption["oumv_delegated_static"], 1)
        self.assertEqual(adoption["oumv_verified_live"], 1)
        self.assertEqual(adoption["oumv_verified_live_passed"], 1)
        self.assertEqual(adoption["oumv_skipped_non_code_edits"], 1)
        self.assertEqual(adoption["oumv_backed_edits"], 1)

    def test_vite_auto_launchable_supports_monorepo_nested_frontend(self):
        mono = os.path.join(self.tmp, "mono")
        web = os.path.join(mono, "web")
        os.makedirs(web, exist_ok=True)
        with open(os.path.join(web, "package.json"), "w", encoding="utf-8") as fh:
            fh.write('{"name": "web", "dependencies": {"react": "^18.0.0"}, "devDependencies": {"vite": "^5.0.0"}}\n')
        self.assertFalse(dev_supervisor._vite_auto_launchable(mono))
        os.makedirs(os.path.join(web, "node_modules"), exist_ok=True)
        self.assertTrue(dev_supervisor._vite_auto_launchable(mono))


if __name__ == "__main__":
    unittest.main()
