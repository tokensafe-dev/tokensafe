"""Angular CLI inject: rewrite the serve builder, restore it byte-for-byte.

`ng serve` is the only entry point for an Angular app that is not on Vite, and it
has no third-party plugin slot. The one supported seam is the per-project builder
in `angular.json`. Two properties are load-bearing and tested here:

* the previous builder is recorded, so `--revert` restores exactly what was there
  (a project that already used a custom builder must survive inject + revert);
* without the builder package installed in the workspace the inject refuses and
  names the install command — writing a builder that `ng serve` cannot resolve
  would make `tokensafe` report an app as wired when it cannot start.
"""

import json
import os
import shutil
import tempfile
import unittest

from tokensafe import angular_cli

ANGULAR_JSON = {
    "$schema": "./node_modules/@angular/cli/lib/config/schema.json",
    "version": 1,
    "projects": {
        "app": {
            "projectType": "application",
            "root": "",
            "architect": {
                "build": {"builder": "@angular/build:application"},
                "serve": {"builder": "@angular/build:dev-server", "options": {"port": 4200}},
            },
        },
        "admin": {
            "projectType": "application",
            "architect": {"serve": {"builder": "@custom/builder:dev-server"}},
        },
    },
}


class TestAngularCliInject(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ts_ng_inject_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        with open(os.path.join(self.ws, "angular.json"), "w", encoding="utf-8") as handle:
            json.dump(ANGULAR_JSON, handle, indent=2)

    def _install_builder(self):
        pkg = os.path.join(self.ws, "node_modules", "tokensafe-ui")
        os.makedirs(pkg, exist_ok=True)
        with open(os.path.join(pkg, "package.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": "tokensafe-ui", "version": "0.5.0"}, handle)
        with open(os.path.join(pkg, "builders.json"), "w", encoding="utf-8") as handle:
            json.dump({"builders": {"dev-server": {}}}, handle)

    def _read(self):
        with open(os.path.join(self.ws, "angular.json"), "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_state_reports_every_serve_target(self):
        state = angular_cli.patch_state(self.ws)
        self.assertEqual(state["projects"], ["admin", "app"])
        self.assertFalse(state["patched"])
        self.assertFalse(state["installed"])

    def test_inject_refuses_without_the_builder_package(self):
        result = angular_cli.apply(self.ws, self.ws)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("npm install --save-dev tokensafe-ui", result["install"])
        # Nothing written: the serve target still points at Angular's own builder.
        self.assertEqual(self._read()["projects"]["app"]["architect"]["serve"]["builder"], "@angular/build:dev-server")

    def test_inject_points_every_target_and_revert_restores_each_original(self):
        self._install_builder()
        result = angular_cli.apply(self.ws, self.ws)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["projects"], ["admin", "app"])
        self.assertEqual(result["previous"]["admin"], "@custom/builder:dev-server")

        patched = self._read()
        self.assertEqual(patched["projects"]["app"]["architect"]["serve"]["builder"], angular_cli.BUILDER_ID)
        self.assertEqual(patched["projects"]["admin"]["architect"]["serve"]["builder"], angular_cli.BUILDER_ID)
        # Options survive: only the builder id changes.
        self.assertEqual(patched["projects"]["app"]["architect"]["serve"]["options"], {"port": 4200})

        reverted = angular_cli.revert_all(self.ws)
        self.assertEqual(reverted["status"], "reverted")
        restored = self._read()
        self.assertEqual(restored["projects"]["app"]["architect"]["serve"]["builder"], "@angular/build:dev-server")
        self.assertEqual(restored["projects"]["admin"]["architect"]["serve"]["builder"], "@custom/builder:dev-server")
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".tokensafe", "angular-cli.json")))

    def test_a_builder_changed_after_inject_is_not_clobbered(self):
        self._install_builder()
        angular_cli.apply(self.ws, self.ws)
        data = self._read()
        data["projects"]["app"]["architect"]["serve"]["builder"] = "@someone/else:dev-server"
        with open(os.path.join(self.ws, "angular.json"), "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)

        angular_cli.revert_all(self.ws)
        restored = self._read()
        self.assertEqual(restored["projects"]["app"]["architect"]["serve"]["builder"], "@someone/else:dev-server")
        # The untouched project is restored.
        self.assertEqual(restored["projects"]["admin"]["architect"]["serve"]["builder"], "@custom/builder:dev-server")

    def test_nothing_to_revert_without_a_record(self):
        self.assertEqual(angular_cli.revert_all(self.ws)["status"], "nothing-to-revert")

    def test_a_workspace_without_serve_targets_is_skipped_with_a_reason(self):
        with open(os.path.join(self.ws, "angular.json"), "w", encoding="utf-8") as handle:
            json.dump({"projects": {"lib": {"architect": {"build": {}}}}}, handle)
        self._install_builder()
        result = angular_cli.apply(self.ws, self.ws)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("no architect.serve target", result["reason"])


if __name__ == "__main__":
    unittest.main()
