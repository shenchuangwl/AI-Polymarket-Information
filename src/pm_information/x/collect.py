"""x collect：经本机会话后端采集帖子，整理成一份要点清单。

内容处理的流程迁移自 x-hotspots-daily：逐个检索词搜索 → 逐个账号读最近帖子 → 统一格式、按帖子编号去重（留互动分高的）
→ 去掉转推、时间窗以外的、噪声 → 按正则归类 → 按互动加权分排序并兼顾作者多样性 → 取前 N 条。
与它不同的地方：没有命中任何类别的帖子归“其他”排在后面，不丢弃；清单里只放摘录和链接，不放全文。
没有迁移：长图渲染、二维码校验、飞书发送。定时由系统的 cron 负责，这里不内置调度器。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Mapping

from .. import config as config_mod
from .cli_backend import METRIC_KEYS, clean_handle, clean_query
from .search import _excerpt, keywords_for, match_query, unique_items

OTHER = "其他"
EXCERPT_CHARS = 140                                        # 清单里的摘录连省略号在内不超过这么多字符


@dataclass
class Settings:
    queries: list[str]                                     # 发给 X 的检索词
    accounts: list[str]                                    # 另外要读最近帖子的公开账号
    hours_window: int
    search_limit: int
    account_posts_limit: int
    item_count_max: int
    categories: list[tuple[str, re.Pattern]]
    noise_handles: set[str]
    noise_rx: re.Pattern | None


def _compile(pattern: object, where: str) -> re.Pattern:
    if not isinstance(pattern, str) or not pattern:
        raise config_mod.ConfigError(f"{where} 要写一个正则（字符串）")
    try:
        return re.compile(pattern, re.I)
    except re.error as exc:
        raise config_mod.ConfigError(f"{where} 的正则写错了：{exc}") from exc


def settings(cfg: Mapping, timeframe: str, queries: Iterable[str] | None = None,
             accounts: Iterable[str] | None = None) -> Settings:
    """读 [x.collect]。queries、accounts 是命令行给的，优先于配置；检索词都没有时用所选周期的 x.keywords。"""
    c = config_mod.get(cfg, "x.collect", {}) or {}
    wanted = list(queries or []) or list(c.get("queries") or [])
    if not wanted:
        try:
            wanted = keywords_for(cfg, timeframe)
        except ValueError as exc:
            raise config_mod.ConfigError(str(exc)) from exc
    cats: list[tuple[str, re.Pattern]] = []
    for i, cat in enumerate(c.get("categories") or [], 1):
        if not isinstance(cat, Mapping) or not cat.get("name") or "pattern" not in cat:
            raise config_mod.ConfigError(f"x.collect.categories 第 {i} 项要有 name 和 pattern 两个键")
        cats.append((str(cat["name"]), _compile(cat["pattern"], f"x.collect.categories 第 {i} 项（{cat['name']}）")))
    noise = c.get("noise_pattern")
    handles: dict[str, str] = {}                           # 账号名不分大小写：同一个账号只留第一次的写法
    for user in list(accounts or []) or list(c.get("accounts") or []):
        handles.setdefault(clean_handle(user).lower(), clean_handle(user))
    return Settings(
        queries=[clean_query(q) for q in dict.fromkeys(wanted)],
        accounts=list(handles.values()),
        hours_window=max(1, int(c.get("hours_window", 48))),
        search_limit=max(1, min(int(c.get("search_limit", 20)), 100)),
        account_posts_limit=max(1, min(int(c.get("account_posts_limit", 10)), 100)),
        item_count_max=max(1, int(c.get("item_count_max", 15))),
        categories=cats,
        noise_handles={str(h).lstrip("@").lower() for h in c.get("noise_handles") or []},
        noise_rx=_compile(noise, "x.collect.noise_pattern") if noise else None)


def categorize(text: str, st: Settings) -> str:
    """按顺序匹配，命中第一个就归入；都不命中归“其他”。"""
    for name, rx in st.categories:
        if rx.search(text or ""):
            return name
    return OTHER


def _when(published_at: str | None) -> datetime | None:
    try:
        return datetime.strptime(published_at or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def build_digest(items: list, st: Settings, now: datetime, fallback_ids: Iterable[str] = (),
                 variants: Mapping[str, str] | None = None) -> tuple[list[dict], dict[str, int], list]:
    """整理成要点清单。返回（清单条目，各步计数，入选的帖子）。

    fallback_ids 是“站内搜索不可用时从后备账号时间线读来的帖子”：它们顶替的是搜索结果，所以要命中某个检索词才留下。
    这里的“命中”是把检索词按空格拆开、每个词都要出现，不理解 X 的搜索运算符（OR、引号、-词、min_faves: 等）。
    使用者点名要读的账号（--account、[x.collect] accounts）不在 fallback_ids 里，不过滤。
    """
    counts = {"fetched": len(items), "unique": 0, "fallback_not_matched": 0, "outside_window": 0, "no_time": 0,
              "noise": 0, "candidates": 0, "other": 0, "selected": 0}
    fallback = set(fallback_ids)
    cutoff = now - timedelta(hours=st.hours_window)
    cands: list[tuple[object, str, float]] = []            # (帖子, 类别, 互动分)
    unique = unique_items(items, best_score=True)
    counts["unique"] = len(unique)
    for item in unique:
        doc = item.doc
        text = doc.plain_text()
        if doc.doc_id in fallback and not any(match_query(q, text, variants)[0] for q in st.queries):
            counts["fallback_not_matched"] += 1
            continue
        when = _when(doc.published_at)
        if when is None:
            counts["no_time"] += 1
            continue
        if when < cutoff:
            counts["outside_window"] += 1
            continue
        if (doc.author_handle or "").lower() in st.noise_handles or (st.noise_rx and st.noise_rx.search(text)):
            counts["noise"] += 1
            continue
        cands.append((item, categorize(text, st), item.score()))
    cands.sort(key=lambda c: (c[1] == OTHER, -c[2], c[0].doc.doc_id))     # “其他”排在后面；同一组里分数高的在前
    counts["candidates"] = len(cands)
    counts["other"] = sum(1 for c in cands if c[1] == OTHER)
    picked: list[tuple[object, str, float]] = []
    seen_authors: set[str] = set()
    for cand in cands:                                     # 第一轮：每个作者只取一条
        if len(picked) >= st.item_count_max:
            break
        author = (cand[0].doc.author_handle or cand[0].doc.doc_id).lower()
        if author not in seen_authors:
            seen_authors.add(author)
            picked.append(cand)
    chosen = {id(c[0]) for c in picked}
    for cand in cands:                                     # 第二轮：按分数补足
        if len(picked) >= st.item_count_max:
            break
        if id(cand[0]) not in chosen:
            chosen.add(id(cand[0]))
            picked.append(cand)
    picked.sort(key=lambda c: (c[1] == OTHER, -c[2], c[0].doc.doc_id))
    counts["selected"] = len(picked)
    entries = []
    for rank, (item, category, score) in enumerate(picked, 1):
        doc = item.doc
        entries.append({"rank": rank, "category": category, "author": doc.author_handle or "",
                        "published_at": doc.published_at or "", "url": doc.url or "", "post_id": doc.doc_id,
                        "metrics": {k: item.metrics.get(k) for k in METRIC_KEYS}, "score": round(score, 1),
                        "excerpt": _excerpt(doc.plain_text(), EXCERPT_CHARS - 1)})   # 只放摘录，不放全文
    return entries, counts, [c[0] for c in picked]


_MD_SPECIAL = re.compile(r"([\\|\[\]!<>`])")


def _cell(text: object) -> str:
    """表格单元格里的第三方文字：压成一行，并转义会破坏表格或被渲染成链接、图片、HTML、代码的字符。"""
    return _MD_SPECIAL.sub(r"\\\1", " ".join(str(text).split()))


def digest_markdown(entries: list[dict], meta: Mapping) -> str:
    """给人看的要点清单：与 digest.json 内容相同的一张表。"""
    tools = "、".join(meta.get("tools") or []) or "（没有取回内容）"
    out = [f"# X 要点清单 {meta.get('date', '')}", "",
           f"- 时间窗：最近 {meta.get('hours_window')} 小时；共 {len(entries)} 条",
           f"- 来源：本机 {tools}（使用者自己已登录的 X 会话，只读）"]
    if meta.get("aborted"):                                # 原因里可能有第三方的文字：与表格单元格一样转义
        out.append(f"- 注意：这次采集中止（{_cell(meta['aborted'])}），清单不完整")
    ok, failed = meta.get("search_ok"), meta.get("search_failed") or 0
    if meta.get("mode") == "timeline_fallback":
        out.append("- 注意：站内搜索不可用，这份清单来自几个公开账号的时间线加本地关键词过滤，不是全站搜索")
    elif meta.get("mode") == "accounts_only":
        out.append("- 注意：检索全部失败，以下只来自账号时间线，不是全站搜索")
    elif failed:
        out.append(f"- 注意：{(ok or 0) + failed} 个检索词里有 {failed} 个检索失败，这份清单不完整")
    out += ["- 摘录不超过 140 个字符，全文见链接；互动数是采集那一刻的数字", ""]
    if not entries:
        return "\n".join(out + ["时间窗内没有符合条件的帖子（0 条）。"]) + "\n"
    out += ["| # | 类别 | 作者 | 发布时间（UTC） | 赞 / 转 / 评 / 看 | 摘录 | 链接 |", "|---|---|---|---|---|---|---|"]
    for e in entries:
        m = e["metrics"]
        nums = " / ".join("-" if m.get(k) is None else str(m[k]) for k in ("likes", "retweets", "replies", "views"))
        out.append(f"| {e['rank']} | {_cell(e['category'])} | @{_cell(e['author']) or '?'} | "
                   f"{e['published_at'].replace('T', ' ').rstrip('Z')} | {nums} | {_cell(e['excerpt'])} | {e['url']} |")
    return "\n".join(out) + "\n"
