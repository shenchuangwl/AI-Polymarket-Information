"""关键词检索与链接检查。

- 有 X_BEARER_TOKEN：调用官方“最近 7 天搜索”，执行前估算费用，超过上限就拒绝。
- 没有令牌：不抓取网页。改为读取用户整理的链接清单，逐条走官方嵌入接口，再按关键词过滤。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping

from ..http import Http, NetworkError
from ..model import Document, now_iso
from .oembed import fetch_oembed
from .urls import parse_x_url

VERIFY_FIELDS = ["url", "canonical_url", "post_id", "status", "http_status", "author", "published_at",
                 "completeness", "note", "checked_at"]
SEARCH_FIELDS = ["query", "url", "post_id", "status", "author", "published_at", "matched", "matched_terms",
                 "excerpt", "completeness", "source", "checked_at"]


class CostLimitError(Exception):
    pass


def keywords_for(cfg: Mapping, timeframe: str) -> list[str]:
    table = (cfg.get("x") or {}).get("keywords") or {}
    if timeframe == "all":
        out: list[str] = []
        for tf in sorted(table, key=lambda k: (len(k), k)):
            out += table[tf]
        return out
    if timeframe not in table:
        raise ValueError(f"不认识的周期 {timeframe!r}，可用：{', '.join(sorted(table))}、all")
    return list(table[timeframe])


def read_links(path: str | Path) -> list[str]:
    """链接清单：每行一个地址；空行和 # 开头的行忽略；一行里有多余文字时取第一个地址。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.search(r"https?://[^\s<>\"'“”‘’（）()\[\]【】《》]+", line)   # Markdown 链接、尖括号、引号里的地址都能取出来
        url = (m.group(0) if m else line.split()[0]).rstrip(",;.!?:，；。！？：、")
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def match_query(query: str, text: str, variants: Mapping[str, str] | None = None) -> tuple[bool, list[str]]:
    """关键词里的每个词都要在文字里出现（按配置的可接受写法）才算命中。返回 (是否命中, 命中的写法)。"""
    variants = variants or {}
    hits: list[str] = []
    for term in query.lower().split():
        rx = variants.get(term) or re.escape(term)
        m = re.search(rx, text, re.I)
        if not m:
            return False, hits
        hits.append(f"{term}→{m.group(0).strip()}")
    return True, hits


def estimate_cost(n_queries: int, max_results: int, cost_per_post: float) -> float:
    return round(n_queries * max_results * cost_per_post, 4)


def check_cost(n_queries: int, max_results: int, cost_per_post: float, limit: float) -> float:
    cost = estimate_cost(n_queries, max_results, cost_per_post)
    if cost > limit + 1e-9:
        raise CostLimitError(f"预计费用 {cost:.3f} 美元，超过上限 {limit:.3f} 美元（{n_queries} 个关键词 × "
                             f"每个最多 {max_results} 条 × 每条 {cost_per_post} 美元）。"
                             "请减少关键词、调小 --max-results，或调大 --max-cost-usd")
    return cost


@dataclass
class LinkCheck:
    url: str
    canonical_url: str = ""
    post_id: str = ""
    status: str = ""
    http_status: str = ""
    author: str = ""
    published_at: str = ""
    completeness: str = ""
    note: str = ""
    checked_at: str = ""
    doc: Document | None = field(default=None, repr=False, compare=False)
    unreachable: bool = field(default=False, repr=False, compare=False)     # 连不上接口（不写进结果表）


def check_link(http: Http, url: str, endpoint: str) -> LinkCheck:
    xurl = parse_x_url(url)
    if xurl.kind == "invalid":
        return LinkCheck(url, status="not_a_post", note=xurl.reason, checked_at=now_iso())
    try:
        doc = fetch_oembed(http, xurl, endpoint)
    except NetworkError as exc:                            # 一条连不上不能让整批作废：记成 error，继续下一条
        return LinkCheck(url, canonical_url=xurl.canonical or "", post_id=xurl.post_id or "", status="error",
                         note=f"连不上嵌入接口：{exc}", checked_at=now_iso(), unreachable=True)
    return LinkCheck(url, canonical_url=doc.url or "", post_id=xurl.post_id or "", status=doc.status,
                     http_status=str(doc.extra.get("http_status", "")), author=doc.author_handle or "",
                     published_at=doc.published_at or "", completeness=doc.completeness if doc.status == "ok" else "",
                     note="；".join(doc.warnings + doc.flags), checked_at=now_iso(), doc=doc)


def verify_links(http: Http, urls: Iterable[str], endpoint: str, *,
                 on_result: Callable[[LinkCheck], None] | None = None,
                 out: list[LinkCheck] | None = None) -> list[LinkCheck]:
    """逐条检查。on_result 每查完一条调用一次；out 是调用方给的列表，中途出错或中断时里面留着已查完的。"""
    seen: dict[str, LinkCheck] = {}
    out = [] if out is None else out
    for url in urls:
        key = parse_x_url(url).canonical or url
        if key in seen:                                   # 同一条帖子的不同写法只检查一次
            prev = seen[key]
            out.append(LinkCheck(**{**{k: v for k, v in asdict(prev).items() if k != "doc"}, "url": url,
                                    "note": "与前面的链接是同一条帖子"}, doc=prev.doc))
            continue
        res = check_link(http, url, endpoint)
        seen[key] = res
        out.append(res)
        if on_result is not None:
            on_result(res)
    return out


def to_csv(rows: list[dict], fields: list[str]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def checks_csv(checks: list[LinkCheck]) -> str:
    return to_csv([{k: v for k, v in asdict(c).items() if k != "doc"} for c in checks], VERIFY_FIELDS)


def search_links(http: Http, urls: list[str], queries: list[str], endpoint: str,
                 variants: Mapping[str, str] | None = None) -> tuple[list[dict], list[LinkCheck]]:
    """没有令牌时的检索：链接清单 → 嵌入接口 → 关键词过滤。返回 (逐条结果, 链接检查结果)。"""
    checks = verify_links(http, urls, endpoint)
    rows: list[dict] = []
    seen: set[str] = set()
    for c in checks:
        key = c.canonical_url or c.url
        if key in seen:                                   # 同一条帖子的另一种写法：结果表里只记一次
            continue
        seen.add(key)
        text = c.doc.plain_text() if (c.doc is not None and c.status == "ok") else ""
        any_hit = False
        for q in queries:
            ok, hits = match_query(q, text, variants) if text else (False, [])
            if ok:
                any_hit = True
                rows.append({"query": q, "url": c.canonical_url or c.url, "post_id": c.post_id, "status": c.status,
                             "author": c.author, "published_at": c.published_at, "matched": "yes",
                             "matched_terms": " ".join(hits), "excerpt": _excerpt(text),
                             "completeness": c.completeness, "source": "links+oembed", "checked_at": c.checked_at})
        if not any_hit:
            rows.append({"query": "", "url": c.canonical_url or c.url, "post_id": c.post_id, "status": c.status,
                         "author": c.author, "published_at": c.published_at, "matched": "no", "matched_terms": "",
                         "excerpt": _excerpt(text), "completeness": c.completeness, "source": "links+oembed",
                         "checked_at": c.checked_at})
    return rows, checks


def _excerpt(text: str, limit: int = 140) -> str:
    """只留简短摘录，不转载全文。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def search_api(http: Http, token: str, queries: list[str], *, max_results: int, base: str,
               variants: Mapping[str, str] | None = None, rows: list[dict] | None = None) -> list[dict]:
    """官方 API 检索（计费）。rows 是调用方给的列表：某个关键词失败时，前面已经取回的结果还在里面。"""
    from .official_api import XApiError, search_recent
    rows = [] if rows is None else rows
    for q in queries:
        try:
            posts = search_recent(http, token, q, max_results, base)
        except XApiError as exc:
            raise XApiError(f"关键词 {q!r} 检索失败：{exc}", exc.status) from exc
        for post in posts:
            ok, hits = match_query(q, post["text"], variants)
            rows.append({"query": q, "url": post["url"], "post_id": post["post_id"], "status": "ok",
                         "author": post["author"] or "", "published_at": post["created_at"] or "",
                         "matched": "yes" if ok else "no", "matched_terms": " ".join(hits),
                         "excerpt": _excerpt(post["text"]), "completeness": "partial", "source": "x_api_recent",
                         "checked_at": now_iso()})
    return rows
