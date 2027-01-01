"""Aggregate apply -> revert matrix: every writing stack returns the tree byte-for-byte.

The per-stack tests pin individual side effects; this one asserts the promise the
CLI makes in one line: `tokensafe inject --revert` leaves the repository exactly
as it was (and manual recipes never wrote anything in the first place).
"""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import auto_inject
from tokensafe.inject import dotnet as inject_dotnet
from tokensafe.inject import go as inject_go
from tokensafe.inject import middleware as inject_middleware


STUB_FILTER = "package dev.tokensafe.oumv;\n\npublic class OumvSandboxFilter {}\n"
STUB_PHP = "<?php\n\nnamespace App\\Http\\Middleware;\n\nclass OumvSandbox {}\n"


def _sha(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(root: str) -> dict:
    state = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            path = os.path.join(base, name)
            relative = os.path.relpath(path, root)
            # The inject dir keeps its own .gitignore so it stays out of git; it is
            # engine-owned metadata, not repository content.
            if relative == os.path.join(".tokensafe", ".gitignore"):
                continue
            state[relative] = _sha(path)
    return state


class RevertMatrixTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_matrix_")
        self.home = tempfile.mkdtemp(prefix="tokensafe_matrix_home_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env = patch.dict(
            os.environ,
            {"TOKENSAFE_HOME": self.home, "TOKENSAFE_INJECT_NO_INSTALL": "1"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        # The middleware source is downloaded, never cached in CI: stub the
        # pinned fetch so the matrix exercises injection, not the network.
        self.middleware_dir = tempfile.mkdtemp(prefix="tokensafe_matrix_mw_")
        self.addCleanup(shutil.rmtree, self.middleware_dir, ignore_errors=True)
        self.stubs = {}
        for kind, text in (("spring", STUB_FILTER), ("php", STUB_PHP)):
            path = os.path.join(self.middleware_dir, f"{kind}.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            self.stubs[kind] = path

    def _write(self, rel: str, content: str) -> None:
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def _project(self, kind: str) -> None:
        if kind == "express":
            self._write("package.json", json.dumps({"name": "api", "dependencies": {"express": "^4.19.0"}}))
            self._write("server.js", "const express = require('express');\nconst app = express();\napp.listen(3000);\n")
        elif kind == "fastify":
            self._write("package.json", json.dumps({"name": "api", "dependencies": {"fastify": "^4.28.0"}}))
            self._write("server.js", "const fastify = require('fastify')();\nfastify.listen({ port: 3000 });\n")
        elif kind == "next":
            self._write("package.json", json.dumps(
                {"name": "web", "dependencies": {"next": "^15.0.0", "react": "^19.0.0"}}
            ))
            self._write("app/api/orders/route.ts",
                        "export async function GET() {\n  return Response.json({ orders: [] });\n}\n")
        elif kind == "fastapi":
            self._write("requirements.txt", "fastapi\n")
            self._write("main.py",
                        "from fastapi import FastAPI\n\napp = FastAPI()\n\n"
                        "@app.get('/health')\ndef health():\n    return {'ok': True}\n")
        elif kind == "flask":
            self._write("requirements.txt", "flask\n")
            self._write("app.py",
                        "from flask import Flask\n\napp = Flask(__name__)\n\n"
                        "@app.route('/health')\ndef health():\n    return {'ok': True}\n")
        elif kind == "go":
            self._write("go.mod", "module example.com/app\n\ngo 1.22\n\nrequire github.com/gin-gonic/gin v1.10.0\n")
            self._write("main.go",
                        'package main\n\nimport "github.com/gin-gonic/gin"\n\n'
                        'func main() {\n\tr := gin.New()\n\tr.Run(":8080")\n}\n')
        elif kind == "dotnet":
            self._write("Cert.csproj",
                        '<Project Sdk="Microsoft.NET.Sdk.Web">\n  <PropertyGroup>'
                        "<TargetFramework>net10.0</TargetFramework></PropertyGroup>\n</Project>\n")
            self._write("Program.cs",
                        "var builder = WebApplication.CreateBuilder(args);\n"
                        "var app = builder.Build();\napp.Run();\n")
        elif kind == "react":
            self._write("package.json", json.dumps(
                {"name": "web", "dependencies": {"react": "^18.3.1"}, "devDependencies": {"vite": "^5.4.0"}}
            ))
        elif kind == "spring":
            self._write("pom.xml",
                        '<project><parent><artifactId>spring-boot-starter-parent</artifactId>'
                        "<version>3.3.4</version></parent><dependencies><dependency>"
                        "<artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>")
            self._write("src/main/java/com/example/demo/DemoApplication.java",
                        "package com.example.demo;\n\n@SpringBootApplication\n"
                        "public class DemoApplication {}\n")
        elif kind == "laravel":
            self._write("composer.json", json.dumps({"require": {"laravel/framework": "^11.0"}}))
            self._write("bootstrap/app.php",
                        "<?php\n\nuse Illuminate\\Foundation\\Application;\n\n"
                        "return Application::configure(basePath: dirname(__DIR__))\n"
                        "    ->withRouting(web: __DIR__ . '/../routes/web.php')\n"
                        "    ->create();\n")
        else:
            raise AssertionError(f"unknown matrix project {kind}")

    def _apply(self):
        with patch.object(inject_go, "_ensure_go_dependency", return_value=None), \
                patch.object(inject_go, "_go_tidy", return_value=(True, "")), \
                patch.object(inject_go, "_go_build", return_value=(True, "")), \
                patch.object(inject_dotnet, "_ensure_dotnet_dependency", return_value=(None, False)), \
                patch.object(inject_dotnet, "_dotnet_build", return_value=(True, "")), \
                patch.object(auto_inject, "ensure_sidecar", return_value=(None, "not cached")), \
                patch.object(inject_middleware, "ensure_middleware",
                             side_effect=lambda kind: (self.stubs[kind], "stub")):
            return auto_inject.apply(self.ws)

    def _assert_round_trip(self, kind: str) -> None:
        self._project(kind)
        before = _snapshot(self.ws)
        applied = self._apply()
        self.assertTrue(applied.get("actions"), f"{kind}: apply produced no actions")
        auto_inject.revert(self.ws)
        after = _snapshot(self.ws)
        self.assertEqual(before, after, f"{kind}: revert did not restore the tree byte-for-byte")

    def test_express_round_trips(self):
        self._assert_round_trip("express")

    def test_fastify_round_trips(self):
        self._assert_round_trip("fastify")

    def test_next_round_trips(self):
        self._assert_round_trip("next")

    def test_fastapi_round_trips(self):
        self._assert_round_trip("fastapi")

    def test_go_round_trips(self):
        self._assert_round_trip("go")

    def test_dotnet_round_trips(self):
        self._assert_round_trip("dotnet")

    def test_zero_footprint_frontend_writes_nothing(self):
        self._project("react")
        before = _snapshot(self.ws)
        applied = self._apply()
        kinds = [action["kind"] for action in applied["actions"]]
        self.assertIn("frontend_zero_footprint", kinds)
        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))

    def test_spring_middleware_round_trips(self):
        self._project("spring")
        before = _snapshot(self.ws)
        applied = self._apply()
        action = next(a for a in applied["actions"] if a["kind"] == "sidecar")
        self.assertEqual(action["middleware"]["status"], "patched")
        filter_path = os.path.join(
            self.ws, "src/main/java/com/example/demo/tokensafe/OumvSandboxFilter.java"
        )
        config_path = os.path.join(
            self.ws, "src/main/java/com/example/demo/tokensafe/TokenSafeSandboxConfig.java"
        )
        self.assertTrue(os.path.isfile(filter_path))
        self.assertTrue(os.path.isfile(config_path))
        with open(filter_path, encoding="utf-8") as handle:
            source = handle.read()
        # The pin certifies the class; only the package line is rewritten so the
        # filter lands inside the application's own component-scan root.
        self.assertTrue(source.startswith("package com.example.demo.tokensafe;"), source[:80])
        self.assertIn("class OumvSandboxFilter", source)
        with open(config_path, encoding="utf-8") as handle:
            config = handle.read()
        self.assertIn("FilterRegistrationBean<OumvSandboxFilter>", config)
        self.assertIn("package com.example.demo.tokensafe;", config)

        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))
        self.assertFalse(os.path.isdir(os.path.dirname(filter_path)))

    def test_laravel_middleware_round_trips(self):
        self._project("laravel")
        before = _snapshot(self.ws)
        applied = self._apply()
        action = next(a for a in applied["actions"] if a["kind"] == "sidecar")
        self.assertEqual(action["middleware"]["status"], "patched")
        middleware_path = os.path.join(self.ws, "app/Http/Middleware/OumvSandbox.php")
        self.assertTrue(os.path.isfile(middleware_path))
        with open(middleware_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), STUB_PHP)
        with open(os.path.join(self.ws, "bootstrap/app.php"), encoding="utf-8") as handle:
            bootstrap = handle.read()
        self.assertIn(
            "$middleware->append(\\App\\Http\\Middleware\\OumvSandbox::class);", bootstrap
        )
        self.assertTrue(bootstrap.rstrip().endswith("->create();"))

        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))
        self.assertFalse(os.path.exists(middleware_path))

    def test_spring_boot_two_is_left_alone(self):
        self._project("spring")
        pom = os.path.join(self.ws, "pom.xml")
        with open(pom, encoding="utf-8") as handle:
            text = handle.read()
        with open(pom, "w", encoding="utf-8") as handle:
            handle.write(text.replace("3.3.4", "2.7.18"))
        before = _snapshot(self.ws)
        applied = self._apply()
        action = next(a for a in applied["actions"] if a["kind"] == "sidecar")
        self.assertEqual(action["middleware"]["status"], "skipped")
        self.assertIn("javax.servlet", action["middleware"]["reason"])
        # Only the engine-owned config may appear (and revert removes it).
        after_apply = {
            key: value for key, value in _snapshot(self.ws).items()
            if not key.startswith(".tokensafe" + os.sep)
        }
        self.assertEqual(before, after_apply)
        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))

    def test_conflicting_middleware_is_not_overwritten(self):
        self._project("spring")
        target = os.path.join(
            self.ws, "src/main/java/com/example/demo/tokensafe/OumvSandboxFilter.java"
        )
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("// hand-written filter\n")
        before = _snapshot(self.ws)
        applied = self._apply()
        action = next(a for a in applied["actions"] if a["kind"] == "sidecar")
        self.assertEqual(action["middleware"]["status"], "conflict")
        with open(target, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "// hand-written filter\n")
        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))

    def test_existing_filter_elsewhere_is_not_mounted_twice(self):
        self._project("spring")
        self._write("src/main/java/com/example/demo/legacy/OumvSandboxFilter.java",
                    "package com.example.demo.legacy;\n\npublic class OumvSandboxFilter {}\n")
        before = _snapshot(self.ws)
        applied = self._apply()
        action = next(a for a in applied["actions"] if a["kind"] == "sidecar")
        self.assertEqual(action["middleware"]["status"], "already_present")
        self.assertIn("legacy", action["middleware"]["reason"])
        after_apply = {
            key: value for key, value in _snapshot(self.ws).items()
            if not key.startswith(".tokensafe" + os.sep)
        }
        self.assertEqual(before, after_apply)
        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))

    def test_plan_never_downloads_the_middleware(self):
        self._project("spring")
        with patch.object(inject_middleware, "ensure_middleware", side_effect=AssertionError("network in plan")), \
                patch.object(auto_inject, "ensure_sidecar", side_effect=AssertionError("network in plan")):
            planned = auto_inject.plan(self.ws)
        action = next(a for a in planned["actions"] if a["kind"] == "sidecar")
        self.assertEqual(action["middleware"]["status"], "ready")
        self.assertTrue(action["writes_repo"])

    def test_manual_flask_recipe_writes_nothing(self):
        self._project("flask")
        before = _snapshot(self.ws)
        applied = self._apply()
        kinds = [action["kind"] for action in applied["actions"]]
        self.assertIn("python_manual_mount", kinds)
        # The recipe itself writes no source file; only engine-owned .tokensafe
        # metadata may appear, and revert removes it too.
        after_apply = {
            key: value
            for key, value in _snapshot(self.ws).items()
            if not key.startswith(".tokensafe" + os.sep)
        }
        self.assertEqual(before, after_apply)
        auto_inject.revert(self.ws)
        self.assertEqual(before, _snapshot(self.ws))


if __name__ == "__main__":
    unittest.main()
