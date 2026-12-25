"""pm-info 命令行。

退出码：0 成功；1 运行错误或被中断；2 参数错误；3 接口不可用；4 检查未通过或部分条目失败。
帖子的 unavailable、not_found、not_a_post 是正常结果，不算失败。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from . import __version__
from . import config as config_mod
from . import evidence as evidence_mod
from . import routes as routes_mod
from . import store as store_mod
from . import wallets as wallets_mod
from .http import Http, NetworkError
from .log import redact, setup
from .model import Document, now_iso
from .store import Store, write_atomic

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_CHECK = 0, 1, 2, 3, 4
STATUS_TEXT = {"ok": "成功", "unavailable": "不可用（作者限制或帖子受保护）", "not_found": "不存在或已删除",
               "not_a_post": "不是帖子地址", "error": "出错"}


class UsageError(Exception):
    """参数或前提条件不满足（退出码 2）。"""


class CheckFailed(Exception):
    """检查未通过或部分条目失败（退出码 4）。"""


class Terminated(KeyboardInterrupt):
    """收到 SIGTERM（kill、timeout、关机默认发的信号）：收尾与 Ctrl-C 完全相同，只是提示不同。"""


def _stopped_by(exc: BaseException) -> str:
    return "收到结束信号" if isinstance(exc, Terminated) else "已中断"


def say(*parts: Any, err: bool = False) -> None:
    print(redact(" ".join(str(p) for p in parts)), flush=True, file=sys.stderr if err else sys.stdout)


class Context:
    def __init__(self, args: argparse.Namespace, transport=None, sleep=None, runner=None, which=None):
        self.args = args
        self.sleep = sleep
        self.runner, self.which = runner, which
        self._backend = None
        if os.environ.get("PM_INFO_NO_DOTENV", "").strip().lower() not in ("1", "true", "yes"):
            config_mod.load_env_file(".env")              # PM_INFO_NO_DOTENV=1：不读 .env（验证“没有令牌”时用）
        config_mod.register_known_secrets()               # 用不用得到都先登记，任何输出里出现都会被替换
        self.cfg = config_mod.load_config(args.config)
        self.out = config_mod.out_dir(self.cfg, args.out_dir)
        self.transport = transport
        self._https: list[Http] = []

    def http(self, min_interval: dict[str, float] | None = None, max_wait: float = 60.0) -> Http:
        h = self.cfg.get("http") or {}
        extra = {"sleep": self.sleep} if self.sleep is not None else {}
        client = Http(transport=self.transport, timeout=float(h.get("timeout_seconds", 20)),
                      max_retries=int(h.get("max_retries", 4)), max_wait=max_wait, min_interval=min_interval, **extra,
                      user_agent=f"{(self.cfg.get('general') or {}).get('user_agent', 'pm-information')}/{__version__}")
        self._https.append(client)
        return client

    def x_http(self) -> Http:
        gap = float(config_mod.get(self.cfg, "x.min_interval_seconds", 0.5))
        return self.http({"publish.x.com": gap, "api.x.com": 1.0})

    def x_backend(self):
        """可选的本机会话后端。只有使用者明确选择（--source cli、--adapter cli、x collect，或配置里开启）时才会建。"""
        if self._backend is None:
            from .x.cli_backend import CliBackend
            extra = {"sleep": self.sleep} if self.sleep is not None else {}
            self._backend = CliBackend(self.cfg, runner=self.runner, which=self.which, **extra)
        return self._backend

    def store(self) -> Store:
        return Store(self.out)

    def close(self) -> None:
        for c in self._https:
            c.close()


# ---------------------------------------------------------------- doctor

def cmd_doctor(ctx: Context) -> int:
    cfg = ctx.cfg
    http = ctx.http()
    http.max_retries = 1
    rows: list[tuple[str, str, str]] = []
    failed = False

    def probe(name: str, fn) -> None:
        nonlocal failed
        try:
            ok, detail = fn()
        except NetworkError as exc:
            ok, detail = False, f"连不上：{exc}"
        rows.append((name, "可用" if ok else "不可用", detail))
        failed = failed or not ok

    def x_embed():
        r = http.get(config_mod.get(cfg, "x.oembed_endpoint"),
                     params={"omit_script": "1", "dnt": "1", "url": "https://x.com/jack/status/20"})
        return r.status_code == 200, f"HTTP {r.status_code}"

    def github():
        token = config_mod.secret("GITHUB_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = http.get(config_mod.get(cfg, "github.api_base") + "/rate_limit", headers=headers)
        if r.status_code != 200:
            return False, f"HTTP {r.status_code}"
        core = (r.json().get("resources") or {}).get("core") or {}
        note = f"HTTP 200；{'已带令牌' if token else '未带令牌'}，本小时剩余 {core.get('remaining', '?')} 次"
        if core.get("remaining") == 0:
            note += "（额度已用完：等下一个小时，或设置 GITHUB_TOKEN，带令牌每小时 5000 次）"
        return True, note

    def osv():
        r = http.post(config_mod.get(cfg, "osv.endpoint") + "/query",
                      json={"package": {"name": "left-pad", "ecosystem": "npm"}})
        return r.status_code == 200, f"HTTP {r.status_code}"

    probe("X 嵌入接口", x_embed)
    probe("GitHub API", github)
    probe("OSV 漏洞库", osv)
    token = config_mod.secret("NOTION_TOKEN")
    if token:
        def notion():
            r = http.get(config_mod.get(cfg, "notion.api_base") + "/users/me",
                         headers={"Authorization": f"Bearer {token}",
                                  "Notion-Version": config_mod.get(cfg, "notion.version")})
            return r.status_code == 200, f"HTTP {r.status_code}"
        probe("Notion API", notion)
    else:
        rows.append(("Notion API", "未配置", "没有 NOTION_TOKEN：--to notion 只能用 --dry-run"))
    rows.append(("X 官方 API", "已配置（未调用，避免产生费用）" if config_mod.secret("X_BEARER_TOKEN") else "未配置",
                 "只有 --adapter api 和 x search 会用到"))
    rows.append(("X 本机后端", *_backend_state(ctx)))          # 可选途径：不影响结论和退出码
    for name, state, detail in rows:
        say(f"{name:<12} {state:<8} {detail}")
    say("结论：" + ("有必需的接口不可用，请检查网络或代理设置" if failed else "必需的接口全部可用"))
    return EXIT_UNAVAILABLE if failed else EXIT_OK


def _backend_state(ctx: Context) -> tuple[str, str]:
    """doctor 的“X 本机后端”一行。没启用时不查找工具、不启动任何进程；启用后也不读任何帖子。"""
    if not config_mod.get(ctx.cfg, "x.cli.enabled", False):
        return "未启用", "可选：用 --source cli、--adapter cli，或在自己的配置里设 [x.cli] enabled = true（会用到你已登录的 X 会话，只读）"
    from .x.cli_backend import BackendSetupError
    try:
        return ctx.x_backend().doctor()
    except BackendSetupError as exc:
        return "不可用", str(exc).splitlines()[0]


# ---------------------------------------------------------------- x

SOURCE_LINE = "来源：本机 {tool}（你已登录的 X 会话，只读）"


def _describe(doc: Document) -> str:
    parts = [f"状态：{STATUS_TEXT.get(doc.status, doc.status)}"]
    if doc.status == "ok":
        counts: dict[str, int] = {}
        for b in doc.iter_blocks():
            counts[b.type] = counts.get(b.type, 0) + 1
        parts.append(f"完整度：{doc.completeness}（适配器 {doc.adapter}）")
        parts.append("内容：" + "，".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return "；".join(parts)


def _fetch_doc(ctx: Context, url: str, adapter: str, html: str | None, thread: bool) -> Document:
    from .x.oembed import fetch_oembed, status_doc
    from .x.urls import parse_x_url
    xurl = parse_x_url(url)
    if xurl.kind == "invalid":
        raise UsageError(f"{xurl.reason}：{url}")
    if xurl.kind == "not_a_post":
        return status_doc(xurl, "not_a_post", xurl.reason)
    if adapter == "oembed":
        return fetch_oembed(ctx.x_http(), xurl, config_mod.get(ctx.cfg, "x.oembed_endpoint"))
    if adapter == "html":
        from .x.saved_html import SavedHtmlError, parse_saved_file
        if not html:
            raise UsageError("--adapter html 需要同时给出 --html <保存的网页文件>")
        if not Path(html).is_file():
            raise UsageError(f"找不到保存的网页文件：{html}")
        try:
            return parse_saved_file(html, target_id=xurl.post_id, thread=thread)
        except SavedHtmlError as exc:
            raise CheckFailed(str(exc)) from exc
    if adapter == "api":
        from .x.official_api import XApiError, fetch_post
        token = config_mod.secret("X_BEARER_TOKEN")
        if not token:
            raise UsageError("--adapter api 需要环境变量 X_BEARER_TOKEN（官方 API 按量计费）")
        say(f"将调用 X 官方 API 读取 1 条帖子，预计费用 {config_mod.get(ctx.cfg, 'x.cost_per_post_usd')} 美元")
        try:
            return fetch_post(ctx.x_http(), token, xurl, config_mod.get(ctx.cfg, "x.api_base"))
        except XApiError as exc:
            if exc.status in (401, 403):
                raise UsageError(str(exc)) from exc
            raise
    if adapter == "cli":
        if html:
            raise UsageError("--adapter cli 不能和 --html 一起用")
        return ctx.x_backend().fetch_post(xurl, thread=thread)
    raise UsageError(f"不认识的适配器：{adapter}")


def _to_notion(ctx: Context, doc: Document, dry_run: bool) -> int:
    from .notion import blocks as nb
    ncfg = ctx.cfg.get("notion") or {}
    max_children, max_text = int(ncfg.get("max_children", 100)), int(ncfg.get("max_text", 2000))
    if dry_run:
        reqs = nb.build_requests(doc, {"type": "page_id", "page_id": "<NOTION_PARENT_ID>"},
                                 max_children=max_children, max_text=max_text)
        problems = nb.validate_requests(reqs, max_children=max_children, max_text=max_text)
        children = [c for r in reqs for c in r["json"]["children"]]
        print(json.dumps({"dry_run": True, "notion_version": ncfg.get("version"), "requests": reqs,
                          "summary": {"requests": len(reqs), "blocks": len(children), "by_type": nb.summarize(children)},
                          "problems": problems}, ensure_ascii=False, indent=2))
        return EXIT_CHECK if problems else EXIT_OK
    token, parent = config_mod.secret("NOTION_TOKEN"), config_mod.secret("NOTION_PARENT_ID")
    if not token or not parent:
        raise UsageError("--to notion 需要环境变量 NOTION_TOKEN 和 NOTION_PARENT_ID；只想看将要写入的内容，请加 --dry-run")
    from .notion.client import NotionClient
    gap = 1.0 / max(float(ncfg.get("requests_per_second", 3)), 0.1)
    client = NotionClient(ctx.http({"api.notion.com": gap}), token, state_path=ctx.out / "store" / "notion_state.json",
                          base=ncfg.get("api_base", "https://api.notion.com/v1"), version=ncfg.get("version", "2025-09-03"),
                          max_children=max_children, max_text=max_text)
    outcome = client.save(doc, parent)
    text = {"created": "已新建页面", "resumed": "已从上次中断的位置续写完成", "exists": "这条帖子已经保存过，没有新建页面",
            "exists_changed": "这条帖子已经保存过，但内容与上次不同：没有新建页面。要重新写入，请先删除旧页面和本地记录"}
    say(f"Notion：{text[outcome.action]}；页面 {outcome.page_id}；块 {outcome.blocks_written}/{outcome.blocks_total}")
    if outcome.url:
        say(f"保存位置：{outcome.url}")
    return EXIT_OK


def cmd_x_save(ctx: Context) -> int:
    a = ctx.args
    adapter = a.adapter or ("html" if a.html else "oembed")
    doc = _fetch_doc(ctx, a.url, adapter, a.html, a.thread)
    quiet = a.dry_run                                      # --dry-run 时标准输出只放 JSON，说明文字走标准错误
    if adapter == "cli" and doc.status != "not_a_post":
        say(SOURCE_LINE.format(tool=ctx.x_backend().order()[0]), err=quiet)
    say(f"{doc.url or a.url}", err=quiet)
    say(_describe(doc), err=quiet)
    for w in doc.warnings:
        say(f"提示：{w}", err=quiet)
    if doc.status == "error":
        raise CheckFailed("没有取到内容")
    if a.to == "notion" and doc.status == "ok" and a.dry_run:
        return _to_notion(ctx, doc, True)
    if a.dry_run:
        print(doc.to_json())
        return EXIT_OK
    res = ctx.store().save(doc)
    if res.json_path is not None:
        note = {"created": "已保存", "updated": "已更新", "unchanged": "内容没有变化，沿用已保存的文件",
                "kept_existing": "已有更完整的版本，保留原文件"}[res.action]
        say(f"{note}。保存位置：{res.md_path}")
    else:
        say(f"没有正文可保存；结果已记入清单：{ctx.store().manifest_path}")
    if a.to == "notion" and doc.status == "ok":
        return _to_notion(ctx, doc, False)
    return EXIT_OK


def _read_links(path: str) -> list[str]:
    """读链接清单。文件不存在、不是 UTF-8、是空的，都是使用者这边的问题（退出码 2）。"""
    from .x.search import read_links
    if not Path(path).is_file():
        raise UsageError(f"找不到链接清单：{path}")
    try:
        links = read_links(path)
    except UnicodeDecodeError as exc:
        raise UsageError(f"链接清单不是 UTF-8 编码的文本文件：{path}") from exc
    if not links:
        raise UsageError(f"链接清单是空的：{path}")
    return links


def _raise_for_link_errors(checks: list) -> None:
    """链接检查的收尾：全部连不上是接口不可用（3）；只有一部分出错是部分失败（4）。"""
    errors = [c for c in checks if c.status == "error"]
    if errors and all(c.unreachable for c in checks):
        raise NetworkError(f"{len(checks)} 条链接全部连不上嵌入接口：{errors[0].note}")
    if errors:
        raise CheckFailed(f"有 {len(errors)} 条出错")


def cmd_x_batch(ctx: Context) -> int:
    from .x.search import checks_csv, verify_links
    links = _read_links(ctx.args.file)
    store = ctx.store()
    out = Path(ctx.args.out) if ctx.args.out else ctx.out / "x" / "batch_results.csv"
    checks: list = []

    def keep(c) -> None:                                   # 取到一条就存一条：中途出错或中断，前面的都留着
        saved = store.save(c.doc) if c.doc is not None else None
        where = f" → {saved.md_path}" if saved is not None and saved.md_path else ""
        say(f"{c.status:<12} {c.canonical_url or c.url}{where}")
    try:
        verify_links(ctx.x_http(), links, config_mod.get(ctx.cfg, "x.oembed_endpoint"), on_result=keep, out=checks)
    finally:
        if checks:
            write_atomic(out, checks_csv(checks))
    counts: dict[str, int] = {}
    for c in checks:
        counts[c.status] = counts.get(c.status, 0) + 1
    say(f"共 {len(checks)} 条：" + "，".join(f"{k} {v}" for k, v in sorted(counts.items())) + f"。结果表：{out}")
    _raise_for_link_errors(checks)
    return EXIT_OK


def cmd_x_verify(ctx: Context) -> int:
    from .x.search import checks_csv, verify_links
    links = _read_links(ctx.args.file)
    out = Path(ctx.args.out) if ctx.args.out else ctx.out / "x" / "verify_links.csv"
    checks: list = []
    try:
        verify_links(ctx.x_http(), links, config_mod.get(ctx.cfg, "x.oembed_endpoint"), out=checks)
    finally:
        if checks:
            write_atomic(out, checks_csv(checks))
    counts: dict[str, int] = {}
    for c in checks:
        counts[c.status] = counts.get(c.status, 0) + 1
    say(f"检查了 {len(checks)} 条链接：" + "，".join(f"{k} {v}" for k, v in sorted(counts.items())) + f"。结果表：{out}")
    _raise_for_link_errors(checks)
    return EXIT_OK


SEARCH_SOURCES = ("auto", "links", "api", "cli")


def _search_source(ctx: Context, token: str | None) -> str:
    """x search 走哪个来源。auto 的顺序：链接清单 → 官方 API（有令牌）→ 本机会话后端（已在配置里开启）。
    命令行上明确给了 --links 而没写 --source 时用链接清单：命令行优先于配置里的默认来源。"""
    a, cfg = ctx.args, ctx.cfg
    source = a.source or config_mod.get(cfg, "x.search_source", "auto")
    if source not in SEARCH_SOURCES:
        raise config_mod.ConfigError(f"x.search_source 的取值不认识：{redact(str(source))[:40]!r}（可用：{'、'.join(SEARCH_SOURCES)}）")
    if a.links and not a.source:
        return "links"
    if source == "cli" and a.links:
        raise UsageError("--source cli 不能和 --links 一起用：要么用本机会话检索，要么用链接清单")
    if source == "links" and not a.links:
        raise UsageError("--source links 需要同时给出 --links 链接清单.txt")
    if source == "api" and a.links:
        raise UsageError("--source api 不能和 --links 一起用")
    if source == "api" and not token:
        raise UsageError("--source api 需要环境变量 X_BEARER_TOKEN（官方 API 按量计费）")
    if source != "auto":
        return source
    if a.links:
        return "links"
    if token:
        return "api"
    if config_mod.get(cfg, "x.cli.enabled", False):
        return "cli"
    raise UsageError(
        "没有 X_BEARER_TOKEN，无法调用官方搜索接口（本工具默认不抓取网页，也不使用登录会话）。三种办法：\n"
        "  1. 在 .env 里设置 X_BEARER_TOKEN（官方 API 按量计费，每读一条帖子约 "
        f"{config_mod.get(cfg, 'x.cost_per_post_usd')} 美元）；\n"
        "  2. 把你整理的帖子链接存成文本文件（每行一个），再运行：pm-info x search --links 链接清单.txt；\n"
        "  3. 加 --source cli：通过本机已安装的 opencli 或 twitter-cli 检索（会使用你本机已登录的 X 会话，只读，"
        "见 README“用本机已登录的会话检索”）")


def cmd_x_search(ctx: Context) -> int:
    from .x import search as xs
    a, cfg = ctx.args, ctx.cfg
    timeframe = a.timeframe or config_mod.get(cfg, "x.default_timeframe", "all")
    try:
        queries = a.query or xs.keywords_for(cfg, timeframe)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    variants = config_mod.get(cfg, "x.term_variants", {})
    token = config_mod.secret("X_BEARER_TOKEN")
    out = Path(a.out) if a.out else ctx.out / "x" / "search_results.csv"
    say("关键词：" + "；".join(queries))
    source = _search_source(ctx, token)
    if source == "cli":
        return _x_search_cli(ctx, queries, timeframe, variants, out)
    if source == "links":
        links = _read_links(a.links)
        rows, checks = xs.search_links(ctx.x_http(), links, queries, config_mod.get(cfg, "x.oembed_endpoint"), variants)
        write_atomic(out, xs.to_csv(rows, xs.SEARCH_FIELDS))
        checked = out.with_name(out.stem + "_links_checked.csv")
        write_atomic(checked, xs.checks_csv(checks))
        posts = {(c.canonical_url or c.url): c.status for c in checks}
        ok = sum(1 for status in posts.values() if status == "ok")
        hit_posts = {r["post_id"] for r in rows if r["matched"] == "yes"}
        say(f"来源：链接清单（{len(links)} 条，去重后 {len(posts)} 条帖子）→ 官方嵌入接口。"
            f"能打开 {ok} 条，命中关键词 {len(hit_posts)} 条。")
        for q in queries:
            say(f"  {q}：{sum(1 for r in rows if r['query'] == q)} 条")
        say(f"结果表：{out}；链接检查表：{checked}")
        _raise_for_link_errors(checks)
        return EXIT_OK
    max_results = int(a.max_results or config_mod.get(cfg, "x.search_max_results", 20))
    limit = float(a.max_cost_usd if a.max_cost_usd is not None else config_mod.get(cfg, "x.max_cost_usd", 1.0))
    try:
        cost = xs.check_cost(len(queries), max(10, min(max_results, 100)), float(config_mod.get(cfg, "x.cost_per_post_usd")),
                             limit)
    except xs.CostLimitError as exc:
        raise UsageError(str(exc)) from exc
    say(f"预计费用最多 {cost:.3f} 美元（上限 {limit:.3f} 美元）；官方“最近搜索”只覆盖最近 7 天")
    from .x.official_api import XApiError
    rows: list[dict] = []
    try:
        xs.search_api(ctx.x_http(), token, queries, max_results=max_results,
                      base=config_mod.get(cfg, "x.api_base"), variants=variants, rows=rows)
    except XApiError as exc:
        if rows:                                           # 前面的关键词已经计费取回：先写下来再报错
            write_atomic(out, xs.to_csv(rows, xs.SEARCH_FIELDS))
            say(f"出错前已取回 {len(rows)} 条，已写入结果表：{out}（检索没有做完，结果不完整）", err=True)
        if exc.status in (401, 403):
            raise UsageError(str(exc)) from exc
        raise
    write_atomic(out, xs.to_csv(rows, xs.SEARCH_FIELDS))
    say(f"来源：X 官方 API。取回 {len(rows)} 条。结果表：{out}")
    return EXIT_OK


SAVE_MODES = ("matched", "all", "none")
SAVE_NOTES = {"created": "新存", "updated": "更新", "unchanged": "没有变化", "kept_existing": "保留已有的更完整版本"}


def _save_mode(ctx: Context) -> str:
    mode = getattr(ctx.args, "save", None) or config_mod.get(ctx.cfg, "x.cli.save", "matched")
    if mode not in SAVE_MODES:
        raise config_mod.ConfigError(f"x.cli.save 的取值不认识：{redact(str(mode))[:40]!r}（可用：{'、'.join(SAVE_MODES)}）")
    return mode


def _store_items(ctx: Context, items: list, mode: str) -> str:
    """把后端取回的帖子存进本地资料库，返回一句计数说明。"""
    if mode == "none":
        return "本地资料库：没有保存（--save none）"
    store = ctx.store()
    counts = dict.fromkeys(SAVE_NOTES, 0)
    for item in items:
        counts[store.save(item.doc).action] += 1
    return f"本地资料库（--save {mode}）：" + "，".join(f"{SAVE_NOTES[k]} {v} 条" for k, v in counts.items())


def _since(value: str | None) -> str | None:
    if not value:
        return None
    from datetime import datetime
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise UsageError(f"--since 要写成 YYYY-MM-DD，例如 2026-12-01：{value!r}") from None


def _x_search_cli(ctx: Context, queries: list[str], timeframe: str, variants: dict, out: Path) -> int:
    """x search 的第三个来源：本机会话后端。本地过滤和结果表的规则与链接清单路径相同。"""
    from .x import cli_backend as cb
    from .x import search as xs
    a, cfg = ctx.args, ctx.cfg
    xc = config_mod.get(cfg, "x.cli", {}) or {}
    mode, since = _save_mode(ctx), _since(a.since)
    remote = [cb.clean_query(q) for q in (a.query or xs.remote_queries_for(cfg, timeframe))]
    fallback = [cb.clean_handle(u) for u in xc.get("fallback_accounts") or []]
    limit = max(1, min(int(a.max_results or config_mod.get(cfg, "x.search_max_results", 20)), 100))
    backend = ctx.x_backend()
    order = backend.order()
    backend.plan(len(remote) + len(order) - 1 + len(fallback))        # 最坏情况：每个工具各试一次，再读后备账号
    if remote != queries:
        say("发给 X 的检索词：" + "；".join(remote))
    say(SOURCE_LINE.format(tool=order[0]) + f"。将发起 {len(remote)} 次检索，相邻两次间隔 {backend.gap:g} 秒")
    links_path = out.with_name("search_links.txt")
    got = xs.CliGather()

    def write() -> tuple[list[dict], list, list, int, int]:
        items = xs.unique_items(got.items)
        kept = [i for i in items if not (since and i.doc.published_at and i.doc.published_at[:10] < since)]
        undated = sum(1 for i in kept if since and not i.doc.published_at)
        rows, matched = xs.cli_rows(kept, queries, variants)
        write_atomic(out, xs.to_csv(rows, xs.SEARCH_FIELDS))
        write_atomic(links_path, "".join(f"{i.doc.url}\n" for i in matched))
        return rows, matched, kept, len(items) - len(kept), undated

    try:
        xs.gather_cli(backend, remote, limit, fallback_accounts=fallback,
                      fallback_limit=int(xc.get("fallback_limit", 20)), into=got, notify=say)
    except (Exception, KeyboardInterrupt) as exc:          # 限流、超时、未登录、中断、预料之外的错误：已取回的先写下来再往外抛
        when = "中断前" if isinstance(exc, KeyboardInterrupt) else "出错前"
        say(f"{when}已完成 {got.search_ok + got.search_failed}/{len(remote)} 次检索"       # 搜到 0 条也算：工具给出过回答
            + (f"，其中 {got.search_failed} 次没有成" if got.search_failed else ""), err=True)
        if got.items:
            try:
                rows, _, kept, _, _ = write()
                say(f"{when}已取回 {len(kept)} 条，已写入结果表：{out}（检索没有做完，结果不完整）", err=True)
            except Exception as failed:                    # noqa: BLE001 - 写盘失败不能盖住原来的错误
                say(f"{when}取回的 {len(got.items)} 条没能写进结果表（{type(failed).__name__}）", err=True)
        raise
    rows, matched, kept, too_old, undated = write()
    if since:
        say(f"早于 {since} 的 {too_old} 条已去掉" + (f"；有 {undated} 条发布时间不明，照常保留" if undated else ""))
    say(f"取回 {len(kept)} 条帖子（去重后），命中关键词 {len(matched)} 条。"
        + ("方式：账号时间线加本地过滤（不是全站搜索）" if got.fallback_accounts else "方式：站内搜索"))
    for q in queries:
        say(f"  {q}：{sum(1 for r in rows if r['query'] == q)} 条")
    say(_store_items(ctx, {"matched": matched, "all": kept, "none": []}[mode], mode))
    say(f"结果表：{out}；命中帖子的链接清单：{links_path}")
    for failure in got.failures:
        say(f"失败：{failure}", err=True)
    if got.failures and got.ok_calls == 0:
        raise NetworkError(f"{len(got.failures)} 次调用全部失败：{got.failures[0]}")
    if got.failures:
        raise CheckFailed(f"有 {len(got.failures)} 次调用失败，结果不完整：其余结果已写入结果表")
    return EXIT_OK


def _has_complete_digest(path: Path) -> bool:
    """当天是不是已经有一份没有中止的清单。没有这个文件、读不了、格式不对的都不算。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and not data.get("aborted")


def cmd_x_collect(ctx: Context) -> int:
    """定时采集并整理成要点清单（流程迁移自 x-hotspots-daily）。只经本机会话后端，所以执行它就是选择了这条途径。"""
    import time
    from datetime import datetime, timezone

    from .x import cli_backend as cb
    from .x import collect as xc
    from .x import search as xs
    a, cfg = ctx.args, ctx.cfg
    timeframe = a.timeframe or config_mod.get(cfg, "x.default_timeframe", "all")
    st = xc.settings(cfg, timeframe, a.query, a.account)
    mode = _save_mode(ctx)
    xcli = config_mod.get(cfg, "x.cli", {}) or {}
    fallback = [cb.clean_handle(u) for u in xcli.get("fallback_accounts") or []]
    backend = ctx.x_backend()
    order = backend.order()
    planned = len(st.queries) + len(st.accounts)
    backend.plan(planned + len(order) - 1 + len(fallback))          # 最坏情况：每个工具各试一次，再读后备账号
    say("检索词：" + "；".join(st.queries) + (f"；另读 {len(st.accounts)} 个账号的最近帖子" if st.accounts else ""))
    say(SOURCE_LINE.format(tool=order[0]) + f"。将发起 {planned} 次调用，相邻两次间隔 {backend.gap:g} 秒")
    started, t0 = datetime.now(timezone.utc), time.monotonic()
    day = ctx.out / "x" / "collect" / started.strftime("%Y-%m-%d")
    got = xs.CliGather()

    def finish(aborted: str = "") -> tuple[dict, str]:
        now = datetime.now(timezone.utc)
        entries, counts, selected = xc.build_digest(got.items, st, now, got.fallback_ids,
                                                    config_mod.get(cfg, "x.term_variants", {}))
        meta = {"date": started.strftime("%Y-%m-%d"), "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "timeframe": timeframe, "hours_window": st.hours_window, "mode": got.mode, "tools": got.tools,
                "search_ok": got.search_ok, "search_failed": got.search_failed, "aborted": aborted}
        # 中止的这次只有一部分内容：当天已经有完整的清单时不去盖它，另写一份
        stem = "digest.aborted" if aborted and _has_complete_digest(day / "digest.json") else "digest"
        files = [f"{stem}.json", f"{stem}.md"]
        write_atomic(day / files[0], json.dumps({**meta, "items": entries}, ensure_ascii=False, indent=1))
        write_atomic(day / files[1], xc.digest_markdown(entries, meta))
        saved = _store_items(ctx, {"matched": selected, "all": xs.unique_items(got.items, best_score=True),
                                   "none": []}[mode], mode)
        by_cat: dict[str, int] = {}
        for e in entries:
            by_cat[e["category"]] = by_cat.get(e["category"], 0) + 1
        summary = {**meta, "digest_files": files, "started_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "duration_seconds": round(time.monotonic() - t0, 1), "queries": st.queries,
                   "accounts": len(st.accounts), "fallback_used": bool(got.fallback_accounts),
                   "fallback_accounts_read": got.fallback_accounts, "search_unsupported": got.unsupported,
                   "calls": backend.calls, "counts": {**counts, **backend.stats}, "by_category": by_cat,
                   "failures": len(got.failures), "save": mode}
        write_atomic(day / "collect_summary.json", json.dumps(summary, ensure_ascii=False, indent=1))
        return summary, saved

    try:
        xs.gather_cli(backend, st.queries, st.search_limit, fallback_accounts=fallback,
                      fallback_limit=int(xcli.get("fallback_limit", 20)), accounts=st.accounts,
                      account_limit=st.account_posts_limit, into=got, notify=say)
    except (Exception, KeyboardInterrupt) as exc:          # 限流、超时、未登录、中断、预料之外的错误：已取回的先整理并写下来
        if got.items:
            interrupted = isinstance(exc, KeyboardInterrupt)
            first = (str(exc).splitlines() or [""])[0]
            known = isinstance(exc, (NetworkError, cb.BackendSetupError))
            reason = _stopped_by(exc) if interrupted else redact(first if known else f"{type(exc).__name__}: {first}")[:200]
            reason = reason or type(exc).__name__          # 不能是空的：空的表示做完了
            when = "中断前" if interrupted else "出错前"
            try:
                summary, _ = finish(aborted=reason)        # 原因先脱敏再截短：它会写进清单和 collect_summary.json
                name = summary["digest_files"][1]
                say(f"{when}已取回 {summary['counts']['fetched']} 条，已整理并写入：{day / name}（采集没有做完，清单不完整"
                    + ("；当天已有的完整清单没有动" if name != "digest.md" else "") + "）", err=True)
            except Exception as failed:                    # noqa: BLE001 - 写盘失败不能盖住原来的错误
                say(f"{when}取回的 {len(got.items)} 条没能整理写盘（{type(failed).__name__}）", err=True)
        raise
    summary, saved = finish()
    c = summary["counts"]
    say(f"取回 {c['fetched']} 条，去重后 {c['unique']} 条；最近 {st.hours_window} 小时内的候选 {c['candidates']} 条"
        f"（时间窗以外 {c['outside_window']}，时间不明 {c['no_time']}，噪声 {c['noise']}"
        + (f"，后备帖子里没命中检索词的 {c['fallback_not_matched']}" if got.fallback_accounts else "") + "）")
    say(f"入选 {c['selected']} 条" + ("：时间窗内没有符合条件的帖子" if not c["selected"] else
                                   "：" + "，".join(f"{k} {v}" for k, v in summary["by_category"].items())))
    say(saved)
    say(f"要点清单：{day / 'digest.md'}（digest.json、collect_summary.json 在同一目录；同一天再执行会覆盖）")
    if got.mode == "accounts_only" and got.search_failed:
        say("注意：检索全部失败，清单里只有账号时间线的内容，不是全站搜索", err=True)
    for failure in got.failures:
        say(f"失败：{failure}", err=True)
    if got.failures and got.ok_calls == 0:
        raise NetworkError(f"{len(got.failures)} 次调用全部失败：{got.failures[0]}")
    if got.failures:
        raise CheckFailed(f"有 {len(got.failures)} 次调用失败，其余结果已整理")
    return EXIT_OK


# ---------------------------------------------------------------- import / evidence / routes / wallets

def cmd_import_md(ctx: Context) -> int:
    from .importers.markdown import import_markdown
    a, store = ctx.args, ctx.store()
    for path in a.files:
        if not Path(path).is_file():
            raise UsageError(f"找不到文件：{path}")
    for path in a.files:
        doc = import_markdown(path, source_url=a.source_url, author=a.author, handle=a.handle,
                              published_at=a.published_at)
        res = store.save(doc)
        say(f"{res.action:<10} {doc.doc_id} {Path(path).name}（{len(doc.blocks)} 个块，来源 {doc.url or '未写'}）")
    return EXIT_OK


def cmd_evidence_build(ctx: Context) -> int:
    items = evidence_mod.build(ctx.store().iter_docs())
    out = Path(ctx.args.out) if ctx.args.out else ctx.out / "evidence" / "evidence.jsonl"
    evidence_mod.write_jsonl(items, out)
    say(f"证据 {len(items)} 条，来自 {len({i['doc_id'] for i in items})} 份资料。文件：{out}")
    if not items:
        raise CheckFailed("资料库是空的：先用 x save / x batch / import md 保存内容")
    return EXIT_OK


def cmd_evidence_check(ctx: Context) -> int:
    a = ctx.args
    ev_path = Path(a.evidence) if a.evidence else ctx.out / "evidence" / "evidence.jsonl"
    if not ev_path.is_file():
        raise UsageError(f"找不到证据包：{ev_path}（先运行 pm-info evidence build）")
    if not Path(a.document).is_file():
        raise UsageError(f"找不到文档：{a.document}")
    res = evidence_mod.check(Path(a.document).read_text(encoding="utf-8"), evidence_mod.load_jsonl(ev_path))
    say(f"结论 {res.conclusions} 条，引用 {res.citations} 处，问题 {len(res.problems)} 个")
    for p in res.problems[:200]:
        say("  " + p)
    if not res.ok:
        raise CheckFailed("引用检查未通过")
    say("引用检查通过：每条结论都有编号，编号都存在，数字都能在所引片段里找到")
    return EXIT_OK


def cmd_routes(ctx: Context) -> int:
    rules = config_mod.load_named(ctx.cfg, "routes", "routes.toml")
    rows = routes_mod.classify_docs(ctx.store().iter_docs(), rules)
    out = Path(ctx.args.out) if ctx.args.out else ctx.out / "routes" / "routes.md"
    write_atomic(out, routes_mod.to_markdown(rows, rules))
    write_atomic(out.with_suffix(".json"), json.dumps(rows, ensure_ascii=False, indent=1))
    for r in rows:
        say(f"{r['primary']}  {'、'.join(r['routes']):<6} {r['title'][:50]}")
    say(f"共 {len(rows)} 份资料。归类表：{out}")
    if not rows:
        raise CheckFailed("资料库是空的")
    return EXIT_OK


CACHE_FLUSH_EVERY = 20                                     # 钱包线索：每新问到这么多个结果，把缓存写一次盘
PROGRESS_EVERY = 50                                        # 钱包线索：每问这么多个，输出一行进度


def cmd_wallets_export(ctx: Context) -> int:
    from .x.search import to_csv
    a = ctx.args
    want_leads = a.expand_links or a.resolve_profiles
    limit = a.max_links if a.max_links is not None else int((ctx.cfg.get("wallets") or {}).get("max_links", 500))
    if limit < 0 and (want_leads or a.max_links is not None):      # 参数先查完，再写任何文件
        raise UsageError("--max-links（或配置里的 wallets.max_links）不能是负数")
    docs = list(ctx.store().iter_docs())
    rows = wallets_mod.extract(docs, ctx.cfg)
    bad = [r["wallet"] for r in rows if not wallets_mod.is_wallet(r["wallet"])]
    out = Path(a.out) if a.out else ctx.out / "wallets" / "wallet_mentions.csv"
    write_atomic(out, to_csv(rows, wallets_mod.FIELDS))
    say(f"钱包 {len({r['wallet'] for r in rows})} 个，出处 {len(rows)} 条。文件：{out}")
    if bad:
        raise CheckFailed(f"有 {len(bad)} 个地址格式无效")
    if want_leads:
        _wallet_leads(ctx, docs, rows, out.parent, limit)
    return EXIT_OK


def _wallet_leads(ctx: Context, docs: list, text_rows: list[dict], folder: Path, limit: int) -> None:
    """短链接 → 个人主页 → 钱包。只读公开内容，不用登录；结果写进缓存，下次不再问。

    缓存每新增 CACHE_FLUSH_EVERY 个结果写一次盘，中断或出错时再写一次：已经问到的不白问。
    先问没问过的，上次没问成的排到最后。一个主机被限流，或者连续几次问不成，这次就不再问它，另一个主机照常；已有的结果照常
    写出，最后报接口不可用（退出码 3）。没问成的只是几个自己有问题的旧条目，不算不可用（见 AskGuard.trouble）。
    对方只拒绝某一条时，把它记成带期限的 refused，接着问下一条，不影响退出码。"""
    from .x.search import to_csv
    wcfg = ctx.cfg.get("wallets") or {}
    exclude = {str(a).lower() for a in wcfg.get("exclude") or []}
    gap, keep_days = float(wcfg.get("min_interval_seconds", 0.3)), float(wcfg.get("negative_cache_days", 7))
    search_url = str(wcfg.get("profile_search_url") or "https://gamma-api.polymarket.com/public-search")
    http = ctx.http({"t.co": gap, urlsplit(search_url).netloc: gap})
    cache_path = folder / "link_cache.json"
    links_cache, handles_cache = wallets_mod.read_cache(cache_path, keep_days)
    failed_links, failed_names = wallets_mod.read_failed(cache_path)
    own_links, own_names = wallets_mod.read_failed(cache_path, "own_fault")
    links_guard = wallets_mod.AskGuard("展开短链接", "短链接一个也没有展开", failed_links, own_links)
    names_guard = wallets_mod.AskGuard("查用户名", "用户名查询全部失败", failed_names, own_names)
    unsaved = 0

    def save_cache() -> None:
        nonlocal unsaved
        write_atomic(cache_path, wallets_mod.dump_cache(links_cache, handles_cache, links_guard, names_guard))
        unsaved = 0

    def remember() -> None:                                # 缓存里新增了一个结果
        nonlocal unsaved
        unsaved += 1
        if unsaved >= CACHE_FLUSH_EVERY:
            save_cache()

    def tell_apart(guard: wallets_mod.AskGuard, known: str | None, ask: Callable[[str], object]) -> None:
        """这个主机这次一个回答都没给：再问一个以前答过的，分清是主机不可用，还是没问成的那几个自己有问题。结果不进缓存。"""
        if guard.unclear() and known is not None:
            try:
                ask(known)
                guard.control(True)
            except NetworkError as exc:
                guard.control(bool(getattr(exc, "refused", False)))      # 只拒绝这一条，也算主机答了

    shorts = wallets_mod.short_links(docs)
    todo = links_guard.order(u for u in shorts if u not in links_cache)
    batch = todo[:limit]
    new = refused = tried = asked = unasked = refused_names = 0
    found: dict[str, dict] = {}
    counts = {"resolved": 0, "not_found": 0, "ambiguous": 0, "refused": 0, "failed": 0}
    try:
        for link in batch:
            tried += 1
            try:
                links_cache[link] = wallets_mod.expand(http, link) or ""       # 空字符串：没有这个短链接（404、410）
                new += 1
            except NetworkError as exc:
                if getattr(exc, "refused", False):         # 只是这一条被拒绝：记下来，过几天再问
                    links_cache[link] = {"status": "refused", "checked_at": now_iso()}
                    refused += 1
                else:                                      # 连不上、限流、403、5xx：不进缓存，下次再试
                    links_guard.failed(link, exc)
            if link in links_cache:                        # 得到了回答
                links_guard.answered(link)
                remember()
            if links_guard.reason:
                break
            if tried % PROGRESS_EVERY == 0:
                say(f"短链接：已问 {tried}/{len(batch)} 个（展开 {new}，被拒绝 {refused}，失败 {links_guard.failures}）")
        tell_apart(links_guard, next((k for k, v in links_cache.items() if isinstance(v, str) and v), None),
                   lambda link: wallets_mod.expand(http, link))
        left = max(len(todo) - limit, 0)
        say(f"短链接 {len(shorts)} 个：新展开 {new} 个，用缓存 {len(shorts) - len(todo)} 个，失败 {links_guard.failures} 个"
            + ("（失败的不进缓存，再执行一次会接着试）" if links_guard.failures else "")
            + (f"，被拒绝 {refused} 个（对方没有给出跳转目标，{keep_days:g} 天内不再问）" if refused else "")
            + (f"，停下来没有问的 {len(batch) - tried} 个" if len(batch) > tried else "")
            + (f"，还有 {left} 个没有展开（--max-links {limit}）" if left else ""))
        if links_guard.reason:
            say(links_guard.reason)

        # 个人主页：短链接指向的，加上正文里直接写出来的
        sources = [(wallets_mod.link_target(links_cache.get(link)), link, holders) for link, holders in shorts.items()]
        sources += [(url, "", holders) for url, holders in wallets_mod.direct_profile_links(docs).items()]
        for target, short, holders in sources:
            ref = wallets_mod.profile_ref(target) if target else None
            if not ref:
                continue
            kind, value = ref
            entry = found.setdefault(f"{kind}:{value.lower()}", {"kind": kind, "value": value, "wallet": "", "status": "",
                                                                  "profile_url": target, "short_link": short, "docs": []})
            entry["docs"] += [d for d in holders if all(d is not x for x in entry["docs"])]
        names = names_guard.order(e["value"].lower() for e in found.values()                # 这次要问的，按先后
                                  if e["kind"] == "handle" and e["value"].lower() not in handles_cache)
        turn = {name: i for i, name in enumerate(names)}
        for entry in sorted(found.values(), key=lambda e: turn.get(e["value"].lower(), -1)):
            if entry["kind"] == "wallet":
                entry["wallet"], entry["status"] = entry["value"], "wallet_in_link"
            elif not ctx.args.resolve_profiles:
                entry["status"] = "handle_not_resolved"
            else:
                key = entry["value"].lower()
                hit = handles_cache.get(key)
                if hit is None and names_guard.reason:     # 用户搜索这个主机已经停下来：不再问
                    entry["status"] = "handle_not_resolved"
                    unasked += 1
                    continue
                if hit is None:
                    asked += 1
                    try:
                        wallet, status = wallets_mod.resolve_handle(http, search_url, entry["value"])
                        names_guard.answered(key)
                    except NetworkError as exc:
                        wallet, status = None, "failed"
                        names_guard.failed(key, exc)
                    hit = {"wallet": wallet or "", "status": status, "checked_at": now_iso()}
                    refused_names += status == "refused"
                    if status != "failed":                 # 查询失败的不进缓存，再执行一次会接着查
                        handles_cache[key] = hit
                        remember()
                    if asked % PROGRESS_EVERY == 0:
                        say(f"用户名：已问 {asked}/{len(names)} 个")
                entry["wallet"], entry["status"] = hit["wallet"], hit["status"]
                counts[hit["status"]] = counts.get(hit["status"], 0) + 1
            if entry["wallet"] in exclude:                 # 合约地址不是钱包
                entry["wallet"], entry["status"] = "", "excluded"
        tell_apart(names_guard, next((k for k, v in handles_cache.items() if v.get("status") == "resolved"), None),
                   lambda name: wallets_mod.resolve_handle(http, search_url, name))
    finally:                                               # 正常结束、中断、意外出错，都把已经问到的写进缓存
        save_cache()
    profiles = sorted(found.values(), key=lambda e: (e["kind"], e["value"].lower()))
    handles = [e for e in profiles if e["kind"] == "handle"]
    line = f"个人主页 {len(profiles)} 个：链接里直接带地址的 {len(profiles) - len(handles)} 个，用户名 {len(handles)} 个"
    if handles and ctx.args.resolve_profiles:
        line += (f"（查到钱包 {counts['resolved']} 个，没查到 {counts['not_found']} 个，同名多个 {counts['ambiguous']} 个"
                 + (f"，被拒绝 {counts['refused']} 个" if counts["refused"] else "")
                 + (f"，停下来没有查的 {unasked} 个" if unasked else "")
                 + (f"，查询失败 {counts['failed']} 个；查询失败的不进缓存，再执行一次会接着查" if counts["failed"] else "")
                 + (f"；被拒绝的 {keep_days:g} 天内不再问" if counts["refused"] else "") + "）")
    elif handles:
        line += "（加 --resolve-profiles 可以把用户名换成钱包地址）"
    say(line)
    if names_guard.reason:
        say(names_guard.reason)
    leads = wallets_mod.build_leads(text_rows, profiles)
    write_atomic(folder / "profile_links.csv", to_csv(
        [{"profile_url": e["profile_url"], "handle": e["value"] if e["kind"] == "handle" else "", "wallet": e["wallet"],
          "status": e["status"], "short_link": e["short_link"],
          "source_url": wallets_mod._source(e["docs"][0]) if e["docs"] else ""} for e in profiles],
        wallets_mod.PROFILE_FIELDS))
    write_atomic(folder / "wallet_leads.csv", to_csv(leads, wallets_mod.LEAD_FIELDS))
    unique = sorted({r["wallet"] for r in leads})
    write_atomic(folder / "wallet_leads.txt", "".join(w + "\n" for w in unique))
    by_via = {v: len({r["wallet"] for r in leads if r["via"] == v}) for v in ("text", "link", "profile")}
    say(f"钱包线索 {len(unique)} 个（正文里写明的 {by_via['text']}，主页链接里带地址的 {by_via['link']}，按用户名查到的 "
        f"{by_via['profile']}；同一个钱包可能有几种来源）。文件：{folder / 'wallet_leads.csv'}（另有 wallet_leads.txt、"
        "profile_links.csv）")
    for what, n, said_no in (("短链接", tried, refused), ("用户名", asked, refused_names)):
        if n >= wallets_mod.STOP_AFTER and said_no == n:   # 不影响退出码，但要说出来：可能不是条目的问题
            say(f"注意：这次新问的 {n} 个{what}全部被拒绝，可能是对方在拦截，或者接口改了格式。它们 {keep_days:g} 天内不会再问；"
                f"要提前重问，删掉 {cache_path} 里 status 是 refused 的条目", err=True)
    # 结果文件都写出之后再报错：哪种情况算接口不可用（退出码 3），见 AskGuard.trouble
    guards = (links_guard, names_guard)
    trouble = [t for t in (g.trouble(any(x.answers for x in guards)) for g in guards) if t]
    if trouble:
        raise NetworkError("；".join(trouble)
                           + "。结果文件已经写出；没有问成的不进缓存，过一会儿重新执行会接着做：先问没问过的，这次没问成的排到最后")
    stubborn = sum(g.failures for g in guards if not g.new_failures)
    if stubborn:
        say(f"没有问成的 {stubborn} 个上次也没有问成，而它们的主机答过别的条目：多半是它们自己的问题，不算接口不可用。它们以后都排在"
            f"最后问（名单在 {cache_path} 的 own_fault 一栏）")


# ---------------------------------------------------------------- github

def _github_dir(ctx: Context) -> Path:
    return ctx.out / "github"


def _load_candidates(ctx: Context) -> dict:
    p = _github_dir(ctx) / "candidates.json"
    if not p.is_file():
        raise UsageError(f"找不到候选清单：{p}（先运行 pm-info github search）")
    return json.loads(p.read_text(encoding="utf-8"))


def _records_for(ctx: Context, candidates: list[dict]) -> list[dict]:
    from .github.collect import load_record
    recs = []
    for c in candidates:
        rec = load_record(ctx.out, c["full_name"])
        if rec is not None:
            rec["category"] = c.get("category", rec.get("category", "strategy"))
            recs.append(rec)
    return recs


def cmd_github_search(ctx: Context) -> int:
    from .github.search import GitHubError, run_search
    a = ctx.args
    token = config_mod.secret("GITHUB_TOKEN")
    if not token:
        say("提示：没有 GITHUB_TOKEN，搜索接口每分钟只有 10 次、每小时 60 次，可能不够用")
    for f in a.seed_file or []:
        if not Path(f).is_file():
            raise UsageError(f"找不到候选池文件：{f}")
    out = _github_dir(ctx) / "candidates.json"
    http = ctx.http(max_wait=120.0)
    try:
        result = run_search(http, token, ctx.cfg, a.timeframe, a.seed_file, sleep=ctx.sleep or http.wait)
    except json.JSONDecodeError as exc:                    # 要排在 ValueError 前面：它是 ValueError 的子类
        raise NetworkError("GitHub 搜索返回的不是 JSON（可能是网关的错误页），稍后再试") from exc
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    except GitHubError as exc:
        partial = getattr(exc, "partial", None)
        if partial and partial["queries"]:                 # 前面的检索词已经有结果：先写下来再报错
            write_atomic(out, json.dumps(partial, ensure_ascii=False, indent=1))
            say(f"出错前已完成 {len(partial['queries'])} 个检索词，得到的 {len(partial['candidates'])} 个候选已写入"
                f"（不完整，标了 partial）：{out}", err=True)
        if exc.status in (403, 429):
            raise NetworkError(f"{exc}（搜索额度用完，稍后再试，或设置 GITHUB_TOKEN）") from exc
        raise
    write_atomic(out, json.dumps(result, ensure_ascii=False, indent=1))
    for q in result["queries"]:
        say(f"  [{q['category']}] {q['query']}：{q['results']} 个")
    cats: dict[str, int] = {}
    for c in result["candidates"]:
        cats[c["category"]] = cats.get(c["category"], 0) + 1
    say(f"周期 {result['timeframe']}；检索词 {len(result['queries'])} 个；合并去重后候选 {len(result['candidates'])} 个"
        f"（策略类 {cats.get('strategy', 0)}，数据类 {cats.get('data', 0)}）。清单：{out}")
    return EXIT_OK


def cmd_github_collect(ctx: Context) -> int:
    from .github.collect import GitHub, collect_all
    a = ctx.args
    loaded = _load_candidates(ctx)
    cands = loaded["candidates"]
    if a.limit:
        cands = cands[: a.limit]
    token = config_mod.secret("GITHUB_TOKEN")
    gap = float(config_mod.get(ctx.cfg, "github.min_interval_seconds", 0.1))
    gh = GitHub(ctx.http({"api.github.com": gap}, max_wait=120.0), token, config_mod.get(ctx.cfg, "github.api_base"))
    records = collect_all(gh, cands, ctx.out, ctx.cfg, refresh=a.refresh, progress=say,
                          timeframe=loaded.get("timeframe", "all"))
    counts: dict[str, int] = {}
    for r in records:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    full = sum(1 for r in records if r.get("level") in ("basic", "deep"))
    say(f"采集 {len(records)} 个仓库：" + "，".join(f"{k} {v}" for k, v in sorted(counts.items()))
        + f"；有完整记录的 {full} 个；读了源码的 {sum(1 for r in records if r.get('level') == 'deep')} 个；"
          f"本次 API 请求 {gh.calls} 次。原始记录：{_github_dir(ctx) / 'raw'}")
    failed = [r for r in records if r["status"] == "error"]
    if failed and len(failed) == len(records):
        codes = sorted({r.get("http_status") for r in failed if r.get("http_status")})
        if codes == [401]:
            raise UsageError("GitHub 拒绝了令牌（HTTP 401）：请检查 GITHUB_TOKEN 是否正确、是否已过期")
        raise NetworkError(f"{len(failed)} 个仓库全部采集失败（HTTP {'、'.join(str(c) for c in codes) or '无响应'}）")
    if failed:
        raise CheckFailed(f"有 {len(failed)} 个仓库采集失败（临时错误）；重新执行 pm-info github collect 会只重试这些仓库")
    return EXIT_OK


MALWARE_VERDICTS = ("clean", "review", "fail")


def _load_manual(path: str) -> dict:
    """人工或 AI 的复核结论。写错的在这里就报参数错误：不能等评估做完、输出文件都改写了才发现。"""
    if not Path(path).is_file():
        raise UsageError(f"找不到复核文件：{path}")
    shape = '{"owner/repo": {"malware_verdict": "clean", "reason": "…"}}'
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise UsageError(f"复核文件不是合法的 JSON（UTF-8）：{path}（{type(exc).__name__}）") from exc
    if not isinstance(data, dict):
        raise UsageError(f"复核文件的最外层应该是对象，写法：{shape}")
    for name, entry in data.items():
        if not isinstance(entry, dict):
            raise UsageError(f"复核文件里 {name} 的值应该是对象，写法：{shape}")
        verdict = entry.get("malware_verdict")
        if verdict is not None and verdict not in MALWARE_VERDICTS:
            raise UsageError(f"复核文件里 {name} 的结论 {redact(str(verdict))[:30]!r} 不认识（可用：{'、'.join(MALWARE_VERDICTS)}）")
        if not isinstance(entry.get("reason", ""), str):
            raise UsageError(f"复核文件里 {name} 的 reason 应该是文字")
    return data


def cmd_github_evaluate(ctx: Context) -> int:
    from .github.report import evaluate_all, summary, write_evaluation
    a = ctx.args
    manual = _load_manual(a.manual) if a.manual else {}
    cand = _load_candidates(ctx)
    records = _records_for(ctx, cand["candidates"])
    if not records:
        raise UsageError("还没有采集记录（先运行 pm-info github collect）")
    reqs = config_mod.load_named(ctx.cfg, "requirements", "requirements.toml")
    rules = config_mod.load_named(ctx.cfg, "routes", "routes.toml")
    timeframe = a.timeframe or cand.get("timeframe", "all")
    http = None if a.offline else ctx.http({"api.osv.dev": 0.2})
    focus = list(a.focus or [])
    if a.focus_file:
        from .github.search import load_seed_file
        if not Path(a.focus_file).is_file():
            raise UsageError(f"找不到点名清单：{a.focus_file}")
        focus += load_seed_file(a.focus_file)
    result = evaluate_all(records, reqs, ctx.cfg, rules, http, timeframe=timeframe, manual=manual, progress=say,
                          focus=focus)
    paths = write_evaluation(ctx.out, records, result, ctx.cfg)
    s = summary(records, result)
    write_atomic(_github_dir(ctx) / "summary.json", json.dumps(s, ensure_ascii=False, indent=1))
    say(f"候选 {s['candidates']} 个；完整记录 {s['full_records']} 个；阶段 F 完整评分 {s['f_complete']} 个，"
        f"未被门槛淘汰 {s['f_not_eliminated']} 个（A {s['grades']['A']}、B {s['grades']['B']}、C {s['grades']['C']}、"
        f"D {s['grades']['D']}）")
    say(f"重点项目：策略类 {len(s['key_strategy'])} 个，数据类 {len(s['key_data'])} 个；达到推荐标准 {len(s['recommended'])} 个；"
        f"恶意代码检查：clean {s['malware']['clean']}、待复核 {s['malware']['review']}、fail {s['malware']['fail']}")
    say("输出：" + "；".join(str(p) for p in paths.values()))
    return EXIT_OK


def cmd_github_report(ctx: Context) -> int:
    from .github.report import write_reports
    a = ctx.args
    cand = _load_candidates(ctx)
    ev = _github_dir(ctx) / "evaluation.json"
    if not ev.is_file():
        raise UsageError(f"找不到评估结果：{ev}（先运行 pm-info github evaluate）")
    result = json.loads(ev.read_text(encoding="utf-8"))
    records = _records_for(ctx, cand["candidates"])
    for name in ("baseline", "audit_notes"):
        value = getattr(a, name)
        if value and not Path(value).is_file():
            raise UsageError(f"找不到文件：{value}")
    notes = Path(a.audit_notes).read_text(encoding="utf-8") if a.audit_notes else None
    paths = write_reports(ctx.out, records, result, ctx.cfg, baseline=a.baseline,
                          baseline_label=a.baseline_label or "", audit_notes=notes)
    for key, p in paths.items():
        if not key.startswith("project:"):
            say(f"{key}: {p}")
    say(f"重点项目五段评估 {sum(1 for k in paths if k.startswith('project:'))} 份：{_github_dir(ctx) / 'projects'}")
    return EXIT_OK


# ---------------------------------------------------------------- 解析

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pm-info",
                                 description="收集、整理、评估 Polymarket 策略信息的命令行工具，只读，不交易。")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--config", help="自定义配置文件（TOML），只写要覆盖的键")
    ap.add_argument("--out-dir", help="输出目录，默认是当前目录下的 out/")
    ap.add_argument("--verbose", action="store_true", help="显示调试日志（已脱敏）")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="命令")
    sub.add_parser("doctor", help="检查各接口是否可用").set_defaults(func=cmd_doctor)

    tf_help = "周期：5m、15m 或 all（两组都查）"
    x = sub.add_parser("x", help="保存和检索 X 帖子").add_subparsers(dest="x_cmd", required=True, metavar="子命令")
    p = x.add_parser("save", help="保存一条帖子")
    p.add_argument("url", help="帖子链接，可带 ?s=20 等参数")
    p.add_argument("--html", help="自己从浏览器保存的网页文件（.mhtml、.html 或复制的 outerHTML）")
    p.add_argument("--adapter", choices=["oembed", "html", "api", "cli"],
                   help="默认 oembed；给了 --html 就用 html；api 会产生费用；cli 通过本机已安装的第三方工具、用你已登录的 X 会话读取（只读）")
    p.add_argument("--thread", action="store_true", help="把同一作者紧跟着的回帖一起并入（只对 html 适配器有效）")
    p.add_argument("--to", choices=["local", "notion"], default="local", help="保存到本地（默认）或同时写入 Notion")
    p.add_argument("--dry-run", action="store_true", help="只输出将要保存或发送的内容，不写入、不联网写 Notion")
    p.set_defaults(func=cmd_x_save)
    p = x.add_parser("batch", help="按链接清单批量保存（默认适配器）")
    p.add_argument("file", help="链接清单，每行一个")
    p.add_argument("--out", help="结果表路径（CSV）")
    p.set_defaults(func=cmd_x_batch)
    p = x.add_parser("verify-links", help="逐条检查链接能否打开，输出 CSV")
    p.add_argument("file", help="链接清单，每行一个")
    p.add_argument("--out", help="结果表路径（CSV）")
    p.set_defaults(func=cmd_x_verify)
    p = x.add_parser("search", help="关键词检索（链接清单、官方 API，或可选的本机会话后端）")
    p.add_argument("--query", action="append", help="关键词，可重复；不写就用配置里的默认关键词")
    p.add_argument("--timeframe", choices=["5m", "15m", "all"], help=tf_help)
    p.add_argument("--links", help="自己整理的帖子链接清单：逐条走官方嵌入接口，再按关键词过滤")
    p.add_argument("--source", choices=list(SEARCH_SOURCES),
                   help="来源：auto（默认）| links | api | cli。cli 会使用你本机已登录的 X 会话（只读），默认不会自动选它")
    p.add_argument("--save", choices=list(SAVE_MODES), help="--source cli 取回的帖子存不存进本地资料库，默认 matched（只存命中的）")
    p.add_argument("--since", help="--source cli：只保留这一天（YYYY-MM-DD，UTC）及以后发布的帖子，在本地筛")
    p.add_argument("--max-cost-usd", type=float, help="官方 API 的费用上限，默认 1 美元")
    p.add_argument("--max-results", type=int, help="每个关键词最多取回多少条（官方 API 10–100；cli 1–100）")
    p.add_argument("--out", help="结果表路径（CSV）")
    p.set_defaults(func=cmd_x_search)
    p = x.add_parser("collect", help="采集并整理成要点清单（经本机已安装的第三方工具，用你已登录的 X 会话，只读）")
    p.add_argument("--timeframe", choices=["5m", "15m", "all"], help=tf_help + "；配置里没写检索词时用这个周期的关键词")
    p.add_argument("--query", action="append", help="发给 X 的检索词，可重复；不写就用配置 [x.collect] queries")
    p.add_argument("--account", action="append", help="另外读最近帖子的公开账号，可重复；不写就用配置 [x.collect] accounts")
    p.add_argument("--save", choices=list(SAVE_MODES), help="帖子存不存进本地资料库，默认 matched（只存入选清单的）")
    p.set_defaults(func=cmd_x_collect)

    imp = sub.add_parser("import", help="导入本地资料").add_subparsers(dest="imp_cmd", required=True, metavar="子命令")
    p = imp.add_parser("md", help="导入本地 Markdown")
    p.add_argument("files", nargs="+", help="Markdown 文件")
    p.add_argument("--source-url", help="原文网址（也可以写在文件开头的元数据里）")
    p.add_argument("--author")
    p.add_argument("--handle")
    p.add_argument("--published-at")
    p.set_defaults(func=cmd_import_md)

    gh = sub.add_parser("github", help="检索和评估开源项目（只读，不安装不运行）") \
        .add_subparsers(dest="gh_cmd", required=True, metavar="子命令")
    p = gh.add_parser("search", help="检索并合并候选仓库")
    p.add_argument("--timeframe", choices=["5m", "15m", "all"], default="all", help=tf_help)
    p.add_argument("--seed-file", action="append", help="额外的候选池文件（CSV 或每行一个仓库），可重复")
    p.set_defaults(func=cmd_github_search)
    p = gh.add_parser("collect", help="用 GitHub API 采集候选仓库的静态内容")
    p.add_argument("--refresh", action="store_true", help="忽略已有记录，全部重新采集")
    p.add_argument("--limit", type=int, help="只采集前 N 个候选（调试用）")
    p.set_defaults(func=cmd_github_collect)
    p = gh.add_parser("evaluate", help="阶段 F 初评和阶段 G 深评")
    p.add_argument("--timeframe", choices=["5m", "15m", "all"], help="按哪个周期算关联度；默认沿用 search 时的周期")
    p.add_argument("--manual", help="人工或 AI 复核结论（JSON：{\"owner/repo\": {\"malware_verdict\": \"clean\", \"reason\": \"…\"}}）")
    p.add_argument("--offline", action="store_true", help="不查询 OSV（R-07 会标为 conditional）")
    p.add_argument("--focus", action="append", help="点名要深评的仓库（owner/repo），可重复；不论排名和门槛都会出五段评估")
    p.add_argument("--focus-file", help="点名清单文件（每行一个仓库，或带 full_name 列的 CSV）")
    p.set_defaults(func=cmd_github_evaluate)
    p = gh.add_parser("report", help="生成 F-02、G-03、G-04、G-05 和重点项目的五段评估")
    p.add_argument("--baseline", help="上一次的评分表（CSV，含 repo_name 和 total_score 列），用于对照")
    p.add_argument("--baseline-label", help="上一次评分的名称，例如 2026-02-25")
    p.add_argument("--audit-notes", help="证据链接抽查记录（Markdown），附在 G-03 末尾")
    p.set_defaults(func=cmd_github_report)

    ev = sub.add_parser("evidence", help="证据包").add_subparsers(dest="ev_cmd", required=True, metavar="子命令")
    p = ev.add_parser("build", help="从本地资料库生成 evidence.jsonl")
    p.add_argument("--out", help="输出路径")
    p.set_defaults(func=cmd_evidence_build)
    p = ev.add_parser("check", help="检查整合文档的引用")
    p.add_argument("document", help="整合文档（Markdown）")
    p.add_argument("--evidence", help="证据包路径，默认 out/evidence/evidence.jsonl")
    p.set_defaults(func=cmd_evidence_check)

    p = sub.add_parser("routes", help="把资料归到策略路线 A/B/C 并给出依据")
    p.add_argument("--out", help="输出路径（Markdown）")
    p.set_defaults(func=cmd_routes)
    w = sub.add_parser("wallets", help="钱包清单").add_subparsers(dest="w_cmd", required=True, metavar="子命令")
    p = w.add_parser("export", help="提取 0x 地址 → wallet_mentions.csv；加 --expand-links 再找出短链接背后的钱包")
    p.add_argument("--out", help="输出路径（CSV）")
    p.add_argument("--expand-links", action="store_true",
                   help="联网：把帖子里的 t.co 短链接展开（只读第一跳），认出 Polymarket 个人主页 → wallet_leads.csv")
    p.add_argument("--resolve-profiles", action="store_true",
                   help="联网：再用 Polymarket 公开的用户搜索把主页的用户名换成钱包地址（隐含 --expand-links）")
    p.add_argument("--max-links", type=int, default=None, metavar="N", help="这次最多新展开多少个短链接（默认见配置 wallets.max_links）")
    p.set_defaults(func=cmd_wallets_export)
    return ap


def _service_exit(exc: Exception) -> int:
    """X、Notion、GitHub 的接口错误按 HTTP 状态分：401 是令牌问题（2）；429 和 5xx 是接口不可用（3）；其余是运行错误（1）。
    本机会话后端的前提问题（没装、没登录、参数不合规、超过调用上限）是 2。"""
    if any(c.__name__ == "BackendSetupError" for c in type(exc).__mro__):
        return EXIT_USAGE
    if type(exc).__name__ in ("XApiError", "NotionError", "GitHubError"):
        status = getattr(exc, "status", None)
        if status == 401:
            return EXIT_USAGE
        if status is not None and (status == 429 or status >= 500):
            return EXIT_UNAVAILABLE
    return EXIT_ERROR


def _on_sigterm(signum: int, frame: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)          # 收尾只写本地文件，很快：这期间再来一次也不打断它
    raise Terminated


@contextmanager
def _sigterm_like_ctrl_c() -> Iterator[None]:
    """命令执行期间把 SIGTERM 转成和 Ctrl-C 一样的收尾，结束时还原。信号处理只能在主线程里装，别的线程里什么都不做。"""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


def _interrupt_note(args: argparse.Namespace, exc: BaseException, wrote: bool) -> str:
    """中断之后的提示：写出过文件才说保留；重新执行是接着做还是从头开始，看是哪条命令。"""
    resumes = (args.func is cmd_wallets_export or (args.func is cmd_github_collect and not args.refresh)
               or getattr(args, "to", "") == "notion")     # 查询缓存、已采集的记录、Notion 的续写记录
    return (f"{_stopped_by(exc)}；" + ("已完成的部分保留在输出目录里" if wrote else "没有写出任何文件")
            + f"，重新执行会{'接着做' if resumes else '从头开始'}")


def main(argv: list[str] | None = None, transport=None, sleep=None, runner=None, which=None) -> int:
    """transport、sleep、runner、which 只给离线测试用：换掉真实网络、真实等待和本机的第三方工具。"""
    args = build_parser().parse_args(argv)
    setup(args.verbose)
    before = store_mod.files_written
    with _sigterm_like_ctrl_c():
        try:
            return _run(args, transport, sleep, runner, which)
        except KeyboardInterrupt as exc:
            print(_interrupt_note(args, exc, store_mod.files_written > before), file=sys.stderr)
            return EXIT_ERROR


def _run(args: argparse.Namespace, transport, sleep, runner, which) -> int:
    """执行一条命令，把各种错误换成退出码。中断（KeyboardInterrupt）往外抛，由 main() 收尾。"""
    ctx = None
    try:
        ctx = Context(args, transport, sleep, runner, which)
        return args.func(ctx)
    except (UsageError, config_mod.ConfigError) as exc:
        print(redact(f"参数错误：{exc}"), file=sys.stderr)
        return EXIT_USAGE
    except NetworkError as exc:
        print(redact(f"接口不可用：{exc}"), file=sys.stderr)
        return EXIT_UNAVAILABLE
    except CheckFailed as exc:
        print(redact(f"未通过：{exc}"), file=sys.stderr)
        return EXIT_CHECK
    except re.error as exc:                                # 程序自己的正则不会错：能走到这里的只有配置或规则文件里的
        print(redact(f"参数错误：配置或规则文件里有写错的正则：{exc}（{redact(str(exc.pattern))[:60]!r}）"), file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        print(redact(f"文件读写出错：{exc}"), file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:                               # noqa: BLE001 - 兜底：给出脱敏后的错误，不打印堆栈
        code = _service_exit(exc)
        if code == EXIT_USAGE:
            print(redact(f"参数错误：{exc}"), file=sys.stderr)
        elif code == EXIT_UNAVAILABLE:
            print(redact(f"接口不可用：{exc}"), file=sys.stderr)
        else:
            print(redact(f"运行出错：{type(exc).__name__}: {exc}"), file=sys.stderr)
        return code
    finally:
        if ctx is not None:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
