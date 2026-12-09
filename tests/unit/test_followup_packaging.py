"""Packaging checks added after the documentation review.

- The `[dev]` extra in setup.py lists the same requirements as requirements-dev.txt.
- GeminiBot is exported from the top-level package like the other providers.
- The Sphinx config reports the same version as setup.py.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _normalize(requirement: str) -> str:
    return re.sub(r"\s+", "", requirement).lower()


def _setup_assignments() -> dict:
    tree = ast.parse((ROOT / "setup.py").read_text(encoding="utf-8"))
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            try:
                found[node.target.id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    return found


def _setup_version() -> str:
    match = re.search(r'version="([^"]+)"', (ROOT / "setup.py").read_text(encoding="utf-8"))
    assert match, "setup.py has no version"
    return match.group(1)


def test_dev_extra_matches_requirements_dev():
    dev_extra = {_normalize(r) for r in _setup_assignments()["EXTRAS_REQUIRE"]["dev"]}
    lines = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
    dev_file = {
        _normalize(line)
        for line in lines
        # The OTLP exporter belongs to the `observability` extra, not `dev`.
        if line.strip() and not line.lstrip().startswith("#") and not line.startswith("opentelemetry-exporter")
    }
    assert dev_extra == dev_file


def test_gemini_bot_is_exported():
    import bots
    from bots.foundation.gemini_bots import GeminiBot

    assert bots.GeminiBot is GeminiBot
    assert "GeminiBot" in bots.__all__


def test_sphinx_version_matches_setup():
    conf = (ROOT / "docs" / "conf.py").read_text(encoding="utf-8")
    release = re.search(r'^release = "([^"]+)"', conf, re.M).group(1)
    version = re.search(r'^version = "([^"]+)"', conf, re.M).group(1)
    assert release == _setup_version()
    assert release.startswith(version + ".")
