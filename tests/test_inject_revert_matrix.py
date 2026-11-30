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

from src import auto_inject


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
        else:
            raise AssertionError(f"unknown matrix project {kind}")

    def _apply(self):
        with patch.object(auto_inject, "_ensure_go_dependency", return_value=None), \
                patch.object(auto_inject, "_go_tidy", return_value=(True, "")), \
                patch.object(auto_inject, "_go_build", return_value=(True, "")), \
                patch.object(auto_inject, "_ensure_dotnet_dependency", return_value=(None, False)), \
                patch.object(auto_inject, "_dotnet_build", return_value=(True, "")):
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
