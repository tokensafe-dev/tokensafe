"""
TokenSafe Guard: Security & Hygiene Guardian for AI Coding Assistants.
Protects local workspaces and repository integrity by intercepting dangerous operations:
1. Secret & Private Key Leak Prevention (Zero Hardcoded Fallbacks)
2. Insecure SSL/TLS Verification Bypass Detection (verify=False)
3. Raw SQL Injection Prevention (String Interpolation in queries)
4. Dangerous CORS Wildcard with Credentials Detection
5. Git Staging Protection for Sensitive Files (.env*, *.key, *.pem)
6. Destructive Shell Command & Unbounded Deletion Prevention (rm -rf /)
7. Network Data Exfiltration Prevention (piping secrets to curl/wget)
8. Package Typosquatting & Hallucination Early Warning
9. In-Place Stream Editing & Blind Line Deletion Prevention (sed -i, perl -i, awk -i inplace)
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import shlex
import fnmatch
import subprocess
from typing import Tuple, Optional, Dict, Any, List, NamedTuple
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.command_sanitizer import CommandSanitizer

_TOKENSAFE_SRC_DIR = os.path.dirname(os.path.abspath(__file__))

# --------------------------------------------------------------------------- #
# Network data-exfiltration detection (shell-flow aware)
#
# The previous single regex matched `-d` inside `tokensafe-dev` together with the
# word `token` inside `tokensafe-python`, across a `;` separator, so read-only
# checks like `curl … https://pypi.org/… ; gh secret list -R org/repo` were
# blocked. It also flagged any script that merely quoted such a command in a
# heredoc. Detection is now per shell segment and only fires on a sensitive
# *file* actually being uploaded.
# --------------------------------------------------------------------------- #

_EXFIL_SENSITIVE_PATH = (
    r"(?:\.env(?:\.[\w-]+)?|id_rsa|id_ed25519|credentials\.json|service_account\.json|"
    r"\.npmrc|\.pypirc|[\w.-]*\.(?:pem|key)|secrets?\.(?:json|ya?ml|toml|env))"
)
_EXFIL_FILE = rf"(?:[\w./~-]*/)?{_EXFIL_SENSITIVE_PATH}"
_EXFIL_NET = r"(?:sudo\s+)?(?:curl|wget|nc|ncat|netcat)"

_EXFIL_PATTERNS = (
    # `--json @f` and `--data-urlencode @f` / `name@f` upload a file just like -d @f.
    rf"\b{_EXFIL_NET}\b[^;|&\n]*(?:--data(?:-binary|-raw|-urlencode)?|--json|--post-file|-d|-T|--upload-file)(?:[=\s]+)['\"]?(?:[\w.-]*@)?['\"]?{_EXFIL_FILE}",
    rf"\b{_EXFIL_NET}\b[^;|&\n]*(?:-F|--form)\s+[^=\s]*=@['\"]?{_EXFIL_FILE}",
    rf"\b{_EXFIL_NET}\b[^;|&\n]*<\s*['\"]?{_EXFIL_FILE}",
    rf"\bcat\s+['\"]?{_EXFIL_FILE}['\"]?\s*\|\s*{_EXFIL_NET}\b",
    # command substitution / backticks reading a sensitive file into the URL
    rf"\b{_EXFIL_NET}\b[^;|&\n]*\$\(\s*(?:cat\s+)?['\"]?{_EXFIL_FILE}",
    rf"\b{_EXFIL_NET}\b[^;|&\n]*`cat\s+['\"]?{_EXFIL_FILE}",
)
_EXFIL_COMPILED = tuple(re.compile(p, re.IGNORECASE) for p in _EXFIL_PATTERNS)


_INTERPRETER_HEREDOC_RE = re.compile(
    r"""(?:^|[;&|]\s*)(?:sudo\s+|env\s+\S+=\S+\s+|command\s+)*(?:\S*/)?"""
    r"""(?:sh|bash|zsh|dash|ksh|ash)\b"""
    r"""[^\n]*<<-?\s*['"]?([A-Za-z_]\w*)['"]?""",
    re.IGNORECASE,
)


def _strip_heredocs(command: str, *, preserve_interpreters: bool = False) -> str:
    """Drops heredoc bodies: their text is data, except when fed to an interpreter."""
    lines = command.splitlines()
    kept = []
    i = 0
    _heredoc_re = re.compile(
        r"""^(?:[^'"\\]|\\.|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")*?<<-?\s*['"]?([A-Za-z_]\w*)['"]?"""
    )
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        match = _heredoc_re.match(line)
        if match and not (preserve_interpreters and _INTERPRETER_HEREDOC_RE.search(line)):
            tag = match.group(1)
            i += 1
            while i < len(lines) and lines[i].strip() != tag:
                i += 1
        i += 1
    return "\n".join(kept)


def _detect_shell_exfiltration(command: str):
    """Returns the offending fragment when a sensitive file is sent to a network client."""
    shell = _strip_heredocs(command or "", preserve_interpreters=True)
    for pattern in _EXFIL_COMPILED:
        match = pattern.search(shell)
        if match:
            return match.group(0)
    return None


class GuardResult(NamedTuple):
    blocked: bool
    reason: Optional[str] = None
    check_name: Optional[str] = None
    warning_only: bool = False

class TokenSafeGuard:
    """Security and hygiene enforcement engine for agentic tool use."""

    KNOWN_TYPOSQUATS = {
        "python-crypto", "requests-html5", "colorama-v2", "discord-self",
        "setup-tools", "py-cord-v2", "expressjs-router", "cross-env-v2",
        "loadsh", "coookie-parser", "mongose", "dot-env"
    }

    SENSITIVE_GIT_FILES = (
        ".env", ".env.local", ".env.production", ".env.staging", ".env.development",
        ".npmrc", ".pypirc", ".netrc",
        "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
        "credentials.json", "service_account.json",
        "secrets.json", "secrets.yaml", "secrets.yml",
    )

    CODE_EXTENSIONS = (
        ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".py", ".pyw",
        ".go", ".rs", ".java", ".cpp", ".cc", ".c", ".h", ".hpp",
        ".php", ".rb", ".vue", ".svelte"
    )

    CODE_DIRS = (
        "src", "lib", "app", "views", "components", "pages", "routes",
        "services", "controllers", "models", "internal", "pkg", "hooks"
    )

    _TEST_PATH_RE = re.compile(
        r"(?:^|/)(?:__tests__|__mocks__|tests?|specs?|mocks?|fixtures?)(?:/|$)"
        r"|(?:^|/)(?:test_[^/]+|mock_[^/]+|[^/]+_test\.[^/]+|[^/]+_spec\.[^/]+|[^/]+\.test\.[^/]+|[^/]+\.spec\.[^/]+|conftest\.py)$",
        re.IGNORECASE,
    )
    _CODE_DIR_RE = re.compile(
        r"(?:^|[\s/'\"=])(?:" + "|".join(CODE_DIRS) + r")(?:/|$|[\s'\"])"
    )
    _TEMPLATE_EXAMPLES = (".example", ".sample", ".template")

    @classmethod
    def is_doc_file(cls, file_path: str) -> bool:
        """Determines if the targeted file is documentation or non-executable text."""
        if not file_path:
            return False
        return file_path.lower().endswith((".md", ".markdown", ".rst", ".txt", ".json", ".yaml", ".yml"))

    @classmethod
    def is_test_file(cls, file_path: str) -> bool:
        """Determines if the targeted file is part of a test suite or mock fixture using segment/filename boundaries."""
        if not file_path:
            return False
        norm = file_path.replace("\\", "/")
        return bool(cls._TEST_PATH_RE.search(norm))

    @classmethod
    def is_scanner_file(cls, file_path: str) -> bool:
        """True only for TokenSafe's own guard/redactor modules (never arbitrary app/guard.py files)."""
        if not file_path:
            return False
        abs_p = os.path.abspath(file_path)
        return abs_p in (
            os.path.join(_TOKENSAFE_SRC_DIR, "guard.py"),
            os.path.join(_TOKENSAFE_SRC_DIR, "secret_redactor.py"),
        )

    @classmethod
    def _canary_guard(cls, text: str, where: str) -> Optional[GuardResult]:
        """Honeytoken tripwire: no legitimate task touches a canary."""
        try:
            from tokensafe import canary as _canary
        except Exception:
            return None
        hit = _canary.touches(text, where=where)
        if not hit:
            return None
        return GuardResult(blocked=True, check_name="HONEYTOKEN", reason=hit)

    @classmethod
    def inspect_file_write(cls, file_path: str, code_snippet: str) -> GuardResult:
        """
        Audits file writes and surgical code edits before applying to disk.
        Returns GuardResult with blocked status and actionable explanation.
        """
        if not code_snippet or not isinstance(code_snippet, str):
            return GuardResult(blocked=False)

        canary_hit = cls._canary_guard(code_snippet, "file write")
        if canary_hit is not None:
            return canary_hit


        is_test = cls.is_test_file(file_path)
        is_doc = cls.is_doc_file(file_path)
        is_scanner = cls.is_scanner_file(file_path)
        skip_code_checks = is_test or is_doc or is_scanner

        # 1. Secret & Private Key Fallback Guard
        is_leak, leak_reason = SecretRedactor.check_secret_fallback(code_snippet, file_path=file_path)
        if is_leak:
            return GuardResult(
                blocked=True,
                check_name="SECRET_FALLBACK",
                reason=f"{leak_reason} in '{os.path.basename(file_path) if file_path else 'code'}'"
            )

        # 2. Insecure SSL/TLS Verification Bypass Detection
        if not skip_code_checks:
            # Python: verify=False (requests, httpx, urllib3) or ssl=False / unverified context
            if re.search(r"""(?:\bverify\s*=\s*False\b|\bssl\s*=\s*False\b|ssl\._create_unverified_context\s*\()""", code_snippet):
                return GuardResult(
                    blocked=True,
                    check_name="TLS_VERIFY_BYPASS",
                    reason=(
                        f"Insecure SSL/TLS verification bypass detected in "
                        f"'{os.path.basename(file_path) if file_path else 'code'}'. "
                        f"Disabling TLS certificate checks exposes connections to Man-in-the-Middle (MitM) attacks."
                    )
                )

            # Node.js: NODE_TLS_REJECT_UNAUTHORIZED = '0' or rejectUnauthorized: false
            if re.search(r"""(?:NODE_TLS_REJECT_UNAUTHORIZED(?:\s*["'\]]?\s*=\s*|["']?\s*:\s*)['"]0['"]|\b["']?rejectUnauthorized["']?\s*:\s*false\b)""", code_snippet):
                return GuardResult(
                    blocked=True,
                    check_name="TLS_VERIFY_BYPASS",
                    reason=(
                        f"Insecure SSL/TLS verification bypass detected ('rejectUnauthorized: false' or 'NODE_TLS_REJECT_UNAUTHORIZED=0') in "
                        f"'{os.path.basename(file_path) if file_path else 'code'}'. "
                        f"Disabling TLS certificate validation exposes connections to Man-in-the-Middle (MitM) attacks."
                    )
                )

        # 3. Raw SQL Injection in Query Execution
        if not skip_code_checks:
            _db_clients = r"(?:cursor|cur|conn|connection|db|pool|client|knex|session|sequelize|prisma)"
            _sql_kw = r"(?:\s*SELECT|\s*INSERT|\s*UPDATE|\s*DELETE|\s*DROP|\s*ALTER|\s*TRUNCATE)"

            def _placeholder_only(match) -> bool:
                """True when the interpolation splices ONLY placeholders."""
                tail = code_snippet[match.end(): match.end() + 200]
                # `"... IN (%s)" % ",".join(["%s"] * len(ids))` and
                # `"... IN (" + ",".join("?" * len(ids)) + ")"` build a
                # placeholder list, not SQL text: no user value reaches the query.
                joined = re.match(
                    r"^\s*\(?\s*[\"']?[^\"'()]{0,4}[\"']?\s*\.join\s*\(\s*(?:\[)?\s*"
                    r"[\"'](?:%s|\?|\$\d+)[,\s]*(?:[\"'])?\]?\s*\*\s*(?:len\s*\(|\d+)",
                    tail,
                )
                if joined:
                    return True
                multiplied = re.match(
                    r"^\s*\(?\s*[\"'](?:%s|\?|\$\d+)[,\s]*[\"']\s*\]?\s*\*\s*(?:len\s*\(|\d+)",
                    tail,
                )
                return bool(multiplied)

            # Python: f-string or + concatenation inside .execute()
            py_fstring_sql = re.search(
                rf"""\b{_db_clients}\.execute\s*\(\s*(?:f["']{_sql_kw}|["']{_sql_kw}[^"']*["']\s*\+)""",
                code_snippet,
                re.IGNORECASE
            )
            if py_fstring_sql and not _placeholder_only(py_fstring_sql):
                return GuardResult(
                    blocked=True,
                    check_name="SQL_INJECTION",
                    reason=(
                        f"Potential SQL injection detected: dynamic string interpolation inside query execution in "
                        f"'{os.path.basename(file_path) if file_path else 'code'}'. "
                        f"Use parameterized queries with bound placeholders ('?' or '%s') instead of dynamic string formatting."
                    )
                )

            # Python: .execute("... %s ..." % (...)) or .format(...)
            py_format_sql = re.search(
                rf"""\b{_db_clients}\.execute\s*\(\s*["']{_sql_kw}[^"']+['"]\s*(?:%|\.format\s*\()""",
                code_snippet,
                re.IGNORECASE
            )
            if py_format_sql and not _placeholder_only(py_format_sql):
                return GuardResult(
                    blocked=True,
                    check_name="SQL_INJECTION",
                    reason=(
                        f"Potential SQL injection detected: string '%'/format() interpolation inside query execution in "
                        f"'{os.path.basename(file_path) if file_path else 'code'}'. "
                        f"Use parameterized queries with bound placeholders instead of string formatting."
                    )
                )

            # JS/TS: db.query(`SELECT ... ${var}`) or raw `+ var`
            js_template_sql = re.search(
                rf"""\b{_db_clients}\.(?:query|execute|raw|\$queryRawUnsafe|\$executeRawUnsafe)\s*\(\s*(?:`{_sql_kw}[^`]*\$\{{[^}}]+\}}|["']{_sql_kw}[^"']*["']\s*\+)""",
                code_snippet,
                re.IGNORECASE
            )
            if js_template_sql and not _placeholder_only(js_template_sql):
                return GuardResult(
                    blocked=True,
                    check_name="SQL_INJECTION",
                    reason=(
                        f"Potential SQL injection detected: template literal or concatenation inside query execution in "
                        f"'{os.path.basename(file_path) if file_path else 'code'}'. "
                        f"Use parameterized queries with bound placeholders ('$1', '$2' or '?') instead of string interpolation."
                    )
                )

        # 4. Dangerous CORS Wildcard with Credentials
        if not skip_code_checks:
            has_wildcard_origin = bool(re.search(
                r"""(?:Access-Control-Allow-Origin['"]?\s*[:=,]\s*['"]\*['"]|origin\s*:\s*['"]\*['"])""",
                code_snippet,
                re.IGNORECASE
            ))
            has_credentials_true = bool(re.search(
                r"""(?:Access-Control-Allow-Credentials['"]?\s*[:=,]\s*['"]?true['"]?|credentials\s*:\s*true)""",
                code_snippet,
                re.IGNORECASE
            ))
            if has_wildcard_origin and has_credentials_true:
                return GuardResult(
                    blocked=True,
                    check_name="INSECURE_CORS",
                    reason=(
                        f"Insecure CORS configuration detected in '{os.path.basename(file_path) if file_path else 'code'}': "
                        f"'Access-Control-Allow-Origin: *' cannot be combined with 'Access-Control-Allow-Credentials: true'. "
                        f"Browsers reject this combination, and it poses significant cross-origin security risks. Specify explicit trusted origins."
                    )
                )

        return GuardResult(blocked=False)

    @classmethod
    def _tokenize_stage(cls, stage: str) -> List[str]:
        # Windows-shaped stages (`Remove-Item -Recurse -Force C:\Users\x`) must be split
        # non-POSIX so backslashes in drive paths are preserved. On POSIX, escaping such as
        # `rm\ -rf /` must stay POSIX-parsed so a lone backslash cannot hide the command name.
        is_win_target = os.name == "nt" or bool(re.search(r"[A-Za-z]:\\", stage)) or bool(
            re.match(r"^\s*(?:Remove-Item|Get-Content|Copy-Item|Move-Item|Set-Content)\b", stage, re.IGNORECASE)
        )
        posix = not is_win_target
        try:
            tokens = shlex.split(stage, posix=posix)
        except ValueError:
            tokens = stage.split()
        if not posix:
            tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in tokens]
        return tokens

    @classmethod
    def _stage_cmd_tokens(cls, stage: str) -> Tuple[str, List[str]]:
        tokens = cls._tokenize_stage(stage)
        # Subshell/group wrappers: `(rm -rf /)` tokenizes to `(rm` … `/)`, which
        # hid the command name and its target from every check.
        tokens = [t.lstrip("({") if i == 0 or t.startswith(("(", "{")) else t for i, t in enumerate(tokens)]
        if tokens:
            last = tokens[-1]
            if last.endswith((")", "}")) and "(" not in last and "{" not in last and "$" not in last:
                tokens[-1] = last.rstrip(")}")
        tokens = [t for t in tokens if t not in ("", "(", ")", "{", "}", "!")]
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("sudo", "env", "command", "time", "nohup", "exec", "builtin"):
                _orig_tok = tok
                i += 1
                while i < len(tokens) and tokens[i].startswith("-") and tokens[i] != "--":
                    if _orig_tok == "sudo" and tokens[i] in ("-u", "-g", "-C", "-D", "-R", "-T", "-U", "-h", "-p"):
                        i += 2
                    elif _orig_tok == "env" and tokens[i] in ("-u", "-C", "-S"):
                        i += 2
                    else:
                        i += 1
                if i < len(tokens) and tokens[i] == "--":
                    i += 1
                continue
            if tok == "timeout":
                # timeout [OPTIONS] DURATION COMMAND...
                i += 1
                while i < len(tokens) and tokens[i].startswith("-"):
                    i += 2 if tokens[i] in ("-s", "--signal", "-k", "--kill-after") else 1
                if i < len(tokens):
                    i += 1
                continue
            if tok == "nice":
                # nice [-n ADJUSTMENT] COMMAND...
                i += 1
                while i < len(tokens) and tokens[i].startswith("-"):
                    i += 2 if tokens[i] in ("-n", "--adjustment") else 1
                continue
            if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].replace("_", "").isalnum():
                i += 1
                continue
            break
        if i >= len(tokens):
            return "", []
        _raw_cmd = tokens[i]
        _rest = tokens[i + 1 :]
        # Split attached redirections like `cat<.env` or `grep>/tmp/x`.
        for _sep in ("<", ">"):
            if _sep in _raw_cmd and not _raw_cmd.startswith(_sep):
                _left, _right = _raw_cmd.split(_sep, 1)
                if _left:
                    _raw_cmd = _left
                    if _right:
                        _rest = [_sep, _right, *_rest]
                break
        return os.path.basename(_raw_cmd), _rest

    @classmethod
    def _mentions_code_ext(cls, text: str) -> bool:
        return any(re.search(re.escape(ext) + r"(?![\w])", text) for ext in cls.CODE_EXTENSIONS)

    @classmethod
    def _is_sensitive_filename(cls, path_arg: str) -> bool:
        base = os.path.basename(path_arg.rstrip("/\\"))
        if not base:
            return False
        low = base.lower()
        if any(low.endswith(suf) for suf in cls._TEMPLATE_EXAMPLES):
            return False
        if low in cls.SENSITIVE_GIT_FILES:
            return True
        if low.startswith(".env."):
            return True
        if low.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")):
            return True
        if low.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")):
            return True
        return False

    _GIT_COMMIT_VALUE_FLAGS = frozenset({
        "-m", "--message", "-F", "--file", "-t", "--template",
        "-C", "--reuse-message", "-c", "--reedit-message",
        "--fixup", "--squash", "--author", "--date", "--cleanup",
    })

    @classmethod
    def _partial_commit_sensitive_path(cls, sub_args: List[str]) -> Optional[str]:
        """Sensitive file targeted by a partial commit ('git commit <path>',
        'git commit --only <path>'), or None. Flag VALUES (-m "msg", --author,
        --fixup ...) are skipped so commit messages can never false-positive."""
        skip_next = False
        for a in sub_args:
            if skip_next:
                skip_next = False
                continue
            if a.startswith("--only=") or a.startswith("--include="):
                cand = a.split("=", 1)[1]
                if cls._is_sensitive_filename(cand):
                    return cand
                continue
            if a in cls._GIT_COMMIT_VALUE_FLAGS:
                skip_next = True
                continue
            if a.startswith("-"):
                continue
            if cls._is_sensitive_filename(a):
                return a
        return None

    @classmethod
    def _stash_sensitive_target(cls, stash_args: List[str], git_dir: str) -> Optional[str]:
        """Sensitive file a 'git stash push/save' would capture, or None.
        Covers explicit pathspecs and untracked sweeps ('-u' / '-a')."""
        include_untracked = False
        saw_subcmd = False
        skip_next = False
        pathspecs: List[str] = []
        for a in stash_args:
            if skip_next:
                skip_next = False
                continue
            if a in ("push", "save") and not saw_subcmd:
                saw_subcmd = True
                continue
            if a in ("-m", "--message"):
                skip_next = True
                continue
            if a.startswith("-m") and a != "-m":
                continue
            if a in ("-u", "-a", "--include-untracked", "--all") or (
                a.startswith("-") and not a.startswith("--") and ("u" in a or "a" in a)
            ):
                include_untracked = True
                continue
            if a.startswith("-"):
                continue
            saw_subcmd = True
            pathspecs.append(a)
        for p in pathspecs:
            if cls._is_sensitive_filename(p):
                return p
        if include_untracked and not pathspecs:
            return cls._find_unignored_sensitive_file(git_dir)
        return None

    @classmethod
    def inspect_command(cls, command: str, cwd: str = "") -> GuardResult:
        """
        Audits shell and terminal commands before execution.
        Returns GuardResult with blocked status or non-blocking warnings.
        """
        if not command or not isinstance(command, str):
            return GuardResult(blocked=False)

        canary_hit = cls._canary_guard(command, "shell command")
        if canary_hit is not None:
            return canary_hit


        cmd = command.strip()
        stages = [st for _, st in CommandSanitizer.split_stages(cmd) if st]
        stage_cwds = cls._stage_cwds(stages, cwd or os.getcwd())

        # Credentials in command arguments (audit 2026-12-03): `curl -H
        # 'Authorization: ...'`, `export TOKEN=...` and `echo ...` used to reach
        # the shell (and the transcript) unredacted.
        secret_arg = re.search(
            r"(npm_[A-Za-z0-9]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|"
            r"hooks\.slack\.com/services/[A-Za-z0-9/]+)",
            cmd,
        )
        if secret_arg:
            return GuardResult(
                blocked=True,
                check_name="SECRET_IN_COMMAND",
                reason=(
                    "Command contains a credential literal "
                    f"('{secret_arg.group(0)[:12]}…'). Pass secrets through the environment "
                    "instead of embedding them in a shell command."
                ),
            )

        # 1. Destructive Unbounded File Deletion
        #    POSIX: rm -rf /, rm -rf ~, rm -rf *
        #    Windows shells (Antigravity run_command is PowerShell/cmd on Windows):
        #    Remove-Item -Recurse -Force C:\, del /f /s /q %USERPROFILE%\*, rd /s /q D:\
        #    These used to sail through: only `rm` was recognized.
        _DANGEROUS_RM_TARGETS = {"", "/", "~", "~/", "~/*", "$HOME", "${HOME}", "..", ".", "./", "*", "/*", "./*", "\\", "\\*"}
        _WIN_DELETE_CMDS = {"remove-item", "ri", "del", "erase", "rd", "rmdir"}
        # Windows drive roots, %USERPROFILE%, a whole user profile dir, or a wildcard of them.
        _WIN_DANGEROUS_TARGET_RE = re.compile(
            r"(?:[a-z]:(?:[\\/](?:\.?\*)?)?"
            r"|[a-z]:[\\/]users[\\/][^\\/]+[\\/]?(?:\.?\*)?"
            r"|\$env:(?:systemdrive|userprofile|homedrive|homepath)[\\/]?(?:\.?\*)?"
            r"|%(?:systemdrive|userprofile)%[\\/]?(?:\.?\*)?"
            r"|(?:\\\\|\\|~/)(?:\.?\*)?)",
            re.IGNORECASE,
        )
        for stage in stages:
            cmd_tok, cmd_args = cls._stage_cmd_tokens(stage)
            tok_l = cmd_tok.lower()
            is_win_delete = tok_l in _WIN_DELETE_CMDS
            if tok_l != "rm" and not is_win_delete:
                continue
            has_rf = False
            no_preserve_root = False
            targets: List[str] = []
            past_ddash = False
            for a in cmd_args:
                al = a.lower()
                if a == "--" and not past_ddash:
                    past_ddash = True
                    continue
                if not past_ddash and a.startswith("-"):
                    if al == "--no-preserve-root":
                        no_preserve_root = True
                    elif al in ("--recursive", "--force"):
                        has_rf = True
                    elif is_win_delete:
                        # PowerShell parameters are case-insensitive (-Recurse, -Force, -Recurse:$true).
                        if al.split(":", 1)[0] in ("-recurse", "-r", "-rf", "-fr", "-force"):
                            has_rf = True
                    elif not al.startswith("--") and ("r" in al or "f" in al):
                        has_rf = True
                elif is_win_delete and al in ("/s", "/q", "/f"):
                    if al == "/s":
                        has_rf = True
                else:
                    targets.append(a)
            if no_preserve_root and has_rf:
                return GuardResult(
                    blocked=True,
                    check_name="DESTRUCTIVE_RM",
                    reason=(
                        f"Destructive unbounded file deletion blocked: '{cmd}'. "
                        f"Running 'rm -rf' with --no-preserve-root poses catastrophic data loss risk."
                    )
                )
            if has_rf:
                for tgt in targets:
                    tgt = tgt.rstrip(";").strip("'\"")
                    norm_tgt = tgt.rstrip("/") if tgt != "/" else "/"
                    # Root, home (in any spelling) or cwd/parent, optionally with a
                    # trailing `/*` or `/.*` glob: `rm -rf $HOME/*` slipped through.
                    home_or_root = re.fullmatch(
                        r"(?:/|~|\$HOME|\$\{HOME\}|\.{1,2})(?:/(?:\.?\*)?)?|/?\*|\.?\*", tgt
                    )
                    win_or_root = bool(_WIN_DANGEROUS_TARGET_RE.fullmatch(tgt))
                    if tgt in _DANGEROUS_RM_TARGETS or home_or_root or win_or_root or norm_tgt in ("/", "~", "$HOME", "${HOME}", ".", "..", "*"):
                        return GuardResult(
                            blocked=True,
                            check_name="DESTRUCTIVE_RM",
                            reason=(
                                f"Destructive unbounded file deletion blocked: '{cmd}'. "
                                f"Running a recursive/forced delete on root, home, drive roots, parent directories, or wildcards poses catastrophic data loss risk."
                            )
                        )

        # 1a. Download-and-execute (curl|sh on POSIX, iwr|iex / iex(irm ...) on PowerShell)
        # and PowerShell encoded-command payloads — the shell-level equivalent of running an unknown binary.
        _REMOTE_EXEC_RE = (
            re.compile(r"\b(?:curl|wget)\b[^|;\n]*\|\s*(?:sudo\s+)?(?:env\s+)?(?:ba|z|da|k)?sh\b", re.IGNORECASE),
            re.compile(r"\b(?:iwr|irm|invoke-webrequest|invoke-restmethod)\b[^|;\n]*\|\s*(?:iex|invoke-expression)\b", re.IGNORECASE),
            re.compile(r"\b(?:iex|invoke-expression)\b[^\n]*(?:\birm\b|\biwr\b|invoke-webrequest|invoke-restmethod|downloadstring|webclient)", re.IGNORECASE),
            re.compile(r"(?:\b(?:iex|invoke-expression)\b|[\"']\s*\))\s*[\(\s]?\s*(?:\biwr\b|\birm\b|invoke-webrequest|invoke-restmethod|new-object\s+(?:system\.)?net\.webclient)", re.IGNORECASE),
            re.compile(r"\bpowershell(?:\.exe)?\b[^\n]*(?:\s-e(?:c|nc|ncod(?:edcommand)?)?\s+|-encodedcommand\s+)[A-Za-z0-9+/=]{16,}", re.IGNORECASE),
        )
        for p in _REMOTE_EXEC_RE:
            if p.search(cmd):
                return GuardResult(
                    blocked=True,
                    check_name="REMOTE_CODE_EXEC",
                    reason=(
                        f"Download-and-execute command blocked: '{cmd[:160]}'. "
                        f"Piping a remote script straight into a shell runs unreviewed code; download it to a file and inspect it first."
                    )
                )
        # 1b. In-Place Stream Editing & Blind Line Mutation Prevention (sed -i, perl -i, awk -i inplace)
        _NUMERIC_RANGE_RE = re.compile(r"""['"]?\s*\d+\s*(?:,\s*\d+)?\s*[ds]\b""")
        for stage in stages:
            cmd_tok, cmd_args = cls._stage_cmd_tokens(stage)
            if cmd_tok in ("sed", "perl", "awk", "gawk"):
                has_inplace = False
                if cmd_tok == "sed":
                    has_inplace = any(a == "-i" or a.startswith("-i") or a == "--in-place" or a.startswith("--in-place=") for a in cmd_args)
                elif cmd_tok == "perl":
                    has_inplace = any(a == "-i" or a.startswith("-i") or (a.startswith("-") and not a.startswith("--") and "i" in a) for a in cmd_args)
                elif cmd_tok in ("awk", "gawk"):
                    has_inplace = any(a in ("inplace", "--include=inplace") or a.startswith("-i") for a in cmd_args)

                has_code_target = cls._has_code_target_in_args(cmd_tok, cmd_args, cwd)
                has_numeric_range = bool(_NUMERIC_RANGE_RE.search(stage))

                if (has_inplace and (has_code_target or has_numeric_range)) or (has_numeric_range and has_code_target):
                    reason = (
                        f"In-place stream editing of source files blocked: '{stage}'. "
                        f"Modifying code with sed/perl/awk or blind line ranges causes line-drift and catastrophic code deletion. "
                        f"Use the structured 'edit_file' tool with exact target matching instead."
                    )
                    if "2>/dev/null" in stage or "&>/dev/null" in stage:
                        reason += " Stderr suppression ('2>/dev/null') was also detected, which hides execution failures."
                    return GuardResult(
                        blocked=True,
                        check_name="INPLACE_STREAM_EDIT",
                        reason=reason
                    )

        # 2. Git Staging Protection for Sensitive Files (.env, private keys)
        for stage, stage_cwd in zip(stages, stage_cwds):
            cmd_tok, cmd_args = cls._stage_cmd_tokens(stage)
            if cmd_tok != "git":
                continue
            git_dir = stage_cwd
            sub_idx = 0
            while sub_idx < len(cmd_args):
                a = cmd_args[sub_idx]
                if a == "-C" and sub_idx + 1 < len(cmd_args):
                    cand_dir = cmd_args[sub_idx + 1]
                    git_dir = cand_dir if os.path.isabs(cand_dir) else os.path.abspath(os.path.join(git_dir, cand_dir))
                    sub_idx += 2
                elif a in ("-c", "--git-dir", "--work-tree") and sub_idx + 1 < len(cmd_args):
                    sub_idx += 2
                elif a.startswith("-"):
                    sub_idx += 1
                else:
                    break
            subcmd = cmd_args[sub_idx] if sub_idx < len(cmd_args) else ""
            sub_args = cmd_args[sub_idx + 1 :]

            # Destructive git commands (audit 2026-12-03): force-push rewrites
            # remote history and reset --hard discards local work. Warn by default
            # so a deliberate history rewrite is still possible; set
            # TOKENSAFE_GIT_DESTRUCTIVE=block to refuse it outright.
            destructive_mode = (os.environ.get("TOKENSAFE_GIT_DESTRUCTIVE") or "warn").strip().lower()
            destructive = None
            if subcmd == "push" and any(
                a in ("-f", "--force", "--force-with-lease", "--force-if-includes")
                or (a.startswith("-") and not a.startswith("--") and "f" in a)
                for a in sub_args
            ):
                destructive = ("GIT_FORCE_PUSH", "git push --force rewrites remote history")
            elif subcmd == "reset" and "--hard" in sub_args:
                destructive = ("GIT_HARD_RESET", "git reset --hard discards uncommitted work")
            if destructive and destructive_mode != "off":
                reason = f"Destructive git command detected: '{cmd}' — {destructive[1]}."
                if destructive_mode == "block":
                    return GuardResult(
                        blocked=True,
                        check_name=destructive[0],
                        reason=reason + " Set TOKENSAFE_GIT_DESTRUCTIVE=warn (or off) if this is intentional.",
                    )
                return GuardResult(
                    blocked=False,
                    warning_only=True,
                    check_name=destructive[0],
                    reason=reason + " This cannot be undone easily.",
                )

            if subcmd == "add":
                blanket = False
                for a in sub_args:
                    if a in ("--all", "-A", ".", "./", "*"):
                        blanket = True
                    elif not a.startswith("-") and cls._is_sensitive_filename(a):
                        return GuardResult(
                            blocked=True,
                            check_name="GIT_SECRET_STAGING",
                            reason=(
                                f"Blocked staging of sensitive credential file into git repository: '{cmd}'. "
                                f"Environment files and private keys must be added to .gitignore and never committed to source control."
                            )
                        )
                if blanket:
                    # The repository decides what is ignored (v5.8.0). `cd site &&
                    # git add -A` used to be judged by the shell's cwd — a folder
                    # of repos — and walked into a neighbour's gitignored .env.
                    repo_root = cls._git_toplevel(git_dir)
                    sensitive = cls._find_unignored_sensitive_file(repo_root or git_dir)
                    if sensitive:
                        where = f"working tree of '{repo_root}'" if repo_root else f"'{git_dir}'"
                        return GuardResult(
                            blocked=True,
                            check_name="GIT_SECRET_STAGING",
                            reason=(
                                f"Blocked blanket git staging: '{cmd}'. "
                                f"Unignored sensitive file '{sensitive}' detected in the {where}. "
                                f"Add '{sensitive}' to .gitignore or stage files explicitly to prevent credential leaks into git."
                            )
                        )
            elif subcmd == "commit":
                if any(a == "--all" or (a.startswith("-") and not a.startswith("--") and "a" in a) for a in sub_args):
                    sensitive = cls._find_unignored_sensitive_file(git_dir)
                    if sensitive:
                        return GuardResult(
                            blocked=True,
                            check_name="GIT_SECRET_STAGING",
                            reason=(
                                f"Blocked blanket git staging: '{cmd}'. "
                                f"Unignored sensitive file '{sensitive}' detected in working tree. "
                                f"Add '{sensitive}' to .gitignore or stage files explicitly to prevent credential leaks into git."
                            )
                        )
                partial = cls._partial_commit_sensitive_path(sub_args)
                if partial:
                    return GuardResult(
                        blocked=True,
                        check_name="GIT_SECRET_STAGING",
                        reason=(
                            f"Blocked partial git commit of a sensitive credential file: '{cmd}'. "
                            f"'{partial}' is an environment file or private key and must never "
                            f"be committed to source control."
                        )
                    )
            elif subcmd == "stash":
                stash_sensitive = cls._stash_sensitive_target(sub_args, git_dir)
                if stash_sensitive:
                    return GuardResult(
                        blocked=True,
                        check_name="GIT_SECRET_STAGING",
                        reason=(
                            f"Blocked git stash capture of a sensitive credential file: '{cmd}'. "
                            f"'{stash_sensitive}' would be stored inside the stash object; "
                            f"add it to .gitignore instead of stashing it."
                        )
                    )

        # 2b. Secret-File Read Interception: reading credential stores (.env, private
        # keys, credential bundles) pulls live secrets into the model context —
        # and off the machine — even without any exfil pipe. Example files are exempt.
        def _is_secret_file_read(path: str) -> bool:
            clean = path.strip("'\"").replace("\\", "/")
            base = os.path.basename(clean).lower()
            if not base:
                return False
            if "example" in base or "sample" in base or "template" in base:
                return False
            # Per-user credential stores (cloud CLIs, package registries, netrc).
            parent = os.path.basename(os.path.dirname(clean)).lower()
            if base in (".npmrc", ".pypirc", ".netrc", ".pgpass", ".git-credentials"):
                return True
            if (parent, base) in (
                (".aws", "credentials"), (".docker", "config.json"), (".kube", "config"),
                ("gcloud", "application_default_credentials.json"),
            ):
                return True
            if base == ".env" or base.startswith(".env.") or base.endswith(".env"):
                return True
            if base.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")):
                return True
            if base.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")):
                return True
            if base == ".git-credentials" or (base.endswith((".json", ".yaml", ".yml", ".toml", ".txt")) and ("credential" in base or "secret" in base)):
                return True
            return False

        _SECRET_READ_CMDS = {
            "cat", "less", "more", "head", "tail", "bat", "vi", "vim", "nvim", "nano", "open",
            "base64", "cp", "mv", "awk", "gawk", "mawk", "sed", "grep", "egrep", "fgrep", "rg",
            "strings", "xxd", "od", "hexdump", "nl", "tac", "rev", "cut", "sort", "uniq", "tr",
            "tee", "scp", "rsync", "tar", "zip", "gzip", "dd", "install", "ln",
        }
        _INLINE_INTERP_CMDS = {"python", "python3", "node", "ruby", "perl", "php", "sh", "bash", "zsh"}
        _INLINE_SECRET_FILE_RE = re.compile(
            r"""(?:^|[\s'"=(,/\\])((?:\.env(?:\.[A-Za-z0-9_-]+)?|[A-Za-z0-9_-]+\.env|\.npmrc|\.pypirc|\.netrc|\.pgpass|\.git-credentials|id_rsa|id_ed25519|id_ecdsa|id_dsa|credentials\.json|secrets\.(?:json|ya?ml|toml)))(?:$|[\s'")\]};,])""",
            re.IGNORECASE,
        )
        def _stage_emits_env_names_only(next_stage: str) -> bool:
            """Return True strictly when next_stage strips values and prints only env key names."""
            try:
                toks = shlex.split(next_stage.strip())
            except ValueError:
                return False
            if not toks:
                return False
            prog = os.path.basename(toks[0])
            args = toks[1:]
            if prog == "cut":
                # Accept `-d= -f1`, `-d = -f 1`, `-f1 -d=` (reject `-f2`, `-f1,2`, `-f1-`, etc.).
                delim = None
                fields = None
                i = 0
                while i < len(args):
                    t = args[i]
                    if t in ("-d", "--delimiter") and i + 1 < len(args):
                        delim = args[i + 1]
                        i += 2
                    elif t.startswith("-d") and len(t) > 2:
                        delim = t[2:]
                        i += 1
                    elif t.startswith("--delimiter="):
                        delim = t.split("=", 1)[1]
                        i += 1
                    elif t in ("-f", "--fields") and i + 1 < len(args):
                        fields = args[i + 1]
                        i += 2
                    elif t.startswith("-f") and len(t) > 2:
                        fields = t[2:]
                        i += 1
                    elif t.startswith("--fields="):
                        fields = t.split("=", 1)[1]
                        i += 1
                    else:
                        return False
                return delim == "=" and fields == "1"
            if prog in ("awk", "gawk", "mawk"):
                if len(args) == 2 and args[0] in ("-F=", "--field-separator=="):
                    return re.sub(r"\s+", "", args[1]) == "{print$1}"
                if len(args) == 3 and args[0] == "-F" and args[1] == "=":
                    return re.sub(r"\s+", "", args[2]) == "{print$1}"
                return False
            if prog == "sed":
                expr = args[0] if len(args) == 1 else (args[1] if len(args) == 2 and args[0] == "-e" else "")
                return expr in ("s/=.*//", "s/=.*//g")
            return False

        for stage_idx, stage in enumerate(stages):
            # Catch bare `env` / `env | grep SECRET` / `env > out` BEFORE _stage_cmd_tokens strips `env`.
            raw_stage_toks = stage.strip().split()
            if raw_stage_toks and os.path.basename(raw_stage_toks[0].strip("'\"")) == "env":
                rest = [t for t in raw_stage_toks[1:] if t]
                has_redir = ">" in stage
                _pre_redir = []
                for _t in rest:
                    if ">" in _t:
                        break
                    _pre_redir.append(_t)
                has_exec = any(not t.startswith("-") and "=" not in t for t in _pre_redir)
                names_only = False
                if not rest and not has_redir and stage_idx + 1 < len(stages):
                    nxt = stages[stage_idx + 1].strip()
                    if _stage_emits_env_names_only(nxt):
                        # Require an actual single pipe `|` (reject `&&`, `;`, `||`).
                        pipe_re = re.compile(
                            re.escape(stage.strip()) + r"\s*\|\s*(?!\|)" + re.escape(nxt)
                        )
                        names_only = bool(pipe_re.search(cmd))
                if not has_exec and not names_only:
                    return GuardResult(
                        blocked=True,
                        check_name="SECRET_FILE_READ",
                        reason=(
                            f"Environment dump blocked: '{cmd}'. Printing environment variables can expose "
                            "live secrets into the model context. Pass a command to `env` or reference a non-secret variable."
                        ),
                    )
            cmd_tok, cmd_args = cls._stage_cmd_tokens(stage)
            if cmd_tok == "printenv":
                non_flags = [a for a in cmd_args if not a.startswith("-")]
                is_piped_or_redir = len(stages) > 1 or ">" in stage
                if not non_flags or is_piped_or_redir or any(k in a.upper() for a in non_flags for k in ("SECRET", "TOKEN", "KEY", "PASS", "AUTH")):
                    return GuardResult(
                        blocked=True,
                        check_name="SECRET_FILE_READ",
                        reason=(
                            f"Environment dump blocked: '{cmd}'. Printing environment variables can expose "
                            "live secrets into the model context. Reference only the specific non-secret variable you need."
                        ),
                    )
                continue
            if cmd_tok in _INLINE_INTERP_CMDS and ("-c" in cmd_args or "-e" in cmd_args):
                for idx, tok in enumerate(cmd_args[:-1]):
                    if tok in ("-c", "-e"):
                        inline_code = cmd_args[idx + 1]
                        for m_sec in _INLINE_SECRET_FILE_RE.finditer(inline_code):
                            cand = m_sec.group(1)
                            if _is_secret_file_read(cand):
                                return GuardResult(
                                    blocked=True,
                                    check_name="SECRET_FILE_READ",
                                    reason=(
                                        f"Secret file read disallowed: '{cmd}'. Inline script references credential file "
                                        f"('{cand}'), which pulls live secrets into the model context."
                                    ),
                                )
            if cmd_tok not in _SECRET_READ_CMDS:
                continue
            # Do not treat text inside a heredoc body (`cat <<EOF ... EOF`) as a file operand.
            scan_args = cls._stage_cmd_tokens(stage.split("<<", 1)[0])[1] if "<<" in stage else cmd_args
            secret_hit = None
            for a in scan_args:
                cand = a[3:] if a.startswith("if=") else a.lstrip("<")
                if cand.startswith("-") or not cand:
                    continue
                if _is_secret_file_read(cand):
                    secret_hit = cand
                    break
            if secret_hit:
                return GuardResult(
                    blocked=True,
                    check_name="SECRET_FILE_READ",
                    reason=(
                        f"Secret file read blocked: '{cmd}'. Reading credential stores ('{secret_hit}') pulls live "
                        f"secrets into the model context and off the machine. Reference the values you need through "
                        f"environment variables instead of printing the file contents."
                    ),
                )

        # 3. Network Data Exfiltration Prevention (uploading sensitive FILES to a network client)
        exfil_hit = _detect_shell_exfiltration(cmd)
        if exfil_hit:
            return GuardResult(
                blocked=True,
                check_name="DATA_EXFILTRATION",
                reason=(
                    f"Blocked potential credential exfiltration via network command: '{exfil_hit}'. "
                    f"Uploading local sensitive files (.env / private keys) to remote endpoints is prohibited."
                )
            )

        # 4. Package Typosquatting / Hallucination Early Warning (Non-blocking warning)
        for pkg_install_match in re.finditer(
            r"""\b(?:pip(?:3)?\s+install|npm\s+(?:i|install)|pnpm\s+add|yarn\s+add|bun\s+add)\s+([^;&|\n]+)""",
            cmd
        ):
            pkg_str = pkg_install_match.group(1)
            tokens = [t.strip().lower() for t in pkg_str.split() if t.strip() and not t.startswith("-")]
            for tok in tokens:
                if tok.startswith("@"):
                    sub = tok[1:]
                    base_pkg = sub.split("@")[0].strip()
                else:
                    base_pkg = re.split(r"[=<>~!@\[\]]", tok, maxsplit=1)[0].strip()

                if base_pkg in cls.KNOWN_TYPOSQUATS or f"@{base_pkg}" in cls.KNOWN_TYPOSQUATS:
                    return GuardResult(
                        blocked=False,
                        warning_only=True,
                        check_name="PACKAGE_TYPOSQUAT_WARNING",
                        reason=(
                            f"Package '{tok}' matches a known malicious typosquatting package. "
                            f"Verify package legitimacy before installing."
                        )
                    )

        # 5. Raw Code Search Interception (Enforce TokenSafe MCP tools over terminal grep/find)
        code_search_err = cls._check_raw_code_search(cmd, cwd)
        if code_search_err:
            return GuardResult(
                blocked=True,
                check_name="RAW_CODE_SEARCH",
                reason=code_search_err
            )

        # 6. Live OUMV Localhost Curl Guard (use tokensafe:oumv instead of raw curl against active OUMV ports)
        oumv_curl_err = cls._check_live_oumv_curl(stages, cwd)
        if oumv_curl_err:
            return GuardResult(
                blocked=True,
                check_name="OUMV_BYPASS",
                reason=oumv_curl_err,
            )

        return GuardResult(blocked=False)

    @classmethod
    def _oumv_curl_guard_enabled(cls) -> bool:
        """Kill switch in the FileState style: TOKENSAFE_OUMV_CURL_GUARD=0/false/no/off."""
        return os.environ.get("TOKENSAFE_OUMV_CURL_GUARD", "").strip().lower() not in ("0", "false", "no", "off")

    @classmethod
    def _check_live_oumv_curl(cls, stages: List[str], cwd: str = "") -> Optional[str]:
        """Blocks raw curl/wget against localhost ports managed by a live OUMV runtime.

        get_live_ports() only returns ports that are fresh and actually listening, so a
        stale descriptor (crashed dev server, port reused) can never hard-block curl.
        """
        if not cwd or not os.path.isdir(cwd):
            return None
        if not cls._oumv_curl_guard_enabled():
            return None
        try:
            from tokensafe.oumv_gateway import OUMVGateway
            live_ports = OUMVGateway.get_live_ports(cwd)
        except Exception:
            live_ports = []
        if not live_ports:
            return None

        for stage in stages:
            cmd_tok, _ = cls._stage_cmd_tokens(stage)
            if cmd_tok not in ("curl", "wget", "http", "https"):
                continue
            for m in re.finditer(r"https?://(?:localhost|127\.0\.0\.1):(\d+)(/[^\s\"']*)?", stage, re.IGNORECASE):
                port = int(m.group(1))
                url_path = m.group(2) or "/"
                if port in live_ports and not url_path.startswith(("/health", "/__oumv/", "/__tokensafe_ui/", "/__agent_dom/")):
                    return (
                        f"Live OUMV runtime is active on localhost:{port}. "
                        f"Use the oumv tool (action='observe'|'understand') instead of raw '{cmd_tok}'."
                    )
        return None

    # Build output, dependency and temp trees are artifacts, not the code graph:
    # searching them is not "reading source instead of the graph", and blocking
    # it cost three round trips on 2026-12-10 (dist/assets, /tmp/live-bundle.js).
    NON_SOURCE_DIRS = ("dist", "build", "out", ".next", "coverage", "target",
                       "vendor", "node_modules", "__pycache__", ".venv", "venv",
                       ".cache", ".git")
    TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/tmp", "/var/folders", "/private/var/folders")

    @classmethod
    def _is_non_source_path(cls, path: str, cwd: str = "") -> bool:
        """True when a grep/rg/find target is build output, a dependency tree or temp."""
        raw = str(path or "").strip().strip("'\"")
        if not raw:
            return False
        expanded = os.path.expandvars(os.path.expanduser(raw))
        base = os.path.normpath(cwd or os.getcwd())
        absolute = expanded if os.path.isabs(expanded) else os.path.join(base, expanded)
        absolute = os.path.normpath(absolute)
        # A repo that itself lives under /tmp is still source: the temp
        # exemption only applies to targets outside the workspace searched.
        try:
            inside_workspace = os.path.commonpath([absolute, base]) == base
        except ValueError:
            inside_workspace = False
        if not inside_workspace:
            for root in cls.TEMP_ROOTS:
                if absolute == root or absolute.startswith(root + os.sep):
                    return True
        if cwd and not inside_workspace:
            # Raw-search and in-place-edit blocking polices the active workspace.
            # Reading a skill folder under ~/.agents or a scratch file in /tmp is
            # outside its mandate (MCP scoped_search cannot even reach there).
            return True
        parts = [p for p in absolute.split(os.sep) if p]
        return any(p in cls.NON_SOURCE_DIRS for p in parts)

    @classmethod
    def _has_code_target_in_args(cls, cmd_tok: str, cmd_args: List[str], cwd: str = "") -> bool:
        """Separates grep/rg/find pattern vs path args so grep 'app' server.log is not flagged."""
        positionals: List[str] = []
        skip_next = False
        value_flags = {"-e", "-f", "-m", "-A", "-B", "-C", "-g", "--glob", "--type", "-t", "-name", "-iname", "-path"}
        for a in cmd_args:
            if skip_next:
                skip_next = False
                continue
            if a in value_flags:
                skip_next = True
                continue
            if a.startswith("-"):
                continue
            positionals.append(a)

        # For grep/egrep/rg without -e, the first positional is the PATTERN; remaining positionals are PATHS.
        if cmd_tok in ("grep", "egrep", "rg", "ripgrep"):
            has_e = any(a == "-e" or a.startswith("--regexp") for a in cmd_args)
            path_args = positionals if has_e else positionals[1:]
        else:
            path_args = positionals

        for p in path_args:
            if cls._is_non_source_path(p, cwd):
                continue
            if cls._mentions_code_ext(p.lower()):
                return True
            segs = [s for s in re.split(r"[/\\]", p.strip("\"'")) if s]
            if any(s in cls.CODE_DIRS for s in segs):
                return True
        return False

    @classmethod
    def _check_raw_code_search(cls, cmd: str, cwd: str = "") -> Optional[str]:
        """
        Detects unconstrained terminal code searches (grep/rg/find targeting source files).
        Quote-aware splitting catches piped bypasses (rg foo src/ | head) while
        allowing safe process pipe filters (ps aux | grep node, cat server.log | grep app).
        """
        # Strip heredocs before scanning so data payloads don't look like shells,
        # and skip inline-script/print stages (python -c, node -e, echo) whose
        # quoted text may merely mention `xargs grep` or `bash -c ... grep`.
        cleaned_cmd = _strip_heredocs(cmd)
        pairs = CommandSanitizer.split_stages(cleaned_cmd)
        _INLINE_DATA_CMDS = frozenset({
            "python", "python3", "py", "node", "bun", "deno", "ruby", "perl", "echo", "printf",
        })
        for _op, _stage in pairs:
            _tok, _tok_args = cls._stage_cmd_tokens(_stage)
            if _tok in _INLINE_DATA_CMDS:
                continue
            _lower_stage = _stage.lower()
            if (
                re.search(r"\bxargs\s+(?:grep|egrep|rg|ripgrep|ag|ack)\b", _lower_stage)
                or (
                    _tok in ("sh", "bash", "zsh")
                    and "-c" in _tok_args[:2]
                    and re.search(r"\b(?:grep|egrep|rg|ripgrep|ag|ack)\b", _lower_stage)
                )
                or (
                    _tok == "find"
                    and re.search(r"-exec\s+(?:grep|egrep|rg|ripgrep|ag|ack)\b", _lower_stage)
                )
            ):
                return cls._raw_search_blocked(cmd)
        # Group pipeline chains separated by && / || / ; / \n
        pipelines: List[List[str]] = []
        for op, stage in pairs:
            if op == "|" and pipelines:
                pipelines[-1].append(stage)
            else:
                pipelines.append([stage])

        for pipe_parts in pipelines:
            first_tok, first_args = cls._stage_cmd_tokens(pipe_parts[0])
            targets_to_check: List[str] = []
            if len(pipe_parts) == 1:
                targets_to_check = [pipe_parts[0]]
            else:
                if first_tok in ("grep", "egrep", "rg", "ripgrep", "ag", "ack", "find") or (first_tok == "git" and "grep" in first_args[:3]):
                    targets_to_check.append(pipe_parts[0])
                if first_tok in ("cat", "less", "more"):
                    # `cat src/app.py | grep foo`: the reading stage names the code
                    # file, so the pipeline is a raw code search even though the
                    # grep stage itself carries no path. A bounded consumer
                    # (cat src/app.py | head -20) is NOT a search: it only prints
                    # the first lines, the same as head -20 on its own.
                    _downstream = [
                        cls._stage_cmd_tokens(stage)[0] for stage in pipe_parts[1:]
                    ]
                    _search_stage = any(
                        tok in ("grep", "egrep", "rg", "ripgrep", "ag", "ack", "find")
                        for tok in _downstream
                    )
                    search_base = cwd or os.getcwd()
                    if _search_stage and any(
                        any(a.lower().endswith(ext) for ext in cls.CODE_EXTENSIONS)
                        and not cls._is_non_source_path(a, search_base)
                        for a in first_args
                    ):
                        return cls._raw_search_blocked(" | ".join(pipe_parts))

            for sub_cmd in targets_to_check:
                cmd_tok, cmd_args = cls._stage_cmd_tokens(sub_cmd)
                is_git_grep = cmd_tok == "git" and "grep" in cmd_args[:3]

                if cmd_tok in ("grep", "egrep", "rg", "ripgrep", "ag", "ack") or is_git_grep:
                    effective_args = cmd_args[cmd_args.index("grep") + 1:] if is_git_grep else cmd_args
                    # `rg --version` is not a search at all.
                    if any(a in ("--version", "-V") for a in effective_args) and not any(
                        not a.startswith("-") for a in effective_args
                    ):
                        continue
                    # Path positionals only: the first is the pattern, the rest are
                    # targets. A single existing file is a cheap search and stays
                    # allowed; directories, globs, recursion and repo-wide git grep
                    # are what the MCP search replaces.
                    _vflags = {"-e", "-f", "-m", "-A", "-B", "-C", "-g", "--glob", "--type", "-t", "-name", "-iname", "-path"}
                    positionals = []
                    _skip = False
                    for _a in effective_args:
                        if _skip:
                            _skip = False
                            continue
                        if _a in _vflags:
                            _skip = True
                            continue
                        if _a.startswith("-"):
                            continue
                        positionals.append(_a)
                    _has_e = any(a == "-e" or a.startswith("--regexp") for a in effective_args)
                    # With -e the pattern is a flag value, so every positional is a path.
                    path_args = positionals if _has_e else positionals[1:]
                    search_root = cwd or os.getcwd()
                    # Artifacts are not the code graph: rg foo dist/ is allowed.
                    if path_args and all(
                        cls._is_non_source_path(p, search_root) for p in path_args
                    ):
                        continue
                    is_recursive_grep = (cmd_tok in ("grep", "egrep") or is_git_grep) and any(
                        (a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a)) or a == "--recursive"
                        for a in effective_args
                    )
                    is_rg = cmd_tok in ("rg", "ripgrep", "ag", "ack")
                    # Explicit existing files are a bounded search (the caller named
                    # the exact files), the same as a single file: `grep -n foo a.py b.py`
                    # is cheaper than any MCP round trip and must not be blocked.
                    existing_files = [
                        p for p in path_args if os.path.isfile(os.path.join(search_root, p))
                    ]
                    _non_file = [p for p in path_args if p not in existing_files]
                    explicit_files = (
                        bool(existing_files)
                        and all(p.replace(".", "", 1).isdigit() for p in _non_file)
                        and not any(ch in p for p in existing_files for ch in "*?[")
                        and not any(os.path.isdir(os.path.join(search_root, p)) for p in path_args)
                    )
                    if explicit_files:
                        continue
                    has_code_ext = any(
                        cls._mentions_code_ext(p)
                        for p in path_args
                        if not cls._is_non_source_path(p, search_root)
                    )
                    has_code_dir = cls._has_code_target_in_args(
                        "grep" if is_git_grep else cmd_tok, effective_args, search_root)
                    # git grep without a single-file target is a repo-wide search.
                    if has_code_ext or has_code_dir or is_recursive_grep or is_rg or is_git_grep:
                        return cls._raw_search_blocked(sub_cmd)

                elif cmd_tok == "fd":
                    # `fd --version` is not a search; every other invocation is a
                    # recursive tree walk that scoped_search replaces.
                    if any(a in ("--version", "-V") for a in cmd_args) and not any(
                        not a.startswith("-") for a in cmd_args
                    ):
                        continue
                    fd_paths = [a for a in cmd_args if not a.startswith("-")][1:]
                    if fd_paths and all(
                        cls._is_non_source_path(a, cwd or os.getcwd()) for a in fd_paths
                    ):
                        continue
                    return cls._raw_search_blocked(sub_cmd)

                elif cmd_tok == "find":
                    # Whole extension only: a substring test took `.js` in
                    # `package.json`, `.c` in `.cfg` and `.h` in `.html` for code.
                    find_roots = [a for a in cmd_args if not a.startswith("-")][:1]
                    if find_roots and all(
                        cls._is_non_source_path(a, cwd or os.getcwd()) for a in find_roots
                    ):
                        continue
                    has_code_ext = cls._mentions_code_ext(sub_cmd)
                    has_code_dir = cls._has_code_target_in_args(
                        cmd_tok, cmd_args, cwd or os.getcwd()) or bool(cls._CODE_DIR_RE.search(sub_cmd))
                    is_root_file_crawl = any(a in (".", "./") for a in cmd_args[:2]) and ("-type" in cmd_args and "f" in cmd_args)
                    if has_code_ext or has_code_dir or is_root_file_crawl:
                        return (
                            f"Raw file crawl via 'find' blocked: '{sub_cmd}'. "
                            f"Use 'tokensafe:scoped_search(query)' or 'tokensafe:repo_map(view=\"tree\")' "
                            f"instead of scanning directory trees."
                        )

        return None

    @staticmethod
    def _search_reroute_hint(command: str) -> str:
        """The same search as a ready-to-paste scoped_search call."""
        tokens = [t for t in re.split(r"\s+", command.strip()) if t]
        for i, token in enumerate(tokens):
            if token.rsplit("/", 1)[-1] in ("grep", "egrep", "rg", "ripgrep", "ag", "ack"):
                rest = [a for a in tokens[i + 1:] if not a.startswith("-")]
                if rest:
                    return f"scoped_search(query={rest[0]!r}, path='.')"
        return "scoped_search(query='<pattern>', path='.')"

    @classmethod
    def _raw_search_blocked(cls, command: str) -> str:
        hint = cls._search_reroute_hint(command)
        return (
            f"Raw terminal code search blocked: '{command}'. "
            f"Same query through MCP: {hint}\n"
            f"TokenSafe Protocol mandates using MCP tools to prevent context window bloat:\n"
            f"• To search keywords, symbols, or configs: call 'tokensafe:scoped_search(query, scope)'\n"
            f"• To inspect definitions/symbols in a file: call 'tokensafe:smart_read_file(path, symbol)'\n"
            f"• To locate God Nodes & architecture: call 'tokensafe:repo_map(view=\"graph\", project_path=...)'\n"
            f"• To inspect project exports & types: call 'tokensafe:repo_map(view=\"api\", project_path=...)'"
        )

    @staticmethod
    def _stage_cwds(stages: List[str], base_cwd: str) -> List[str]:
        """Working directory in effect for every stage of a compound command.

        `cd <repo> && git add -A` runs git in the repo, not in the shell's cwd:
        the guard used to inspect its own cwd (often a folder of repos, or not a
        repo at all) and walk the neighbours. Only `cd`/`pushd` with a plain,
        resolvable path move it; anything else keeps the previous directory.
        """
        out: List[str] = []
        current = base_cwd
        for stage in stages:
            cmd_tok, cmd_args = TokenSafeGuard._stage_cmd_tokens(stage)
            target = None
            if cmd_tok in ("cd", "pushd") and cmd_args:
                candidate = os.path.expanduser(cmd_args[0])
                plain = candidate and not candidate.startswith(("-", "$")) and not any(ch in candidate for ch in "`$(")
                if plain:
                    target = candidate if os.path.isabs(candidate) else os.path.join(current, candidate)
            elif cmd_tok == "cd" and not cmd_args:
                target = os.path.expanduser("~")
            if target:
                current = os.path.normpath(target)
            out.append(current)
        return out

    @staticmethod
    def _git_toplevel(git_dir: str) -> Optional[str]:
        """Top-level directory of the repository `git_dir` belongs to, or None.

        None means the directory is outside any repository, or git itself could
        not answer. The caller then judges the folder's own files only, never a
        nested repository (whose ignore rules it does not know).
        """
        try:
            res = subprocess.run(
                ["git", "-C", git_dir, "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5
            )
        except Exception:
            return None
        if res.returncode == 0 and res.stdout.strip():
            return os.path.realpath(res.stdout.strip())
        return None

    @classmethod
    def _find_unignored_sensitive_file(cls, target_dir: str) -> Optional[str]:
        """
        Returns the repo-relative path of the first unignored sensitive file, or None.
        Prefers git itself: `ls-files -o` for untracked files, then `status` on
        tracked sensitive paths only (skipping deleted 'D' entries).
        """
        def _is_sensitive_name(name: str) -> bool:
            low = name.lower()
            if any(low.endswith(suf) for suf in cls._TEMPLATE_EXAMPLES):
                return False
            return name in cls.SENSITIVE_GIT_FILES or (name.startswith(".env") and not any(low.endswith(suf) for suf in cls._TEMPLATE_EXAMPLES))

        # 1. Fast & exact: ask git itself (only lists non-ignored files).
        # `git status -uall` refreshed the whole index and diffed every
        # tracked file on each `git add -A`. The same answer needs much less:
        # untracked, non-ignored files come from `ls-files -o` (no content
        # diff), and tracked files are filtered by name from the index first,
        # so `git status` only runs on the few sensitive paths, if any.
        def _git(args: List[str]) -> Optional[str]:
            res = subprocess.run(
                ["git", "-C", target_dir, *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5
            )
            return res.stdout if res.returncode == 0 else None

        try:
            untracked = _git(["ls-files", "-z", "--others", "--exclude-standard", "--", ":/"])
            if untracked is not None:
                for candidate in untracked.split("\0"):
                    if candidate and _is_sensitive_name(os.path.basename(candidate)):
                        return candidate
                tracked = _git(["ls-files", "-z", "--cached", "--", ":/"])
                if tracked is not None:
                    suspects = sorted({
                        c for c in tracked.split("\0")
                        if c and _is_sensitive_name(os.path.basename(c))
                    })
                    if not suspects:
                        return None
                    status = _git(["status", "--porcelain", "--", *suspects])
                    if status is not None:
                        for line in status.splitlines():
                            if len(line) >= 2 and line[:2] in (" D", "D ", "DD"):
                                continue
                            path_part = line[3:].strip() if len(line) > 3 else ""
                            if path_part.startswith('"') and path_part.endswith('"'):
                                path_part = path_part[1:-1]
                            for candidate in (seg.strip() for seg in path_part.split("->")):
                                if candidate and _is_sensitive_name(os.path.basename(candidate)):
                                    return candidate
                        return None
        except Exception as _ts_exc:
            _ts_record_swallowed('guard', _ts_exc)

        # 2. Fallback: bounded manual walk with cached .gitignore patterns
        ignore_patterns = cls._load_gitignore_patterns(target_dir)
        for root, dirs, files in os.walk(target_dir):
            # A nested repository has its own ignore rules: this walk only knows
            # `target_dir/.gitignore`, so it must never judge a repo's files.
            dirs[:] = [
                d for d in dirs
                if d not in (".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".turbo")
                and not os.path.exists(os.path.join(root, d, ".git"))
            ]
            for f in files:
                if _is_sensitive_name(f):
                    full = os.path.join(root, f)
                    rel_path = os.path.relpath(full, target_dir)
                    if not cls._matches_gitignore(full, target_dir, ignore_patterns):
                        return rel_path
        return None

    @staticmethod
    def _load_gitignore_patterns(repo_root: str) -> List[str]:
        gitignore_path = os.path.join(repo_root, ".gitignore")
        patterns: List[str] = []
        if not os.path.exists(gitignore_path):
            return patterns
        try:
            with open(gitignore_path, "r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if line and not line.startswith("#") and not line.startswith("!"):
                        patterns.append(line.lstrip("/"))
        except Exception as _ts_exc:
            _ts_record_swallowed('guard', _ts_exc)
        return patterns

    @staticmethod
    def _matches_gitignore(file_path: str, repo_root: str, patterns: List[str]) -> bool:
        if not patterns:
            return False
        filename = os.path.basename(file_path)
        rel_path = os.path.relpath(file_path, repo_root).replace("\\", "/")
        for clean_pattern in patterns:
            if fnmatch.fnmatch(filename, clean_pattern) or fnmatch.fnmatch(rel_path, clean_pattern):
                return True
            if clean_pattern.endswith("/") and rel_path.startswith(clean_pattern):
                return True
            if "/" not in clean_pattern and rel_path.startswith(clean_pattern + "/"):
                return True
        return False
