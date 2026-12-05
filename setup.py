"""Setuptools hook that ships runtime assets inside the wheel.

``pip install tokensafe`` must provide the same hooks, skills and plugin
manifests as the npm and .exe channels. setuptools only packages
``tokensafe*``, so ``build_py`` stages the top-level assets into
``tokensafe/_bundle/`` in the build tree; ``installer._asset_root()`` reads
them from there when the package root has no ``mcp_config.json``.
"""

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

ASSETS = (
    "hooks",
    "skills",
    "bin",
    "assets/logo.png",
    "mcp_config.json",
    "hooks.json",
    "plugin.json",
    "kimi.plugin.json",
)
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", ".git")


class build_py(_build_py):
    def run(self):
        super().run()
        root = Path(__file__).parent
        bundle = Path(self.build_lib) / "tokensafe" / "_bundle"
        for rel in ASSETS:
            src = root / rel
            dst = bundle / rel
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=IGNORE)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    def get_outputs(self, include_bytecode=1):
        outputs = list(super().get_outputs(include_bytecode))
        bundle = Path(self.build_lib) / "tokensafe" / "_bundle"
        if bundle.is_dir():
            outputs.extend(str(path) for path in bundle.rglob("*") if path.is_file())
        return outputs


setup(cmdclass={"build_py": build_py})
