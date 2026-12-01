#!/usr/bin/env python3
"""Copy the oumv-protocol agent skill from the OUMV repo into skills/oumv-protocol.

The OUMV repo (skills/oumv-protocol/SKILL.md) is the source of truth; TokenSafe ships
a byte-identical copy so the npm package can install it next to token-optimizer.

    python3 scripts/sync_oumv_skill.py            # copy
    python3 scripts/sync_oumv_skill.py --check    # exit 1 when the copies differ

The OUMV checkout defaults to ../oumv next to this repo; override with --oumv-repo
or the OUMV_REPO environment variable.
"""

import argparse
import filecmp
import os
import shutil
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_REL = os.path.join("skills", "oumv-protocol")


def default_oumv_repo() -> str:
    return os.environ.get("OUMV_REPO") or os.path.join(os.path.dirname(REPO_ROOT), "oumv")


def skill_files(skill_dir: str):
    """Relative paths of the skill's files (SKILL.md plus any references)."""
    out = []
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            out.append(os.path.relpath(os.path.join(root, name), skill_dir))
    return out


def diff(src_dir: str, dst_dir: str):
    """Relative paths that differ, are missing, or are extra in dst."""
    src_files = set(skill_files(src_dir))
    dst_files = set(skill_files(dst_dir)) if os.path.isdir(dst_dir) else set()
    changed = sorted(src_files ^ dst_files)
    for rel in sorted(src_files & dst_files):
        if not filecmp.cmp(os.path.join(src_dir, rel), os.path.join(dst_dir, rel), shallow=False):
            changed.append(rel)
    return changed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--oumv-repo", default=default_oumv_repo())
    parser.add_argument("--check", action="store_true", help="report drift, do not copy")
    args = parser.parse_args(argv)

    src = os.path.join(args.oumv_repo, SKILL_REL)
    dst = os.path.join(REPO_ROOT, SKILL_REL)
    if not os.path.isfile(os.path.join(src, "SKILL.md")):
        print(f"No OUMV skill at {src}", file=sys.stderr)
        return 2

    changed = diff(src, dst)
    if args.check:
        if changed:
            print("oumv-protocol skill differs from the OUMV repo: " + ", ".join(changed))
            print("Run: python3 scripts/sync_oumv_skill.py")
            return 1
        print("oumv-protocol skill is in sync")
        return 0

    if not changed:
        print("oumv-protocol skill already in sync")
        return 0
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".*"))
    print(f"Synced {', '.join(changed)} from {src}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
