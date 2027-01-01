"""Vendored agent skills must match the engine repo byte for byte.

tokensafe-site publishes every shipped skill at
https://tokensafe.dev/.well-known/agent-skills/<name>/SKILL.md so agents can
discover it without a GitHub checkout. The site build vendors a copy under
agent/skills/ (scripts/sync-skills.ts) because its build must not depend on a
sibling checkout. Without this guard the public artefact could drift from the
skill the engine installs while both still look healthy.

The site checkout is optional, so the test skips when it is absent, matching
the tokensafe-site/public/install.sh parity rule in test_install_scripts.py.
"""

try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SKILLS = ("tokensafe-context", "oumv-protocol", "blender")
VENDOR_ROOT = PROJECT_ROOT.parent / "tokensafe-site" / "agent" / "skills"


@unittest.skipUnless(VENDOR_ROOT.exists(), "tokensafe-site checkout is not present")
class SiteSkillParityTest(unittest.TestCase):
    def test_vendored_skills_match_engine(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                engine = PROJECT_ROOT / "skills" / name / "SKILL.md"
                vendored = VENDOR_ROOT / name / "SKILL.md"
                self.assertTrue(engine.exists(), f"engine skill {name} is missing")
                self.assertTrue(
                    vendored.exists(),
                    f"vendored skill {name} is missing; run bun scripts/sync-skills.ts",
                )
                self.assertEqual(
                    engine.read_bytes(),
                    vendored.read_bytes(),
                    f"{name}/SKILL.md drifted; run bun scripts/sync-skills.ts",
                )

    def test_frontmatter_name_matches_directory(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                text = (VENDOR_ROOT / name / "SKILL.md").read_text(encoding="utf-8")
                self.assertIn(f"name: {name}", text.split("---")[1])


if __name__ == "__main__":
    unittest.main()
