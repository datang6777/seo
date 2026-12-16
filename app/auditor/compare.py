from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from ..config import Settings
from ..safety import local_targets_for

# 当前评分规则版本。规则变化时递增；历史结果若版本不同，对比前先用当前规则重算。
SCORING_VERSION = "3"


def issue_key(f: dict[str, Any]) -> str:
    """问题的稳定标识。标题改写（例如去掉括号里的数值）不应把同一问题算成新增或消失。"""
    title = str(f.get("title") or "")
    cat = str(f.get("category") or "")
    low = title.lower()
    rules = [
        ("noindex_header", lambda: "响应头带 noindex" in title and "站点地图" in title),
        ("ai_noindex", lambda: "ai 搜索" in low and "noindex" in low),
        ("onpage_noindex_conflict", lambda: "noindex" in low and "冲突" in title),
        ("hsts_missing", lambda: "hsts" in low),
        ("www_not_consolidated", lambda: "www" in low and ("301" in title or "统一" in title)),
        ("thin_majority", lambda: "薄内容页面占比" in title),
        ("thin_content", lambda: "正文偏薄" in title or "正文太薄" in title),
        ("desc_duplicate", lambda: "description" in low and "重复" in title),
        ("desc_too_long", lambda: "description" in low and "过长" in title),
        ("missing_title", lambda: "缺少 title" in low),
        ("first_image_lazy", lambda: "lazy" in low and ("首图" in title or "first-image" in low)),
        ("wide_dom", lambda: "wide-dom" in low or "dom 节点" in low),
        ("lh_perf_low", lambda: "lighthouse" in low and "性能分偏低" in title),
        ("lcp_slow", lambda: "lcp" in low and "慢" in title),
        ("cls_high", lambda: "cls" in low and "高" in title),
        ("llms_txt", lambda: "llms.txt" in low),
        ("content_signal", lambda: "content-signal" in low),
        ("server_rendered", lambda: "javascript" in low and "正文" in title),
        ("schema_missing", lambda: "结构化数据" in title),
        ("images_alt", lambda: "alt" in low),
        ("content_quality_low", lambda: "内容质量分偏低" in title),
    ]
    for key, pred in rules:
        try:
            if pred():
                return key
        except Exception:
            continue
    norm = re.sub(r"（[^）]*）|\([^)]*\)", "", title)
    norm = re.sub(r"\d+(\.\d+)?", "#", norm)
    norm = re.sub(r"\s+", "", norm)
    return f"{cat}::{norm}"


def compare_scored(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    cur_score = int(current.get("health_score") or 0)
    base_score = int(baseline.get("health_score") or 0)
    cur_cats = {c["name"]: c for c in (current.get("categories") or [])}
    base_cats = {c["name"]: c for c in (baseline.get("categories") or [])}
    category_deltas = []
    for name in sorted(set(cur_cats) | set(base_cats)):
        c_raw = (cur_cats.get(name) or {}).get("score")
        b_raw = (base_cats.get(name) or {}).get("score")
        c = int(c_raw) if c_raw is not None else None
        b = int(b_raw) if b_raw is not None else None
        delta = (c - b) if (c is not None and b is not None) else None
        category_deltas.append({"name": name, "baseline": b, "current": c, "delta": delta})

    def keyset(scored: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for f in scored.get("findings") or []:
            if f.get("severity") == "info":
                continue
            out.setdefault(issue_key(f), f)
        return out

    cur_map = keyset(current)
    base_map = keyset(baseline)
    new_issues = [cur_map[k] for k in sorted(cur_map.keys() - base_map.keys())]
    resolved = [base_map[k] for k in sorted(base_map.keys() - cur_map.keys())]
    lingering = [cur_map[k] for k in sorted(cur_map.keys() & base_map.keys())]
    worsened = [
        {"key": k, "baseline": base_map[k], "current": cur_map[k]}
        for k in sorted(cur_map.keys() & base_map.keys())
        if _sev_rank(cur_map[k].get("severity")) < _sev_rank(base_map[k].get("severity"))
    ]

    return {
        "baseline_health_score": base_score,
        "current_health_score": cur_score,
        "health_delta": cur_score - base_score,
        "category_deltas": category_deltas,
        "new_issues": new_issues,
        "resolved_issues": resolved,
        "lingering_issues": lingering,
        "worsened_issues": worsened,
        "stable": (cur_score == base_score and not new_issues and not resolved and not worsened),
        "comparable": True,
    }


def _sev_rank(s: Any) -> int:
    return {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}.get(str(s), 5)


def task_scoring_version(task: dict[str, Any]) -> str:
    try:
        meta = json.loads(task.get("meta_json") or "{}")
    except json.JSONDecodeError:
        meta = {}
    if meta.get("scoring_version"):
        return str(meta["scoring_version"])
    # 版本号是后来才写入的。新规则的结果会记录 transport_hsts_present，据此识别为版本 2。
    if "transport_hsts_present" in meta:
        return "2"
    return "1"


def load_raw_result(settings: Settings, task_id: str) -> Optional[dict[str, Any]]:
    base = settings.raw_dir / task_id
    p = base / "audit-raw-result.json"
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    # 补齐可能未内嵌的结构化结果
    for key, fname in (("transport", "transport.json"), ("agentic", "agentic.json"), ("crawl", "crawl-summary.json"),
                       ("page_checks", "page-checks-home.json"), ("content_quality", "content-quality-home.json")):
        fp = base / "raw" / fname
        if fp.exists() and (not isinstance(raw.get(key), dict) or key in ("transport", "agentic")):
            try:
                raw[key] = json.loads(fp.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
    return raw


def scored_under_current_rules(settings: Settings, task: dict[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
    """返回 (按当前评分规则得到的结果, 说明)。无法得到时结果为 None。"""
    from .scoring import build_scored_result

    version = task_scoring_version(task)
    if version == SCORING_VERSION:
        scores = json.loads(task.get("scores_json") or "{}")
        cats = scores.get("categories") if isinstance(scores, dict) else scores
        return {
            "health_score": task.get("health_score"),
            "categories": cats or [],
            "findings": json.loads(task.get("findings_json") or "[]"),
            "scoring_version": version,
        }, "当前规则"
    raw = load_raw_result(settings, task["id"])
    if raw is None:
        return None, f"评分规则版本 {version}，且没有保存原始检查结果，无法按当前规则重算"
    rescored = build_scored_result(raw)
    rescored["scoring_version"] = SCORING_VERSION
    return rescored, f"原为评分规则版本 {version}，已用保存的原始检查结果按当前规则（版本 {SCORING_VERSION}）重算"


def build_task_compare(settings: Settings, task: dict[str, Any], baseline_task: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """对比只反映站点变化：两边都按当前评分规则计算后再比较。"""
    if not baseline_task or task.get("status") != "completed":
        return None
    cur, cur_note = scored_under_current_rules(settings, task)
    base, base_note = scored_under_current_rules(settings, baseline_task)
    if cur is None or base is None:
        return {
            "comparable": False,
            "baseline_task_id": baseline_task["id"],
            "note": "评分规则已变化，且无法把旧结果按当前规则重算，因此不计算分数差，也不判定变差。",
            "current_note": cur_note,
            "baseline_note": base_note,
        }
    cmp = compare_scored(cur, base)
    cmp["baseline_task_id"] = baseline_task["id"]
    cmp["baseline_note"] = base_note
    cmp["current_note"] = cur_note
    cmp["scoring_version"] = SCORING_VERSION
    notes = []
    if task_scoring_version(baseline_task) != SCORING_VERSION:
        notes.append(f"基线 {baseline_task['id']} {base_note}")
    if task_scoring_version(task) != SCORING_VERSION:
        notes.append(f"本次 {cur_note}")
    cmp["note"] = "；".join(notes)
    return cmp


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
