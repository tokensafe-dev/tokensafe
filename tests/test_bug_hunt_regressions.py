"""Regression tests for Bug Hunt Suites 1+2+3 fixes."""
import subprocess
from pathlib import Path

from tokensafe.batch_editor import execute_batch_edits
from tokensafe.batch_search import execute_batch_search
from tokensafe.guard import TokenSafeGuard
from tokensafe.mcp.read_tools import _blocked_sensitive_read_path, is_sensitive_credential_basename
from tokensafe.review_gate import run_deterministic_gate
from tokensafe.review_router import assess_risk
from tokensafe.syntax_guard import check_syntax


def test_sensitive_env_suffix_variants():
    assert is_sensitive_credential_basename("config/prod.env") is True
    assert is_sensitive_credential_basename("staging.env") is True
    assert is_sensitive_credential_basename(".env.local") is True
    assert is_sensitive_credential_basename(".ENV") is True
    assert is_sensitive_credential_basename("prod.env.example") is False
    assert is_sensitive_credential_basename(".env.sample") is False
    assert is_sensitive_credential_basename(".env.template") is False
    assert _blocked_sensitive_read_path("/tmp/demo/config/prod.env") is not None


def test_batch_editor_blocks_sensitive_files(tmp_path):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "sub"
    sub.mkdir()
    for rel, content in [
        ("sub/.env.local", "SECRET=1\n"),
        ("config/prod.env", "PROD=1\n"),
        (".npmrc", "//registry.npmjs.org/:_authToken=fake\n"),
        ("credentials.json", '{"k":"v"}\n'),
        ("id_rsa", "fake\n"),
    ]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        res = execute_batch_edits(
            [{"path": rel, "hunks": [{"target": [content.splitlines()[0]], "replacement": ["PWN=1"]}]}],
            cwd=str(tmp_path),
            allow_unread_range=True,
        )
        assert not res["success"], f"Expected {rel} to be blocked: {res}"
        assert p.read_text(encoding="utf-8") == content


def test_guard_blocks_obfuscated_secret_reads():
    blocked_cmds = [
        "base64 .env",
        "cp .env /tmp/x",
        'python3 -c "print(open(\'.env\').read())"',
        'node -e "console.log(require(\'fs\').readFileSync(\'.env\',\'utf8\'))"',
        "awk '{print}' .env",
        "sed -n '1,5p' .env",
        "grep . .env",
        "strings .env",
        "xxd .env",
        "printenv",
        "env | grep SECRET",
        "cat config/prod.env",
    ]
    for cmd in blocked_cmds:
        res = TokenSafeGuard.inspect_command(cmd)
        assert res.blocked, f"Expected blocked for: {cmd}"

    # Ensure benign commands are not false-positived
    for safe in ["env FOO=bar pytest -q", "printenv HOME", "cat .env.example", "echo hello"]:
        res = TokenSafeGuard.inspect_command(safe)
        assert not res.blocked, f"Unexpected block for: {safe} ({res.reason})"


def test_python_utf8_bom_syntax_and_edit(tmp_path):
    (tmp_path / ".git").mkdir()
    src = "\ufeffdef alpha():\r\n    return 1\r\n"
    fp = tmp_path / "bom_crlf.py"
    fp.write_bytes(src.encode("utf-8"))
    syn = check_syntax(str(fp), src)
    assert syn["status"] == "passed", syn
    res = execute_batch_edits(
        [{"path": "bom_crlf.py", "hunks": [{"target": ["    return 1"], "replacement": ["    return 2"]}]}],
        cwd=str(tmp_path),
        allow_unread_range=True,
    )
    assert res["success"], res
    after = fp.read_bytes()
    assert after.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in after
    assert b"return 2" in after


def test_review_non_utf8_and_staged_env_and_bom(tmp_path):
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    # Non-UTF-8 + BOM Python
    subprocess.run(["git", "checkout", "-b", "feat"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "latin1.txt").write_bytes(b"caf\xe9\n")
    (tmp_path / "bom.py").write_bytes(b"\xef\xbb\xbfdef ok():\r\n    return 1\r\n")
    (tmp_path / ".env").write_text("DB_PASS=dummy\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "latin1.txt", "bom.py", ".env"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "mixed"], cwd=tmp_path, check=True, capture_output=True)

    assessment = assess_risk(str(tmp_path), base="main", head="HEAD")
    evidence, findings = run_deterministic_gate(str(tmp_path), assessment)
    assert evidence.syntax_check == "passed", findings
    assert evidence.secret_scan == "failed", findings
    assert any(f.file == ".env" and f.category == "secret" and f.severity == "blocker" for f in findings)


def test_batch_search_scope_directory_fallback(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("def needle_bug_hunt_xyz():\n    return 42\n", encoding="utf-8")
    res = execute_batch_search([{"query": "needle_bug_hunt_xyz", "scope": "src"}], cwd=str(tmp_path))
    assert "app.py" in str(res), res
