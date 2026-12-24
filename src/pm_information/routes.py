"""策略路线归类：按 routes.toml 的规则把内容归到路线 A / B / C，并给出命中的依据。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .model import Document


@dataclass
class RouteHit:
    route: str
    name: str
    score: float
    basis: list[dict] = field(default_factory=list)       # [{label, weight, snippet}]


def _snippet(text: str, start: int, end: int, width: int = 40) -> str:
    a, b = max(0, start - width), min(len(text), end + width)
    return ("…" if a > 0 else "") + " ".join(text[a:b].split()) + ("…" if b < len(text) else "")


def score_text(text: str, rules: Mapping) -> list[RouteHit]:
    """每条规则命中一次计一次权重（同一条规则多次命中不重复计分）。按得分从高到低返回全部路线。"""
    hits: list[RouteHit] = []
    for route in rules.get("route") or []:
        hit = RouteHit(route["id"], route.get("name", ""), 0.0)
        for term in route.get("terms") or []:
            m = re.search(term["pattern"], text, re.I)
            if m:
                weight = float(term.get("weight", 1.0))
                hit.score += weight
                hit.basis.append({"label": term.get("label") or term["pattern"], "weight": weight,
                                  "snippet": _snippet(text, m.start(), m.end())})
        hit.score = round(hit.score, 2)
        hits.append(hit)
    return sorted(hits, key=lambda h: (-h.score, h.route))


def classify_text(text: str, rules: Mapping) -> dict:
    settings = rules.get("settings") or {}
    min_score = float(settings.get("min_score", 2.0))
    fallback = settings.get("fallback_id", "X")
    hits = score_text(text, rules)
    strategy = [h for h in hits if h.route != fallback and h.score >= min_score]
    other = next((h for h in hits if h.route == fallback), None)
    if strategy:
        return {"primary": strategy[0].route, "routes": [h.route for h in strategy], "hits": strategy,
                "all": hits}
    reason = other if other is not None and other.score > 0 else RouteHit(
        fallback, settings.get("fallback_name", "其他（不属于路线 A/B/C）"), 0.0,
        [{"label": "没有命中任何路线规则", "weight": 0.0, "snippet": ""}])
    return {"primary": fallback, "routes": [fallback], "hits": [reason], "all": hits}


def classify_docs(docs: Iterable[Document], rules: Mapping) -> list[dict]:
    rows = []
    for doc in docs:
        result = classify_text(doc.plain_text(), rules)
        rows.append({"doc_id": doc.doc_id, "title": doc.title or doc.plain_text()[:40].replace("\n", " "),
                     "url": doc.url or "", "author": doc.author_handle or doc.author_name or "",
                     "primary": result["primary"], "routes": result["routes"],
                     "scores": {h.route: h.score for h in result["all"]},
                     "basis": [{"route": h.route, **b} for h in result["hits"] for b in h.basis]})
    return rows


def to_markdown(rows: list[dict], rules: Mapping) -> str:
    names = {r["id"]: r.get("name", "") for r in rules.get("route") or []}
    out = ["# 策略路线归类", "", "| 文档 | 来源 | 主路线 | 全部路线 | 各路线得分 |", "|---|---|---|---|---|"]
    for r in rows:
        scores = "，".join(f"{k}={v}" for k, v in sorted(r["scores"].items()))
        out.append(f"| {r['title'][:50]} | {r['url'] or r['doc_id']} | {r['primary']} {names.get(r['primary'], '')} | "
                   f"{'、'.join(r['routes'])} | {scores} |")
    out += ["", "## 归类依据", ""]
    for r in rows:
        out.append(f"### {r['title'][:60]}（{r['doc_id']}）")
        for b in r["basis"]:
            out.append(f"- 路线 {b['route']}：{b['label']}（权重 {b['weight']}）— “{b['snippet']}”")
        out.append("")
    return "\n".join(out).rstrip() + "\n"
