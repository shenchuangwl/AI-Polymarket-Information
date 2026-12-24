"""阶段 F 检索：两组查询（策略类、数据获取类）+ 种子清单 + 用户给的候选池，合并去重。"""

from __future__ import annotations

import csv
import re
import time
from pathlib import Path
from typing import Callable, Mapping

from ..http import Http

_REPO = re.compile(r"(?:https?://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")
SEARCH_GAP = 2.2                                           # 搜索接口另有每分钟限额


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status
        self.partial: dict | None = None                  # 检索中途失败时，前面已经得到的结果


def repo_name(text: str) -> str | None:
    m = _REPO.match((text or "").strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def timeframes(cfg: Mapping, timeframe: str) -> list[str]:
    known = sorted((cfg.get("timeframes") or {}).keys(), key=lambda k: (len(k), k))
    if timeframe == "all":
        return known
    if timeframe not in known:
        raise ValueError(f"不认识的周期 {timeframe!r}，可用：{', '.join(known)}、all")
    return [timeframe]


def build_queries(cfg: Mapping, timeframe: str = "all") -> dict[str, list[str]]:
    """{类别: [检索词]}。策略类的模板里 {tf} 换成所选周期的各种写法。"""
    q = (cfg.get("github") or {}).get("queries") or {}
    tf_terms = q.get("tf_terms") or {}
    strategy: list[str] = []
    for tf in timeframes(cfg, timeframe):
        for term in tf_terms.get(tf) or [tf]:
            for template in (q.get("strategy") or {}).get("templates") or []:
                strategy.append(template.replace("{tf}", term))
    strategy += (q.get("strategy") or {}).get("all") or []
    data = list((q.get("data") or {}).get("all") or [])
    dedup = lambda xs: list(dict.fromkeys(xs))            # noqa: E731
    return {"strategy": dedup(strategy), "data": dedup(data)}


def load_seed_file(path: str | Path) -> list[str]:
    """候选池文件：CSV（取 full_name / repo / url / html_url 列）或每行一个仓库的文本。"""
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    names: list[str] = []
    if p.suffix.lower() == ".csv":
        for row in csv.DictReader(text.splitlines()):
            for col in ("full_name", "repo_name", "repo", "repository", "html_url", "github_url", "url", "name"):
                name = repo_name(row.get(col) or "")
                if name:
                    names.append(name)
                    break
    else:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                name = repo_name(line.split()[0])
                if name:
                    names.append(name)
    return list(dict.fromkeys(names))


def search_repositories(http: Http, token: str | None, query: str, per_page: int, base: str) -> list[dict]:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    q = query if (query.startswith("topic:") or " in:" in query) else f"{query} in:name,description,readme"
    resp = http.get(f"{base}/search/repositories", headers=headers,
                    params={"q": q, "per_page": str(max(1, min(per_page, 100)))})
    if resp.status_code == 422:
        return []
    if resp.status_code != 200:
        raise GitHubError(f"GitHub 搜索失败：HTTP {resp.status_code}", resp.status_code)
    return [{"full_name": i["full_name"], "stars": i.get("stargazers_count", 0), "archived": i.get("archived", False),
             "pushed_at": i.get("pushed_at"), "description": i.get("description") or ""}
            for i in resp.json().get("items") or []]


def merge_candidates(search_hits: dict[str, list[tuple[str, dict]]], cfg: Mapping,
                     seed_files: list[str] | None = None) -> list[dict]:
    """合并去重（不区分大小写）。每个候选记下来源和类别；类别以种子清单为准，其次看是哪组查询找到的。"""
    out: dict[str, dict] = {}

    def add(name: str, source: str, category: str, extra: dict | None = None) -> None:
        key = name.lower()
        item = out.setdefault(key, {"full_name": name, "sources": [], "categories": [], "queries": [],
                                    "stars_hint": 0})
        if source not in item["sources"]:
            item["sources"].append(source)
        if category and category not in item["categories"]:
            item["categories"].append(category)
        if extra:
            if extra.get("query") and extra["query"] not in item["queries"]:
                item["queries"].append(extra["query"])
            item["stars_hint"] = max(item["stars_hint"], extra.get("stars", 0))

    seeds = (cfg.get("github") or {}).get("seeds") or {}
    for category in ("data", "strategy"):                  # 数据类种子先登记：两边都有时以数据类为主
        for name in seeds.get(category) or []:
            add(name, "seed", category)
    for path in seed_files or []:
        for name in load_seed_file(path):
            add(name, f"file:{Path(path).name}", "")
    for category, hits in search_hits.items():
        for query, hit in hits:
            add(hit["full_name"], "search", category, {"query": query, "stars": hit.get("stars", 0)})
    for item in out.values():
        if not item["categories"]:
            item["categories"] = ["strategy"]
        item["category"] = "data" if item["categories"][0] == "data" else "strategy"
    order = {"seed": 0}
    return sorted(out.values(), key=lambda c: (min(order.get(s, 1 if s.startswith("file:") else 2)
                                                   for s in c["sources"]), -c["stars_hint"], c["full_name"].lower()))


def run_search(http: Http, token: str | None, cfg: Mapping, timeframe: str = "all",
               seed_files: list[str] | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
    gh = cfg.get("github") or {}
    base, per_query = gh.get("api_base", "https://api.github.com"), int(gh.get("per_query", 30))
    queries = build_queries(cfg, timeframe)
    hits: dict[str, list[tuple[str, dict]]] = {"strategy": [], "data": []}
    log: list[dict] = []
    first = True
    for category, qs in queries.items():
        for q in qs:
            if not first:
                sleep(SEARCH_GAP)
            first = False
            try:
                found = search_repositories(http, token, q, per_query, base)
            except GitHubError as exc:                     # 第 N 个检索词失败（多半是限速）：把前面得到的带给调用方
                exc.partial = {"timeframe": timeframe, "queries": log, "partial": True, "failed_query": q,
                               "candidates": merge_candidates(hits, cfg, seed_files)}
                raise
            log.append({"category": category, "query": q, "results": len(found)})
            hits[category] += [(q, h) for h in found]
    candidates = merge_candidates(hits, cfg, seed_files)
    return {"timeframe": timeframe, "queries": log, "candidates": candidates}
