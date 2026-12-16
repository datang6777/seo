from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Optional

from ..config import Settings
from ..safety import local_targets_for


def compare_scored(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    cur_score = int(current.get("health_score") or 0)
    base_score = int(baseline.get("health_score") or 0)
    cur_cats = {c["name"]: c for c in (current.get("categories") or [])}
    base_cats = {c["name"]: c for c in (baseline.get("categories") or [])}
    category_deltas = []
    for name in sorted(set(cur_cats) | set(base_cats)):
        c = int((cur_cats.get(name) or {}).get("score") or 0)
        b = int((base_cats.get(name) or {}).get("score") or 0)
        category_deltas.append({"name": name, "baseline": b, "current": c, "delta": c - b})

    def keyset(scored: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out = {}
        for f in scored.get("findings") or []:
            if f.get("severity") == "info":
                continue
            k = f"{f.get('category')}::{f.get('title')}"
            out[k] = f
        return out

    cur_map = keyset(current)
    base_map = keyset(baseline)
    new_issues = [cur_map[k] for k in cur_map.keys() - base_map.keys()]
    resolved = [base_map[k] for k in base_map.keys() - cur_map.keys()]
    lingering = [cur_map[k] for k in cur_map.keys() & base_map.keys()]

    return {
        "baseline_health_score": base_score,
        "current_health_score": cur_score,
        "health_delta": cur_score - base_score,
        "category_deltas": category_deltas,
        "new_issues": new_issues,
        "resolved_issues": resolved,
        "lingering_issues": lingering,
        "stable": (cur_score == base_score and not new_issues and not resolved),
    }


def run_drift_compare(settings: Settings, url: str, host: str) -> Optional[dict[str, Any]]:
    script = settings.claude_seo_root / "scripts" / "drift_compare.py"
    env = os.environ.copy()
    env["CLAUDE_SEO_LOCAL_TARGETS"] = local_targets_for(host, settings)
    try:
        proc = subprocess.run(
            [str(settings.claude_seo_python), str(script), url, "--skip-cwv"],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            cwd=str(settings.claude_seo_root),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "drift_compare 超时"}
    data = None
    if proc.stdout and proc.stdout.strip().startswith("{"):
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            data = None
    return {"ok": proc.returncode == 0, "data": data, "stderr": (proc.stderr or "")[-1000:]}
