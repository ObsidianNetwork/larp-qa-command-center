"""Clean-room AI-slop and voice-profile copy linter for PRs, docs, and release notes.

Zero title-specific or private paths; works standalone with built-in PR/dev defaults
or loads an external `schema_version == 1` `voice_rules.json` ruleset.
"""

from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
import re
from typing import Any

_DEFAULT_BUZZWORDS: dict[str, str] = {
    "delve": "look into",
    "delving": "looking into",
    "seamless": "smooth",
    "seamlessly": "smoothly",
    "leverage": "use",
    "leveraging": "using",
    "robust": "solid",
    "elevate": "improve",
    "cutting-edge": "modern",
    "tapestry": "mix",
    "streamline": "simplify",
    "streamlining": "simplifying",
    "synergy": "fit",
    "holistic": "full",
    "supercharge": "speed up",
    "bespoke": "custom",
    "testament": "proof",
    "paradigm": "model",
    "deep dive": "closer look",
    "next-level": "better",
    "state-of-the-art": "current",
    "world-class": "solid",
    "unmatched": "strong",
    "thriving": "active",
    "groundbreaking": "new",
}

_DEFAULT_FILLER_PHRASES: dict[str, str] = {
    "Great question!": "",
    "Huge thanks!": "Thanks!",
    "Thank you so much!": "Thanks,",
    "Happy to help!": "",
    "Bottom line:": "",
    "In conclusion,": "",
    "To summarize,": "",
    "To summarise,": "",
    "To sum up,": "",
    "All in all,": "",
    "At the end of the day,": "",
    "Moving forward,": "Next,",
    "Needless to say,": "",
    "Certainly!": "",
    "Absolutely!": "",
}

_DEFAULT_PROFILES: dict[str, dict[str, Any]] = {
    "pr_and_dev": {"max_chars": None, "jargon_firewall": False, "require_au_english": False},
    "discord_player": {"max_chars": 2000, "jargon_firewall": True, "require_au_english": False},
    "public_docs": {"max_chars": None, "jargon_firewall": False, "require_au_english": False},
    "social_announcements": {"max_chars": 500, "jargon_firewall": True, "require_au_english": False},
}

_FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S+")
_CONTRAST_CLICHE_RE = re.compile(r"\bnot\s+just\b[^.!?\n]{1,90}[—-]\s*it(?:'s|\s+is)\b", re.IGNORECASE)
_COLON_BOLD_BULLET_RE = re.compile(r"^\s*[-*]\s+\*\*[^*\n]+:\*\*")
_HEX_PTR_RE = re.compile(r"\b0" + r"x[0-9a-fA-F]{4,}\b")
_SOURCE_EXT_RE = re.compile(r"\b[A-Za-z0-9_.-]+\.(?:rs|py|cs|cpp|c|hpp|h|js|ts|ps1|ini|toml|yaml|yml)\b")
_ENV_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]{2,}\b")


def _strip_code_and_urls(text: str) -> str:
    """Replace fenced/inline code spans and URLs with same-line placeholders preserving line numbers."""
    def _preserve_newlines(m: re.Match[str]) -> str:
        return "\n" * m.group(0).count("\n")

    cleaned = _FENCED_BLOCK_RE.sub(_preserve_newlines, text)
    cleaned = _INLINE_CODE_RE.sub(" `code` ", cleaned)
    cleaned = _URL_RE.sub(" https://url ", cleaned)
    return cleaned


def _parse_rules_mapping(raw: Any, source_label: str) -> dict[str, Any]:
    """Validate and merge a `schema_version == 1` rules mapping with clean-room defaults."""
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ValueError(f"unsupported voice rules schema in {source_label} (expected schema_version: 1)")

    profiles = dict(_DEFAULT_PROFILES)
    if isinstance(raw.get("profiles"), dict):
        for k, v in raw["profiles"].items():
            if isinstance(v, dict):
                profiles[str(k)] = v

    buzz = dict(_DEFAULT_BUZZWORDS)
    for item in raw.get("buzzwords") or []:
        if isinstance(item, dict) and item.get("word"):
            buzz[str(item["word"]).lower()] = str(item.get("replacement") or "")

    fillers = dict(_DEFAULT_FILLER_PHRASES)
    for item in raw.get("filler_phrases") or []:
        if isinstance(item, dict) and item.get("phrase"):
            fillers[str(item["phrase"])] = str(item.get("replacement") or "")

    au_map = {str(k).lower(): str(v) for k, v in (raw.get("us_to_au_spellings") or {}).items()}
    scale_claims = [c for c in (raw.get("banned_scale_claims") or []) if isinstance(c, dict) and c.get("pattern")]
    return {
        "schema_version": 1,
        "profiles": profiles,
        "buzzwords": buzz,
        "filler_phrases": fillers,
        "us_to_au_spellings": au_map,
        "banned_scale_claims": scale_claims,
    }


def load_rules(
    rules_path: str | Path | None = None,
    *,
    rules_dict: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Load an optional `schema_version == 1` inline dict / JSON ruleset or return built-in defaults."""
    if rules_dict is not None:
        return _parse_rules_mapping(rules_dict, "inline"), "inline"

    resolved_path: Path | None = None
    if rules_path is not None:
        resolved_path = Path(rules_path)
    elif os.environ.get("LARP_QA_VOICE_RULES"):
        resolved_path = Path(os.environ["LARP_QA_VOICE_RULES"])

    if resolved_path is None:
        return {
            "schema_version": 1,
            "profiles": dict(_DEFAULT_PROFILES),
            "buzzwords": dict(_DEFAULT_BUZZWORDS),
            "filler_phrases": dict(_DEFAULT_FILLER_PHRASES),
            "us_to_au_spellings": {},
            "banned_scale_claims": [],
        }, "builtin"

    if not resolved_path.is_file():
        raise FileNotFoundError(f"voice rules JSON not found: {resolved_path}")
    raw = json.loads(resolved_path.read_text(encoding="utf-8"))
    return _parse_rules_mapping(raw, str(resolved_path)), str(resolved_path)


def lint_text(
    text: str,
    *,
    profile: str = "pr_and_dev",
    rules_path: str | Path | None = None,
    rules_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run clean-room AI-slop and voice-profile detectors over `text`."""
    rules, source = load_rules(rules_path, rules_dict=rules_dict)
    profiles = rules["profiles"]
    if profile not in profiles:
        raise ValueError(f"unknown profile {profile!r}; available: {sorted(profiles)}")
    prof_cfg = profiles[profile]

    issues: list[dict[str, Any]] = []
    prose = _strip_code_and_urls(text)
    prose_lines = prose.splitlines()

    em_dash_count = prose.count("\u2014")
    if em_dash_count >= 2:
        issues.append({
            "category": "em_dash_spam",
            "line": 1,
            "match": f"{em_dash_count}x em-dash",
            "suggestion": "Use full stops or commas instead of multiple em-dashes.",
        })

    for lineno, line in enumerate(prose_lines, 1):
        if _COLON_BOLD_BULLET_RE.search(line):
            issues.append({
                "category": "colon_bold_bullet_wall",
                "line": lineno,
                "match": line.strip()[:80],
                "suggestion": "Use plain sentences or unlabelled bullets.",
            })
        m_cc = _CONTRAST_CLICHE_RE.search(line)
        if m_cc:
            issues.append({
                "category": "contrast_cliche",
                "line": lineno,
                "match": m_cc.group(0),
                "suggestion": "State what it actually does in one direct sentence.",
            })

    for phrase, repl in rules["filler_phrases"].items():
        rx = re.compile(re.escape(phrase), re.IGNORECASE)
        for lineno, line in enumerate(prose_lines, 1):
            m = rx.search(line)
            if m:
                issues.append({
                    "category": "filler_opener",
                    "line": lineno,
                    "match": m.group(0),
                    "suggestion": f"Replace with {repl!r}" if repl else "Drop filler opener.",
                })

    for word, repl in rules["buzzwords"].items():
        rx = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
        for lineno, line in enumerate(prose_lines, 1):
            m = rx.search(line)
            if m:
                issues.append({
                    "category": "ai_buzzword",
                    "line": lineno,
                    "match": m.group(0),
                    "suggestion": f"Prefer {repl!r}" if repl else "Use plain wording.",
                })

    max_chars = prof_cfg.get("max_chars")
    if isinstance(max_chars, int) and len(text) > max_chars:
        issues.append({
            "category": "max_chars_exceeded",
            "line": 1,
            "match": f"{len(text)} > {max_chars}",
            "suggestion": f"Shorten copy to <= {max_chars} characters for {profile}.",
        })

    if prof_cfg.get("jargon_firewall"):
        for lineno, raw_line in enumerate(_URL_RE.sub(" ", _FENCED_BLOCK_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)).splitlines(), 1):
            for pat_rx in (_HEX_PTR_RE, _SOURCE_EXT_RE, _ENV_TOKEN_RE):
                m_j = pat_rx.search(raw_line)
                if m_j:
                    issues.append({
                        "category": "jargon_firewall",
                        "line": lineno,
                        "match": m_j.group(0),
                        "suggestion": f"Avoid raw pointers, filenames, or env tokens in {profile}.",
                    })

    if prof_cfg.get("require_au_english") and rules["us_to_au_spellings"]:
        for us_w, au_w in rules["us_to_au_spellings"].items():
            rx = re.compile(rf"\b{re.escape(us_w)}\b", re.IGNORECASE)
            for lineno, line in enumerate(prose_lines, 1):
                m_au = rx.search(line)
                if m_au:
                    issues.append({
                        "category": "au_spelling",
                        "line": lineno,
                        "match": m_au.group(0),
                        "suggestion": f"Use Australian spelling {au_w!r}.",
                    })

    for claim in rules["banned_scale_claims"]:
        try:
            rx = re.compile(str(claim["pattern"]), re.IGNORECASE)
        except re.error:
            continue
        for lineno, line in enumerate(prose_lines, 1):
            m_cl = rx.search(line)
            if m_cl:
                issues.append({
                    "category": "banned_scale_claim",
                    "line": lineno,
                    "match": m_cl.group(0),
                    "suggestion": str(claim.get("reason") or "Remove unverified scale claim."),
                })

    counts = dict(Counter(i["category"] for i in issues))
    return {
        "ok": len(issues) == 0,
        "profile": profile,
        "rules_source": source,
        "char_count": len(text),
        "issue_count": len(issues),
        "counts_by_category": counts,
        "issues": issues,
    }


def lint_file(
    path: str | Path,
    *,
    profile: str = "pr_and_dev",
    rules_path: str | Path | None = None,
) -> dict[str, Any]:
    """Lint a Markdown or plain-text file on disk via `lint_text`."""
    fp = Path(path)
    if not fp.is_file():
        raise FileNotFoundError(f"text file not found: {fp}")
    res = lint_text(fp.read_text(encoding="utf-8"), profile=profile, rules_path=rules_path)
    res["path"] = str(fp)
    return res
