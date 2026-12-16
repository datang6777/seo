from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

import requests

from ..config import Settings
from ..safety import local_targets_for, validate_redirect_url

HeartbeatFn = Callable[[str], None]


class AuditRunner:
    """按固定步骤调用 claude-seo 脚本，产出结构化检查结果。不修改 claude-seo 检出。"""

    def __init__(self, settings: Settings, task_id: str, url: str, work_dir: Path, deadline_ts: float | None = None):
        self.settings = settings
        self.task_id = task_id
        self.url = url
        self.host = (urlparse(url).hostname or "").lower()
        self.work_dir = work_dir
        self.raw_dir = work_dir / "raw"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.local_targets = local_targets_for(self.host, settings)
        self.artifacts: dict[str, Any] = {}
        self.limitations: list[str] = []
        self.deadline_ts = deadline_ts

    def _check_deadline(self) -> None:
        if self.deadline_ts is None:
            return
        left = self.deadline_ts - time.time()
        if left <= 0:
            raise TimeoutError("单次审计超时")

    def _remaining_timeout(self, desired: int) -> int:
        if self.deadline_ts is None:
            return desired
        left = int(self.deadline_ts - time.time())
        if left <= 0:
            raise TimeoutError("单次审计超时")
        return max(1, min(desired, left))

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["CLAUDE_SEO_LOCAL_TARGETS"] = self.local_targets
        # 不把 REPORT_LLM_KEY 传进子进程日志环境以外的地方；脚本本身不需要该 key
        env.pop("REPORT_LLM_KEY", None)
        return env

    def _run_py(
        self,
        script: str,
        args: list[str],
        *,
        timeout: int = 300,
        out_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        import threading

        script_path = self.settings.claude_seo_root / "scripts" / script
        cmd = [str(self.settings.claude_seo_python), str(script_path), *args]
        stop = threading.Event()

        def _hb_loop() -> None:
            hb = getattr(self, "_heartbeat", None)
            while not stop.wait(20):
                try:
                    self._check_deadline()
                    if hb:
                        stage = "fetch" if any(x in script for x in ("crawl", "sitemap", "render")) else "check"
                        hb(stage)
                except TimeoutError:
                    break
                except Exception:
                    break

        th = threading.Thread(target=_hb_loop, daemon=True)
        th.start()
        try:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self._remaining_timeout(timeout),
                    env=self._env(),
                    cwd=str(self.settings.claude_seo_root),
                )
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": f"{script} 超时（{timeout}s）", "stdout": "", "stderr": ""}
        finally:
            stop.set()
            th.join(timeout=1)

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        if out_path is not None:
            out_path.write_text(stdout, encoding="utf-8")
        data: Any = None
        if stdout.strip().startswith("{") or stdout.strip().startswith("["):
            try:
                data = json.loads(stdout)
            except json.JSONDecodeError:
                data = None
        return {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "data": data,
            "stdout": stdout[-4000:],
            "stderr": stderr[-4000:],
            "error": None if proc.returncode == 0 else (stderr.strip() or stdout.strip() or f"exit {proc.returncode}"),
        }

    def _chrome_dump(self, url: str, dest: Path, timeout: int = 60) -> dict[str, Any]:
        chrome = str(self.settings.chrome_path)
        cmd = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--virtual-time-budget=8000",
            "--dump-dom",
            url,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self._remaining_timeout(timeout), env=self._env())
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Chrome 渲染超时"}
        html = proc.stdout or ""
        dest.write_text(html, encoding="utf-8", errors="replace")
        return {"ok": bool(html.strip()), "chars": len(html), "error": None if html.strip() else (proc.stderr or "空 DOM")[-500:]}

    def _lighthouse(self, url: str, dest: Path, form_factor: str = "mobile") -> dict[str, Any]:
        lh = self.settings.lighthouse_bin
        if not lh.exists():
            self.limitations.append("未找到本机 Lighthouse，跳过性能实验室测试")
            return {"ok": False, "error": "lighthouse missing"}
        cmd = [
            str(lh),
            url,
            "--quiet",
            "--chrome-flags=--headless=new --no-sandbox --disable-dev-shm-usage",
            "--only-categories=performance",
            f"--form-factor={form_factor}",
            "--output=json",
            f"--output-path={dest}",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self._remaining_timeout(180), env=self._env())
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Lighthouse 超时"}
        if not dest.exists():
            return {"ok": False, "error": (proc.stderr or proc.stdout or "no output")[-500:]}
        try:
            data = json.loads(dest.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"Lighthouse JSON 无效: {exc}"}
        cats = data.get("categories", {})
        audits = data.get("audits", {})
        summary = {
            "performance_score": (cats.get("performance") or {}).get("score"),
            "lcp": (audits.get("largest-contentful-paint") or {}).get("displayValue"),
            "lcp_ms": (audits.get("largest-contentful-paint") or {}).get("numericValue"),
            "cls": (audits.get("cumulative-layout-shift") or {}).get("numericValue"),
            "tbt": (audits.get("total-blocking-time") or {}).get("displayValue"),
            "si": (audits.get("speed-index") or {}).get("displayValue"),
        }
        return {"ok": True, "summary": summary, "path": str(dest)}

    def _fetch_text(self, url: str, timeout: int = 30) -> tuple[Optional[str], Optional[dict[str, str]], Optional[str]]:
        try:
            # 通过 url_safety 的 safe get
            import sys

            scripts = str(self.settings.claude_seo_root / "scripts")
            if scripts not in sys.path:
                sys.path.insert(0, scripts)
            import url_safety  # type: ignore

            os.environ["CLAUDE_SEO_LOCAL_TARGETS"] = self.local_targets
            resp = url_safety.safe_requests_get(
                url,
                timeout=timeout,
                headers={"User-Agent": "AuroraSEOSite/0.1 (+internal audit; read-only)"},
                allow_redirects=True,
            )
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.text, headers, None
        except Exception as exc:  # noqa: BLE001
            return None, None, str(exc)

    def run(self, heartbeat: HeartbeatFn) -> dict[str, Any]:
        t0 = time.time()
        self._heartbeat = heartbeat
        self._check_deadline()
        heartbeat("fetch")

        # 1) 原始首页
        homepage = self._run_py(
            "render_page.py",
            [self.url, "--mode", "never", "--output", str(self.raw_dir / "homepage.html"), "--json"],
            timeout=90,
            out_path=self.raw_dir / "homepage.json",
        )
        self.artifacts["homepage"] = {"ok": homepage["ok"], "error": homepage.get("error")}
        if homepage.get("data"):
            (self.raw_dir / "homepage.json").write_text(
                json.dumps(homepage["data"], ensure_ascii=False, indent=2), encoding="utf-8"
            )

        # 2) Chrome 渲染
        rendered = self._chrome_dump(self.url, self.raw_dir / "homepage-rendered.html")
        self.artifacts["homepage_rendered"] = rendered
        if not rendered.get("ok"):
            self.limitations.append("Chrome 无头渲染首页失败，后续部分检查改用原始 HTML")

        self._check_deadline()
        # 3) robots + sitemap
        heartbeat("fetch")
        robots_url = urljoin(self.url, "/robots.txt")
        robots_text, robots_headers, robots_err = self._fetch_text(robots_url)
        if robots_text is not None:
            (self.raw_dir / "robots.txt").write_text(robots_text, encoding="utf-8", errors="replace")
        self.artifacts["robots"] = {"ok": robots_err is None, "error": robots_err, "bytes": len(robots_text or "")}

        sitemap = self._run_py(
            "sitemap_discovery.py",
            [self.url, "--json"],
            timeout=120,
            )
        (self.raw_dir / "sitemap.json").write_text(
            json.dumps(sitemap.get("data") or {"raw": sitemap.get("stdout")}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.artifacts["sitemap"] = {"ok": sitemap["ok"], "error": sitemap.get("error"), "data": sitemap.get("data")}

        self._check_deadline()
        # 4) crawl
        heartbeat("fetch")
        crawl_out = self.raw_dir / "crawl-summary.json"
        crawl = self._run_py(
            "crawl_site.py",
            [
                self.url,
                "--max-pages",
                str(self.settings.max_pages),
                "--max-depth",
                "4",
                "--timeout",
                "15",
                "--output",
                str(crawl_out),
                "--json",
            ],
            timeout=900,
        )
        crawl_data = crawl.get("data")
        if crawl_out.exists() and not crawl_data:
            try:
                crawl_data = json.loads(crawl_out.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                crawl_data = None
        if crawl_data:
            crawl_out.write_text(json.dumps(crawl_data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.artifacts["crawl"] = {
            "ok": crawl["ok"] or crawl_out.exists(),
            "error": crawl.get("error"),
            "meta": (crawl_data or {}).get("meta") if isinstance(crawl_data, dict) else None,
        }
        if isinstance(crawl_data, dict):
            meta = crawl_data.get("meta") or {}
            if meta.get("truncated") or not meta.get("crawl_complete", True):
                self.limitations.append(
                    f"爬虫抓取 {meta.get('pages_crawled', '?')} 页即达上限或未完成，属于部分抓取"
                )
            if meta.get("crawl_blocked_reason"):
                raise RuntimeError(f"爬取被 robots 阻止：{meta.get('crawl_blocked_reason')}")

        self._check_deadline()
        heartbeat("check")
        # 5) page_checks
        page_file = self.raw_dir / "homepage.html"
        if not page_file.exists() or page_file.stat().st_size == 0:
            page_file = self.raw_dir / "homepage-rendered.html"
        page_checks = self._run_py(
            "page_checks.py",
            ["--file", str(page_file), "--base-url", self.url, "--json"],
            timeout=60,
            out_path=self.raw_dir / "page-checks-home.json",
        )
        if page_checks.get("data"):
            (self.raw_dir / "page-checks-home.json").write_text(
                json.dumps(page_checks["data"], ensure_ascii=False, indent=2), encoding="utf-8"
            )
        self.artifacts["page_checks"] = {"ok": page_checks["ok"], "data": page_checks.get("data"), "error": page_checks.get("error")}

        # 6) transport
        transport = self._run_py(
            "transport_check.py",
            [self.url, "--json"],
            timeout=60,
            out_path=self.raw_dir / "transport.json",
        )
        if transport.get("data"):
            (self.raw_dir / "transport.json").write_text(
                json.dumps(transport["data"], ensure_ascii=False, indent=2), encoding="utf-8"
            )
        self.artifacts["transport"] = {"ok": transport["ok"], "data": transport.get("data"), "error": transport.get("error")}

        # 7) content quality
        cq_source = self.raw_dir / "homepage-rendered.html"
        if not cq_source.exists() or cq_source.stat().st_size < 50:
            cq_source = self.raw_dir / "homepage.html"
        content_quality = self._run_py(
            "content_quality.py",
            [str(cq_source), "--json"],
            timeout=60,
            out_path=self.raw_dir / "content-quality-home.json",
        )
        if content_quality.get("data"):
            (self.raw_dir / "content-quality-home.json").write_text(
                json.dumps(content_quality["data"], ensure_ascii=False, indent=2), encoding="utf-8"
            )
        self.artifacts["content_quality"] = {
            "ok": content_quality["ok"],
            "data": content_quality.get("data"),
            "error": content_quality.get("error"),
        }

        # 8) agentic
        agentic = self._run_py(
            "agentic_check.py",
            [self.url, "--json"],
            timeout=120,
            out_path=self.raw_dir / "agentic.json",
        )
        if agentic.get("data"):
            (self.raw_dir / "agentic.json").write_text(
                json.dumps(agentic["data"], ensure_ascii=False, indent=2), encoding="utf-8"
            )
        self.artifacts["agentic"] = {"ok": agentic["ok"], "data": agentic.get("data"), "error": agentic.get("error")}

        # 9) keyword discover from crawl
        if crawl_out.exists():
            kw = self._run_py(
                "keyword_discover.py",
                ["--crawl", str(crawl_out), "--output", str(self.raw_dir / "keyword-discovery.json"), "--json"],
                timeout=120,
            )
            self.artifacts["keyword_discover"] = {"ok": kw["ok"], "error": kw.get("error")}
        else:
            self.artifacts["keyword_discover"] = {"ok": False, "error": "no crawl"}

        self._check_deadline()
        # 10) lighthouse
        heartbeat("check")
        lh = self._lighthouse(self.url, self.raw_dir / "lh-home-mobile.json", "mobile")
        self.artifacts["lighthouse_mobile"] = lh
        if not lh.get("ok"):
            self.limitations.append("本机 Lighthouse 未产出结果，性能分为启发式估计")

        self._check_deadline()
        # 11) sitemap URL header probe（检测 X-Robots-Tag noindex 等）
        heartbeat("check")
        probe = self._probe_sitemap_urls(sitemap.get("data"), crawl_data)
        self.artifacts["sitemap_probe"] = probe

        # 12) drift baseline snapshot for homepage (page-level)
        heartbeat("check")
        drift_base = self._run_py(
            "drift_baseline.py",
            [self.url, "--skip-cwv"],
            timeout=120,
        )
        self.artifacts["drift_baseline"] = {"ok": drift_base["ok"], "error": drift_base.get("error"), "data": drift_base.get("data")}

        elapsed = round(time.time() - t0, 1)
        self.limitations.append("无 GSC/GA4/CrUX/DataForSEO 等需授权的数据源")
        self.limitations.append("写报告 key 未配置时使用模板报告，不调用外部大模型")

        result = {
            "url": self.url,
            "host": self.host,
            "elapsed_sec": elapsed,
            "artifacts": self.artifacts,
            "limitations": self.limitations,
            "crawl": crawl_data,
            "page_checks": page_checks.get("data"),
            "transport": transport.get("data"),
            "content_quality": content_quality.get("data"),
            "agentic": agentic.get("data"),
            "lighthouse": lh.get("summary"),
            "sitemap": sitemap.get("data"),
            "sitemap_probe": probe,
            "raw_dir": str(self.raw_dir),
        }
        (self.work_dir / "audit-raw-result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return result

    def _probe_sitemap_urls(self, sitemap_data: Any, crawl_data: Any) -> dict[str, Any]:
        urls: list[str] = []
        if isinstance(sitemap_data, dict):
            for key in ("urls", "pages", "all_urls", "discovered_urls"):
                val = sitemap_data.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            urls.append(item)
                        elif isinstance(item, dict) and item.get("url"):
                            urls.append(item["url"])
            # nested sitemaps listing
            for key in ("sitemaps", "sitemap_urls"):
                val = sitemap_data.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.endswith(".xml"):
                            pass  # discovery script should already expand
                        elif isinstance(item, dict):
                            for u in item.get("urls") or []:
                                if isinstance(u, str):
                                    urls.append(u)
        if isinstance(crawl_data, dict):
            for page in crawl_data.get("pages") or []:
                if isinstance(page, dict) and page.get("url"):
                    urls.append(page["url"])

        # unique preserve order
        seen = set()
        uniq = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                uniq.append(u)
        uniq = uniq[: self.settings.max_sitemap_probe]

        noindex = 0
        checked = 0
        samples = []
        import sys

        scripts = str(self.settings.claude_seo_root / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import url_safety  # type: ignore

        os.environ["CLAUDE_SEO_LOCAL_TARGETS"] = self.local_targets
        for i, u in enumerate(uniq):
            if i % 10 == 0:
                self._check_deadline()
            try:
                resp = url_safety.safe_requests_head(
                    u,
                    timeout=15,
                    headers={"User-Agent": "AuroraSEOSite/0.1 (+internal audit; read-only)"},
                    allow_redirects=True,
                )
                checked += 1
                xrobots = (resp.headers.get("X-Robots-Tag") or resp.headers.get("x-robots-tag") or "").lower()
                if "noindex" in xrobots:
                    noindex += 1
                    if len(samples) < 8:
                        samples.append({"url": u, "x_robots_tag": xrobots, "status": resp.status_code})
            except Exception:
                continue
        out = {
            "urls_listed": len(uniq),
            "checked": checked,
            "x_robots_noindex": noindex,
            "samples": samples,
        }
        (self.raw_dir / "sitemap-probe.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out
