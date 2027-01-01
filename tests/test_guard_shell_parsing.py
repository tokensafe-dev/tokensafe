"""Guard verdicts replayed from real agent sessions: what may block, and with which hint."""
import os
import shutil
import tempfile
import unittest

from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.guard import TokenSafeGuard


class GuardShellCase(unittest.TestCase):
    def setUp(self):
        self.ws = os.path.realpath(tempfile.mkdtemp(prefix="ts_guard_shell_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        os.makedirs(os.path.join(self.ws, "site", "src"))
        for rel in ("site/src/app.ts", "site/src/s2s.section.ts", "main.py"):
            with open(os.path.join(self.ws, rel), "w", encoding="utf-8") as fh:
                fh.write("x\n")

    def verdict(self, command):
        return TokenSafeGuard.inspect_command(command, cwd=self.ws)

    def assertAllowed(self, command):
        res = self.verdict(command)
        self.assertFalse(res.blocked, f"{command!r}: {res.reason}")

    def assertBlocked(self, command, check):
        res = self.verdict(command)
        self.assertTrue(res.blocked, command)
        self.assertEqual(res.check_name, check, command)
        return res.reason


class TestSearchesThatCostLessThanADeny(GuardShellCase):
    def test_named_files_are_found_after_cd_and_through_variables(self):
        self.assertAllowed("cd site && grep -n foo src/app.ts")
        self.assertAllowed("cd site && git grep -n foo -- src/app.ts")
        self.assertAllowed("W=site; cd $W\ngrep -n foo src/app.ts")
        self.assertAllowed(f"R={self.ws}/site; grep -n foo $R/src/app.ts")
        self.assertAllowed("git -C site grep -n foo src/app.ts")

    def test_globs_lists_counts_and_capped_output_pass(self):
        self.assertAllowed("grep -n foo site/src/*.ts")
        self.assertAllowed("for f in a b; do grep -n foo site/src/$f.ts; done")
        self.assertAllowed("grep -rln foo site/src")
        self.assertAllowed("git grep -c foo -- site/src")
        self.assertAllowed("grep -rn foo site/src 2>/dev/null | head -30")
        self.assertAllowed("rg foo site/src | wc -l")
        self.assertAllowed("cat main.py | sed -n 1,400p | grep -n 'def \\|class '")

    def test_docs_and_old_revisions_have_no_mcp_equivalent(self):
        self.assertAllowed("git grep -n -i rollback -- '*.md'")
        self.assertAllowed("git grep -n rollback HEAD~3 -- site/src")

    def test_unbounded_searches_stay_blocked(self):
        for command in (
            "grep -rn foo site/src", "rg foo site/src", "git grep foo", "git grep -n foo -- '*.ts'",
            "grep -rn foo site/src | head -500", "grep -rn foo site/src | tail -n +2",
            "grep -n foo site/**/*.ts -r", "xargs grep foo", "for d in a; do grep -rn foo site/src; done",
        ):
            self.assertBlocked(command, "RAW_CODE_SEARCH")

    def test_a_commit_message_about_grep_is_not_a_search(self):
        self.assertAllowed(
            "git commit -m \"$(cat <<'EOF'\nfix: \"rg foo src/\" ; xargs grep x ; cat .env ; don't\nEOF\n)\""
        )


class TestSearchHint(GuardShellCase):
    def hint(self, command):
        return self.assertBlocked(command, "RAW_CODE_SEARCH")

    def test_quotes_and_spaces_in_the_pattern(self):
        self.assertIn("scoped_search(query='def run', path='site/src')", self.hint('grep -rn "def run" site/src'))

    def test_basic_regex_alternation(self):
        self.assertIn(
            r"scoped_search(query='def |environ\\(', mode='regex', path='site/src')",
            self.hint(r'grep -rn "def \|environ(" site/src'))

    def test_extended_regex_include_and_cd(self):
        self.assertIn(
            "scoped_search(query='a|b', mode='regex', path='site', glob='*.ts')",
            self.hint("cd site && grep -rnE 'a|b' --include='*.ts' ."))

    def test_several_patterns_and_double_dash(self):
        self.assertIn("query='one|two', mode='regex'", self.hint("git grep -n -e one -e two -- site/src"))
        self.assertIn("query='-x-y'", self.hint("grep -rn -- '-x-y' site/src"))

    def test_message_is_short_and_quotes_one_stage(self):
        reason = self.hint("echo " + "x" * 3000 + "; grep -rn foo site/src")
        self.assertLess(len(reason), 420)
        self.assertNotIn("xxxx", reason)


class TestSecretReads(GuardShellCase):
    def test_a_search_pattern_is_not_a_file(self):
        for command in (
            "git diff --cached --name-only | grep -i 'env\\|secret\\|\\.pem'",
            "ls -a | grep '^\\.env'",
            "grep -n 'setInterval\\|process.env' main.py",
            "grep -n -e rule.key main.py",
        ):
            self.assertAllowed(command)

    def test_every_spelling_of_a_secret_operand_is_still_blocked(self):
        for command in (
            "grep TOKEN .env", "grep -- -x .env", "grep -nefoo .env", "grep -ne foo .env", "grep -f .env main.py",
            "grep --file=.env main.py", "grep -A 3 foo .env", "grep '' .env", "grep foo <.env", "grep foo < .env",
            "rg -tpy foo .env", "cat .env*", "jq . credentials.json",
        ):
            self.assertBlocked(command, "SECRET_FILE_READ")

    def test_comments_keywords_and_groups_do_not_hide_a_command(self):
        for command in (
            "# don't\ncat .env\n# it's", "for f in 1; do cat .env; done", "if true; then cat .env; fi",
            "(cat .env; ls)", "(cd site && cat .env)", "{ cat .env; }", "(cat .env; ls) 2>&1 | head",
        ):
            self.assertBlocked(command, "SECRET_FILE_READ")
        self.assertBlocked("(cd site; rm -rf ~)", "DESTRUCTIVE_RM")

    def test_reads_through_substitution_git_redirects_and_scripts_are_blocked(self):
        for command in (
            "echo $(cat .env)", "echo `cat .env`", 'echo "k: $(head -3 .env)"', "echo $(echo $(cat .env))",
            "diff <(cat .env) main.py", "echo $(< .env)",
            "git show HEAD:.env", "git -C site show HEAD~2:cfg/.env", "git diff .env", "git diff HEAD~1 -- .env",
            "git log -p -- .env", "git log -p --stat .env", "git blame .env", "git cat-file -p HEAD:.env",
            "while read l; do echo $l; done < .env", "while read l; do echo $l; done <.env", "mapfile -t a < .env",
            "source .env && env", "set -a; . ./.env; set +a; export -p", "source .env; set",
            "python3 - <<'EOF'\nprint(open('.env').read())\nEOF", "python3 <<EOF\nPath('.env').read_text()\nEOF",
            "node <<'EOF'\nfs.readFileSync('cfg/.env', 'utf8')\nEOF", "bash <<'EOF'\ncat .env\nEOF",
        ):
            self.assertBlocked(command, "SECRET_FILE_READ")

    def test_mentioning_staging_or_loading_a_secret_file_passes(self):
        for command in (
            "git status", "git add .env.example", "git diff .env.example", "git show HEAD:.env.sample",
            "cat .env.template", "ls -la .env*", "echo $(ls -a)", "echo '$(cat .env)'", "test -f .env && echo yes",
            "git diff --stat -- .env", "git diff --name-only .env", "git log --oneline -- .env", "git diff -- . ':!.env'",
            "git check-ignore .env", "git rm --cached .env", 'git commit -m "stop reading .env"',
            "git commit -m \"$(cat <<'EOF'\nfix: `cat .env` and $(cat .env) are blocked\nEOF\n)\"",
            "source .env && npm start", "TOKEN=$(cut -d= -f2 .env) npm start",
            "python3 - <<'EOF'\nopen('.env', 'w').write('A=1')\nload_dotenv('.env')\nprint('.env')\nEOF",
            "while read l; do echo $l; done < list.txt", "cat <<'EOF' > notes.md\ncat .env\nEOF",
        ):
            self.assertAllowed(command)


class TestStreamEdit(GuardShellCase):
    def test_reading_a_range_is_not_an_edit(self):
        self.assertAllowed("sed -n 250,335p site/src/s2s.section.ts")
        self.assertAllowed("sed '1,5d' main.py")

    def test_writes_are_still_blocked(self):
        for command in ("sed -i '' '5,9d' main.py", "sed '5,9d' main.py > main2.py", "sed -i s/a/b/ main.py"):
            self.assertBlocked(command, "INPLACE_STREAM_EDIT")


class TestSplitStages(unittest.TestCase):
    def test_comment_apostrophe_does_not_swallow_the_next_command(self):
        self.assertEqual(
            [s for _, s in CommandSanitizer.split_stages("ls # don't\npwd; echo a#b $#")],
            ["ls", "pwd", "echo a#b $#"])

    def test_heredoc_inside_a_quoted_substitution_is_one_stage(self):
        command = "git commit -m \"$(cat <<'EOF'\nsay \"hi\"; x | y\nEOF\n)\" && ls"
        self.assertEqual([op for op, _ in CommandSanitizer.split_stages(command)], ["", "&&"])


if __name__ == "__main__":
    unittest.main()
