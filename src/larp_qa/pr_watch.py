"""Title-agnostic GitHub PR & Issue priority comment watcher (via `gh` CLI).

Checks authored/commented PRs & issues, identifies external replies,
`CHANGES_REQUESTED`, closed-with-activity, or merge conflicts, and tracks a
local cursor strictly outside any git worktree.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any, Callable


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_state_path() -> Path:
    return Path.home() / ".cache" / "larp-qa" / "pr_watch_state.json"


def _run_gh(args: list[str]) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()[:240]}")
    return proc.stdout


def _extract_gh_login(raw: str) -> str:
    """Return the final non-empty stripped line from `gh api user --jq .login`, ignoring stdout preludes."""
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _loads_gh_json(raw: str, *, default: str = "{}") -> Any:
    """Parse JSON from `gh` stdout, stripping any non-JSON prelude lines before the payload."""
    text = str(raw or "").strip()
    if not text:
        return json.loads(default)
    try:
        return json.loads(text)
    except json.JSONDecodeError as first_exc:
        decoder = json.JSONDecoder()
        candidates = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n" and i + 1 < len(text)]
        first_valid: Any | None = None
        has_valid = False
        for idx in candidates:
            if text[idx] not in "{[":
                continue
            try:
                obj, end = decoder.raw_decode(text, idx)
            except json.JSONDecodeError:
                continue
            if not text[end:].strip():
                return obj
            if not has_valid:
                first_valid = obj
                has_valid = True
        if has_valid:
            return first_valid
        raise first_exc


def _discover_targets(repo: str, run_gh_fn: Callable[[list[str]], str]) -> tuple[str, list[dict[str, Any]]]:
    login = _extract_gh_login(run_gh_fn(["api", "user", "--jq", ".login"]))
    seen: dict[tuple[str, int], dict[str, Any]] = {}
    for kind, flag in (("pr", "--author"), ("pr", "--commenter"), ("issue", "--commenter")):
        raw = run_gh_fn([
            "search", f"{kind}s", "--repo", repo, flag, "@me",
            "--json", "number,title,state,updatedAt,url",
        ])
        for row in _loads_gh_json(raw, default="[]"):
            num = int(row["number"])
            key = ("issue" if kind == "issue" and key_not_pr(row) else "pr", num)
            if ("pr", num) in seen:
                continue
            seen[(kind, num)] = {"kind": kind, "number": num, "title": row.get("title"), "url": row.get("url")}
    return login, sorted(seen.values(), key=lambda x: x["number"], reverse=True)


def key_not_pr(row: dict[str, Any]) -> bool:
    return "/pull/" not in str(row.get("url") or "")


def _inspect_item(repo: str, kind: str, number: int, self_login: str, run_gh_fn: Callable[[list[str]], str]) -> dict[str, Any]:
    if kind == "pr":
        fields = "number,title,state,reviewDecision,mergeable,updatedAt,url,comments,reviews"
        raw = run_gh_fn(["pr", "view", str(number), "--repo", repo, "--json", fields])
        data = _loads_gh_json(raw)
        comments = data.get("comments") or []
        reviews = data.get("reviews") or []
    else:
        fields = "number,title,state,updatedAt,url,comments"
        raw = run_gh_fn(["issue", "view", str(number), "--repo", repo, "--json", fields])
        data = _loads_gh_json(raw)
        comments = data.get("comments") or []
        reviews = []

    events: list[dict[str, str]] = []
    for c in comments:
        author = str((c.get("author") or {}).get("login") or "")
        ts = str(c.get("createdAt") or "")
        body = " ".join(str(c.get("body") or "").split())[:180]
        if author and ts:
            events.append({"ts": ts, "author": author, "kind": "comment", "state": "COMMENTED", "preview": body})
    for r in reviews:
        author = str((r.get("author") or {}).get("login") or "")
        ts = str(r.get("submittedAt") or "")
        state = str(r.get("state") or "")
        body = " ".join(str(r.get("body") or "").split())[:180]
        if author and ts:
            events.append({"ts": ts, "author": author, "kind": "review", "state": state, "preview": body})

    events.sort(key=lambda e: e["ts"])
    last_ev = events[-1] if events else None
    last_self_ts = max((e["ts"] for e in events if e["author"].lower() == self_login.lower()), default="")
    ext_after_self = [e for e in events if e["author"].lower() != self_login.lower() and e["ts"] > last_self_ts]

    reasons: list[str] = []
    rev_dec = str(data.get("reviewDecision") or "")
    mergeable = str(data.get("mergeable") or "")
    state = str(data.get("state") or "")

    if rev_dec == "CHANGES_REQUESTED":
        reasons.append("CHANGES_REQUESTED")
    if ext_after_self:
        reasons.append("EXTERNAL_REPLY_PENDING")
    if state == "CLOSED" and ext_after_self:
        reasons.append("CLOSED_WITH_NEW_COMMENT")
    if state == "OPEN" and mergeable == "CONFLICTING":
        reasons.append("MERGE_CONFLICT")
    if state == "OPEN" and rev_dec == "APPROVED" and mergeable == "MERGEABLE":
        reasons.append("APPROVED_MERGEABLE")

    priority = "high" if any(r in reasons for r in ("CHANGES_REQUESTED", "EXTERNAL_REPLY_PENDING", "MERGE_CONFLICT", "CLOSED_WITH_NEW_COMMENT")) else ("medium" if reasons else "low")
    return {
        "kind": kind,
        "number": int(data.get("number") or number),
        "title": str(data.get("title") or ""),
        "state": state,
        "review_decision": rev_dec or None,
        "mergeable": mergeable or None,
        "updated_at": data.get("updatedAt"),
        "url": data.get("url"),
        "last_event": last_ev,
        "external_after_self_count": len(ext_after_self),
        "needs_attention": priority in ("high", "medium"),
        "priority": priority,
        "reasons": reasons,
    }


def check_pr_watch(
    *,
    repo: str = "larpcity/larp",
    items: list[dict[str, Any]] | None = None,
    state_path: str | Path | None = None,
    self_login: str | None = None,
    run_gh_fn: Callable[[list[str]], str] | None = None,
    save_state: bool = True,
) -> dict[str, Any]:
    """Inspect tracked PRs/issues and highlight those requiring attention or reply."""
    gh_fn = run_gh_fn or _run_gh
    spath = Path(state_path) if state_path else default_state_path()

    if items is not None:
        login = self_login or _extract_gh_login(gh_fn(["api", "user", "--jq", ".login"]))
        targets = items
    else:
        login, targets = _discover_targets(repo, gh_fn)
        if self_login:
            login = self_login

    results = [
        _inspect_item(repo, str(t.get("kind") or "pr"), int(t["number"]), login, gh_fn)
        for t in targets
    ]
    results.sort(key=lambda r: (0 if r["priority"] == "high" else 1 if r["priority"] == "medium" else 2, -r["number"]))
    attention = [r for r in results if r["needs_attention"]]

    payload = {
        "ok": True,
        "repo": repo,
        "self_login": login,
        "checked_utc": _utc_now(),
        "total": len(results),
        "attention_count": len(attention),
        "attention": attention,
        "items": results,
    }
    if save_state:
        try:
            spath.parent.mkdir(parents=True, exist_ok=True)
            spath.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        except OSError:
            pass
    return payload


def load_cached_pr_watch(state_path: str | Path | None = None) -> dict[str, Any]:
    """Read last saved `pr_watch_state.json` without hitting the network."""
    spath = Path(state_path) if state_path else default_state_path()
    if not spath.is_file():
        return {"ok": True, "cached": False, "attention_count": 0, "attention": [], "items": []}
    try:
        data = json.loads(spath.read_text(encoding="utf-8"))
        data["cached"] = True
        return data
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "cached": True, "error": str(exc), "attention_count": 0, "attention": [], "items": []}
