"""Bundled agent skills: shipped in the package, installed and removed with token-optimizer."""

import json
import os
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe import installer
from tokensafe.installer import AGENTS_REGISTRY, BUNDLED_SKILLS, PROJECT_ROOT, SKILL_COPY_MARKER, AgentInstaller

SKILLS_DIR = os.path.join(PROJECT_ROOT, "skills")


def _frontmatter(path):
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not match:
        return {}
    fields = {}
    block = match.group(1)
    for key in ("name", "description"):
        m = re.search(rf"^{key}:\s*(.*?)(?=^\w[\w-]*:|\Z)", block, re.S | re.M)
        if m:
            value = m.group(1).strip()
            if value.startswith(">-") or value.startswith(">"):
                value = " ".join(line.strip() for line in value.split("\n")[1:])
            fields[key] = value.strip().strip('"')
    return fields


class TestBundledSkillFiles(unittest.TestCase):
    def test_every_bundled_skill_has_valid_frontmatter(self):
        self.assertEqual(BUNDLED_SKILLS[0], "tokensafe-context")
        self.assertNotIn("token-optimizer", BUNDLED_SKILLS)
        self.assertIn("oumv-protocol", BUNDLED_SKILLS)
        for name in BUNDLED_SKILLS:
            skill_md = os.path.join(SKILLS_DIR, name, "SKILL.md")
            self.assertTrue(os.path.isfile(skill_md), skill_md)
            fm = _frontmatter(skill_md)
            self.assertEqual(fm.get("name"), name)
            self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$")
            desc = fm.get("description", "")
            self.assertTrue(desc, f"{name}: empty description")
            self.assertLessEqual(len(desc), 1024, f"{name}: description over 1024 chars")
            self.assertNotRegex(desc, r"[<>]", f"{name}: description must not contain angle brackets")

    def test_oumv_skill_names_every_tokensafe_oumv_action(self):
        with open(os.path.join(SKILLS_DIR, "oumv-protocol", "SKILL.md"), "r", encoding="utf-8") as f:
            text = f.read()
        for action in ("status", "brief", "observe", "understand", "index", "graph",
                       "mutate", "preview", "verify", "build", "cancel"):
            self.assertIn(f"| `{action}` |", text, action)
        self.assertNotIn("runConformanceSuite", text)

    def test_npm_tarball_and_plugin_manifests_carry_the_skills(self):
        with open(os.path.join(PROJECT_ROOT, "package.json"), "r", encoding="utf-8") as f:
            files = json.load(f)["files"]
        self.assertIn("skills/", files)
        with open(os.path.join(PROJECT_ROOT, "kimi.plugin.json"), "r", encoding="utf-8") as f:
            kimi_skills = json.load(f)["skills"]
        for name in BUNDLED_SKILLS:
            self.assertIn(f"skills/{name}", kimi_skills)

    def test_oumv_skill_matches_the_oumv_repo(self):
        import importlib.util
        script = os.path.join(PROJECT_ROOT, "scripts", "sync_oumv_skill.py")
        spec = importlib.util.spec_from_file_location("sync_oumv_skill", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        src = os.path.join(mod.default_oumv_repo(), "skills", "oumv-protocol")
        if not os.path.isfile(os.path.join(src, "SKILL.md")):
            self.skipTest("no OUMV checkout next to this repo (set OUMV_REPO)")
        self.assertEqual(mod.diff(src, os.path.join(SKILLS_DIR, "oumv-protocol")), [],
                         "run: python3 scripts/sync_oumv_skill.py")


class TestBundledSkillInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.skills_dir = os.path.join(self.tmp, ".claude", "skills")
        self.anchor = os.path.join(self.skills_dir, "tokensafe-context")
        self.oumv_link = os.path.join(self.skills_dir, "oumv-protocol")
        entry = {
            "name": "Claude Code CLI",
            "type": "claude_md",
            "config_path": os.path.join(self.tmp, ".claude.json"),
            "agents_md_path": os.path.join(self.tmp, ".claude", "CLAUDE.md"),
            "skills_path": self.anchor,
            "detect_path": os.path.join(self.tmp, ".claude"),
        }
        self._registry = patch.dict(AGENTS_REGISTRY, {"claude_code": entry})
        self._registry.start()

    def tearDown(self):
        self._registry.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _install(self):
        ok, _ = AgentInstaller.install_mcp_config("claude_code")
        self.assertTrue(ok)

    def _uninstall(self):
        ok, _ = AgentInstaller.uninstall_mcp_config("claude_code")
        self.assertTrue(ok)

    def test_install_links_every_bundled_skill_and_uninstall_removes_them(self):
        self._install()
        for name in BUNDLED_SKILLS:
            link = os.path.join(self.skills_dir, name)
            self.assertTrue(os.path.islink(link), name)
            self.assertEqual(os.path.realpath(link), os.path.realpath(os.path.join(SKILLS_DIR, name)))
            self.assertTrue(os.path.isfile(os.path.join(link, "SKILL.md")))
        self._install()  # idempotent
        self.assertTrue(os.path.islink(self.oumv_link))
        self._uninstall()
        for name in BUNDLED_SKILLS:
            self.assertFalse(os.path.lexists(os.path.join(self.skills_dir, name)), name)

    def test_legacy_skill_link_is_swept_when_it_is_ours(self):
        # An older install linked skills/token-optimizer into the package; the
        # upgrade must not leave a second copy of the same protocol behind.
        old_pkg = os.path.join(self.tmp, "oldpkg")
        legacy_pkg = os.path.join(old_pkg, "skills", "token-optimizer")
        os.makedirs(legacy_pkg)
        os.makedirs(os.path.join(old_pkg, "tokensafe"))
        with open(os.path.join(old_pkg, "tokensafe", "installer.py"), "w", encoding="utf-8") as f:
            f.write("# old tokensafe package\n")
        os.makedirs(self.skills_dir, exist_ok=True)
        os.symlink(legacy_pkg, os.path.join(self.skills_dir, "token-optimizer"))
        self._install()
        self.assertFalse(os.path.lexists(os.path.join(self.skills_dir, "token-optimizer")))

    def test_foreign_skill_of_the_old_name_is_left_alone(self):
        foreign = os.path.join(self.skills_dir, "token-optimizer")
        os.makedirs(foreign)
        with open(os.path.join(foreign, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: token-optimizer\ndescription: someone else\n---\n")
        self._install()
        self.assertTrue(os.path.isdir(foreign))
        self.assertTrue(os.path.isfile(os.path.join(foreign, "SKILL.md")))

    def test_user_owned_oumv_skill_is_neither_replaced_nor_removed(self):
        os.makedirs(self.oumv_link)
        own = os.path.join(self.oumv_link, "SKILL.md")
        with open(own, "w", encoding="utf-8") as f:
            f.write("---\nname: oumv-protocol\ndescription: mine\n---\n")
        other_checkout = os.path.join(self.tmp, "oumv", "skills", "oumv-protocol")
        os.makedirs(other_checkout)

        self._install()
        self.assertFalse(os.path.islink(self.oumv_link))
        with open(own, "r", encoding="utf-8") as f:
            self.assertIn("description: mine", f.read())
        self._uninstall()
        self.assertTrue(os.path.isfile(own))
        self.assertFalse(os.path.lexists(self.anchor))

        # A symlink to another (non-TokenSafe) checkout is the user's choice too.
        shutil.rmtree(self.oumv_link)
        os.symlink(other_checkout, self.oumv_link)
        self._install()
        self.assertEqual(os.path.realpath(self.oumv_link), os.path.realpath(other_checkout))
        self._uninstall()
        self.assertTrue(os.path.islink(self.oumv_link))

    def test_stale_links_from_older_installs_are_replaced_and_removed(self):
        old_pkg = os.path.join(self.tmp, "old-node", "lib", "node_modules", "tokensafe")
        os.makedirs(os.path.join(old_pkg, "tokensafe"))
        with open(os.path.join(old_pkg, "tokensafe", "installer.py"), "w", encoding="utf-8") as f:
            f.write("")
        os.makedirs(os.path.join(old_pkg, "skills", "oumv-protocol"))
        os.makedirs(self.skills_dir)
        os.symlink(os.path.join(old_pkg, "skills", "oumv-protocol"), self.oumv_link)

        self._install()
        self.assertEqual(os.path.realpath(self.oumv_link),
                         os.path.realpath(os.path.join(SKILLS_DIR, "oumv-protocol")))

        # The old package goes away and the link is left dangling: still ours.
        os.unlink(self.oumv_link)
        os.symlink(os.path.join(self.tmp, "gone", "skills", "oumv-protocol"), self.oumv_link)
        self._uninstall()
        self.assertFalse(os.path.lexists(self.oumv_link))

    def test_copy_fallback_is_marked_and_removed(self):
        with patch.object(installer.os, "symlink", side_effect=OSError("no symlinks")):
            self._install()
        for name in BUNDLED_SKILLS:
            path = os.path.join(self.skills_dir, name)
            self.assertFalse(os.path.islink(path))
            self.assertTrue(os.path.isfile(os.path.join(path, "SKILL.md")))
            self.assertTrue(os.path.isfile(os.path.join(path, SKILL_COPY_MARKER)))
        self.assertFalse(os.path.exists(os.path.join(SKILLS_DIR, "oumv-protocol", SKILL_COPY_MARKER)))
        self._uninstall()
        for name in BUNDLED_SKILLS:
            self.assertFalse(os.path.lexists(os.path.join(self.skills_dir, name)), name)

    def test_every_agent_with_tokensafe_context_gets_the_bundled_skills(self):
        for key, info in AGENTS_REGISTRY.items():
            if "skills_path" not in info:
                continue
            self.assertEqual(os.path.basename(info["skills_path"]), BUNDLED_SKILLS[0], key)
            links = AgentInstaller._bundled_skill_links(info["skills_path"])
            self.assertEqual([n for n, _ in links], list(BUNDLED_SKILLS))
            for name, link in links:
                self.assertEqual(os.path.dirname(link), os.path.dirname(info["skills_path"]))
                self.assertEqual(os.path.basename(link), name)


if __name__ == "__main__":
    unittest.main()
