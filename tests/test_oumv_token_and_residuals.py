"""OUMV residuals: spawned-runtime tokens, write locks, requestId/cancel,
out-of-repo policy and backups, multi-line destructured props."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tokensafe import oumv_home, oumv_policy
from tokensafe import oumv_gateway as gw
from tokensafe.oumv_gateway import OUMVGateway

URL = "http://127.0.0.1:59999/__oumv/rpc"


def _version(text: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Base(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_resid_ws_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="ts_resid_home_"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = patch.dict(os.environ, {"TOKENSAFE_HOME": self.home}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ("TOKENSAFE_OUMV_AUTH_TOKEN", "OUMV_TOKEN"):
            os.environ.pop(name, None)
        OUMVGateway._workspace_states.clear()
        OUMVGateway._port_liveness.clear()
        self.addCleanup(OUMVGateway._workspace_states.clear)

    def write(self, rel, text):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def offline(self):
        return patch.object(OUMVGateway, "_resolve_client_url",
                            side_effect=RuntimeError("No live OUMV runtime detected"))

    def write_policy(self, data, repo=False):
        path = os.path.join(self.ws, ".tokensafe", "oumv.json") if repo else oumv_home.policy_file(self.ws)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))
        return path


# --------------------------------------------------------------------------- #
# Task 1: session token for spawned runtimes
# --------------------------------------------------------------------------- #

class SessionTokenTest(_Base):
    def test_fresh_token_reaches_every_adapter_input_and_the_token_file(self):
        env, argv = oumv_policy.with_session_token({}, [self.ws], "backend", argv=["uvicorn", "app:app"])
        token = env["TOKENSAFE_OUMV_AUTH_TOKEN"]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(env["OUMV_TOKEN"], token)  # PHP sidecar
        self.assertEqual(argv, ["uvicorn", "app:app"])
        path = oumv_home.session_token_file(self.ws)
        self.assertTrue(path.startswith(os.path.join(self.home, "tokens")))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(oumv_home.read_session_token(self.ws, "backend"), token)
        # Two launches never share a token.
        env2, _ = oumv_policy.with_session_token({}, [self.ws], "backend")
        self.assertNotEqual(env2["TOKENSAFE_OUMV_AUTH_TOKEN"], token)

    def test_java_gets_the_token_in_env_never_on_argv_and_a_user_token_is_kept(self):
        env, argv = oumv_policy.with_session_token({}, [self.ws], "backend",
                                                   argv=["java", "OumvSpring.java", "--root", "."])
        token = oumv_home.read_session_token(self.ws, "backend")
        self.assertEqual(argv, ["java", "OumvSpring.java", "--root", "."])
        self.assertNotIn("--token", argv)
        self.assertNotIn(token, " ".join(argv))
        self.assertEqual(env["TOKENSAFE_OUMV_AUTH_TOKEN"], token)
        self.assertEqual(env["OUMV_TOKEN"], token)

        env, argv = oumv_policy.with_session_token({"TOKENSAFE_OUMV_AUTH_TOKEN": "mine"}, [self.ws], "backend",
                                                   argv=["java", "X.java"])
        self.assertEqual(env["TOKENSAFE_OUMV_AUTH_TOKEN"], "mine")
        self.assertEqual(argv, ["java", "X.java"])
        self.assertEqual(oumv_home.read_session_token(self.ws, "backend"), "mine")

        env, argv = oumv_policy.with_session_token({}, [self.ws], "backend",
                                                   argv=["java", "X.java", "--token", "flagged"])
        self.assertEqual(argv.count("--token"), 1)
        self.assertEqual(env["OUMV_TOKEN"], "flagged")

    def test_run_backend_execs_with_a_token_and_never_prints_it(self):
        from tokensafe import cli

        captured = {}

        def fake_exec(path, argv, env):
            captured.update(path=path, argv=argv, env=env)
            raise SystemExit(0)

        cwd = os.getcwd()
        os.chdir(self.ws)
        self.addCleanup(os.chdir, cwd)
        with patch("tokensafe.cli.shutil.which", return_value="/usr/bin/php"), \
                patch("tokensafe.cli.os.execvpe", side_effect=fake_exec), \
                patch("tokensafe.oumv_policy.current", return_value=("full", "solo")), \
                patch("builtins.print") as printed:
            with self.assertRaises(SystemExit):
                cli.main(["run-backend", "php", "-S", "127.0.0.1:7332", "oumv-php", "--root", self.ws])
        token = captured["env"]["OUMV_TOKEN"]
        self.assertEqual(oumv_home.read_session_token(self.ws, "backend"), token)
        self.assertNotIn(token, " ".join(str(c) for c in printed.call_args_list))

    def _run_backend(self, tool_path, argv):
        from tokensafe import cli

        captured = {}

        def fake_exec(path, exec_argv, env):
            captured.update(path=path, argv=exec_argv, env=env)
            raise SystemExit(0)

        cwd = os.getcwd()
        os.chdir(self.ws)
        self.addCleanup(os.chdir, cwd)
        with patch("tokensafe.cli.shutil.which", return_value=tool_path), \
                patch("tokensafe.cli.os.execvpe", side_effect=fake_exec), \
                patch("tokensafe.auto_inject.ensure_python_autoload", return_value=None), \
                patch("tokensafe.oumv_policy.current", return_value=("full", "solo")), \
                patch("builtins.print"):
            with self.assertRaises(SystemExit):
                cli.main(["run-backend", *argv])
        return captured

    def test_run_backend_java_passes_the_token_in_env_not_argv(self):
        captured = self._run_backend("/usr/bin/java",
                                     ["java", "OumvSpring.java", "--root", self.ws, "--port", "7331"])
        token = captured["env"]["TOKENSAFE_OUMV_AUTH_TOKEN"]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(captured["argv"], ["java", "OumvSpring.java", "--root", self.ws, "--port", "7331"])
        self.assertNotIn("--token", captured["argv"])
        self.assertFalse(any(token in str(arg) for arg in captured["argv"]))
        self.assertEqual(oumv_home.read_session_token(self.ws, "backend"), token)

    def test_run_backend_dotnet_gets_the_env_token(self):
        captured = self._run_backend("/usr/local/bin/dotnet", ["dotnet", "run"])
        token = captured["env"]["TOKENSAFE_OUMV_AUTH_TOKEN"]
        self.assertTrue(token)
        self.assertEqual(captured["argv"], ["dotnet", "run"])
        self.assertEqual(oumv_home.read_session_token(self.ws, "backend"), token)

    def test_dev_runs_vite_with_the_token_in_env_only(self):
        from tokensafe import cli

        captured = {}

        def fake_run(cmd, cwd=None, env=None, **_kwargs):
            captured.update(cmd=cmd, cwd=cwd, env=env)
            return type("Done", (), {"returncode": 0})()

        stack = {"frontend": {"framework": "react", "vite": True, "root": "."}, "packages": []}
        with patch("tokensafe.retrofit.detect_project_stack", return_value=stack), \
                patch("tokensafe.retrofit.resolve_zero_footprint_vite_command",
                      return_value=(["npx", "tokensafe-ui", "dev", self.ws], "test")), \
                patch("tokensafe.cli.subprocess.run", side_effect=fake_run), \
                patch("tokensafe.oumv_policy.current", return_value=("full", "solo")), \
                patch("builtins.print") as printed:
            with self.assertRaises(SystemExit) as done:
                cli.main(["dev", self.ws])
        self.assertEqual(done.exception.code, 0)
        token = captured["env"]["TOKENSAFE_OUMV_AUTH_TOKEN"]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(captured["env"]["OUMV_TOKEN"], token)
        self.assertFalse(any(token in str(arg) for arg in captured["cmd"]))
        self.assertEqual(oumv_home.read_session_token(self.ws, "frontend"), token)
        self.assertNotIn(token, " ".join(str(c) for c in printed.call_args_list))

    def test_gateway_sends_the_recorded_token_when_the_descriptor_has_none(self):
        oumv_home.record_session_token(self.ws, "backend", "recorded-token")
        desc = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(desc), exist_ok=True)
        with open(desc, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": self.ws, "backend": {"url": URL}}, fh)
        os.chmod(desc, 0o600)
        seen = []

        def fake_handshake(url, token=None):
            seen.append(token)
            return {"protocolVersion": "1.6.0", "runtimeInfo": {"name": "php"}}

        with patch.object(OUMVGateway, "_handshake", side_effect=fake_handshake):
            st = OUMVGateway._check_workspace_runtime_files(self.ws)
        self.assertEqual(seen, ["recorded-token"])
        self.assertEqual(st["be"]["sessionToken"], "recorded-token")

    def test_descriptor_token_wins_over_the_recorded_one(self):
        oumv_home.record_session_token(self.ws, "backend", "recorded-token")
        desc = OUMVGateway.global_runtime_file(self.ws)
        os.makedirs(os.path.dirname(desc), exist_ok=True)
        with open(desc, "w", encoding="utf-8") as fh:
            json.dump({"workspaceRoot": self.ws, "backend": {"url": URL, "sessionToken": "desc-token"}}, fh)
        os.chmod(desc, 0o600)
        with patch.object(OUMVGateway, "_handshake",
                          return_value={"runtimeInfo": {}}) as hs:
            OUMVGateway._check_workspace_runtime_files(self.ws)
        hs.assert_called_with(URL, "desc-token")


# --------------------------------------------------------------------------- #
# Task 2: per-file advisory write lock
# --------------------------------------------------------------------------- #

class WriteLockTest(_Base):
    def test_lock_file_location_and_exclusion(self):
        target = self.write("a.py", "a = 1\n")
        lock = oumv_home.lock_path_for(target)
        self.assertRegex(os.path.basename(lock), r"^[0-9a-f]{16}\.lock$")
        self.assertEqual(os.path.dirname(lock), os.path.join(self.home, "locks"))
        with oumv_home.file_write_lock(target):
            with self.assertRaises(TimeoutError):
                with oumv_home.file_write_lock(target, timeout=0.1):
                    pass
        with oumv_home.file_write_lock(target, timeout=0.1):
            pass  # released

    def _assert_waits_for_lock(self, target, fn):
        done = threading.Event()
        box = {}

        def run():
            try:
                box["res"] = fn()
            except Exception as exc:  # pragma: no cover - surfaced below
                box["err"] = exc
            done.set()

        with oumv_home.file_write_lock(target):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            self.assertFalse(done.wait(0.3), "writer did not wait for the lock")
        self.assertTrue(done.wait(10))
        self.assertNotIn("err", box, box.get("err"))
        return box["res"]

    def test_offline_mutate_holds_the_lock(self):
        target = self.write("m.py", "x = 1\n")
        with self.offline():
            res = self._assert_waits_for_lock(target, lambda: OUMVGateway.mutate(
                path="m.py", replacement="x = 2\n", expected_version=_version("x = 1\n"), workspace_dir=self.ws))
        self.assertTrue(res["success"])

    def test_apply_edits_holds_the_lock(self):
        from tokensafe.batch_editor import execute_batch_edits
        target = self.write("b.py", "y = 1\n")
        res = self._assert_waits_for_lock(target, lambda: execute_batch_edits(
            [{"path": "b.py", "hunks": [{"target": "y = 1", "replacement": ["y = 2"]}]}], cwd=self.ws))
        self.assertTrue(res["success"], res)
        with open(target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "y = 2\n")

    def test_apply_edits_refuses_a_file_changed_after_its_read(self):
        from tokensafe import batch_editor
        target = self.write("c.py", "z = 1\n")
        real = batch_editor._apply_hunk_to_text

        def racing(*args, **kwargs):
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("z = 99\n")  # an external editor, which takes no lock
            return real(*args, **kwargs)

        with patch.object(batch_editor, "_apply_hunk_to_text", side_effect=racing):
            res = batch_editor.execute_batch_edits(
                [{"path": "c.py", "hunks": [{"target": "z = 1", "replacement": ["z = 2"]}]}], cwd=self.ws)
        self.assertFalse(res["success"])
        self.assertIn("changed on disk", json.dumps(res))
        with open(target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "z = 99\n")


# --------------------------------------------------------------------------- #
# Task 3: requestId on every RPC, in-flight registry, cancel last
# --------------------------------------------------------------------------- #

class RequestIdCancelTest(_Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.release = threading.Event()
        self.entered = threading.Event()

        def fake_send(req, endpoint_url, timeout):
            body = json.loads(req.data.decode("utf-8"))
            self.sent.append(body)
            if body["method"] == "oumv/cancel":
                return {"cancelled": True}
            if body["method"] == "oumv/observe":
                self.entered.set()
                self.release.wait(10)
            return {"ok": True}

        patcher = patch.object(OUMVGateway, "_rpc_send", side_effect=fake_send)
        patcher.start()
        self.addCleanup(patcher.stop)
        url_patch = patch.object(OUMVGateway, "_resolve_client_url", return_value=URL)
        url_patch.start()
        self.addCleanup(url_patch.stop)

    def _observe_in_thread(self, **kwargs):
        box = {}
        worker = threading.Thread(target=lambda: box.update(res=OUMVGateway.observe(
            level="L1", target="App", workspace_dir=self.ws, **kwargs)), daemon=True)
        worker.start()
        self.assertTrue(self.entered.wait(5))
        return worker, box

    def test_caller_request_id_is_sent_registered_and_cancelled_by_last(self):
        worker, box = self._observe_in_thread(request_id="rid-123")
        self.assertEqual(OUMVGateway.inflight(self.ws)[-1]["requestId"], "rid-123")
        res = OUMVGateway.cancel(target="last", workspace_dir=self.ws)
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["requestId"], "rid-123")
        cancel_msg = [b for b in self.sent if b["method"] == "oumv/cancel"][0]
        self.assertEqual(cancel_msg["params"], {"requestId": "rid-123"})
        self.release.set()
        worker.join(5)
        observe_msg = [b for b in self.sent if b["method"] == "oumv/observe"][0]
        self.assertEqual(observe_msg["params"]["requestId"], "rid-123")
        self.assertEqual(box["res"]["requestId"], "rid-123")
        self.assertEqual(OUMVGateway.inflight(self.ws), [])

    def test_generated_request_id_and_nothing_in_flight(self):
        self.release.set()
        res = OUMVGateway.observe(level="L1", target="App", workspace_dir=self.ws)
        self.assertRegex(res["requestId"], r"^[0-9a-f-]{36}$")
        observe_msg = [b for b in self.sent if b["method"] == "oumv/observe"][0]
        self.assertEqual(observe_msg["params"]["requestId"], res["requestId"])
        idle = OUMVGateway.cancel(target="last", workspace_dir=self.ws)
        self.assertFalse(idle["cancelled"])
        self.assertFalse(any(b["method"] == "oumv/cancel" for b in self.sent))

    def test_registry_is_per_workspace(self):
        worker, _ = self._observe_in_thread(request_id="ws-a")
        other = tempfile.mkdtemp(prefix="ts_resid_other_")
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        self.assertIsNone(OUMVGateway.last_inflight(other))
        self.release.set()
        worker.join(5)

    def test_handshake_carries_no_request_id(self):
        self.sent.clear()
        OUMVGateway._handshake(URL)
        self.assertEqual(self.sent[0]["method"], "oumv/handshake")
        self.assertNotIn("requestId", self.sent[0]["params"])

    def test_mcp_handler_forwards_request_id(self):
        from tokensafe import mcp_server
        self.release.set()
        with patch.object(mcp_server, "_oumv_workspace_arg", return_value=(self.ws, None)):
            out = mcp_server.handle_tool_call("oumv", {"action": "observe", "level": "L1", "target": "App",
                                                       "requestId": "from-agent", "workspace_dir": self.ws})
        self.assertIn("from-agent", json.dumps(out))
        self.assertEqual(self.sent[-1]["params"]["requestId"], "from-agent")


# --------------------------------------------------------------------------- #
# Task 4: authoritative policy outside the repo
# --------------------------------------------------------------------------- #

class OutOfRepoPolicyTest(_Base):
    def test_out_of_repo_deny_wins_over_repo_allow(self):
        self.write("p.py", "p = 1\n")
        self.write_policy({"permissions": {"mutate": True}}, repo=True)
        path = self.write_policy({"permissions": {"mutate": False}})
        self.assertTrue(path.startswith(os.path.join(self.home, "policy")))
        with self.offline(), self.assertRaises(RuntimeError) as ctx:
            OUMVGateway.mutate(path="p.py", replacement="p = 2\n", expected_version=_version("p = 1\n"),
                               workspace_dir=self.ws)
        self.assertIn("-32007", str(ctx.exception))
        self.assertIn(path, str(ctx.exception))

    def test_repo_deny_still_applies(self):
        self.write_policy({"permissions": {"mutate": False}}, repo=True)
        with self.offline(), self.assertRaises(RuntimeError):
            OUMVGateway.mutate(path="p.py", replacement="p = 2\n", workspace_dir=self.ws)

    def test_corrupt_authoritative_policy_fails_closed(self):
        self.write_policy("{not json")
        with self.offline(), self.assertRaises(RuntimeError) as ctx:
            OUMVGateway.mutate(path="p.py", replacement="p = 2\n", workspace_dir=self.ws)
        self.assertIn("unreadable", str(ctx.exception))

    def test_policy_file_is_not_a_write_target(self):
        self.write_policy({"permissions": {"mutate": False}}, repo=True)
        for call in (
            lambda: OUMVGateway.mutate(path=".tokensafe/oumv.json", replacement="{}", workspace_dir=self.ws),
            lambda: OUMVGateway.preview(path=".tokensafe/oumv.json", replacement="{}", workspace_dir=self.ws),
            lambda: OUMVGateway.preview(path="x.py", batch=[{"path": ".tokensafe/OUMV.json"}],
                                        workspace_dir=self.ws),
        ):
            with self.offline(), self.assertRaises(RuntimeError) as ctx:
                call()
            self.assertIn(oumv_home.policy_file(self.ws), str(ctx.exception))

        from tokensafe.batch_editor import execute_batch_edits
        res = execute_batch_edits([{"path": ".tokensafe/oumv.json", "create": "{}", "overwrite": True}], cwd=self.ws)
        self.assertFalse(res["success"])
        self.assertIn(oumv_home.policy_file(self.ws), json.dumps(res))
        with open(os.path.join(self.ws, ".tokensafe", "oumv.json"), encoding="utf-8") as fh:
            self.assertIn('"mutate": false', fh.read())

    def test_verify_build_preview_are_gated(self):
        self.write_policy({"permissions": {"verify": False, "build": False, "preview": False}})
        with patch.object(OUMVGateway, "_resolve_client_url", return_value=URL), \
                patch.object(OUMVGateway, "_rpc_call") as rpc:
            for call in (
                lambda: OUMVGateway.verify(target="GET /api/x", workspace_dir=self.ws),
                lambda: OUMVGateway.build(command="npm test", workspace_dir=self.ws),
                lambda: OUMVGateway.preview(path="x.py", replacement="x = 1\n", workspace_dir=self.ws),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    call()
                self.assertIn("-32007", str(ctx.exception))
            rpc.assert_not_called()

    def test_offline_static_verify_executes_nothing_and_stays_allowed(self):
        self.write("v.py", "v = 1\n")
        self.write_policy({"permissions": {"verify": False}})
        with self.offline():
            res = OUMVGateway.verify(target="v.py", workspace_dir=self.ws)
        self.assertIsInstance(res, dict)


# --------------------------------------------------------------------------- #
# Task 5: backups outside the repo
# --------------------------------------------------------------------------- #

class BackupLocationTest(_Base):
    def test_backup_lands_in_tokensafe_home_and_is_pruned_there(self):
        self.write("k.py", "k = 1\n")
        with self.offline():
            res = OUMVGateway.mutate(path="k.py", replacement="k = 2\n", expected_version=_version("k = 1\n"),
                                     workspace_dir=self.ws)
        backup = res["backupPath"]
        self.assertEqual(os.path.dirname(backup), oumv_home.backup_dir(self.ws))
        self.assertTrue(os.path.dirname(backup).startswith(os.path.join(self.home, "backups")))
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".tokensafe", "backups")))
        # path_tag naming from c486848: <digest>_<path_tag>-<basename>.bak
        self.assertRegex(os.path.basename(backup), r"^[0-9a-f]{8}_[0-9a-f]{8}-k\.py\.bak$")
        old = time.time() - 40 * 86400
        os.utime(backup, (old, old))
        self.assertIn(backup, OUMVGateway.prune_backups(self.ws))


# --------------------------------------------------------------------------- #
# Task 6: multi-line destructured props
# --------------------------------------------------------------------------- #

class MultiLinePropsTest(unittest.TestCase):
    def test_multiline_destructuring_with_nesting_comments_and_strings(self):
        from tokensafe.oumv_brief import _extract_public_props
        code = (
            "export function Card({\n"
            "  title,            // heading, shown first\n"
            "  size = 'md',\n"
            "  items = [1, 2],\n"
            "  onPick = (a, b) => a + b,\n"
            "  style = { color: 'red', margin: 0 },\n"
            "  /* legacy, kept */ label: string = \"a,b}\",\n"
            "  map = new Map<string, number>(),\n"
            "  ...rest\n"
            "}: CardProps) {\n  return null\n}\n"
        )
        props = _extract_public_props(code, ["Card"])
        self.assertEqual(props["source"], "destructured_params")
        names = [m["name"] for m in props["members"]]
        self.assertEqual(names, ["title", "size", "items", "onPick", "style", "label", "map"])
        by = {m["name"]: m for m in props["members"]}
        self.assertFalse(by["title"]["optional"])
        self.assertTrue(by["size"]["optional"])
        self.assertEqual(by["label"]["type"], "string")

    def test_function_body_is_not_mistaken_for_props(self):
        from tokensafe.oumv_brief import _extract_public_props
        code = "function Foo(props) {\n  const a = 1,\n    b = 2\n  return a\n}\n"
        self.assertIsNone(_extract_public_props(code, ["Foo"]))

    def test_single_line_behaviour_is_unchanged(self):
        from tokensafe.oumv_brief import _extract_public_props
        props = _extract_public_props("const Bar = memo(({ a, b = 2 }) => null)", ["Bar"])
        self.assertEqual([(m["name"], m["optional"]) for m in props["members"]], [("a", False), ("b", True)])


if __name__ == "__main__":
    unittest.main()
