"""Narrow, review-facing file classifiers.

`TokenSafeGuard.is_doc_file` intentionally treats JSON/YAML as non-executable
text (it is a token-economy heuristic). Review risk classification must not use
that broad list: `.github/workflows/*.yml`, `package.json`, `openapi.yaml` and
Kubernetes manifests are executable infrastructure, not documentation.

This module keeps the narrow truth in one place so the review router, the batch
editor and future consumers cannot drift apart.
"""

from __future__ import annotations

import os
import re
from typing import Iterable

DOC_EXTS = frozenset({".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc"})
ASSET_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"})
DOC_BASENAMES = frozenset({"license", "notice", "authors", "changelog", "contributing", ".gitignore"})
TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:__tests__|__mocks__|tests?|specs?|mocks?|fixtures?)(?:/|$)"
    r"|(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+_spec\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|conftest\.py)$",
    re.IGNORECASE,
)

# Test configuration can silently narrow collection (pytest.ini, jest/vitest
# config, conftest, setup.cfg). Review risk must treat it as a control file,
# never as a mechanical test edit.
TEST_CONFIG_RE = re.compile(
    r"(?:^|/)(?:pytest\.ini|tox\.ini|conftest\.py|setup\.cfg|"
    r"jest\.config\.[^/]+|vitest\.config\.[^/]+|jest\.setup\.[^/]+|vitest\.setup\.[^/]+|"
    r"karma\.conf\.[^/]+|\.mocharc(?:\.[^/]+)?|playwright\.config\.[^/]+|cypress\.config\.[^/]+)$",
    re.IGNORECASE,
)

# Executable infrastructure: config-as-code that can run arbitrary commands or
# change what a protected branch deploys. Always a hotspot, never "mechanical".
INFRA_DIR_PATTERNS = (
    ".github/workflows/",
    ".github/actions/",
    ".gitlab/ci/",
    ".circleci/",
    "terraform/",
    "k8s/",
    "kubernetes/",
    "helm/",
    "charts/",
    "deploy/",
)
INFRA_BASENAMES = frozenset(
    {
        ".gitlab-ci.yml",
        "jenkinsfile",
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
        "chart.yaml",
        "values.yaml",
        "skaffold.yaml",
        "cloudbuild.yaml",
        "serverless.yml",
        "procfile",
        "fly.toml",
        "vercel.json",
        "netlify.toml",
    }
)
POLICY_PATH = ".tokensafe/review.json"


def _norm(rel: str) -> str:
    path = str(rel or "").replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lower()


def is_doc_like(rel: str) -> bool:
    """Markdown/reST/text documentation only (never JSON/YAML manifests)."""
    name = os.path.basename(_norm(rel))
    if name in DOC_BASENAMES:
        return True
    return os.path.splitext(name)[1] in DOC_EXTS


def is_doc_or_asset(rel: str) -> bool:
    """Documentation or binary asset (the batch editor's low-risk set)."""
    name = os.path.basename(_norm(rel))
    if name in DOC_BASENAMES:
        return True
    return os.path.splitext(name)[1] in (DOC_EXTS | ASSET_EXTS)


def is_test_like(rel: str) -> bool:
    """Test/spec/fixture paths — mechanical only when they are not infra."""
    return bool(TEST_FILE_RE.search(_norm(rel)))


def is_test_config(rel: str) -> bool:
    """Test-runner configuration that can change what gets collected."""
    return bool(TEST_CONFIG_RE.search(_norm(rel)))


def is_infra_like(rel: str) -> bool:
    """CI/CD, container, IaC and deploy configuration."""
    low = _norm(rel)
    if not low:
        return False
    name = os.path.basename(low)
    if name in INFRA_BASENAMES:
        return True
    if name.startswith("dockerfile") or name.startswith("docker-compose"):
        return True
    if low.startswith(".github/workflows/") or low.startswith(".github/actions/"):
        return True
    return any(f"/{pattern}" in f"/{low}" or low.startswith(pattern) for pattern in INFRA_DIR_PATTERNS)


def is_policy_file(rel: str) -> bool:
    """The repository review policy itself, never trusted from a PR head."""
    return _norm(rel) == POLICY_PATH


def matches_any(rel: str, patterns: Iterable[str]) -> bool:
    """Case-insensitive substring match, mirroring the review critical paths."""
    low = _norm(rel)
    return any(str(p or "").strip().lower() in low for p in patterns if str(p or "").strip())
