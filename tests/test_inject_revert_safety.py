"""Regression tests for the inject/revert audit (P0–P3).

Each test pins one promise the CLI makes: a revert never deletes a user file,
`--revert` undoes every side effect it created, a monorepo is not truncated to
the first app, and a planned stack is never presented as ready.
"""
import glob
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import auto_inject
from tokensafe.inject import dotnet as inject_dotnet
from tokensafe.inject import go as inject_go
from tokensafe.backend_release import BACKEND_DOTNET_VERSION
from tokensafe.cli import main
from tokensafe.retrofit import detect_project_stack, generate_config, run_doctor


GO_GIN_MAIN = """package main

import (
	"github.com/gin-gonic/gin"
)

func main() {
	r := gin.New()
	r.Run(":8080")
}
"""

GO_MOD = "module example.com/app\n\ngo 1.22\n\nrequire github.com/gin-gonic/gin v1.10.0\n"


class InjectSafetyBase(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_safety_")
        self.home = tempfile.mkdtemp(prefix="tokensafe_safety_home_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_HOME": self.home,
                # Tests must never reach a package registry.
                "TOKENSAFE_INJECT_NO_INSTALL": "1",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, rel, content, binary=False):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if binary else "w"
        kwargs = {} if binary else {"encoding": "utf-8"}
        with open(path, mode, **kwargs) as handle:
            handle.write(content)
        return path

    def read(self, rel, binary=False):
        path = os.path.join(self.ws, rel)
        mode = "rb" if binary else "r"
        kwargs = {} if binary else {"encoding": "utf-8"}
        with open(path, mode, **kwargs) as handle:
            return handle.read()

    def manifests(self, prefix="*"):
        return glob.glob(os.path.join(auto_inject._inject_dir(self.ws), "manifests", f"{prefix}.json"))


def _write_express(root, name="a"):
    with open(os.path.join(root, "package.json"), "w", encoding="utf-8") as handle:
        json.dump({"name": name, "main": "server.js", "dependencies": {"express": "^4.19.0"}}, handle)
    with open(os.path.join(root, "server.js"), "w", encoding="utf-8") as handle:
        handle.write("const express = require('express');\nconst app = express();\napp.listen(3000);\n")


def _write_next(root, version="15.4.0"):
    with open(os.path.join(root, "package.json"), "w", encoding="utf-8") as handle:
        json.dump({"name": "web", "dependencies": {"next": version}}, handle)
    app = os.path.join(root, "app")
    os.makedirs(app, exist_ok=True)
    return app


class NextRevertSafetyTest(InjectSafetyBase):
    def test_preexisting_bridge_files_are_not_owned_or_deleted(self):
        app = _write_next(self.ws)
        route = os.path.join(app, "api", "tokensafe", "route.ts")
        bridge = os.path.join(app, "api", "tokensafe", "bridge", "route.ts")
        os.makedirs(os.path.dirname(bridge), exist_ok=True)
        with open(route, "w", encoding="utf-8") as handle:
            handle.write(auto_inject._NEXT_RPC_SOURCE)
        with open(bridge, "w", encoding="utf-8") as handle:
            handle.write(auto_inject._NEXT_BRIDGE_SOURCE)
        instrumentation = os.path.join(self.ws, "instrumentation-client.ts")
        with open(instrumentation, "w", encoding="utf-8") as handle:
            handle.write(auto_inject._NEXT_INSTRUMENTATION_SOURCE)

        applied = auto_inject.apply(self.ws)
        action = next(a for a in applied["actions"] if a["kind"] == "next_route_handler")
        self.assertEqual(action["status"], "already_patched")
        self.assertEqual(self.manifests("next"), [])

        reverted = auto_inject.revert(self.ws)
        self.assertEqual(reverted["next"]["status"], "nothing-to-revert")
        self.assertTrue(os.path.isfile(route))
        self.assertTrue(os.path.isfile(bridge))

    def test_legacy_manifest_never_deletes_user_content(self):
        app = _write_next(self.ws)
        user_files = [
            os.path.join(app, "api", "tokensafe", "route.ts"),
            os.path.join(app, "api", "tokensafe", "bridge", "route.ts"),
            os.path.join(app, "instrumentation-client.ts"),
        ]
        for index, path in enumerate(user_files):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(f"// hand-written {index}\n")
        manifest_path = os.path.join(auto_inject._inject_dir(self.ws), "manifests", "next.json")
        os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump({"mode": "next_route_v2", "entrypoint": user_files[0], "owned": user_files}, handle)

        result = auto_inject.revert(self.ws)["next"]
        self.assertEqual(result["status"], "kept")
        for path in user_files:
            self.assertTrue(os.path.isfile(path))
        self.assertTrue(all(item["reason"] for item in result["kept"]))

    def test_upgraded_v1_route_is_restored_on_revert(self):
        app = _write_next(self.ws)
        route = os.path.join(app, "api", "tokensafe", "route.ts")
        os.makedirs(os.path.dirname(route), exist_ok=True)
        with open(route, "w", encoding="utf-8") as handle:
            handle.write(auto_inject._NEXT_LEGACY_ROUTE_SOURCE)

        auto_inject.apply(self.ws)
        reverted = auto_inject.revert(self.ws)["next"]
        self.assertEqual(reverted["status"], "reverted")
        self.assertEqual(self.read("app/api/tokensafe/route.ts"), auto_inject._NEXT_LEGACY_ROUTE_SOURCE)
        self.assertFalse(os.path.exists(os.path.join(app, "api", "tokensafe", "bridge")))


class GoRevertTest(InjectSafetyBase):
    def test_go_mod_and_go_sum_are_restored(self):
        self.write("go.mod", GO_MOD)
        self.write("go.sum", "github.com/gin-gonic/gin v1.10.0 h1:abc\n")
        self.write("main.go", GO_GIN_MAIN)
        before_mod = self.read("go.mod", binary=False).encode()
        before_sum = self.read("go.sum", binary=False).encode()

        with patch.object(inject_go, "_ensure_go_dependency", return_value=None), \
             patch.object(inject_go, "_go_tidy", return_value=(True, "")), \
             patch.object(inject_go, "_go_build", return_value=(True, "")):
            patched = auto_inject.apply_go_patch(self.ws)
        self.assertEqual(patched["status"], "patched")

        result = auto_inject.revert_go_patch(self.ws)
        self.assertEqual(result["status"], "reverted")
        self.assertEqual(self.read("go.mod", binary=True), before_mod)
        self.assertEqual(self.read("go.sum", binary=True), before_sum)

    def test_generated_go_sum_is_removed(self):
        self.write("go.mod", GO_MOD)
        self.write("main.go", GO_GIN_MAIN)

        def create_sum(workspace):
            with open(os.path.join(workspace, "go.sum"), "w", encoding="utf-8") as handle:
                handle.write("github.com/gin-gonic/gin v1.10.0 h1:generated\n")
            return None

        with patch.object(inject_go, "_ensure_go_dependency", side_effect=create_sum), \
             patch.object(inject_go, "_go_tidy", return_value=(True, "")), \
             patch.object(inject_go, "_go_build", return_value=(True, "")):
            auto_inject.apply_go_patch(self.ws)
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "go.sum")))

        result = auto_inject.revert_go_patch(self.ws)
        statuses = {item["status"] for item in result["modules"]}
        self.assertIn("removed", statuses)
        self.assertFalse(os.path.isfile(os.path.join(self.ws, "go.sum")))

    def test_modified_go_mod_is_left_alone(self):
        self.write("go.mod", GO_MOD)
        self.write("main.go", GO_GIN_MAIN)
        with patch.object(inject_go, "_ensure_go_dependency", return_value=None), \
             patch.object(inject_go, "_go_tidy", return_value=(True, "")), \
             patch.object(inject_go, "_go_build", return_value=(True, "")):
            auto_inject.apply_go_patch(self.ws)

        with open(os.path.join(self.ws, "go.mod"), "a", encoding="utf-8") as handle:
            handle.write("\n// user edit after inject\n")
        user_edit = self.read("go.mod")
        result = auto_inject.revert_go_patch(self.ws)
        statuses = {item["status"] for item in result["modules"]}
        self.assertIn("modules_modified", statuses)
        self.assertEqual(self.read("go.mod"), user_edit)


class DotnetRevertTest(InjectSafetyBase):
    def _project(self):
        self.write(
            "Cert.csproj",
            '<Project Sdk="Microsoft.NET.Sdk.Web">\n  <PropertyGroup>'
            "<TargetFramework>net10.0</TargetFramework></PropertyGroup>\n</Project>\n",
        )
        self.write(
            "Program.cs",
            "var builder = WebApplication.CreateBuilder(args);\n"
            "var app = builder.Build();\napp.Run();\n",
        )

    def test_csproj_is_restored_and_package_reference_removed(self):
        self._project()
        original = self.read("Cert.csproj", binary=True)

        def add_package(project):
            with open(project, "a", encoding="utf-8") as handle:
                handle.write('  <ItemGroup><PackageReference Include="TokenSafe.Oumv.AspNetCore" Version="0.7.0" /></ItemGroup>\n')
            return None, True

        with patch.object(inject_dotnet, "_ensure_dotnet_dependency", side_effect=add_package), \
             patch.object(inject_dotnet, "_dotnet_build", return_value=(True, "")):
            patched = auto_inject.apply_dotnet_patch(self.ws)
        self.assertEqual(patched["status"], "patched")
        self.assertIn("TokenSafe.Oumv.AspNetCore", self.read("Cert.csproj"))

        result = auto_inject.revert_dotnet_patch(self.ws)
        self.assertEqual(result["status"], "reverted")
        self.assertEqual(result["project"], "restored")
        self.assertEqual(self.read("Cert.csproj", binary=True), original)

    def test_legacy_manifest_removes_only_the_exact_package_reference(self):
        self._project()
        with open(os.path.join(self.ws, "Cert.csproj"), "a", encoding="utf-8") as handle:
            handle.write('  <ItemGroup><PackageReference Include="TokenSafe.Oumv.AspNetCore" Version="0.3.0" /></ItemGroup>\n')
        program = os.path.join(self.ws, "Program.cs")
        backup = os.path.join(auto_inject._inject_dir(self.ws), "Program.cs.bak")
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(program, backup)
        manifest_path = os.path.join(auto_inject._inject_dir(self.ws), "manifests", "dotnet.json")
        os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump({"mode": "dotnet_mount", "entrypoint": program, "backup": backup}, handle)

        result = auto_inject.revert_dotnet_patch(self.ws)
        self.assertEqual(result["project"], "package_reference_removed")
        self.assertNotIn("TokenSafe.Oumv.AspNetCore", self.read("Cert.csproj"))

    def test_csproj_modified_after_inject_is_not_clobbered(self):
        self._project()

        def add_package(project):
            with open(project, "a", encoding="utf-8") as handle:
                handle.write("<ItemGroup />\n")
            return None, True

        with patch.object(inject_dotnet, "_ensure_dotnet_dependency", side_effect=add_package), \
             patch.object(inject_dotnet, "_dotnet_build", return_value=(True, "")):
            auto_inject.apply_dotnet_patch(self.ws)
        with open(os.path.join(self.ws, "Cert.csproj"), "a", encoding="utf-8") as handle:
            handle.write("<!-- user edit -->\n")
        edited = self.read("Cert.csproj")

        result = auto_inject.revert_dotnet_patch(self.ws)
        self.assertEqual(result["project"], "project_modified")
        self.assertEqual(self.read("Cert.csproj"), edited)


class PythonAutoloadRevertTest(InjectSafetyBase):
    def test_last_manifest_removes_the_global_hook(self):
        written = auto_inject.ensure_python_autoload()
        auto_inject._write_manifest(self.ws, "python", {"kind": "python", "app": ".", "path": written["path"]})

        result = auto_inject.revert_python_autoload(self.ws)
        self.assertEqual(result["status"], "removed")
        self.assertFalse(os.path.isfile(written["path"]))

    def test_another_workspace_keeps_the_hook(self):
        written = auto_inject.ensure_python_autoload()
        other = os.path.join(self.home, "inject", "otherhash", "manifests")
        os.makedirs(other, exist_ok=True)
        with open(os.path.join(other, "python.json"), "w", encoding="utf-8") as handle:
            json.dump({"kind": "python", "app": ".", "path": written["path"]}, handle)
        auto_inject._write_manifest(self.ws, "python", {"kind": "python", "app": ".", "path": written["path"]})

        result = auto_inject.revert_python_autoload(self.ws)
        self.assertEqual(result["status"], "kept")
        self.assertTrue(os.path.isfile(written["path"]))


class ConfigRevertTest(InjectSafetyBase):
    def test_unknown_stack_gets_no_config(self):
        config, path, created = generate_config(self.ws)
        self.assertEqual(path, "")
        self.assertFalse(created)
        self.assertIn("_skipped_reason", config)
        self.assertFalse(os.path.isfile(os.path.join(self.ws, ".tokensafe", "oumv.json")))

        applied = auto_inject.apply(self.ws)
        self.assertTrue(applied["config"]["skipped"])
        self.assertFalse(os.path.isfile(os.path.join(self.ws, ".tokensafe", "oumv.json")))

    def test_created_config_is_removed_but_preexisting_is_preserved(self):
        _write_express(self.ws)
        applied = auto_inject.apply(self.ws)
        self.assertTrue(applied["config"]["created"])
        self.assertTrue(os.path.isfile(os.path.join(self.ws, ".tokensafe", "oumv.json")))

        reverted = auto_inject.revert(self.ws)
        self.assertEqual(reverted["config"]["status"], "removed")
        self.assertFalse(os.path.isfile(os.path.join(self.ws, ".tokensafe", "oumv.json")))

    def test_reapplying_keeps_config_ownership(self):
        _write_express(self.ws)
        auto_inject.apply(self.ws)
        auto_inject.apply(self.ws)  # the second run sees an existing config
        reverted = auto_inject.revert(self.ws)
        self.assertEqual(reverted["config"]["status"], "removed")
        self.assertFalse(os.path.isfile(os.path.join(self.ws, ".tokensafe", "oumv.json")))

        # A config the user already had is not ours to delete.
        os.makedirs(os.path.join(self.ws, ".tokensafe"), exist_ok=True)
        with open(os.path.join(self.ws, ".tokensafe", "oumv.json"), "w", encoding="utf-8") as handle:
            json.dump({"permissions": {"mutate": False}}, handle)
        auto_inject.apply(self.ws)
        preserved = auto_inject.revert_config(self.ws)
        self.assertEqual(preserved["status"], "preserved")
        self.assertTrue(os.path.isfile(os.path.join(self.ws, ".tokensafe", "oumv.json")))


class MonorepoInjectTest(InjectSafetyBase):
    def test_every_frontend_is_planned_and_ready(self):
        for name in ("apps/web1", "apps/web2"):
            os.makedirs(os.path.join(self.ws, name), exist_ok=True)
            self.write(
                f"{name}/package.json",
                json.dumps({"name": name, "dependencies": {"react": "^18.0.0"}, "devDependencies": {"vite": "^5.0.0"}}),
            )

        planned = auto_inject.plan(self.ws)
        frontends = [a for a in planned["actions"] if a["kind"] == "frontend_zero_footprint"]
        self.assertEqual({a["app"] for a in frontends}, {"apps/web1", "apps/web2"})
        for action in frontends:
            self.assertIn(action["app"], action["run"])

        applied = auto_inject.apply(self.ws)
        ready = [a for a in applied["actions"] if a["kind"] == "frontend_zero_footprint"]
        self.assertEqual(len(ready), 2)
        self.assertTrue(all(a["status"] == "ready" for a in ready))

    def test_every_backend_is_patched_and_reverted(self):
        for name in ("apps/a", "apps/b"):
            os.makedirs(os.path.join(self.ws, name), exist_ok=True)
            _write_express(os.path.join(self.ws, name), name=name)
        originals = {
            name: self.read(f"{name}/server.js")
            for name in ("apps/a", "apps/b")
        }

        planned = auto_inject.plan(self.ws)
        node_actions = [a for a in planned["actions"] if a["kind"] == "node_one_line_patch"]
        self.assertEqual({a["app"] for a in node_actions}, {"apps/a", "apps/b"})

        applied = auto_inject.apply(self.ws)
        patched = [a for a in applied["actions"] if a["kind"] == "node_one_line_patch"]
        self.assertEqual({a["app"] for a in patched}, {"apps/a", "apps/b"})
        self.assertTrue(all(a["status"] == "patched" for a in patched))
        self.assertEqual(len(self.manifests("node--*")), 2)

        auto_inject.revert(self.ws)
        for name, original in originals.items():
            self.assertEqual(self.read(f"{name}/server.js"), original)
        self.assertEqual(self.manifests("node--*"), [])


class PlannedStackTest(InjectSafetyBase):
    def test_svelte_is_planned_not_ready(self):
        self.write("package.json", json.dumps({"dependencies": {"svelte": "^5.0.0", "vite": "^5.0.0"}}))
        planned = auto_inject.plan(self.ws)
        action = next(a for a in planned["actions"] if a["profile"] == "frontend")
        self.assertEqual(action["kind"], "frontend_unsupported")
        self.assertEqual(action["status"], "planned")
        self.assertNotIn("run", action)

        applied = auto_inject.apply(self.ws)
        action = next(a for a in applied["actions"] if a["profile"] == "frontend")
        self.assertEqual(action["status"], "planned")
        self.assertNotEqual(action.get("status"), "ready")

    def test_doctor_never_calls_a_planned_stack_ready(self):
        self.write("package.json", json.dumps({"dependencies": {"svelte": "^5.0.0", "vite": "^5.0.0"}}))
        self.write("node_modules/tokensafe-ui/package.json", json.dumps({"name": "tokensafe-ui"}))
        doctor = run_doctor(self.ws)
        frontend = doctor["adapter_readiness"]["frontend"]
        self.assertFalse(frontend["supported"])
        self.assertFalse(frontend["ready"])
        self.assertFalse(doctor["ready_for_agent"])

    def test_nest_is_planned_and_not_patched(self):
        self.write("package.json", json.dumps({"dependencies": {"@nestjs/core": "^10.0.0", "express": "^4.19.0"}}))
        planned = auto_inject.plan(self.ws)
        action = next(a for a in planned["actions"] if a["profile"] == "backend")
        self.assertEqual(action["kind"], "backend_unsupported")
        self.assertEqual(action["status"], "planned")

        applied = auto_inject.apply(self.ws)
        action = next(a for a in applied["actions"] if a["profile"] == "backend")
        self.assertEqual(action["status"], "skipped")


class GoHonestyTest(InjectSafetyBase):
    def test_net_http_gets_a_manual_recipe_and_no_write(self):
        self.write("go.mod", "module example.com/app\n\ngo 1.22\n")
        original = (
            "package main\n\nimport \"net/http\"\n\n"
            "func main() {\n\tmux := http.NewServeMux()\n\thttp.ListenAndServe(\":8080\", mux)\n}\n"
        )
        self.write("main.go", original)

        planned = auto_inject.plan(self.ws)
        action = next(a for a in planned["actions"] if a["profile"] == "backend")
        self.assertEqual(action["kind"], "go_manual_recipe")
        self.assertEqual(action["status"], "manual")
        self.assertIn("NewServeMux", action["snippet"])

        applied = auto_inject.apply(self.ws)
        action = next(a for a in applied["actions"] if a["kind"] == "go_one_line_patch")
        self.assertEqual(action["status"], "manual")
        self.assertEqual(self.read("main.go"), original)

    def test_echo_is_planned(self):
        self.write("go.mod", "module example.com/app\n\ngo 1.22\n\nrequire github.com/labstack/echo/v4 v4.12.0\n")
        self.write("main.go", "package main\n\nfunc main() {}\n")
        stack = detect_project_stack(self.ws)
        self.assertFalse(stack["backend"]["oumv_supported"])
        self.assertEqual(stack["backend"]["status"], "planned")

        planned = auto_inject.plan(self.ws)
        action = next(a for a in planned["actions"] if a["profile"] == "backend")
        self.assertEqual(action["kind"], "backend_unsupported")

        applied = auto_inject.apply(self.ws)
        skipped = next(a for a in applied["actions"] if a["profile"] == "backend")
        self.assertEqual(skipped["status"], "skipped")


class SidecarSafetyTest(InjectSafetyBase):
    def test_plan_never_downloads(self):
        self.write("pom.xml", "<project><artifactId>spring-boot-starter</artifactId></project>")
        with patch.object(auto_inject, "ensure_sidecar", side_effect=AssertionError("network in plan")):
            planned = auto_inject.plan(self.ws)
        action = next(a for a in planned["actions"] if a["kind"] == "sidecar")
        self.assertIn("not cached", action["install"])

    def test_offline_mismatch_needs_an_explicit_repo(self):
        repo = tempfile.mkdtemp(prefix="tokensafe_backend_repo_")
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        sidecar = os.path.join(repo, "java", "src", "dev", "tokensafe", "oumv")
        os.makedirs(sidecar, exist_ok=True)
        with open(os.path.join(sidecar, "OumvSpring.java"), "w", encoding="utf-8") as handle:
            handle.write("// unpinned local bytes\n")

        with patch.dict(os.environ, {"TOKENSAFE_SIDECAR_OFFLINE": "1"}), \
                patch.dict(auto_inject._SIDECARS, {
                    "spring": ("java/src/dev/tokensafe/oumv/OumvSpring.java", "OumvSpring.java", "0" * 64),
                }):
            path, note = auto_inject.ensure_sidecar("spring")
        self.assertIsNone(path)
        # No explicit backend repo means no local candidate is adopted at all.
        self.assertIn("offline", note)

        with patch.dict(os.environ, {"TOKENSAFE_SIDECAR_OFFLINE": "1", "OUMV_BACKEND_REPO": repo}), \
                patch.dict(auto_inject._SIDECARS, {
                    "spring": ("java/src/dev/tokensafe/oumv/OumvSpring.java", "OumvSpring.java", "0" * 64),
                }):
            path, note = auto_inject.ensure_sidecar("spring")
        self.assertIsNotNone(path)
        self.assertIn("unpinned (OUMV_BACKEND_REPO)", note)


class CliRevertOutputTest(InjectSafetyBase):
    def test_revert_prints_every_adapter_and_config(self):
        _write_express(self.ws)
        auto_inject.apply(self.ws)

        output = io.StringIO()
        with patch("os.getcwd", return_value=self.ws), \
             patch("sys.argv", ["tokensafe", "inject", "revert"]), \
             patch("sys.stdout", output):
            main()
        text = output.getvalue()
        self.assertIn("node: reverted", text)
        self.assertIn("config: removed", text)


class DotnetPinTest(unittest.TestCase):
    def test_pin_is_shared_and_matches_the_published_line(self):
        # The literal used to live here too: a release bumped the constant and
        # this test kept passing against the old line. Assert the shape, and
        # that both surfaces read the one constant.
        self.assertRegex(BACKEND_DOTNET_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertEqual(auto_inject._DOTNET_PACKAGE_VERSION, BACKEND_DOTNET_VERSION)


if __name__ == "__main__":
    unittest.main()
