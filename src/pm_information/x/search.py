"""关键词检索与链接检查。三个来源，结果表的格式相同：

- 链接清单（--links）：读取用户整理的链接，逐条走官方嵌入接口，再按关键词过滤。不抓取网页。
- 官方 API（有 X_BEARER_TOKEN）：调用官方“最近 7 天搜索”，执行前估算费用，超过上限就拒绝。
- 本机会话后端（可选，默认关闭）：通过本机已安装的第三方命令行工具，用使用者自己已登录的会话检索，只读。
  站内搜索不可用时改读几个公开账号的最近帖子再在本地过滤，并如实标明“这不是全站搜索”。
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
                 "excerpt", "completeness", "source", "checked_at", "likes", "views"]   # 后两列只有本机会话后端会填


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


TEXT_COLUMNS = frozenset({"author", "excerpt", "context", "handle", "title"})     # 来自帖子或别人主页的自由文字


def _plain_cell(value: object) -> object:
    """表格软件会把以 = + - @（以及制表符、回车）开头的单元格当成公式执行：这样的文字前面加一个单引号。"""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def to_csv(rows: list[dict], fields: list[str]) -> str:
    """写成 CSV。TEXT_COLUMNS 里的列是第三方写的文字，按上面的规则处理；钱包地址、链接、编号、数字这些列不动。"""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    guarded = [f for f in fields if f in TEXT_COLUMNS]
    writer.writerows({**row, **{f: _plain_cell(row[f]) for f in guarded if row.get(f) is not None}} for row in rows)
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


# ---------------------------------------------------------------- 本机会话后端

class NoSearchPath(NetworkError):
    """站内搜索不可用，又没有可用的后备（退出码 3）。"""


@dataclass
class CliGather:
    """本机会话后端取回的东西和经过（x search 和 x collect 共用）。中途出错时，已经取回的还在里面。"""
    items: list = field(default_factory=list)              # Item，按取回顺序，没有去重
    tools: list[str] = field(default_factory=list)         # 实际取回过内容的工具
    unsupported: list[str] = field(default_factory=list)   # 搜不了的工具：搜索接口返回 404，或者换过去才发现它自己用不了
    fallback_accounts: int = 0                             # 走后备时读了几个账号的时间线；0 表示没有走后备
    fallback_ids: set[str] = field(default_factory=set)    # 后备取回的帖子编号
    failures: list[str] = field(default_factory=list)      # 失败的检索词或账号（其余的照常进行）
    ok_calls: int = 0
    search_ok: int = 0                                     # 成功的站内搜索次数（搜到 0 条也算成功）
    search_failed: int = 0                                 # 出错的检索词个数（限流、超时这类直接中止的不在内）

    @property
    def mode(self) -> str:
        """search：至少有一次站内搜索成功；timeline_fallback：搜索不可用，改读了后备账号；
        accounts_only：一次搜索都没成功（全部出错），手里的内容只来自点名账号的时间线。"""
        if self.fallback_accounts:
            return "timeline_fallback"
        return "search" if self.search_ok else "accounts_only"


def remote_queries_for(cfg: Mapping, timeframe: str) -> list[str]:
    """发给 X 的检索词：x.cli.remote_queries 里有这个周期的就用它，否则用 x.keywords。"""
    remote = ((cfg.get("x") or {}).get("cli") or {}).get("remote_queries") or {}
    table = (cfg.get("x") or {}).get("keywords") or {}
    if timeframe != "all" and timeframe not in table:
        raise ValueError(f"不认识的周期 {timeframe!r}，可用：{', '.join(sorted(table))}、all")
    out: list[str] = []
    for tf in (sorted(table, key=lambda k: (len(k), k)) if timeframe == "all" else [timeframe]):
        out += list(remote.get(tf) or table[tf])
    return list(dict.fromkeys(out))


def gather_cli(backend, queries: list[str], limit: int, *, fallback_accounts: list[str], fallback_limit: int,
               accounts: list[str] | tuple[str, ...] = (), account_limit: int = 10, into: CliGather,
               notify: Callable[[str], None] | None = None) -> CliGather:
    """逐个检索词搜索 → （搜索不可用时）换工具 → 再不行读后备账号的时间线 → 读 accounts 里的账号。

    限流、超时、登录墙，以及首选工具自己没登录、没连上浏览器，会直接抛出（调用方先把 into 里已经取回的写盘）。
    换过来的工具自己用不了（没登录、没连上浏览器、启动不了）时，只当作它也搜不了，接着往下走：首选工具还能读账号。
    搜不了、又没有读到后备账号时抛出 NoSearchPath；还有点名的账号可读时不抛，读完它们，检索没有做成记进 failures。
    单个检索词的其他错误记进 failures，继续下一个。
    accounts 是使用者点名要读的账号：它们的帖子不按关键词过滤，即使同一个账号也写在 fallback_accounts 里。
    同一个账号（不分大小写）一次运行只读一次。
    """
    from .cli_backend import BackendError, BackendNotInstalled, BackendNotLoggedIn, BackendNotReady, SearchUnsupported
    say = notify or (lambda _msg: None)
    order = backend.order()
    tools = list(order)
    reasons: list[str] = []                                # 每个工具为什么搜不了：写进说明和报错
    pending = list(queries)
    named = {a.lower() for a in accounts}
    read: set[str] = set()                                 # 这次运行已经读过（或试过）时间线的账号

    def keep(tool: str, got: list) -> None:
        into.ok_calls += 1
        into.items += got
        if tool not in into.tools:
            into.tools.append(tool)

    def timeline(account: str, count: int) -> list:
        """用首选工具读一个账号的最近帖子。0 条是正常结果，但要说清楚是哪一种：工具什么都没给（看不到和没发帖，它分不出来），
        还是给的全是转推、被跳过了。"""
        before = backend.stats["retweets_skipped"]
        got = backend.timeline(order[0], account, count)
        keep(order[0], got)
        if not got:
            retweets = backend.stats["retweets_skipped"] - before
            say(f"账号 {account}：" + (f"取回的 {retweets} 条都是转推，已跳过" if retweets else
                                     "没有取回帖子（账号可能受保护、被封或没有近期帖子）"))
        return got

    while pending and tools:
        tool = tools[0]
        for idx, q in enumerate(pending):
            try:
                got = backend.search(tool, q, limit)
            except SearchUnsupported:                      # 这个工具的搜索接口本身不可用
                reason = "返回 404"
                if len(tools) > 1:
                    say(f"{tool} 的站内搜索不可用（{reason}），改用 {tools[1]} 搜索")
            except (BackendNotInstalled, BackendNotLoggedIn, BackendNotReady, BackendError) as exc:
                reason = getattr(exc, "brief", "")         # 不为空：工具自己用不了，和对方、和这个检索词都无关
                if reason and tool != order[0] and not getattr(exc, "restricted", False):
                    say(f"{tool} 也搜不了：{reason}")          # 换过来的工具用不了：等于它也搜不了
                elif isinstance(exc, BackendError):        # 只是这个检索词没有成
                    into.failures.append(f"检索词 {q!r}：{exc}")
                    into.search_failed += 1
                    continue
                else:                                      # 首选工具自己用不了，或者是账号被锁住了：立刻停
                    raise
            else:
                keep(tool, got)
                into.search_ok += 1
                continue
            into.unsupported.append(tool)                  # 走到这里的都是搜不了：剩下的词不再用它搜
            reasons.append(f"{tool} {reason}")
            tools.pop(0)
            pending = pending[idx:]
            break
        else:
            pending = []
    if pending:                                            # 装着的工具都搜不了
        why = "；".join(reasons)
        if fallback_accounts:
            say(f"站内搜索不可用（{why}）。已改为读取 {len(fallback_accounts)} 个账号的最近帖子"
                "并在本地按关键词过滤：这不是全站搜索")
        for account in fallback_accounts:
            if account.lower() in read:
                continue
            read.add(account.lower())
            is_named = account.lower() in named
            try:
                got = timeline(account, max(fallback_limit, account_limit) if is_named else fallback_limit)
            except BackendError as exc:
                into.failures.append(f"账号 {account}：{exc}")
                continue
            into.fallback_accounts += 1
            if not is_named:                               # 点名的账号顶替的不是搜索结果：不进“要命中检索词才留下”的名单
                into.fallback_ids |= {i.doc.doc_id for i in got}
        if not into.fallback_accounts:                     # 没有后备，或者一个都没读到
            problem = (f"站内搜索不可用（{why}），后备账号也都没读到：{into.failures[-1]}" if fallback_accounts else
                       f"站内搜索不可用（{why}），也没有配置后备账号。两种办法："
                       "在自己的配置里写 [x.cli] fallback_accounts = [\"公开账号\"]；"
                       "或改用链接清单：pm-info x search --links 链接清单.txt")
            if named <= read:                              # 没有别的可读了
                raise NoSearchPath(problem)
            into.failures.append(problem)                  # 点名的账号不靠搜索：照样读完，检索没有做成记进 failures
            into.search_failed += len(pending)
    for account in accounts:
        if account.lower() in read:
            continue
        read.add(account.lower())
        try:
            timeline(account, account_limit)
        except BackendError as exc:
            into.failures.append(f"账号 {account}：{exc}")
    return into


def unique_items(items: list, best_score: bool = False) -> list:
    """按帖子编号去重。默认留先取回的；best_score 时留互动分高的（位置按第一次出现）。"""
    by_id: dict[str, object] = {}
    for item in items:
        prev = by_id.get(item.doc.doc_id)
        if prev is None or (best_score and item.score() > prev.score()):      # type: ignore[attr-defined]
            by_id[item.doc.doc_id] = item
    return list(by_id.values())


def cli_rows(items: list, queries: list[str], variants: Mapping[str, str] | None = None) -> tuple[list[dict], list]:
    """本机会话后端的结果表：每条帖子逐个关键词判断，命中一个写一行；一个都不命中写一行（matched=no）。
    规则与链接清单路径相同。返回（结果行，命中的帖子）。互动数只写在这里，不进 Document。"""
    rows: list[dict] = []
    matched: list = []
    for item in unique_items(items):
        doc = item.doc
        text = doc.plain_text()
        base = {"url": doc.url or "", "post_id": doc.doc_id, "status": doc.status, "author": doc.author_handle or "",
                "published_at": doc.published_at or "", "excerpt": _excerpt(text), "completeness": doc.completeness,
                "source": item.source, "checked_at": now_iso(),
                "likes": "" if item.metrics.get("likes") is None else item.metrics["likes"],
                "views": "" if item.metrics.get("views") is None else item.metrics["views"]}
        hit = False
        for q in queries:
            ok, hits = match_query(q, text, variants)
            if ok:
                hit = True
                rows.append({"query": q, "matched": "yes", "matched_terms": " ".join(hits), **base})
        if hit:
            matched.append(item)
        else:
            rows.append({"query": "", "matched": "no", "matched_terms": "", **base})
    return rows, matched
