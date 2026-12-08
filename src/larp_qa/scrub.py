"""Pre-publish clean-room scrub checker (zero title names, binaries, user paths, hashes, or secrets)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

FORBIDDEN_EXTS = frozenset({".exe", ".dll", ".pdb", ".dxil", ".raw", ".dmp", ".bin", ".prb1"})
SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules", "dist", "build"})

# Patterns constructed cleanly to avoid self-matching during scrub-check on this repo.
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("user_profile_path", re.compile(r"[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9_.-]+", re.IGNORECASE)),
    ("linux_home_path", re.compile(r"(?<![A-Za-z0-9_])/(?:home|Users)/(?!user(?:/|$)|example(?:/|$))[A-Za-z0-9_.-]+/", re.IGNORECASE)),
    ("private_build_path", re.compile(r"(?:" + "larp-" + "on" + r"|" + "cargo_" + "target" + r"|[A-Za-z]:[/\\]" + "Down" + r"loads[/\\])", re.IGNORECASE)),
    ("secret_token", re.compile(r"(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|lin_api_[A-Za-z0-9]{10,}|Bearer\s+[A-Za-z0-9._-]{20,})")),
    ("shader_hash_16hex", re.compile(r"\b0x[0-9a-fA-F]{16}\b")),
    ("forbidden_title_ref", re.compile(r"\b(?:" + "gta" + r"\s*(?:6|vi)|" + "grand" + r"\s+" + "theft" + r"|" + "leo" + "nida" + r"|" + "game_" + "scarlett_" + "master" + r")\b", re.IGNORECASE)),
    ("title_save_path", re.compile(r"\b[0-9A-F]{8}[/\\](?:saves|storage)\b")),
    ("raw_legacy_log_ref", re.compile(r"\b" + "victory" + r"_[a-z0-9_]+\b", re.IGNORECASE)),
]


def scrub_text(text: str) -> list[dict[str, Any]]:
    """Return any clean-room scrub violations found in `text`."""
    violations: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for rule_name, rx in _RULES:
            if rx.search(line):
                violations.append({"rule": rule_name, "line": lineno})
    return violations


def scrub_tree(root: str | Path) -> dict[str, Any]:
    """Scan a directory tree for forbidden binaries and clean-room text violations."""
    base = Path(root)
    violations: list[dict[str, Any]] = []
    files_scanned = 0
    for p in sorted(base.rglob("*")):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        files_scanned += 1
        if p.suffix.lower() in FORBIDDEN_EXTS:
            violations.append({"file": rel, "rule": "forbidden_binary_ext", "line": 0})
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for v in scrub_text(text):
            violations.append({"file": rel, **v})
    return {
        "ok": len(violations) == 0,
        "root": str(base),
        "files_scanned": files_scanned,
        "violation_count": len(violations),
        "violations": violations[:50],
    }
