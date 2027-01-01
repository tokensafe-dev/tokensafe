"""
Command Sanitizer: Intercepts and rewrites shell commands in PreToolUse
to prevent context window poisoning from lockfile diffs, unconstrained logs,
and verbose test output.

Every rule operates per-stage: compound commands (a && b ; c | d) are split
quote-aware, each stage is optimized independently, and the result is rejoined
so rewrites never leak pathspecs into an unrelated stage (e.g. lockfile
excludes landing on `npm test` after `git diff && npm test`).
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import shlex
import shutil
import sys
from typing import Tuple, Dict, Any, List, Optional

class CommandSanitizer:
    """Optimizes terminal command lines to eliminate token waste."""

    # Test-runner guard: spots jest/vitest/package-manager test stages so they
    # can be forced into run-once mode (a watch-mode command never exits, and
    # an agent blocked on its completion waits forever)
    _TOKENSAFE_TESTS_RE = re.compile(r"\btokensafe\s+tests?\b")
    _TOKENSAFE_WRAP_RE = re.compile(r"\btokensafe\s+wrap\b")
    _VITEST_RE = re.compile(r"^\s*(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+)?(?:npx\s+|yarn\s+|pnpm\s+|bunx\s+)?vitest(?:\s|$)")
    _JEST_RE = re.compile(r"^\s*(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+)?(?:npx\s+|yarn\s+|pnpm\s+|bunx\s+)?jest(?:\s|$)")
    _JEST_SCRIPT_RE = re.compile(r"\b(?:react-scripts|craco)\s+test\b")
    # Jest-only flags positively fingerprint jest behind an opaque test script
    _JEST_FINGERPRINT_RE = re.compile(r"--watchAll|--detectOpenHandles|--testPathPattern|--testMatch|--runInBand")
    _BARE_WATCH_RE = re.compile(r"\s--watch(?=[\s]|$)")

    # Lockfiles and binary patterns that should never be dumped in git diffs or searches
    LOCKFILE_EXCLUDES = [
        "':!package-lock.json'",
        "':!pnpm-lock.yaml'",
        "':!yarn.lock'",
        "':!bun.lock'",
        "':!bun.lockb'",
        "':!Cargo.lock'",
        "':!go.sum'",
        "':!composer.lock'",
        "':!*.lock'",
        "':!*.min.js'",
        "':!*.min.css'",
        "':!*.bundle.js'",
        "':!*.map'",
    ]

    # Files whose `cat` dumps thousands of near-useless tokens into context
    _CAT_JUNK_RE = re.compile(
        r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lock|bun\.lockb"
        r"|Cargo\.lock|go\.sum|composer\.lock|poetry\.lock|Gemfile\.lock"
        r"|.*\.min\.js|.*\.min\.css|.*\.bundle\.js|.*\.map)$"
    )
    # Sensitive reads: pipe through `tokensafe redact` instead of pasting keys.
    _SENSITIVE_READ_NAMES = (
        "mcp_config.json", ".env", "credentials.json", "service_account.json",
        "id_rsa", "id_ed25519", ".npmrc", ".pypirc",
    )

    # Output limiters at command position that make an extra `| head` redundant
    _LIMITER_RE = re.compile(
        r"^(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+|env\s+)?(?:head|tail|less|wc|jq)\b"
    )
    _GIT_REF_RE = re.compile(
        r"^(?:HEAD(?:[~^]\d*)*|main|master|origin/[\w./-]+|[0-9a-f]{7,40}|[\w./-]+(?:\.\.\.?|@\{)[\w./@-]*|v?\d+\.\d+(?:\.\d+)*)$"
    )
    _FD_DUP_RE = re.compile(r"(?:^|\s)[0-9]*>&[0-9-]+(?=\s|$)")
    _FILE_REDIRECT_RE = re.compile(r"(?:^|\s)(?:[0-9]*>{1,2}|&>{1,2})")
    _PRECOMPILED_QUOTED_RE = re.compile(r"""'(?:[^']*)'|"(?:\\.|[^"\\])*"|`(?:[^`]*)`""")
    _ENV_PREFIX_RE = re.compile(r"""^\s*(?:[A-Za-z_]\w*=(?:"(?:\\.|[^"\\])*"|'[^']*'|\S*)\s+|sudo\s+|env\s+)*""")
    _SUBSHELL_WRAP_RE = re.compile(r"^\s*[\(\{].*[\)\}]\s*$")
    _GIT_DIFF_LIMIT_RE = re.compile(r"(?:\s-[0-9]+|\s-n\s*\d+|\s--max-count[=\s]\d+)")
    _GIT_SHOW_SHORT_RE = re.compile(r"--stat|--name-only|--name-status|\s-s\b|--oneline")
    _CURL_FILE_RE = re.compile(r"-o\s|-O\b|--output|-F\b|--form|-T\b|--upload-file|-I\b|--head")
    _LS_VERBOSE_RE = re.compile(r"\bls\s+-([lahA1pF]*l[lahA1pF]*)(?=\s|$)")
    _PKG_MANAGER_TEST_RE = re.compile(r"\b(?:yarn|npm|pnpm|bun)\s+(?:run\s+)?test(?:[:_-][\w.-]+)?\b")
    _NPM_TEST_RE = re.compile(r"\bnpm\s+(?:run\s+)?test[\w:./-]*")
    _CD_RE = re.compile(r'^\s*(?:cd|pushd)\s+(?:--\s+)?(["\']?)(.+?)\1\s*$')

    # (unit, limit) specs for end-of-command output caps
    _CAP_LINES_30 = ("n", 30)
    _CAP_LINES_200 = ("n", 200)
    _CAP_BYTES_4K = ("c", 4096)

    @staticmethod
    def split_stages(cmd: str) -> List[Tuple[str, str]]:
        """
        Quote-, escape-, and subshell-aware split of a shell command into
        (operator, stage) pairs. Operators: '', '|', '||', '&&', ';', '\\n'.
        """
        pairs: List[Tuple[str, str]] = []
        buf: List[str] = []
        quote = ""
        paren_depth = 0
        brace_depth = 0
        pending_op = ""
        i = 0
        n = len(cmd)

        def flush():
            stage = "".join(buf).strip()
            buf.clear()
            pairs.append((pending_op, stage))

        def heredoc_end(pos: int) -> int:
            """End of the heredoc opened at pos (its body is data), or 0 if none is."""
            if cmd[pos:pos + 2] != "<<" or cmd[pos + 2:pos + 3] == "<":
                return 0
            m_hd = re.match(r"""<<-?\s*['"]?([A-Za-z_]\w*)['"]?""", cmd[pos:])
            nl = cmd.find("\n", pos + m_hd.end()) if m_hd else -1
            if not m_hd or nl == -1:
                return 0
            closing = re.compile(r"^[ \t]*" + re.escape(m_hd.group(1)) + r"[ \t\r]*$\n?", re.M).search(cmd, nl + 1)
            return closing.end() if closing else n

        while i < n:
            ch = cmd[i]
            # `"$(cat <<'EOF' … )"`: quotes in the body do not close the string.
            if ch == "<" and cmd[i + 1:i + 2] == "<" and (not quote or (quote == '"' and re.search(r"\$\([^()\n]*$", "".join(buf)))):
                end_pos = heredoc_end(i)
                if end_pos:
                    buf.append(cmd[i:end_pos])
                    i = end_pos
                    continue
            if quote:
                # Backslash escapes inside "..." and `...` (not inside '...').
                if ch == "\\" and quote in ('"', "`") and i + 1 < n:
                    buf.append(ch)
                    buf.append(cmd[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                buf.append(ch)
                i += 1
                continue

            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == "#" and (i == 0 or cmd[i - 1] in " \t\n;&|("):
                # A comment: its apostrophe (`# don't`) is not an open quote.
                nl = cmd.find("\n", i)
                i = n if nl == -1 else nl
                continue
            if ch in ("'", '"', "`"):
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if ch == "(":
                paren_depth += 1
                buf.append(ch)
                i += 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
                i += 1
                continue
            if ch == "{" and (i == 0 or cmd[i - 1].isspace()):
                brace_depth += 1
                buf.append(ch)
                i += 1
                continue
            if ch == "}" and brace_depth > 0:
                brace_depth -= 1
                buf.append(ch)
                i += 1
                continue

            if paren_depth == 0 and brace_depth == 0:
                if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
                    flush()
                    pending_op = "&&"
                    i += 2
                    continue
                if ch == "|" and i + 1 < n and cmd[i + 1] == "|":
                    flush()
                    pending_op = "||"
                    i += 2
                    continue
                if ch == "&":
                    prev_ch = cmd[i - 1] if i > 0 else ""
                    next_ch = cmd[i + 1] if i + 1 < n else ""
                    if prev_ch not in (">", "<", "|") and next_ch != ">":
                        flush()
                        pending_op = "&"
                        i += 1
                        continue
                if ch == "|":
                    flush()
                    pending_op = "|"
                    i += 1
                    continue
                if ch in (";", "\n"):
                    flush()
                    pending_op = ch
                    i += 1
                    continue

            buf.append(ch)
            i += 1

        flush()
        cleaned = [(op, s) for op, s in pairs if s]
        if not cleaned:
            cleaned = [("", "")]
        return cleaned

    @staticmethod
    def join_stages(pairs: List[Tuple[str, str]]) -> str:
        """Rejoins (operator, stage) pairs from split_stages into a command line."""
        out = ""
        for op, stage in pairs:
            if not out:
                out = stage
            elif op == "\n":
                out += f"\n{stage}"
            elif op == "|":
                out += f" | {stage}"
            else:
                out += f" {op} {stage}"
        return out

    @classmethod
    def _has_redirect(cls, stage: str) -> bool:
        """True if the stage redirects stdout to a file/stream (ignoring 2>&1 merges and quoted '>')."""
        unquoted = cls._PRECOMPILED_QUOTED_RE.sub(" ", stage)
        without_fd_dups = cls._FD_DUP_RE.sub(" ", unquoted)
        return bool(cls._FILE_REDIRECT_RE.search(without_fd_dups))

    @classmethod
    def _strip_cmd_prefix(cls, stage: str) -> str:
        return cls._ENV_PREFIX_RE.sub("", stage.lstrip())

    @classmethod
    def _split_tokens_safe(cls, stage: str) -> List[str]:
        try:
            return shlex.split(stage, posix=(os.name != "nt"))
        except ValueError:
            return stage.split()

    @classmethod
    def _primary_cmd_and_args(cls, stage: str) -> Tuple[str, List[str]]:
        tokens = cls._split_tokens_safe(stage)
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("sudo", "env", "command", "time", "nohup"):
                idx += 1
                continue
            if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].replace("_", "").isalnum():
                idx += 1
                continue
            break
        if idx >= len(tokens):
            return "", []
        cmd_tok = os.path.basename(tokens[idx])
        return cmd_tok, tokens[idx + 1 :]

    @classmethod
    def _has_git_hooks(cls, cwd: Optional[str] = None) -> bool:
        """Checks if pre-commit hooks exist in cwd or git root."""
        base = os.path.abspath(os.path.expanduser(cwd)) if cwd else os.getcwd()
        cur = base
        for _ in range(5):
            if os.path.isfile(os.path.join(cur, ".husky", "pre-commit")):
                return True
            if os.path.isfile(os.path.join(cur, ".git", "hooks", "pre-commit")):
                return True
            if os.path.isfile(os.path.join(cur, ".pre-commit-config.yaml")):
                return True
            if os.path.isfile(os.path.join(cur, "lefthook.yml")):
                return True
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return False

    @classmethod
    def _is_tokensafe_available(cls) -> bool:
        """Returns True if tokensafe executable is in PATH or known install locations."""
        import shutil
        if shutil.which("tokensafe"):
            return True
        for candidate in (
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "tokensafe"),
            os.path.expanduser("~/.tokensafe/bin/tokensafe"),
            os.path.expanduser("~/.local/bin/tokensafe"),
            "/usr/local/bin/tokensafe",
        ):
            if os.path.exists(candidate):
                return True
        return False

    _FIND_COMPLEX_ARGS = frozenset({
        "-o", "-or", "-exec", "-execdir", "-ok", "-okdir", "-delete", "(", "\\(", "!",
        "-print", "-print0", "-printf", "-fprint", "-fprint0", "-fprintf", "-ls", "-fls",
        "-prune", "-quit",
    })
    _FIND_PRUNE = (
        "-not -path '*/.git' -not -path '*/.git/*' -not -path '*/node_modules/*' "
        "-not -path '*/venv/*' -not -path '*/.venv/*'"
    )
    # git diff modes whose result is an exit status or a list of files: hiding
    # lockfiles there changes the answer (diff --quiet passes on a lock change).
    _GIT_DIFF_FILE_MODES = (
        "--quiet", "--exit-code", "--name-only", "--name-status", "--stat", "--numstat",
        "--shortstat", "--dirstat", "--summary", "--check", "--raw", "--no-patch",
    )
    # curl short options that consume the rest of a clustered flag as their value.
    _CURL_ARG_SHORT = frozenset("AbcCdDeEFHKmoPQrTuUwxXyYz")

    @classmethod
    def _git_diff_reports_files(cls, arg: str) -> bool:
        return arg == "-s" or any(arg == m or arg.startswith(m + "=") for m in cls._GIT_DIFF_FILE_MODES)

    @staticmethod
    def _python_module(cmd_args: List[str]) -> str:
        """Module run by `python -m <module>` (empty when not -m)."""
        for i, a in enumerate(cmd_args):
            if a == "-m":
                return cmd_args[i + 1] if i + 1 < len(cmd_args) else ""
            if a.startswith("-m") and len(a) > 2:
                return a[2:]
            if not a.startswith("-"):
                return ""
        return ""

    @classmethod
    def _curl_fails_on_http_error(cls, cmd_args: List[str]) -> bool:
        for a in cmd_args:
            if a in ("--fail", "--fail-with-body", "--fail-early"):
                return True
            if a.startswith("-") and not a.startswith("--"):
                for ch in a[1:]:
                    if ch == "f":
                        return True
                    if ch in cls._CURL_ARG_SHORT:
                        break
        return False

    @classmethod
    def _optimize_stage(
        cls, stage: str, cwd: Optional[str] = None, non_posix: bool = False
    ) -> Optional[Tuple[str, int, str, Optional[Tuple[str, int]]]]:
        """
        Applies one rewrite rule to a single stage (command-position aware).
        Returns (new_stage, est_saved, reason, cap_spec) or None.
        """
        if cls._SUBSHELL_WRAP_RE.match(stage):
            return None

        cmd_tok, cmd_args = cls._primary_cmd_and_args(stage)
        if not cmd_tok:
            return None

        # git subcommands (skip optional flags like -C <dir>, -c k=v, --git-dir=...)
        if cmd_tok == "git":
            sub_idx = 0
            while sub_idx < len(cmd_args):
                a = cmd_args[sub_idx]
                if a in ("-C", "-c", "--git-dir", "--work-tree"):
                    sub_idx += 2
                elif a.startswith("-"):
                    sub_idx += 1
                else:
                    break
            subcmd = cmd_args[sub_idx] if sub_idx < len(cmd_args) else ""
            sub_args = cmd_args[sub_idx + 1 :]

            # git status: compact porcelain format + bounded output (a long-lived
            # monorepo branch can list hundreds of untracked files)
            if subcmd == "status":
                if "--porcelain" not in sub_args and "-s" not in sub_args and "--short" not in sub_args and "-uno" not in sub_args and "--untracked-files" not in stage:
                    new_stage = re.sub(r"\b(git(?:\s+-C\s+\S+)?\s+status)\b", r"\1 --porcelain", stage, count=1)
                    return new_stage, 1500, "Switched git status to compact porcelain output, capped to 200 lines", cls._CAP_LINES_200
                if ("-s" in sub_args or "--short" in sub_args) and not cls._has_redirect(stage):
                    return stage, 1200, "Capped short git status output to 200 lines", cls._CAP_LINES_200

            # git diff: exclude lockfiles/bundles and cap oversized diff output
            if subcmd == "diff":
                has_unified = any(a == "-U" or a.startswith(("-U", "--unified")) for a in sub_args)
                if not any(a.startswith(":!") for a in sub_args) and ":!" not in stage \
                        and not any(cls._git_diff_reports_files(a) for a in sub_args):
                    has_path = any(not a.startswith("-") and not cls._GIT_REF_RE.match(a) for a in sub_args)
                    if not has_path:
                        excludes_str = " ".join(cls.LOCKFILE_EXCLUDES)
                        base_diff = stage.rstrip()
                        if not has_unified:
                            base_diff = re.sub(r"\b(git(?:\s+-C\s+\S+)?\s+diff)\b", r"\1 -U1", base_diff, count=1)
                        if " -- " in base_diff or base_diff.endswith(" --"):
                            new_stage = f"{base_diff} {excludes_str}"
                        else:
                            new_stage = f"{base_diff} -- {excludes_str}"
                        return new_stage, 3500, "Excluded lockfiles/bundles from git diff", cls._CAP_LINES_200
                    if not has_unified and not cls._has_redirect(stage):
                        new_stage = re.sub(r"\b(git(?:\s+-C\s+\S+)?\s+diff)\b", r"\1 -U1", stage, count=1)
                        return new_stage, 1800, "Capped scoped git diff context and lines", cls._CAP_LINES_200

            # git log: cap unbounded commit history
            elif subcmd == "log":
                has_limit = bool(cls._GIT_DIFF_LIMIT_RE.search(stage))
                # -n 10 --reverse prints the 10 NEWEST commits oldest-first, not the
                # first 10; date bounds and A..B ranges are already bounded.
                bounded = any(
                    a == "--reverse"
                    or a.startswith(("--since", "--after", "--until", "--before"))
                    or (".." in a and not a.startswith("-"))
                    for a in sub_args
                )
                if not has_limit and not bounded:
                    if "--oneline" not in sub_args:
                        new_stage = re.sub(r"\b(git(?:\s+-C\s+\S+)?\s+log)\b", r"\1 -n 10 --oneline", stage, count=1)
                    else:
                        new_stage = re.sub(r"\b(git(?:\s+-C\s+\S+)?\s+log)\b", r"\1 -n 10", stage, count=1)
                    return new_stage, 1200, "Capped unbounded git log to 10 entries", None

            # git grep: exclude lockfiles & generated dirs via pathspecs
            elif subcmd == "grep":
                if ":!*.lock" not in stage and ":!bun.lock" not in stage:
                    git_excludes = "':!*.lock' ':!bun.lock' ':!bun.lockb' ':!package-lock.json' ':!dist' ':!build' ':!node_modules'"
                    if " -- " in stage or stage.rstrip().endswith(" --"):
                        new_stage = f"{stage.rstrip()} {git_excludes}"
                    else:
                        new_stage = f"{stage.rstrip()} -- . {git_excludes}"
                    return new_stage, 3500, "Excluded lockfiles from git grep and capped output", cls._CAP_LINES_30

            # git show: full patch dumps are capped
            elif subcmd == "show":
                if not cls._GIT_SHOW_SHORT_RE.search(stage):
                    return stage, 1500, "Capped git show patch output", cls._CAP_LINES_200

            # git blame: one output line per file line
            elif subcmd == "blame":
                if "-L" not in sub_args and not any(a.startswith("-L") for a in sub_args):
                    return stage, 1500, "Capped git blame output", cls._CAP_LINES_200

            # git push: eliminate interactive progress animation spam (Counting objects, Writing objects)
            elif subcmd == "push":
                if "--no-progress" not in sub_args and "-q" not in sub_args and "--quiet" not in sub_args:
                    new_stage = re.sub(r"\b(git(?:\s+-C\s+\S+)?\s+push)\b", r"\1 --no-progress", stage, count=1)
                    return new_stage, 800, "Added --no-progress to git push to eliminate object counting animation spam", None

            # git commit: wrap with tokensafe wrap when hooks exist and message is provided
            elif subcmd == "commit":
                has_msg = any(
                    a in ("-m", "--message", "-F", "--file", "--no-edit")
                    or a.startswith(("-m=", "--message=", "-F=", "--file="))
                    for a in sub_args
                )
                if has_msg and cls._has_git_hooks(cwd) and cls._is_tokensafe_available() and not cls._TOKENSAFE_WRAP_RE.search(stage):
                    wrapped = f"tokensafe wrap {shlex.quote(stage)}"
                    return wrapped, 2500, "Wrapped git commit with tokensafe wrap to compact pre-commit hooks and test output", None

        # pytest (or python -m pytest): compact quiet traceback
        if cmd_tok == "pytest" or (cmd_tok.startswith("python") and cls._python_module(cmd_args) == "pytest"):
            if "--tb=" not in stage and "-q" not in cmd_args and "--quiet" not in cmd_args:
                return f"{stage} -q --tb=short", 800, "Applied short traceback to pytest", None

        # python -m unittest (or python3 -m unittest): wrap with tokensafe wrap to fold test noise
        if cmd_tok.startswith("python") and cls._python_module(cmd_args) == "unittest":
            if cls._is_tokensafe_available() and not cls._TOKENSAFE_WRAP_RE.search(stage):
                wrapped = f"tokensafe wrap {shlex.quote(stage)}"
                return wrapped, 2000, "Wrapped python unittest with tokensafe wrap to compact test results into one-line summary", None

        # cargo test: quiet test runner by default when not specified
        if cmd_tok == "cargo" and cmd_args[:1] == ["test"]:
            if "--quiet" not in stage and "-q" not in stage and "--" not in stage:
                return f"{stage} -- --quiet", 600, "Applied quiet mode to cargo test", None

        # test runners: agents block on watch mode
        guard = cls._optimize_test_stage(stage, cwd, non_posix=non_posix)
        if guard:
            return guard

        # build commands: fold verbose progress spam and multi-page asset tables
        build_guard = cls._optimize_build_stage(stage, cwd)
        if build_guard:
            return build_guard

        # vite / React+Vite dev servers: route through zero-footprint `tokensafe dev`
        dev_guard = cls._optimize_vite_dev_stage(stage, cwd)
        if dev_guard:
            return dev_guard

        # FastAPI / backend dev servers: run through `tokensafe run-backend` so the global
        # autoload hook / sidecar mounts OUMV without editing the project.
        py_dev_guard = cls._optimize_python_dev_stage(stage, cwd)
        if py_dev_guard:
            return py_dev_guard
        be_dev_guard = cls._optimize_backend_dev_stage(stage, cwd)
        if be_dev_guard:
            return be_dev_guard

        # Verbose inline scripts (python3 -c / node -e): wrap with tokensafe wrap
        # to fold >40-line output before host 10.4KB truncation forces output.txt reads.
        if (
            cmd_tok in ("python", "python3", "node")
            and len(stage) >= 80
            and any(a in ("-c", "-e", "--eval") for a in cmd_args)
            and not cls._has_redirect(stage)
            and "|" not in stage
            and "<<" not in stage
            and not stage.rstrip().endswith("&")
            and not cls._TOKENSAFE_WRAP_RE.search(stage)
            and not cls._TOKENSAFE_TESTS_RE.search(stage)
            and cls._is_tokensafe_available()
        ):
            return f"tokensafe wrap {shlex.quote(stage)}", 1500, "Wrapped verbose inline script with tokensafe wrap to bound output", None

        # find: prune unbounded recursion on simple directory crawls (avoid breaking -o / -exec / -delete expressions)
        if cmd_tok == "find" and "node_modules" not in stage and ".git" not in stage:
            # An action before the appended tests would run on pruned paths too.
            has_complex = any(a in cls._FIND_COMPLEX_ARGS for a in cmd_args)
            if not has_complex and (
                re.search(r"\bfind\s+(\.|\/|[\w./-]+)\s*$", stage)
                or re.search(r"\bfind\s+\.\s+-name\b", stage)
            ):
                # '*/.*' also hid the dot-files being searched for (find . -name .env).
                new_stage = f"{stage} {cls._FIND_PRUNE}"
                return new_stage, 1500, "Pruned .git, node_modules, and venv from find", None

        # grep / egrep recursive search: exclude junk dirs and cap output
        if cmd_tok in ("grep", "egrep"):
            is_recursive = any(
                (a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a)) or a == "--recursive"
                for a in cmd_args
            )
            if is_recursive and "--exclude-dir" not in stage and "node_modules" not in stage:
                excludes = "--exclude='*.lock' --exclude='*.lockb' --exclude-dir={dist,build,node_modules,.git,coverage,__pycache__,.next,data}"
                return f"{stage} {excludes}", 2500, "Sanitized grep directories and capped output to 30 matches", cls._CAP_LINES_30

        # ripgrep: cap output
        if cmd_tok == "rg" and "-- " not in cmd_args and not any(a in ("-m", "--max-count", "-g", "--glob") or a.startswith(("-m", "--max-count=", "-g", "--glob=")) for a in cmd_args):
            new_stage = stage
            if "--no-ignore" in cmd_args:
                new_stage += " -g '!node_modules' -g '!.git' -g '!dist' -g '!build'"
            return new_stage, 2500, "Capped rg output to 30 matches and excluded junk dirs", cls._CAP_LINES_30

        # docker logs / docker container logs
        if cmd_tok == "docker" and (cmd_args[:1] == ["logs"] or cmd_args[:2] == ["container", "logs"]):
            if "--tail" not in stage and not any(a == "-n" or a.startswith(("-n", "--tail=")) for a in cmd_args):
                return f"{stage} --tail 100", 2000, "Capped docker logs to last 100 lines", None

        # docker build / docker compose build: fold the stage log without losing the
        # exit code. A `| tail -50` pipeline reports tail's status, so a failed build
        # read as success; `tokensafe wrap` keeps the command's own exit code and now
        # folds STEP/#n stage lines into a summary.
        if cmd_tok == "docker" and (cmd_args[:1] == ["build"] or cmd_args[:2] == ["compose", "build"]):
            if not cls._has_redirect(stage) and "|" not in stage and cls._is_tokensafe_available():
                return (
                    f"tokensafe wrap {shlex.quote(stage)}",
                    2500,
                    "Wrapped docker build with tokensafe wrap to fold stage logs and keep the exit code",
                    None,
                )

        # kubectl logs
        if cmd_tok == "kubectl" and cmd_args[:1] == ["logs"]:
            if "--tail" not in stage:
                return f"{stage} --tail=100", 2000, "Capped kubectl logs to last 100 lines", None

        # npm install/i/ci/add
        if cmd_tok == "npm" and cmd_args and cmd_args[0] in ("install", "i", "ci", "add"):
            if "--no-audit" not in cmd_args:
                return f"{stage} --no-progress --no-fund --no-audit", 600, "Silenced npm install progress/audit output", None

        # pip / pip3 install
        if cmd_tok in ("pip", "pip3") and cmd_args[:1] == ["install"]:
            if "-q" not in cmd_args and "--quiet" not in cmd_args:
                return f"{stage} -q", 400, "Applied quiet mode to pip install", None

        # cat on lockfiles/minified bundles: only rewrite when all paths are junk so normal files are never truncated
        if cmd_tok == "cat" and not cls._has_redirect(stage):
            if cmd_args and all(not p.startswith("-") for p in cmd_args):
                if all(cls._CAT_JUNK_RE.search(p) for p in cmd_args):
                    quoted_paths = " ".join(shlex.quote(p) for p in cmd_args)
                    return f"head -n 120 {quoted_paths}", 3000, "Replaced cat of lockfile/bundle with bounded head", None

        # curl printing to stdout
        if cmd_tok == "curl":
            if not cls._CURL_FILE_RE.search(stage) and not cls._curl_fails_on_http_error(cmd_args):
                return stage, 3000, "Capped curl stdout to 4096 bytes", cls._CAP_BYTES_4K

        # ls: no rewrite.  `ls -lh` -> `ls -1 -p` silently dropped -h/-l/-F
        # (and `-p` adds a trailing slash), so a size/mtime check became a
        # different question.  The 380-token estimate is not worth it.

        # Sensitive config reads: pipe through `tokensafe redact` so an API key
        # in mcp_config.json/.env never reaches the model's context.
        if cmd_tok in ("cat", "head", "tail", "grep", "egrep", "rg", "less"):
            joined = " ".join(cmd_args)
            if (
                any(name in joined for name in cls._SENSITIVE_READ_NAMES)
                and "tokensafe redact" not in stage
                and not cls._has_redirect(stage)
                and cls._is_tokensafe_available()
            ):
                return f"{stage} | tokensafe redact", 500, "Piped sensitive config output through `tokensafe redact`", None

        return None

    _POWERSHELL_HINT_RE = re.compile(
        r"\b(?:Write-Host|Write-Output|Get-ChildItem|Get-Content|Get-Process|"
        r"Get-Command|Select-String|Select-Object|Where-Object|ForEach-Object|"
        r"Invoke-RestMethod|Invoke-WebRequest)\b|\$LASTEXITCODE\b|@\s*'\s*$"
        r"|\$\s*\w+\s*=\s*@'\b",
        re.IGNORECASE | re.MULTILINE,
    )

    @classmethod
    def _is_non_posix_shell(cls, command: str) -> bool:
        """True on Windows (cmd/PowerShell) or when a command uses PowerShell syntax."""
        if os.name == "nt":
            return True
        return bool(cls._POWERSHELL_HINT_RE.search(command or ""))

    @classmethod
    def _optimize_test_stage(
        cls,
        stage: str,
        cwd: Optional[str] = None,
        non_posix: bool = False,
    ) -> Optional[Tuple[str, int, str, None]]:
        """
        Forces run-once mode on JS test-runner stages. Agents launch these in
        the background and block until process exit; watch mode or an unclosed
        jest handle ("Jest did not exit one second after the test run has
        completed") means the process never terminates and the agent waits
        forever. The guard:
          - normalizes bare --watch / --watchAll to =false for jest-family,
          - rewrites bare `vitest` to `vitest run` (--watch=false is unreliable),
          - appends --forceExit for jest-family so open handles cannot stall exit,
          - inserts ` -- ` after `npm test` so args reach the runner (npm
            silently swallows them otherwise, leaving default watch mode on),
          - prepends CI=true as a run-once fallback for opaque package scripts
            (CRA and vitest both gate watch mode on the CI variable).
        An opaque `yarn/npm test` script is classified via a jest-only flag
        fingerprint (--watchAll, --detectOpenHandles...) when present; without
        one, `cwd` unlocks a package.json peek at scripts.test ("react-scripts
        test" -> script-jest, "vitest" -> script-vitest). No cwd or an
        unrecognized script falls back to the conservative generic treatment.
        """
        if cls._TOKENSAFE_TESTS_RE.search(stage):
            return None
        cmd_tok, cmd_args = cls._primary_cmd_and_args(stage)
        # Do not rewrite `vitest bench` or `vitest typecheck`
        vitest_sub = cmd_args[1:2] if cmd_tok in ("npx", "yarn", "pnpm", "bunx") and cmd_args[:1] == ["vitest"] else cmd_args[:1]
        if (cmd_tok == "vitest" or cls._VITEST_RE.match(stage)) and not any(a in ("bench", "typecheck") for a in vitest_sub):
            runner = "vitest"
        elif cls._JEST_RE.match(stage) or cls._JEST_SCRIPT_RE.search(stage):
            runner = "jest"
        elif (cmd_tok == "bun" and cmd_args[:1] == ["test"]) or (cmd_tok in ("bunx",) and cmd_args[1:2] == ["test"]):
            runner = "bun"
        elif cls._PKG_MANAGER_TEST_RE.match(cls._strip_cmd_prefix(stage)):
            if cls._JEST_FINGERPRINT_RE.search(stage):
                runner = "jest"
            elif cls._strip_cmd_prefix(stage).startswith("bun "):
                runner = "bun"
            else:
                script_runner = cls._peek_test_script_runner(cwd)
                runner = {"jest": "script-jest", "vitest": "script-vitest"}.get(script_runner, "generic")
        else:
            return None

        new_stage = stage
        reasons: List[str] = []
        saved = 0

        if runner == "bun":
            if cls._BARE_WATCH_RE.search(new_stage):
                new_stage = cls._BARE_WATCH_RE.sub("", new_stage)
                reasons.append("Dropped bare --watch from bun test command")
                saved += 300
            if not non_posix and not re.search(r"\bCI=", new_stage):
                new_stage = f"CI=true {new_stage}"
                saved += 300
                reasons.append("Prepended CI=true for bun test run-once mode")
            if cls._is_tokensafe_available() and not cls._TOKENSAFE_WRAP_RE.search(new_stage):
                quoted = (
                    f'"{new_stage.replace(chr(34), chr(92) + chr(34))}"'
                    if non_posix
                    else shlex.quote(new_stage)
                )
                new_stage = f"tokensafe wrap {quoted}"
                saved += 2000
                reasons.append("Wrapped bun test with tokensafe wrap to fold passing tests into compact summary")
            if not reasons:
                return None
            return new_stage, saved, "; ".join(reasons), None

        if runner in ("vitest", "script-vitest"):
            if cls._BARE_WATCH_RE.search(new_stage):
                new_stage = cls._BARE_WATCH_RE.sub("", new_stage)
                reasons.append("Dropped bare --watch from vitest command")
                saved += 300
            if (
                runner == "vitest"
                and not re.search(r"\bvitest\s+(?:run|bench|typecheck)\b", new_stage)
                and "--run" not in cmd_args
            ):
                # Replace vitest at command position, never inside an env-var value
                new_stage = re.sub(r"^(\s*(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+)?(?:npx\s+|yarn\s+|pnpm\s+|bunx\s+)?)vitest\b", r"\1vitest run", new_stage, count=1)
                reasons.append("Rewrote vitest to one-shot `vitest run`")
                saved += 400
        elif runner in ("jest", "script-jest"):
            if cls._BARE_WATCH_RE.search(new_stage):
                new_stage = cls._BARE_WATCH_RE.sub(" --watch=false", new_stage)
                reasons.append("Normalized bare --watch to --watch=false")
                saved += 400
            if re.search(r"\s--watchAll(?=[\s]|$)", new_stage):
                new_stage = re.sub(r"\s--watchAll(?=[\s]|$)", " --watchAll=false", new_stage)
                reasons.append("Normalized bare --watchAll to --watchAll=false")
                saved += 400
            if runner == "script-jest" and "--watch=false" not in new_stage:
                # A script like "jest --watch" can bake watch mode in; jest's
                # yargs parser takes the last flag, so this one wins over it
                new_stage += " --watch=false"
                reasons.append("Appended --watch=false (package.json script may bake watch mode in)")
                saved += 300
            if "--forceExit" not in new_stage:
                new_stage += " --forceExit"
                reasons.append("Appended --forceExit so jest exits despite open handles")
                saved += 800

        # npm silently swallows args without ` -- `: insert ` -- ` unless caller is
        # passing npm's own flags (--workspace, --prefix, --silent, -w, --if-present).
        npm_match = cls._NPM_TEST_RE.search(new_stage)
        if npm_match and " -- " not in new_stage:
            tail = new_stage[npm_match.end():].lstrip()
            if tail and not tail.startswith(("--workspace", "-w ", "-w=", "--prefix", "--silent", "--if-present")):
                new_stage = new_stage[:npm_match.end()] + " -- " + tail
                reasons.append("Inserted ` -- ` so npm forwards args to the test runner")
                saved += 600

        if not non_posix and not re.search(r"\bCI=", new_stage):
            new_stage = f"CI=true {new_stage}"
            saved += 300
            if runner == "generic":
                reasons.append("Prepended CI=true so an unknown test runner stays in run-once mode")
            else:
                reasons.append("Prepended CI=true for run-once mode")

        if not reasons:
            return None
        return new_stage, saved, "; ".join(reasons), None

    @classmethod
    def _peek_test_script_runner(cls, cwd: Optional[str]) -> Optional[str]:
        """
        Classifies the runner behind an opaque package.json test script
        (e.g. "test": "react-scripts test" -> "jest"). Returns "jest",
        "vitest", or None when cwd is unknown, package.json is missing or
        unreadable, or the script is an unrecognized runner — callers then
        fall back to the conservative generic treatment.
        """
        if not cwd:
            return None
        try:
            with open(os.path.join(cwd, "package.json"), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        scripts = data.get("scripts")
        script = scripts.get("test") if isinstance(scripts, dict) else None
        if not isinstance(script, str):
            return None
        if re.search(r"\bvitest\b", script):
            return "vitest"
        if re.search(r"\bjest\b", script) or cls._JEST_SCRIPT_RE.search(script):
            return "jest"
        return None

    @classmethod
    def _optimize_build_stage(cls, stage: str, cwd: Optional[str] = None) -> Optional[Tuple[str, int, str, None]]:
        """
        Wraps long-output build commands (vite build, npm run build, next build, cargo build)
        with `tokensafe wrap` so progress carriage-return spam and multi-page asset tables
        are folded into a clean 3-4 line summary while preserving 100% of compiler errors
        and the exact exit code.
        """
        if cls._TOKENSAFE_WRAP_RE.search(stage) or cls._TOKENSAFE_TESTS_RE.search(stage):
            return None
        if cls._has_redirect(stage) or "|" in stage:
            return None

        cmd_tok, cmd_args = cls._primary_cmd_and_args(stage)
        if not cmd_tok:
            return None

        is_build = False
        saved = 1800
        reason = "Wrapped build command with tokensafe wrap to fold progress noise and asset tables"

        # 1. Build commands
        if cmd_tok == "npm":
            is_build = any(a in ("build", "build:prod", "build:cloud") or a.startswith("build:") for a in cmd_args) or (
                "run" in cmd_args and any("build" in a for a in cmd_args)
            )
        elif cmd_tok in ("yarn", "pnpm", "bun"):
            is_build = any(a in ("build", "build:prod", "build:cloud") or "build" in a for a in cmd_args)
        elif cmd_tok == "vite" and "build" in cmd_args:
            is_build = True
        elif cmd_tok in ("npx", "bunx"):
            is_build = ("vite" in cmd_args and "build" in cmd_args) or ("next" in cmd_args and "build" in cmd_args)
        elif cmd_tok == "next" and "build" in cmd_args:
            is_build = True
        elif cmd_tok == "cargo" and cmd_args[:1] == ["build"]:
            is_build = True

        # 2. TypeScript compiler & type-checking commands (tsc, npx tsc, npm run typecheck)
        if not is_build:
            if cmd_tok == "tsc":
                is_build = True
                saved = 2500
                reason = "Wrapped TypeScript compiler command with tokensafe wrap to compact error cascades"
            elif cmd_tok in ("npx", "bunx") and "tsc" in cmd_args:
                is_build = True
                saved = 2500
                reason = f"Wrapped {cmd_tok} tsc command with tokensafe wrap to compact error cascades"
            elif cmd_tok in ("npm", "yarn", "pnpm", "bun"):
                typecheck_hit = any(
                    a in ("typecheck", "type-check", "tsc", "check-types") or "typecheck" in a or "type-check" in a
                    for a in cmd_args
                )
                if typecheck_hit:
                    is_build = True
                    saved = 2500
                    reason = f"Wrapped {cmd_tok} typecheck command with tokensafe wrap to compact error cascades"

        # 3. Linter commands (eslint, npx eslint, biome, npx biome)
        if not is_build:
            if cmd_tok in ("eslint", "biome"):
                is_build = True
                saved = 1500
                reason = f"Wrapped {cmd_tok} linter command with tokensafe wrap to bound output"
            elif cmd_tok in ("npx", "bunx") and any(a in ("eslint", "biome") for a in cmd_args):
                is_build = True
                saved = 1500
                reason = f"Wrapped {cmd_tok} linter command with tokensafe wrap to bound output"

        if not is_build:
            return None

        if not cls._is_tokensafe_available():
            return None

        wrapped = f"tokensafe wrap {shlex.quote(stage)}"
        return wrapped, saved, reason, None

    @classmethod
    def _tokensafe_ui_available(cls, cwd: str) -> bool:
        """True when a tokensafe-ui CLI is installed locally or globally.

        Without it the rewrite would make `npm run dev` fetch the companion package
        via npx at dev-server start (or fail offline), so the command must stay as-is.
        """
        try:
            from tokensafe.retrofit import resolve_tokensafe_ui_cli
            return resolve_tokensafe_ui_cli(cwd) is not None
        except Exception:
            return False

    @classmethod
    def _is_fastapi_workspace(cls, cwd: Optional[str]) -> bool:
        """Cheap, side-effect-free FastAPI detection for the rewrite decision."""
        if not cwd or not os.path.isdir(cwd):
            return False
        for name in ("pyproject.toml", "requirements.txt", "main.py", "app.py"):
            path = os.path.join(cwd, name)
            try:
                if os.path.isfile(path):
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        if "fastapi" in f.read().lower():
                            return True
            except OSError:
                continue
        app_dir = os.path.join(cwd, "app")
        for name in ("main.py", "app.py"):
            path = os.path.join(app_dir, name)
            try:
                if os.path.isfile(path):
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        if "fastapi" in f.read().lower():
                            return True
            except OSError:
                continue
        return False

    @classmethod
    def _optimize_python_dev_stage(cls, stage: str, cwd: Optional[str] = None) -> Optional[Tuple[str, int, str, None]]:
        """Rewrites `uvicorn ...` / `python -m uvicorn ...` into `tokensafe run-backend ...`.

        The wrapper only sets PYTHONPATH/TOKENSAFE_OUMV_AUTOMOUNT and execs the same
        command, so the agent keeps control of ports/flags and the repository stays
        untouched.
        """
        stripped = stage.strip()
        if "tokensafe run-backend" in stripped or "tokensafe inject" in stripped:
            return None
        if not re.match(r"^(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+)?(?:(?:python[0-9.]*\s+-m\s+)?uvicorn|fastapi\s+dev)\b", stripped):
            return None
        if not cls._is_fastapi_workspace(cwd):
            return None
        rewritten = f"tokensafe run-backend {stripped}"
        try:
            from tokensafe import dev_supervisor
            port_m = re.search(r"--port[= ](\d{2,5})", stripped)
            dev_supervisor.save_recipe(cwd, "backend", rewritten, port=int(port_m.group(1)) if port_m else 8000)
        except Exception as _ts_exc:
            _ts_record_swallowed('command_sanitizer', _ts_exc)
        return (
            rewritten,
            1400,
            "Routed FastAPI dev server through `tokensafe run-backend` (auto-mounts OUMV, no repo changes)",
            None,
        )

    @classmethod
    def _optimize_backend_dev_stage(cls, stage: str, cwd: Optional[str] = None) -> Optional[Tuple[str, int, str, None]]:
        """Record backend launch recipes and wrap Laravel/Symfony/Spring Boot dev commands."""
        if not cwd or not os.path.isdir(cwd):
            return None
        stripped = stage.strip()
        if "tokensafe run-backend" in stripped or "tokensafe inject" in stripped:
            return None
        if cls._has_redirect(stripped) or "|" in stripped:
            return None
        matched = False
        default_port = 8080
        if re.match(r"^(?:[A-Za-z_]\w*=\S*\s+)*php\s+artisan\s+serve\b", stripped) and os.path.isfile(os.path.join(cwd, "artisan")):
            matched, default_port = True, 8000
        elif re.match(r"^(?:[A-Za-z_]\w*=\S*\s+)*symfony\s+server:start\b", stripped) and os.path.isfile(os.path.join(cwd, "composer.json")):
            matched, default_port = True, 8000
        elif re.match(r"^(?:[A-Za-z_]\w*=\S*\s+)*(?:\./mvnw|mvn)\s+spring-boot:run\b", stripped) and os.path.isfile(os.path.join(cwd, "pom.xml")):
            matched, default_port = True, 8080
        elif re.match(r"^(?:[A-Za-z_]\w*=\S*\s+)*(?:\./gradlew|gradle)\s+bootRun\b", stripped) and (
            os.path.isfile(os.path.join(cwd, "build.gradle")) or os.path.isfile(os.path.join(cwd, "build.gradle.kts"))
        ):
            matched, default_port = True, 8080
        if not matched:
            return None
        rewritten = f"tokensafe run-backend {stripped}"
        try:
            from tokensafe import dev_supervisor
            port_m = re.search(r"--port[= ](\d{2,5})", stripped)
            dev_supervisor.save_recipe(cwd, "backend", rewritten, port=int(port_m.group(1)) if port_m else default_port)
        except Exception as _ts_exc:
            _ts_record_swallowed('command_sanitizer', _ts_exc)
        return (
            rewritten,
            1400,
            "Routed backend dev server through `tokensafe run-backend` (auto-mounts OUMV sidecar, no repo changes)",
            None,
        )

    @classmethod
    def _optimize_vite_dev_stage(cls, stage: str, cwd: Optional[str] = None) -> Optional[Tuple[str, int, str, None]]:
        """
        Rewrites Vite+React dev server launches (`vite`, `npm run dev`, `bun run dev`, `pnpm dev`, `yarn dev`)
        to zero-footprint `tokensafe dev` when `tokensafe-ui` is not yet wired in the project's Vite config,
        so live OUMV RPC starts automatically without mutating repository files.

        Only launches whose flags `tokensafe dev` can reproduce are rewritten: any other
        flag (`--mode`, `--config`, `--`, …) means the original command is preserved,
        because dropping it would silently start the dev server in a different config.
        """
        if not cwd or not os.path.isdir(cwd):
            return None
        if cls._TOKENSAFE_WRAP_RE.search(stage) or cls._TOKENSAFE_TESTS_RE.search(stage):
            return None
        if cls._has_redirect(stage) or "|" in stage:
            return None

        cmd_tok, cmd_args = cls._primary_cmd_and_args(stage)
        if not cmd_tok:
            return None

        is_vite_dev = False
        passthrough: List[str] = []
        unknown: List[str] = []

        def _extract_vite_flags(args_list: List[str]) -> Tuple[List[str], List[str]]:
            """Splits dev flags tokensafe-ui supports from everything it would drop."""
            out: List[str] = []
            rest: List[str] = []
            i = 0
            if args_list[:1] == ["--"]:
                i = 1
            while i < len(args_list):
                a = args_list[i]
                if a == "--":
                    rest.extend(args_list[i:])
                    break
                if a in ("--open",):
                    out.append(a)
                elif a == "--host":
                    if i + 1 < len(args_list) and not args_list[i + 1].startswith("-"):
                        out.append(f"--host={args_list[i + 1]}")
                        i += 1
                    else:
                        out.append("--host")
                elif a.startswith(("--port=", "--host=")):
                    out.append(a)
                elif a in ("--port", "-p") and i + 1 < len(args_list):
                    out.append(f"--port={args_list[i + 1]}")
                    i += 1
                else:
                    rest.append(a)
                i += 1
            return out, rest

        pkg_json_path = os.path.join(cwd, "package.json")
        if not os.path.isfile(pkg_json_path):
            return None
        try:
            with open(pkg_json_path, "r", encoding="utf-8") as fh:
                pkg = json.load(fh)
        except Exception:
            return None
        if not isinstance(pkg, dict):
            return None
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        has_supported_fe = any(d in deps for d in ("react", "vue", "solid-js", "@angular/core"))
        if not has_supported_fe or "vite" not in deps:
            return None

        # Skip if tokensafe-ui is already wired into vite.config.*
        for cfg_name in ("vite.config.ts", "vite.config.js", "vite.config.mts", "vite.config.mjs"):
            cfg_path = os.path.join(cwd, cfg_name)
            if os.path.isfile(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8", errors="ignore") as cf:
                        if "tokensafe-ui" in cf.read():
                            return None
                except Exception as _ts_exc:
                    _ts_record_swallowed('command_sanitizer', _ts_exc)

        if cmd_tok == "vite" and (not cmd_args or cmd_args[0].startswith("-") or cmd_args[0] in ("dev", "serve")):
            is_vite_dev = True
            rest_args = cmd_args[1:] if cmd_args[:1] in (["dev"], ["serve"]) else cmd_args
            passthrough, unknown = _extract_vite_flags(rest_args)
        elif cmd_tok in ("npx", "bunx") and cmd_args[:1] == ["vite"] and (len(cmd_args) == 1 or cmd_args[1].startswith("-") or cmd_args[1] in ("dev", "serve")):
            is_vite_dev = True
            rest_args = cmd_args[2:] if cmd_args[1:2] in (["dev"], ["serve"]) else cmd_args[1:]
            passthrough, unknown = _extract_vite_flags(rest_args)
        elif cmd_tok in ("npm", "bun", "pnpm", "yarn"):
            sub = cmd_args[:2]
            is_dev_script = (sub == ["run", "dev"]) or (cmd_tok in ("pnpm", "yarn") and cmd_args[:1] == ["dev"])
            if is_dev_script:
                scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
                dev_script = str(scripts.get("dev") or "")
                if re.search(r"(?:^|\s)vite(?:\s|$)", dev_script):
                    is_vite_dev = True
                    script_idx = 2 if sub == ["run", "dev"] else 1
                    passthrough, unknown = _extract_vite_flags(cmd_args[script_idx:])

        if not is_vite_dev or unknown:
            return None
        if not cls._tokensafe_ui_available(cwd):
            return None

        flags_str = (" " + " ".join(passthrough)) if passthrough else ""
        rewritten = f"tokensafe dev --detach{flags_str}"
        try:
            from tokensafe import dev_supervisor
            port_m = re.search(r"--port=(\d{2,5})", flags_str)
            dev_supervisor.save_recipe(cwd, "frontend", rewritten, port=int(port_m.group(1)) if port_m else 5173, extra_args=passthrough)
        except Exception as _ts_exc:
            _ts_record_swallowed('command_sanitizer', _ts_exc)
        return rewritten, 500, "Routed Vite+React dev server through zero-footprint detached `tokensafe dev --detach` for live OUMV", None

    _MIN_REWRITE_TOKENS = 120

    @classmethod
    def _min_rewrite_tokens(cls) -> int:
        """Estimated savings below which a rewrite is cosmetic noise."""
        try:
            return max(0, int(os.environ.get("TOKENSAFE_MIN_COMMAND_SAVINGS", cls._MIN_REWRITE_TOKENS)))
        except (TypeError, ValueError):
            return cls._MIN_REWRITE_TOKENS

    @classmethod
    def rewrite_policy(cls) -> Dict[str, Any]:
        """Whether command rewriting is on, and what switched it off.

        Rewriting changes the text of a command, so there has to be one switch
        that turns every rule off without uninstalling: a rewrite that breaks a
        peculiar shell (a wrapper that needs its exact argv, a CI action that
        diffs the command line) otherwise leaves the user to disable TokenSafe
        entirely. Returns {"enabled", "source", "env"} so a caller can name the
        reason instead of guessing why nothing was rewritten.
        """
        raw = os.environ.get("TOKENSAFE_SANITIZE_DISABLE", "").strip()
        disabled = raw.lower() in ("1", "true", "yes", "on")
        return {
            "enabled": not disabled,
            "source": "env" if raw else "default",
            "env": "TOKENSAFE_SANITIZE_DISABLE",
            "value": raw,
        }

    # Stable names for every rewrite, keyed by the sentence the optimizer
    # returns. The name is the interface (`guard explain` prints it, and a user
    # reports it), the sentence is the detail: rewording a sentence must not
    # rename a rule, and a new rewrite cannot ship anonymous —
    # tests/test_command_sanitizer.py asserts every reason literal in this
    # module has a name here.
    RULES: Dict[str, Tuple[str, str]] = {
        "Switched git status to compact porcelain output, capped to 200 lines": ("git-status-compact", "git"),
        "Capped short git status output to 200 lines": ("git-status-short-cap", "git"),
        "Excluded lockfiles/bundles from git diff": ("git-diff-no-lockfiles", "git"),
        "Capped scoped git diff context and lines": ("git-diff-scoped-cap", "git"),
        "Capped unbounded git log to 10 entries": ("git-log-cap", "git"),
        "Excluded lockfiles from git grep and capped output": ("git-grep-no-lockfiles", "git"),
        "Capped git show patch output": ("git-show-patch-cap", "git"),
        "Capped git blame output": ("git-blame-cap", "git"),
        "Added --no-progress to git push to eliminate object counting animation spam": ("git-push-quiet", "git"),
        "Wrapped git commit with tokensafe wrap to compact pre-commit hooks and test output": ("git-commit-wrapped", "git"),
        "Applied short traceback to pytest": ("pytest-short-traceback", "tests"),
        "Wrapped python unittest with tokensafe wrap to compact test results into one-line summary": ("unittest-wrapped", "tests"),
        "Applied quiet mode to cargo test": ("cargo-test-quiet", "tests"),
        "Pruned .git, node_modules, and venv from find": ("find-prune", "search"),
        "Sanitized grep directories and capped output to 30 matches": ("grep-scoped", "search"),
        "Capped rg output to 30 matches and excluded junk dirs": ("rg-scoped", "search"),
        "Capped docker logs to last 100 lines": ("docker-logs-cap", "logs"),
        "Capped kubectl logs to last 100 lines": ("kubectl-logs-cap", "logs"),
        "Silenced npm install progress/audit output": ("npm-install-quiet", "install"),
        "Applied quiet mode to pip install": ("pip-install-quiet", "install"),
        "Replaced cat of lockfile/bundle with bounded head": ("cat-lockfile-bounded", "read"),
        "Capped curl stdout to 4096 bytes": ("curl-stdout-cap", "network"),
        "Piped sensitive config output through `tokensafe redact`": ("sensitive-read-redacted", "secrets"),
        "Routed Vite+React dev server through zero-footprint detached `tokensafe dev --detach` for live OUMV": ("vite-dev-detached", "dev"),
        "Routed backend dev server through `tokensafe run-backend` (auto-mounts OUMV sidecar, no repo changes)": ("backend-dev-oumv", "dev"),
        "Wrapped verbose inline script with tokensafe wrap to bound output": ("inline-script-wrapped", "script"),
    }

    @classmethod
    def rule_name(cls, reason: str) -> str:
        """The registered name for a rewrite sentence, or `unnamed`.

        `unnamed` is a visible gap on purpose: it means a rewrite reached a user
        without a name to look up or report.
        """
        entry = cls.RULES.get(str(reason or "").strip())
        return entry[0] if entry else "unnamed"

    @classmethod
    def explain(cls, command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Which named rules would rewrite this command, and to what.

        Runs the same code path as `sanitize` and only adds names, so "why did
        TokenSafe change my command?" is answerable with an id to look up
        instead of a sentence to grep for.
        """
        rewritten, saved, reason = cls.sanitize(command, cwd=cwd)
        details = [part for part in str(reason or "").split("; ") if part]
        return {
            "command": str(command or ""),
            "rewritten": rewritten or "",
            "changed": bool(rewritten) and rewritten != command,
            "tokens_saved": int(saved or 0),
            "rules": [{"name": cls.rule_name(part), "detail": part} for part in details],
            "policy": cls.rewrite_policy(),
            "is_test_command": cls.is_test_command(command),
        }

    @classmethod
    def sanitize(cls, command: str, cwd: Optional[str] = None) -> Tuple[Optional[str], int, str]:
        """
        Analyzes a shell command stage by stage. If any stage creates massive
        token waste, returns (rewritten_command, est_tokens_saved, reason).
        If no change is needed, returns (None, 0, "").
        `cwd` is the working directory the command will run in; when provided,
        the test-runner guard may read <cwd>/package.json to identify the
        runner behind an opaque test script. A `cd` stage updates that
        directory for the stages that follow (cd app && yarn test ...).
        """
        if not command or not command.strip():
            return None, 0, ""
        if not cls.rewrite_policy()["enabled"]:
            # One switch for every rule: the command goes out byte-identical so a
            # wrapper that needs its exact argv still works.
            return None, 0, ""

        pairs = cls.split_stages(command.strip())
        non_posix = cls._is_non_posix_shell(command)
        string_changed = False
        total_saved = 0
        reasons: List[str] = []
        cap_spec: Optional[Tuple[str, int]] = None
        current_dir = os.path.abspath(os.path.expanduser(cwd)) if cwd else None

        for i, (op, stage) in enumerate(pairs):
            cd_match = cls._CD_RE.match(stage)
            if cd_match:
                target = os.path.expanduser(cd_match.group(2).strip())
                if target and target != "-":
                    base = current_dir or os.getcwd()
                    current_dir = os.path.normpath(
                        target if os.path.isabs(target) else os.path.join(base, target)
                    )
            res = cls._optimize_stage(stage, current_dir, non_posix=non_posix)
            if not res:
                continue
            new_stage, saved, reason, rule_cap = res
            piped = i + 1 < len(pairs) and pairs[i + 1][0] in ("|", "|&")
            if "git log" in reason and (piped or cls._has_redirect(stage)):
                # The history feeds another program or a file, not the model:
                # capping it makes `git log | grep fix` miss matches silently.
                continue
            if new_stage != stage:
                pairs[i] = (op, new_stage)
                string_changed = True
            total_saved += saved
            reasons.append(reason)
            # Only the FINAL stage may request the end-of-command cap: an
            # earlier stage's cap would land after unrelated trailing stages
            # (e.g. capping `npm test` instead of the `git grep` that fed it).
            if rule_cap and i == len(pairs) - 1:
                cap_spec = rule_cap

        cap_applied = False
        if cap_spec and not non_posix:
            last_stage = pairs[-1][1]
            if not cls._LIMITER_RE.match(last_stage) and not cls._has_redirect(last_stage):
                unit, limit = cap_spec
                pairs[-1] = (pairs[-1][0], f"{last_stage} | head -{unit} {limit}")
                cap_applied = True

        if not (string_changed or cap_applied):
            return None, 0, ""
        # A rewrite the host will announce as "arguments changed" must buy real
        # savings; a 30-token cosmetic flag swap is not worth the confusion.
        # The end-of-command cap is structural (bounded output) and always kept.
        if not cap_applied and total_saved < cls._min_rewrite_tokens():
            return None, 0, ""

        return cls.join_stages(pairs), total_saved, "; ".join(reasons)

    _ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_]\w*=")
    _PIPE_RUNNER_RE = re.compile(
        r"^(?:[A-Za-z_]\w*=\S*\s+)*(?:sudo\s+)?"
        r"(?:"
        r"python(?:\d+(?:\.\d+)*)?\s+-m\s+(?:unittest|pytest)\b|"
        r"pytest\b|vitest\b|jest\b|tokensafe\s+tests?\b|make\b|tsc\b|"
        r"(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?(?:test|build|lint|typecheck|check)\b|"
        r"(?:go|cargo)\s+(?:test|build|check|vet)\b"
        r")"
    )
    _PIPE_MASK_RE = re.compile(r"^(?:tail|head|grep|rg)\b")
    _PKILL_PORT_RE = re.compile(r"(?:--port[= ]|:|localhost.*|127\.0\.0\.1.*|tcp.*)(\d{2,5})\b")
    _TIMEOUT_ARG_OPTS = {"-k", "--kill-after", "-s", "--signal"}
    _TIMEOUT_FLAG_OPTS = {"--preserve-status", "--foreground", "-v", "--verbose"}

    @classmethod
    def _token_spans(cls, text: str, start: int = 0) -> List[Tuple[int, int]]:
        """Whitespace tokens of ``text`` with their raw spans, quote/escape aware.

        Repairs splice the original text with these spans instead of re-joining
        shlex tokens: `shlex.quote` turns `2>&1` into `'2>&1'` and `*.py` into
        `'*.py'`, which silences a redirection or a glob while looking harmless.
        """
        spans: List[Tuple[int, int]] = []
        i = start
        n = len(text)
        while i < n:
            while i < n and text[i].isspace():
                i += 1
            if i >= n:
                break
            begin = i
            quote = ""
            while i < n:
                ch = text[i]
                if quote:
                    if ch == "\\" and quote == '"' and i + 1 < n:
                        i += 2
                        continue
                    if ch == quote:
                        quote = ""
                    i += 1
                    continue
                if ch in ("'", '"'):
                    quote = ch
                    i += 1
                    continue
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch.isspace():
                    break
                i += 1
            spans.append((begin, i))
        return spans

    @classmethod
    def _repair_timeout_stage(cls, stage: str, platform: str) -> Optional[str]:
        if platform != "darwin" or shutil.which("timeout"):
            return None
        try:
            tokens = shlex.split(stage, posix=True)
        except ValueError:
            return None
        idx = 0
        while idx < len(tokens) and cls._ENV_ASSIGN_RE.match(tokens[idx]):
            idx += 1
        if idx < len(tokens) and tokens[idx] == "sudo":
            idx += 1
        if idx >= len(tokens) or tokens[idx] != "timeout":
            return None
        timeout_index = idx
        idx += 1
        consumed = 1  # the `timeout` word itself
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--":
                idx += 1
                consumed += 1
                break
            if tok in cls._TIMEOUT_ARG_OPTS:
                idx += 2
                consumed += 2
                continue
            if any(tok.startswith(o + "=") for o in cls._TIMEOUT_ARG_OPTS) or tok in cls._TIMEOUT_FLAG_OPTS:
                idx += 1
                consumed += 1
                continue
            if tok.startswith("-"):
                idx += 1
                consumed += 1
                continue
            break
        if idx >= len(tokens) - 1:
            return None
        consumed += 1  # the duration token
        spans = cls._token_spans(stage)
        if len(spans) < len(tokens):
            return None
        begin = spans[timeout_index][0]
        end = spans[timeout_index + consumed - 1][1]
        if not stage[begin:end].startswith("timeout"):
            return None
        rest_raw = stage[end:].lstrip()
        if not rest_raw:
            return None
        head = stage[:begin]
        if not head or head[-1].isspace():
            joiner = ""
        else:
            joiner = " "
        if shutil.which("gtimeout"):
            kept = re.sub(r"^timeout\b", "gtimeout", stage[begin:end], count=1)
            return f"{head}{joiner}{kept} {rest_raw}"
        return f"{head}{joiner}{rest_raw}"

    @classmethod
    def _pkill_pattern_compiles(cls, pattern: str) -> bool:
        try:
            re.compile(pattern)
        except re.error:
            return False
        return True

    @classmethod
    def _repair_pkill_stage(cls, stage: str) -> Optional[str]:
        try:
            tokens = shlex.split(stage, posix=True)
        except ValueError:
            return None
        idx = 0
        while idx < len(tokens) and cls._ENV_ASSIGN_RE.match(tokens[idx]):
            idx += 1
        if idx < len(tokens) and tokens[idx] == "sudo":
            idx += 1
        if idx >= len(tokens) or tokens[idx] != "pkill":
            return None
        has_f = False
        pat_idx: Optional[int] = None
        for j in range(idx + 1, len(tokens)):
            tok = tokens[j]
            if tok.startswith("-") and tok != "-":
                if "f" in tok[1:]:
                    has_f = True
            elif pat_idx is None:
                pat_idx = j
        if not has_f or pat_idx is None:
            return None
        pattern = tokens[pat_idx]
        # A pattern that compiles is a deliberate regex (`foo(bar)`, `a.b`):
        # escaping it would change what pkill matches, so leave it alone.
        if cls._pkill_pattern_compiles(pattern):
            return None
        ports = cls._PKILL_PORT_RE.findall(pattern)
        if len(ports) == 1:
            port = ports[0]
            return f'pids=$(lsof -ti tcp:{port}) && [ -n "$pids" ] && kill $pids'
        escaped = re.sub(r"(?<!\\)([()|+\[\]{}])", r"\\\1", pattern)
        if escaped == pattern or not cls._pkill_pattern_compiles(escaped):
            return None
        spans = cls._token_spans(stage)
        if len(spans) != len(tokens):
            return None
        begin, end = spans[pat_idx]
        raw = stage[begin:end]
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            # Keep the caller's quoting: a pattern with spaces must stay one token.
            escaped = f"{raw[0]}{escaped}{raw[0]}"
        return stage[:begin] + escaped + stage[end:]

    @classmethod
    def _repair_python_test_stage(cls, stage: str) -> Optional[str]:
        if cls._TOKENSAFE_TESTS_RE.search(stage) or cls._TOKENSAFE_WRAP_RE.search(stage):
            return None
        cmd_tok, cmd_args = cls._primary_cmd_and_args(stage)
        if not cmd_tok:
            return None
        if cmd_tok.startswith("python") and cls._python_module(cmd_args) == "unittest":
            if "discover" in cmd_args:
                return "tokensafe tests"
            return f"tokensafe wrap {shlex.quote(stage)}"
        if cmd_tok == "pytest" or (cmd_tok.startswith("python") and cls._python_module(cmd_args) == "pytest"):
            if cmd_tok.startswith("python"):
                # Preserve the caller's exact interpreter, `-m` flags, and targets so
                # `python3 -m pytest` never degrades to bare `pytest` (exit 127).
                return f"tokensafe wrap {shlex.quote(stage)}"
            rest = [a for a in cmd_args if not a.startswith("-")]
            if not rest or rest == ["tests"] or rest == ["tests/"]:
                return "tokensafe tests pytest"
            return f"tokensafe wrap {shlex.quote(stage)}"
        return None
    @classmethod
    def classify_repair(
        cls, command: str, cwd: str = "", platform: Optional[str] = None
    ) -> Tuple[Optional[str], str, int]:
        """Deterministic repair for 4 broken/noisy shell classes.

        Returns (fixed_command, reason, rule_class) where rule_class in {1,2,3,4} or (None, "", 0).
        Kill switch: TOKENSAFE_COMMAND_REPAIR=0.
        """
        if os.environ.get("TOKENSAFE_COMMAND_REPAIR", "1").strip().lower() in ("0", "false", "no", "off"):
            return None, "", 0
        if not command or not command.strip():
            return None, "", 0
        plat = platform or sys.platform
        stripped = command.strip()
        pairs = cls.split_stages(stripped)
        if not pairs:
            return None, "", 0

        # Class 1: `timeout` on macOS without GNU coreutils
        new_pairs = list(pairs)
        changed_1 = False
        for idx, (op, stage) in enumerate(new_pairs):
            fixed_stage = cls._repair_timeout_stage(stage, plat)
            if fixed_stage:
                new_pairs[idx] = (op, fixed_stage)
                changed_1 = True
        if changed_1:
            return cls.join_stages(new_pairs), "Removed/replaced GNU `timeout` unavailable on macOS", 1

        # Class 2: `pkill -f` with unescaped regex metacharacters
        new_pairs = list(pairs)
        changed_2 = False
        for idx, (op, stage) in enumerate(new_pairs):
            fixed_stage = cls._repair_pkill_stage(stage)
            if fixed_stage:
                new_pairs[idx] = (op, fixed_stage)
                changed_2 = True
        if changed_2:
            return cls.join_stages(new_pairs), "Escaped/replaced `pkill -f` regex metacharacters or port lookup", 2

        # Class 3: test/build runner piped to tail|head|grep without pipefail (POSIX only)
        if plat != "win32" and "pipefail" not in stripped:
            for idx in range(len(pairs) - 1):
                _op_l, stage_l = pairs[idx]
                op_r, stage_r = pairs[idx + 1]
                if op_r == "|" and cls._PIPE_RUNNER_RE.match(stage_l.strip()) and cls._PIPE_MASK_RE.match(stage_r.strip()):
                    fixed = f"set -o pipefail; {stripped}"
                    if '__rc=$?' not in stripped:
                        fixed = f'{fixed}; echo "__rc=$?"'
                    return fixed, "Added `set -o pipefail` so pipeline preserves runner exit code", 3

        # Class 4: manual python unittest/pytest -> tokensafe tests / tokensafe wrap
        new_pairs = list(pairs)
        changed_4 = False
        for idx, (op, stage) in enumerate(new_pairs):
            fixed_stage = cls._repair_python_test_stage(stage)
            if fixed_stage:
                new_pairs[idx] = (op, fixed_stage)
                changed_4 = True
        if changed_4:
            return cls.join_stages(new_pairs), "Routed test runner through `tokensafe tests` / `tokensafe wrap`", 4

        return None, "", 0

    @classmethod
    def repair(cls, command: str, cwd: str = "", platform: Optional[str] = None) -> Tuple[Optional[str], str]:
        """Returns (fixed_command, reason) or (None, '') for repairable shell patterns."""
        fixed, reason, _rule_class = cls.classify_repair(command, cwd=cwd, platform=platform)
        return fixed, reason

    _DOTS_PROGRESS_RE = re.compile(r'^\s*\.[\s.]*(?:\[\s*\d+%\s*\])?\s*$')
    _VERBOSE_PASSED_RE = re.compile(r'\bPASSED\b')
    _VERBOSE_KEEP_RE = re.compile(r'\b(FAILED|ERROR|XFAIL|XPASS|SKIPPED|SKIP|WARNING|Traceback)\b')

    @classmethod
    def _strip_failure_noise(cls, raw: str) -> str:
        """Failure-output compaction: every traceback/failure frame is kept
        intact; only zero-information noise is removed (pure progress-dots
        lines, blank-line runs, verbose PASSED lines collapsed to a counter).
        Error context is never altered."""
        lines = raw.splitlines()
        out: List[str] = []
        blanks = 0
        passed_collapsed = 0
        for ln in lines:
            s = ln.strip()
            if not s:
                blanks += 1
                if blanks <= 1:
                    out.append("")
                continue
            blanks = 0
            if cls._DOTS_PROGRESS_RE.match(ln):
                continue  # pure progress dots: counts live in the summary line
            if cls._VERBOSE_PASSED_RE.search(s) and not cls._VERBOSE_KEEP_RE.search(s):
                passed_collapsed += 1
                continue
            out.append(ln)
        if passed_collapsed:
            out.append(f"[verbose runner: {passed_collapsed} passed test lines collapsed — all failures kept intact]")
        while out and not out[-1].strip():
            out.pop()
        return "\n".join(out)

    @classmethod
    def compact_test_output(cls, raw: str, exit_code: int=0, *, cwd: str="", command: str="") -> str:
        """
        Compacts test execution output to prevent context bloating in Messages history.
        - If exit_code != 0: strips zero-information noise, folds framework frames,
          deduplicates warnings, clusters identical failures, and attaches incremental
          delta vs previous run (when cwd+command are provided) while keeping the
          canonical failure name, error type, and first project traceback frame intact.
        - If exit_code == 0: extracts concise summary lines (e.g. 'PASS: 42 passed in 1.2s')
          discarding repetitive passing test lines.
        """
        if not raw or (not raw.strip()):
            return raw
        from tokensafe.test_failure_compactor import reports_failure
        # `go test ./... | tail` exits 0: the runner's own verdict outranks the code.
        if exit_code != 0 or reports_failure(raw):
            stripped = cls._strip_failure_noise(raw)
            try:
                from tokensafe.test_failure_compactor import compact_failing_test_output
                compacted, meta = compact_failing_test_output(
                    stripped, cwd=cwd, command=command, enable_delta=bool(cwd and command)
                )
                if meta.get("compacted"):
                    return compacted
            except Exception as _ts_exc:
                _ts_record_swallowed('command_sanitizer', _ts_exc)
            return stripped

        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if not lines:
            return raw

        # 1. pytest check
        for line in reversed(lines):
            if re.search(r"=\s*(?:[0-9]+\s+passed.*in\s+[\d\.]+s|passed in\s+[\d\.]+s)\s*=", line):
                clean = re.sub(r"^=+\s*|\s*=+$", "", line)
                return f"PASS: {clean}"

        # 2. unittest check
        # The verdict line is exactly "OK" or "OK (skipped=N)" and only counts after
        # a "Ran N tests" line: a bare prefix match took `OKTA_DOMAIN=…` for a pass.
        ran_line = ""
        for line in lines:
            if re.match(r"Ran \d+ tests? in ", line):
                ran_line = line
            elif ran_line and re.fullmatch(r"OK(?:\s+\(.*\))?", line):
                return f"PASS: {ran_line} ({line})"

        # 3. jest / vitest check
        for line in reversed(lines):
            if "Tests:" in line and "passed" in line:
                return f"PASS: {line}"
            if re.search(r"✓.*tests? passed", line):
                return f"PASS: {line}"

        # 4. cargo test check
        for line in reversed(lines):
            if line.startswith("test result: ok."):
                return f"PASS: {line}"

        # 5. go test check: `go test` prints a lone "PASS" line or "ok  \t<pkg>\t<time>";
        # a prefix match also took `PASSWORD_MIN=8` from `cat .env` for a pass.
        for line in reversed(lines):
            if line.startswith("ok  \t") or line == "PASS":
                return f"PASS: {line}"

        # 6. bun test check
        for line in reversed(lines):
            if "test files passed in" in line:
                return f"PASS: {line} (bun test)"
            if line.startswith("Ran ") and "tests across" in line and "file" in line:
                return f"PASS: {line} (bun test)"
            if re.search(r"^\d+\s+pass\b", line):
                return f"PASS: {line} (bun test)"

        # No recognised runner summary: this is not test output (`cat`, `ls`, `wc`,
        # `git diff --stat` …). Return it untouched. The former "first line … last
        # line (exit code 0)" fallback replaced ordinary output with a fake PASS
        # verdict and an exit code nobody reported.
        return raw

    # PostToolUse shell tools whose stdout can be compacted (hook payload tool_name)
    SHELL_TOOL_NAMES = {
        "Bash", "bash", "Shell", "shell", "sh",
        "run_command", "RunCommand", "execute_command", "ExecuteCommand", "terminal", "Terminal",
    }

    # Test invocations: the only shell output that may be reduced against a
    # runner summary. Reading a log (`cat run.log`, `grep "Tests: 5 passed"`)
    # is not running a suite, and answering "PASS" for it was the lie.
    _TEST_INVOCATION_RES = (
        ("pytest", re.compile(r"(?:^|[\s;&|(])(?:python[\d.]*\s+-m\s+)?pytest\b")),
        ("unittest", re.compile(r"(?:^|[\s;&|(])python[\d.]*\s+-m\s+unittest\b")),
        ("go-test", re.compile(r"(?:^|[\s;&|(])go\s+test\b")),
        ("cargo-test", re.compile(r"(?:^|[\s;&|(])cargo\s+test\b")),
        ("bun-test", re.compile(r"(?:^|[\s;&|(])bun\s+test\b")),
        ("tox", re.compile(r"(?:^|[\s;&|(])(?:tox|nox)\b")),
        (
            "package-manager-test",
            re.compile(r"\b(?:yarn|npm|pnpm|bun)\s+(?:-\S+\s+)*(?:run\s+)?test(?:[:_-][\w.-]+)?\b"),
        ),
    )

    @classmethod
    def is_test_command(cls, cmd: str) -> Optional[str]:
        """Name the test runner a shell command invokes, or None.

        Stages are split first, so `cd api && pytest -q` and `pnpm -w test`
        both answer. Deciding this from the command rather than from the
        output matters: a log file that happens to contain `Tests: 5 passed`
        is evidence of a test run, not a test run itself.
        """
        for _op, stage in cls.split_stages(str(cmd or "")):
            text = (stage or "").strip()
            if not text:
                continue
            if cls._TOKENSAFE_TESTS_RE.search(text):
                return "tokensafe-tests"
            head = text.lstrip()
            if cls._VITEST_RE.match(head):
                return "vitest"
            if cls._JEST_RE.match(head):
                return "jest"
            if cls._JEST_SCRIPT_RE.search(head):
                return "jest"
            for name, pattern in cls._TEST_INVOCATION_RES:
                if pattern.search(text):
                    return name
        return None

    @staticmethod
    def _extract_tool_stdout(response: Any) -> Tuple[str, Optional[int]]:

        """Extracts (stdout_text, exit_code_or_None) from a PostToolUse tool_response payload.
        Handles plain strings, {stdout|output|content|text|result} dicts, content-block lists,
        and common exit-code keys (exit_code/exitCode/returncode/return_code/code).
        A `success`/`error` flag is not a status: only an explicit exit code counts."""
        if isinstance(response, str):
            return response, None
        if isinstance(response, dict):
            stdout = ""
            for key in ("stdout", "output", "content", "text", "result"):
                val = response.get(key)
                if isinstance(val, str) and val:
                    stdout = val
                    break
            if not stdout:
                blocks = response.get("content")
                if isinstance(blocks, list):
                    texts = [
                        b.get("text", "") for b in blocks
                        if isinstance(b, dict) and isinstance(b.get("text"), str)
                    ]
                    stdout = "\n".join(t for t in texts if t)
            exit_code = None
            for key in ("exit_code", "exitCode", "returncode", "return_code", "code"):
                val = response.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    exit_code = int(val)
                    break
            return stdout, exit_code
        return "", None

    @classmethod
    def compact_tool_output(cls, tool_name: str, tool_response: Any, command: str = "") -> Optional[Tuple[str, int, int]]:
        """
        PostToolUse helper: compacts verbose successful shell output before the model reads it.
        `command` is the shell string that produced the output; when it is not a test
        runner, nothing is compacted — see `is_test_command`.
        Returns (compacted_text, original_chars, compacted_chars), or None when not applicable:
        non-shell tool, short output, failed command, or when compaction saves too little.
        Fail-open by design — callers must degrade to the raw output on None.
        """
        if str(tool_name or "") not in cls.SHELL_TOOL_NAMES:
            return None
        # The command names what produced this output. Unless it is a test
        # runner there is no summary to compact against: `cat run.log` that
        # happens to contain "Tests: 5 passed" must not become a verdict.
        _is_build_log_cmd = bool(command) and bool(re.search(
            r"\b(?:npm\s+run\s+build|yarn\s+build|pnpm\s+(?:run\s+)?build|vite\s+build|next\s+build|cargo\s+build|go\s+build|docker\s+build|kubectl\s+apply|blender)\b",
            str(command),
            re.IGNORECASE,
        ))
        if command and not cls.is_test_command(command) and not _is_build_log_cmd:
            return None
        raw, resolved_exit = cls._extract_tool_stdout(tool_response)
        if not raw or len(raw) < 400:
            return None
        from tokensafe.format_parsers.ansi import strip_ansi
        raw = strip_ansi(raw)
        try:
            from tokensafe.secret_redactor import SecretRedactor
            _redacted = SecretRedactor.redact_text(raw)
            raw = _redacted[0] if isinstance(_redacted, tuple) else _redacted
        except Exception as _ts_exc:
            _ts_record_swallowed('command_sanitizer', _ts_exc)

        # Every replacement passes the format-invariant gate: no inflation, no
        # dropped diff/table/declaration lines, and structural lossy output gets
        # an exact-recovery anchor. A rejected candidate keeps the raw output.
        from tokensafe.format_invariants import gate as _format_gate

        def _accept(candidate: Optional[str]) -> Optional[Tuple[str, int, int]]:
            if not candidate:
                return None
            gated = _format_gate(raw, candidate)
            return (gated, len(raw), len(gated)) if gated else None

        # Blender CLI logs: fold Fra:/Time: progress and keep the traceback.
        try:
            from tokensafe.format_parsers.blender import BlenderLogReducer
            if resolved_exit is not None and BlenderLogReducer.detect("", raw):
                compacted_blender, was_blender = BlenderLogReducer.reduce(raw, resolved_exit)
                if was_blender:
                    return _accept(compacted_blender)
        except Exception as _ts_exc:
            _ts_record_swallowed('command_sanitizer', _ts_exc)

        if resolved_exit is None:
            # Unknown exit status: refuse to mute anything that looks like a failure,
            # but allow noise-only stripping (tracebacks stay intact) when it saves >=15%.
            # Case-insensitive "error": tsc (`error TS2322`), gcc/rustc (`error:`) and
            # npm (`npm error`) print it lower-case and a red run must not read as clean.
            if re.search(r"Traceback|AssertionError|(?i:\berror\b)|FAILED|exit code [1-9]", raw):
                stripped = cls._strip_failure_noise(raw)
                if len(stripped) < len(raw) * 0.85:
                    return _accept(stripped + "\n[exit status not reported]")
                return None
            return None
        elif resolved_exit != 0:
            # Check failure-aware clustering compactor first (zero-loss canonical failures,
            # framework frame folding, warning dedup, and incremental delta).
            try:
                from tokensafe.test_failure_compactor import compact_failing_test_output
                cwd_val = ""
                try:
                    cwd_val = os.getcwd()
                except OSError:
                    cwd_val = ""
                compacted_fail, fail_meta = compact_failing_test_output(
                    cls._strip_failure_noise(raw), cwd=cwd_val, command=command, enable_delta=bool(command and cwd_val)
                )
                if fail_meta.get("compacted") and len(compacted_fail) < len(raw) * 0.85:
                    return _accept(compacted_fail)
            except Exception as _ts_exc:
                _ts_record_swallowed('command_sanitizer', _ts_exc)

            # Check test & compiler error compactor (tsc error cascades, pytest failures)
            from tokensafe.test_parsers import TestOutputParser
            compacted_test, was_test = TestOutputParser.compact(raw)
            if was_test and len(compacted_test) < len(raw) * 0.85:
                return _accept(compacted_test)

            from tokensafe.build_parsers import BuildOutputParser
            compacted_build, was_build = BuildOutputParser.compact(raw, resolved_exit)
            if was_build and len(compacted_build) < len(raw) * 0.85:
                return _accept(compacted_build)

            # Failed run: failure noise (progress dots / blank runs / verbose PASSED lines)
            # is stripped while every traceback frame stays intact; skip when it saves <15%.
            stripped = cls._strip_failure_noise(raw)
            if len(stripped) >= len(raw) * 0.85:
                return None
            return _accept(stripped)
        from tokensafe.test_failure_compactor import reports_failure
        if reports_failure(raw):
            compacted = cls.compact_test_output(raw, resolved_exit)
            return _accept(compacted) if len(compacted) < len(raw) * 0.85 else None
        # Check build output parser first (vite, next, webpack, cargo, go build)
        from tokensafe.build_parsers import BuildOutputParser
        compacted_build, was_build = BuildOutputParser.compact(raw, resolved_exit)
        if was_build and len(compacted_build) < len(raw) * 0.8:
            return _accept(compacted_build)

        # Docker build logs: the reducer already folds STEP/#n stage lines and keeps
        # errors, but only `tokensafe wrap` and the result ledger used it — this path
        # rewrote docker output to `| tail -50` and lost the stage structure. Success
        # only: a failed build keeps every diagnostic line for the failure branch.
        from tokensafe.format_parsers.docker_k8s import ContainerAndK8sReducer
        reduced_docker, was_docker = ContainerAndK8sReducer.reduce_docker_build(raw)
        if was_docker and len(reduced_docker) < len(raw) * 0.8:
            return _accept(reduced_docker)

        try:
            from tokensafe.format_parsers.structured_data import StructuredDataReducer
            reduced_sd, was_sd = StructuredDataReducer.reduce(raw)
            if was_sd and len(reduced_sd) < len(raw) * 0.8:
                return _accept(reduced_sd)
        except Exception as _ts_exc:
            _ts_record_swallowed('command_sanitizer', _ts_exc)

        compacted = cls.compact_test_output(raw, resolved_exit)
        if compacted is raw or len(compacted) >= len(raw) * 0.6:
            return None
        return _accept(compacted)

    _AUTO_WRAP_NOISY_RE = re.compile(
        r"^(?:docker\s+(?:logs|compose\s+logs|buildx?\s+build|compose\s+build)|"
        r"kubectl\s+(?:logs|describe|get\s+.*-o\s+yaml)|"
        r"gh\s+(?:pr|run)\s+(?:view|watch)|terraform\s+plan|"
        r"(?:bun|npm|pnpm|yarn)\s+(?:run\s+)?(?:build|deploy|test)\b|"
        r"(?:python3?|py)\s+scripts/test_(?:parallel|hygiene)\.py\b|"
        r"(?:cargo\s+(?:build|test|clippy)|go\s+test)\b|"
        r"psql\b.*-c\s+|sqlite3\b)",
        re.IGNORECASE,
    )
    _CD_AND_PREFIX_RE = re.compile(r"^(cd\s+[^\n&|;]+?)\s*&&\s*(.+)$")

    @classmethod
    def _is_readonly_db_cmd(cls, s: str) -> bool:
        try:
            argv = shlex.split(s)
        except ValueError:
            return False
        if not argv:
            return False
        tool = os.path.basename(argv[0]).lower()
        sql = ""
        if tool == "psql":
            sql_parts: List[str] = []
            i = 1
            while i < len(argv):
                tok = argv[i]
                if tok in ("-f", "--file", "-o", "--output", "-L", "--log-file") or tok.startswith(("--file=", "--output=", "--log-file=")):
                    return False
                if tok.startswith(("-f", "-o", "-L")) and len(tok) > 2:
                    return False
                if tok in ("-c", "--command"):
                    if i + 1 >= len(argv):
                        return False
                    sql_parts.append(argv[i + 1])
                    i += 2
                    continue
                if tok.startswith("--command="):
                    sql_parts.append(tok.split("=", 1)[1])
                    i += 1
                    continue
                if tok.startswith("-c") and len(tok) > 2:
                    return False
                i += 1
            if len(sql_parts) != 1:
                return False
            sql = sql_parts[0]
        elif tool == "sqlite3":
            positionals: List[str] = []
            end_of_opts = False
            for tok in argv[1:]:
                if not end_of_opts and tok == "--":
                    end_of_opts = True
                    continue
                if not end_of_opts:
                    if tok in ("-cmd", "-init", ".open") or tok.startswith(".") or tok.startswith(("-cmd=", "-init=")):
                        return False
                    if tok.startswith("-"):
                        continue
                positionals.append(tok)
            if len(positionals) != 2:
                return False
            sql = positionals[1]
        if not sql or not sql.strip():
            return False
        # Strip leading SQL line/block comments and whitespace.
        cleaned = sql.strip()
        while cleaned:
            if cleaned.startswith("--"):
                nl = cleaned.find("\n")
                cleaned = cleaned[nl + 1:].strip() if nl >= 0 else ""
            elif cleaned.startswith("/*"):
                end_c = cleaned.find("*/")
                if end_c < 0:
                    return False
                cleaned = cleaned[end_c + 2:].strip()
            else:
                break
        if tool == "sqlite3" and cleaned.startswith("."):
            return False
        if tool == "psql" and re.search(r"\\[a-zA-Z!]", cleaned):
            return False
        if not re.match(r"^(?:SELECT|EXPLAIN|PRAGMA|SHOW|WITH)\b", cleaned, re.IGNORECASE):
            return False
        if re.search(r";\s*\S", cleaned):
            return False
        if re.search(r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|COPY|VACUUM|ATTACH|DETACH)\b", cleaned, re.IGNORECASE):
            return False
        if tool == "sqlite3":
            if re.search(r"\bload_extension\s*\(", cleaned, re.IGNORECASE):
                return False
            if re.match(r"^PRAGMA\b", cleaned, re.IGNORECASE) and "=" in cleaned:
                return False
        if tool == "psql" and re.search(r"\b(?:pg_read_file|pg_read_binary_file|pg_ls_dir|pg_write_file|lo_import|lo_export|dblink|dblink_exec|set_config)\s*\(", cleaned, re.IGNORECASE):
            return False
        return True

    @classmethod
    def _is_wrappable_single_cmd(cls, s: str) -> bool:
        if not s or "tokensafe wrap" in s or "tokensafe tests" in s or cls._is_non_posix_shell(s):
            return False
        if any(tok in s for tok in (">", "|", "&&", "||", ";", "\n", "-it ")):
            return False
        if re.search(r"\s(?:-[a-zA-Z]*f[a-zA-Z]*|--follow(?:=\S+)?)(?:\s|$)", s):
            return False
        if re.search(r"(?:^|\s)(?:--watch(?:All)?(?:=\S+)?|-w)(?:\s|$)", s, re.IGNORECASE):
            return False
        if not cls._AUTO_WRAP_NOISY_RE.match(s):
            return False
        if re.match(r"^(?:psql|sqlite3)\b", s, re.IGNORECASE):
            if not cls._is_readonly_db_cmd(s):
                return False
        return True

    @classmethod
    def auto_wrap_noisy_command(cls, cmd: str) -> Optional[str]:
        """Auto-wrap noisy read-only/build/test CLI commands in `tokensafe wrap` (kill switch TOKENSAFE_AUTO_WRAP=0)."""
        if os.environ.get("TOKENSAFE_AUTO_WRAP", "1").strip().lower() in ("0", "false", "no", "off"):
            return None
        s = (cmd or "").strip()
        if not s or "tokensafe wrap" in s or "tokensafe tests" in s or cls._is_non_posix_shell(s):
            return None
        m_cd = cls._CD_AND_PREFIX_RE.match(s)
        if m_cd:
            cd_part, inner = m_cd.group(1).strip(), m_cd.group(2).strip()
            if any(tok in cd_part for tok in ("$(", "`", ">", "<", "|", "&", ";", "\n", "\r")):
                return None
            try:
                cd_argv = shlex.split(cd_part)
            except ValueError:
                return None
            if len(cd_argv) != 2 or cd_argv[0] != "cd" or not cd_argv[1] or cd_argv[1].startswith("-"):
                return None
            if cls._is_wrappable_single_cmd(inner) and cls._is_tokensafe_available():
                return f"cd {shlex.quote(cd_argv[1])} && tokensafe wrap {shlex.quote(inner)}"
            return None
        if not cls._is_wrappable_single_cmd(s):
            return None
        if not cls._is_tokensafe_available():
            return None
        return f"tokensafe wrap {shlex.quote(s)}"
