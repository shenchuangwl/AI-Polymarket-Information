"""阶段 F 采集：只用 GitHub API 读取，固定到一个提交。不克隆、不安装、不运行任何第三方代码。

读取的内容：仓库元数据、文件树、README、许可证、依赖清单、CI 配置、最近的 CI 结论、近 90 天的提交、
贡献者、Issue 与 PR 的抽样，以及打分和恶意代码检查要用到的源码文件内容。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Callable, Mapping

from ..http import Cancelled, Http
from ..log import get_logger
from ..model import now_iso
from ..store import write_atomic

log = get_logger()
MANIFEST_NAMES = {"package.json", "requirements.txt", "requirements-dev.txt", "pyproject.toml", "setup.py",
                  "setup.cfg", "Pipfile", "Cargo.toml", "go.mod", "environment.yml"}
CONFIG_TEMPLATES = re.compile(r"(?:^|/)(?:\.env\.(?:example|sample|template)|env\.example|config\.example\.[a-z]+|"
                              r"example\.env|\.env\.dist)$", re.I)
CI_FILES = re.compile(r"^(?:\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|\.circleci/config\.yml|\.travis\.yml)$")
CODE_EXT = {".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".mjs", ".cjs", ".rs", ".go", ".sol", ".sh"}
VENDORED = re.compile(r"(?:^|/)(?:node_modules|dist|build|vendor|\.next|target|__pycache__|venv|\.venv|site-packages)/"
                      r"|\.min\.js$|\.d\.ts$")
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|e2e|integration)/|(?:^|/)test_[^/]+\.py$|[._-](?:test|spec)\.[a-z]+$",
                       re.I)
PATH_HINTS = ("strategy", "arb", "market", "maker", "order", "risk", "backtest", "clob", "socket", "ws", "position",
              "hedge", "pair", "trade", "bot", "exec", "main", "index", "app", "client", "fetch", "collect", "data",
              "config", "wallet", "install", "setup", "util")


def raw_path(out_dir: str | Path, name: str) -> Path:
    return Path(out_dir) / "github" / "raw" / (name.replace("/", "__").lower() + ".json")


def is_code(path: str) -> bool:
    return Path(path).suffix.lower() in CODE_EXT and not VENDORED.search(path)


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path))


class GitHub:
    def __init__(self, http: Http, token: str | None, base: str = "https://api.github.com",
                 sleep: Callable[[float], None] | None = None):
        self.http, self.base = http, base.rstrip("/")
        self.stop = http.stop                            # 中断时置位：正在等限速重置的线程马上醒来并放弃
        self.sleep = sleep if sleep is not None else http.wait
        self._local = threading.local()                  # 每个线程正在采集的那个仓库里，暂时失败的请求
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.calls = 0

    def begin(self) -> None:
        """开始采集一个仓库：清空这个线程的“暂时失败”清单。"""
        self._local.failed = []

    def failed(self) -> list[str]:
        return list(getattr(self._local, "failed", []))

    @staticmethod
    def _rate_limited(resp) -> bool:
        """403 有两种：真的禁止访问，或者触发了限速（次级限速也用 403）。后一种是暂时的。"""
        if resp.status_code == 429:
            return True
        if resp.status_code != 403:
            return False
        if resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Remaining") == "0":
            return True
        return bool(re.search(r"rate limit|abuse", resp.text or "", re.I))

    def get(self, path: str, params: dict | None = None):
        """返回 (状态码, JSON 或 None)。额度用完或触发限速时，按服务端给的时间等待后再试一次。

        限速造成的 403 统一报成 429；429 和 5xx 记进“暂时失败”清单，调用方据此把记录标为待重试。"""
        for attempt in range(2):
            if self.stop.is_set():                       # 已经收到中断：不再发新的请求
                raise Cancelled("已中断，不再请求")
            self.calls += 1
            resp = self.http.get(self.base + path, headers=self.headers, params=params)
            if self._rate_limited(resp) and attempt == 0:
                if resp.headers.get("X-RateLimit-Remaining") == "0":
                    reset = float(resp.headers.get("X-RateLimit-Reset") or 0)
                    wait = min(max(reset - time.time() + 2, 5), 3700)
                else:
                    try:
                        wait = min(max(float(resp.headers.get("Retry-After") or 60), 1), 3700)
                    except ValueError:
                        wait = 60.0
                log.warning("GitHub 限速，等待 %.0f 秒", wait)
                self.sleep(wait)
                continue
            break
        status = 429 if self._rate_limited(resp) else resp.status_code
        if status == 429 or status >= 500:
            if not hasattr(self._local, "failed"):
                self._local.failed = []
            self._local.failed.append(f"{path} HTTP {resp.status_code}")
        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = None
        return status, data

    def blob(self, full_name: str, sha: str) -> str | None:
        status, data = self.get(f"/repos/{full_name}/git/blobs/{sha}")
        if status != 200 or not data or data.get("encoding") != "base64":
            return None
        try:
            return base64.b64decode(data.get("content") or "").decode("utf-8", "replace")
        except ValueError:
            return None


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def collect_meta(gh: GitHub, candidate: Mapping) -> dict:
    name = candidate["full_name"]
    rec = {"requested": name, "full_name": name, "status": "error", "level": "meta",
           "category": candidate.get("category", "strategy"), "sources": list(candidate.get("sources") or []),
           "queries": list(candidate.get("queries") or []), "collected_at": now_iso(), "renamed_from": None}
    status, repo = gh.get(f"/repos/{name}")
    rec["http_status"] = status
    if status == 404:
        rec["status"] = "not_found"
        return rec
    if status in (403, 451):
        rec["status"] = "blocked"
        return rec
    if status != 200 or not isinstance(repo, dict):
        return rec
    full = repo.get("full_name") or name
    if full.lower() != name.lower():
        rec["renamed_from"] = name
    lic = repo.get("license") or {}
    rec.update({
        "full_name": full, "html_url": repo.get("html_url"), "description": repo.get("description") or "",
        "topics": repo.get("topics") or [], "stars": repo.get("stargazers_count", 0),
        "forks": repo.get("forks_count", 0), "open_issues": repo.get("open_issues_count", 0),
        "language": repo.get("language"), "license_spdx": lic.get("spdx_id"), "license_name": lic.get("name"),
        "archived": bool(repo.get("archived")), "is_fork": bool(repo.get("fork")),
        "created_at": repo.get("created_at"), "pushed_at": repo.get("pushed_at"),
        "default_branch": repo.get("default_branch"), "size_kb": repo.get("size", 0),
        "status": "archived" if repo.get("archived") else "ok",
    })
    return rec


def collect_basic(gh: GitHub, rec: dict, cfg: Mapping, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    full, branch = rec["full_name"], rec.get("default_branch") or "main"
    since = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    status, commit = gh.get(f"/repos/{full}/commits/{branch}")
    if status != 200 or not isinstance(commit, dict):
        rec["level"] = "meta"
        rec["collect_note"] = (f"取不到默认分支的提交（HTTP {status}）："
                               + ("空仓库" if status == 409 else "可能是空仓库或默认分支不存在"))
        return rec
    sha = commit["sha"]
    rec["commit_sha"] = sha
    rec["commit_date"] = ((commit.get("commit") or {}).get("committer") or {}).get("date")
    status, tree = gh.get(f"/repos/{full}/git/trees/{sha}", {"recursive": "1"})
    entries = [e for e in (tree or {}).get("tree") or [] if e.get("type") == "blob"] if status == 200 else []
    rec["tree"] = [{"path": e["path"], "size": e.get("size", 0), "sha": e["sha"]} for e in entries]
    rec["tree_truncated"] = bool((tree or {}).get("truncated")) if status == 200 else True
    by_path = {e["path"]: e for e in rec["tree"]}
    max_bytes = int((cfg.get("github") or {}).get("max_file_bytes", 200000))

    def read(path: str) -> str | None:
        e = by_path.get(path)
        if e is None or e["size"] > max_bytes:
            return None
        return gh.blob(full, e["sha"])

    readme_path = next((p for p in sorted(by_path, key=len) if re.fullmatch(r"readme(?:\.[a-z]+)?", p, re.I)), None)
    rec["readme_path"] = readme_path
    rec["readme"] = (read(readme_path) or "") if readme_path else ""
    license_path = next((p for p in sorted(by_path, key=len)
                         if re.fullmatch(r"(?:licen[sc]e|copying)(?:\.[a-z]+)?", p, re.I)), None)
    rec["license_path"] = license_path
    rec["license_text"] = (read(license_path) or "")[:3000] if license_path else ""
    manifests = [p for p in by_path if p.rsplit("/", 1)[-1] in MANIFEST_NAMES and p.count("/") <= 2
                 and not VENDORED.search(p)]
    rec["manifests"] = {p: read(p) or "" for p in sorted(manifests, key=lambda p: (p.count("/"), p))[:8]}
    templates = [p for p in by_path if CONFIG_TEMPLATES.search(p) and not VENDORED.search(p)]
    rec["config_templates"] = {p: read(p) or "" for p in sorted(templates)[:3]}
    ci = [p for p in by_path if CI_FILES.match(p)]
    rec["ci_files"] = {p: read(p) or "" for p in sorted(ci)[:5]}
    status, runs = gh.get(f"/repos/{full}/actions/runs", {"per_page": "10"})
    rec["ci_runs"] = [{"name": r.get("name"), "conclusion": r.get("conclusion"), "status": r.get("status"),
                       "created_at": r.get("created_at"), "head_sha": r.get("head_sha"),
                       "html_url": r.get("html_url")}
                      for r in (runs or {}).get("workflow_runs") or []] if status == 200 else []
    status, commits = gh.get(f"/repos/{full}/commits", {"since": since, "per_page": "100"})
    rec["commits_90d"] = len(commits) if status == 200 and isinstance(commits, list) else 0
    status, contributors = gh.get(f"/repos/{full}/contributors", {"per_page": "100", "anon": "1"})
    rec["contributors"] = len(contributors) if status == 200 and isinstance(contributors, list) else 0
    rec["issues"] = _issue_stats(gh, full, now)
    status, pulls = gh.get(f"/repos/{full}/pulls", {"state": "closed", "sort": "updated", "direction": "desc",
                                                    "per_page": "50"})
    cutoff = now - timedelta(days=90)
    rec["prs_merged_90d"] = sum(1 for p in pulls if (_parse(p.get("merged_at")) or cutoff) > cutoff) \
        if status == 200 and isinstance(pulls, list) else 0
    rec["level"] = "basic"
    return rec


def _issue_stats(gh: GitHub, full: str, now: datetime) -> dict:
    status, items = gh.get(f"/repos/{full}/issues", {"state": "all", "per_page": "50", "sort": "created",
                                                     "direction": "desc"})
    stats = {"sampled": 0, "responded": 0, "median_first_response_hours": None, "opened_90d": 0, "closed_90d": 0,
             "unanswered_over_7d": 0}
    if status != 200 or not isinstance(items, list):
        return stats
    issues = [i for i in items if "pull_request" not in i]
    cutoff = now - timedelta(days=90)
    stats["sampled"] = len(issues)
    stats["opened_90d"] = sum(1 for i in issues if (_parse(i.get("created_at")) or cutoff) > cutoff)
    stats["closed_90d"] = sum(1 for i in issues if i.get("closed_at") and (_parse(i["closed_at"]) or cutoff) > cutoff)
    hours: list[float] = []
    for issue in [i for i in issues if i.get("comments", 0) > 0][:5]:
        st, comments = gh.get(f"/repos/{full}/issues/{issue['number']}/comments", {"per_page": "1"})
        created = _parse(issue.get("created_at"))
        if st == 200 and comments and created:
            first = _parse(comments[0].get("created_at"))
            if first:
                hours.append(max((first - created).total_seconds() / 3600, 0.0))
    stats["responded"] = len(hours)
    stats["median_first_response_hours"] = round(median(hours), 1) if hours else None
    stats["unanswered_over_7d"] = sum(1 for i in issues if i.get("comments", 0) == 0 and i.get("state") == "open"
                                      and (_parse(i.get("created_at")) or now) < now - timedelta(days=7))
    return stats


def pick_source_files(rec: Mapping, limit: int, max_bytes: int) -> list[str]:
    """挑要读的源码文件：先是安装钩子指向的脚本，再按路径关键词排序的业务代码，另加几个测试文件。"""
    tree = [e for e in rec.get("tree") or [] if is_code(e["path"]) and 0 < e["size"] <= max_bytes]
    hooked: list[str] = []
    for text in (rec.get("manifests") or {}).values():
        try:
            data = json.loads(text) if text.lstrip().startswith("{") else {}
            scripts = (data.get("scripts") or {}) if isinstance(data, dict) else {}
        except ValueError:
            scripts = {}
        for key in ("preinstall", "install", "postinstall", "prepare"):
            for m in re.finditer(r"[\w./-]+\.(?:mjs|cjs|mts|cts|tsx|js|ts|sh|py)\b",
                             str(scripts.get(key, "") if isinstance(scripts, dict) else "")):
                hooked.append(m.group(0).lstrip("./"))
    paths = {e["path"] for e in tree}
    picked = [p for p in dict.fromkeys(hooked) if p in paths]

    def rank(e: dict) -> tuple:
        path = e["path"].lower()
        base = path.rsplit("/", 1)[-1]
        score = sum(3 for k in PATH_HINTS if k in base) + sum(1 for k in PATH_HINTS if k in path)
        score += 2 if path.startswith(("src/", "lib/", "app/", "bot/", "core/")) else 0
        return (-score, path.count("/"), -min(e["size"], 60000), path)

    code = sorted((e for e in tree if not is_test(e["path"])), key=rank)
    tests = sorted((e for e in tree if is_test(e["path"])), key=rank)
    n_tests = min(4, len(tests), max(limit // 6, 1))
    for e in code:
        if len(picked) >= limit - n_tests:
            break
        if e["path"] not in picked:
            picked.append(e["path"])
    picked += [e["path"] for e in tests[:n_tests] if e["path"] not in picked]
    return picked[:limit]


def collect_sources(gh: GitHub, rec: dict, cfg: Mapping) -> dict:
    gcfg = cfg.get("github") or {}
    limit, max_bytes = int(gcfg.get("max_source_files", 24)), int(gcfg.get("max_file_bytes", 200000))
    by_path = {e["path"]: e for e in rec.get("tree") or []}
    files: dict[str, str] = {}
    for path in pick_source_files(rec, limit, max_bytes):
        text = gh.blob(rec["full_name"], by_path[path]["sha"])
        if text is not None:
            files[path] = text
    rec["source_files"] = files
    rec["level"] = "deep"
    return rec


def gate_by_meta(rec: Mapping, cfg: Mapping, now: datetime | None = None) -> list[str]:
    """只看元数据就能确定的硬性门槛（已归档、没有许可证、太久没更新）。命中的仓库不再读详细内容。"""
    now = now or datetime.now(timezone.utc)
    reasons = []
    if rec.get("archived"):
        reasons.append("已归档")
    if not rec.get("license_spdx"):
        reasons.append("没有许可证")
    pushed = _parse(rec.get("pushed_at"))
    stale = int((cfg.get("github") or {}).get("stale_days_gate", 365))
    if pushed and (now - pushed).days > stale:
        reasons.append(f"主分支超过 {stale} 天没有更新")
    return reasons


def load_record(out_dir: str | Path, name: str) -> dict | None:
    p = raw_path(out_dir, name)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def save_record(out_dir: str | Path, rec: Mapping) -> None:
    write_atomic(raw_path(out_dir, rec["requested"]), json.dumps(rec, ensure_ascii=False, indent=1))


def load_all(out_dir: str | Path) -> list[dict]:
    d = Path(out_dir) / "github" / "raw"
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))] if d.is_dir() else []


def _collect_one(gh: GitHub, cand: Mapping, out_dir: str | Path, cfg: Mapping, refresh: bool,
                 now: datetime | None) -> tuple[dict, bool]:
    rec = None if refresh else load_record(out_dir, cand["full_name"])
    if rec is None or rec.get("status") == "error":
        gh.begin()
        rec = collect_meta(gh, cand)
        is_seed = "seed" in rec["sources"]
        if rec["status"] in ("ok", "archived") and (is_seed or not gate_by_meta(rec, cfg, now)):
            collect_basic(gh, rec, cfg, now)
        failed = gh.failed()
        if failed:          # 限速或服务端错误造成的缺口不是这个仓库的真实情况：标成 error，下次执行会重新采集
            rec["status"] = "error"
            rec["collect_note"] = "这些请求暂时失败，下次执行会重新采集：" + "；".join(failed[:5])
        save_record(out_dir, rec)
        return rec, True
    # 已有记录：以最新的候选信息为准（来源、类别可能变了）
    rec["sources"] = sorted(set(rec.get("sources") or []) | set(cand.get("sources") or []))
    rec["category"] = cand.get("category", rec.get("category", "strategy"))
    return rec, False


def collect_all(gh: GitHub, candidates: list[Mapping], out_dir: str | Path, cfg: Mapping, *, refresh: bool = False,
                progress: Callable[[str], None] | None = None, now: datetime | None = None,
                timeframe: str = "all") -> list[dict]:
    """先读全部候选的元数据和完整记录，再给初评靠前的仓库和种子读源码文件。用少量线程并行（只读请求）。"""
    from concurrent.futures import ThreadPoolExecutor

    from .evaluate import select_key, stage_f               # 预排序要用初评分数
    gcfg = cfg.get("github") or {}
    say = progress or (lambda _msg: None)
    todo = list(candidates[: int(gcfg.get("max_repos", 400))])
    workers = max(1, int(gcfg.get("workers", 4)))
    records: list[dict] = []
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        results = pool.map(lambda c: _collect_one(gh, c, out_dir, cfg, refresh, now), todo)
        for i, (rec, fresh) in enumerate(results, 1):
            if fresh:
                say(f"[{i}/{len(todo)}] {rec['requested']} → {rec['status']}（{rec['level']}）")
            records.append(rec)
        reqs = _requirements(cfg)
        usable = [r for r in records if r.get("level") in ("basic", "deep") and r["status"] == "ok"]
        f_all = {r["requested"]: stage_f(r, reqs, cfg, now) for r in usable}
        sel = select_key(usable, f_all, cfg, timeframe, scale=2)   # 重点项目的候选多取一倍，保证深评时都有源码
        wanted = sel["ranked"][: int(gcfg.get("deep_top", 30))] + sel["strategy"] + sel["data"]
        wanted += [r["requested"] for r in usable if "seed" in r["sources"] and not f_all[r["requested"]]["eliminated"]]
        by_name = {r["requested"]: r for r in usable}
        targets = [by_name[n] for n in dict.fromkeys(wanted) if by_name[n].get("level") != "deep"]

        def deepen(rec: dict) -> dict:
            gh.begin()
            collect_sources(gh, rec, cfg)
            failed = gh.failed()
            if failed:                                    # 源码没读全：不算读过，下次执行再读
                rec["level"] = "basic"
                rec["collect_note"] = "读源码时这些请求暂时失败，下次执行会重读：" + "；".join(failed[:5])
            save_record(out_dir, rec)
            return rec
        for i, rec in enumerate(pool.map(deepen, targets), 1):
            say(f"[源码 {i}/{len(targets)}] {rec['full_name']}：{len(rec['source_files'])} 个文件")
    except BaseException:                                  # 中断（Ctrl-C）或出错：叫醒正在等待的线程，取消还没开始的，不等它们
        gh.stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    return records


def _requirements(cfg: Mapping) -> dict:
    from ..config import load_named
    return load_named(cfg, "requirements", "requirements.toml")
