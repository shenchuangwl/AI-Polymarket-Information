"""从资料库里提取钱包地址 → wallet_mentions.csv。交易哈希（64 位）、已知合约地址、
区块浏览器 /token/ 和 /tx/ 链接里的地址不会混进来。0x 和 0X 开头的都认，统一成小写。

钱包线索（wallet_leads.csv）在此之外再做两步，都要联网、都只读公开内容、不用登录：
1. 帖子里的短链接（t.co）只读第一跳，看它指向哪里；指向 Polymarket 个人主页的留下。
2. 个人主页是 /profile/<地址> 或 /@<地址>-<数字> 的，地址就在链接里；是 /@<用户名> 的，
   用 Polymarket 公开的用户搜索按名字查，只有恰好一个同名用户时才采用它的钱包地址。

查询结果缓存在输出目录的 link_cache.json 里。那个文件可能被手改或写坏，所以读回来时逐项校验，
不合格的条目当作没有缓存；写进线索文件的每个地址都再过一遍 is_wallet。"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable, Mapping
from urllib.parse import urljoin, urlsplit

import httpx

from .http import Http, NetworkError
from .log import redact
from .model import Document, now_iso

FIELDS = ["wallet", "source_url", "source_type", "author", "published_at", "context", "first_seen_at"]
_ADDR = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_NOT_A_WALLET = re.compile(r"/(?:token|tx)/$", re.I)       # 区块浏览器的代币页、交易页：路径里的是合约地址或哈希


def is_wallet(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"0x[0-9a-f]{40}", value))


def _texts(doc: Document) -> Iterable[str]:
    if doc.title:
        yield doc.title
    for b in doc.blocks:
        yield b.text()
        for s in b.spans:
            if s.link:
                yield s.link


def extract(docs: Iterable[Document], cfg: Mapping | None = None) -> list[dict]:
    exclude = {a.lower() for a in ((cfg or {}).get("wallets") or {}).get("exclude") or []}
    rows: dict[tuple[str, str], dict] = {}
    for top in docs:
        for doc in top.iter_documents():
            if doc.status != "ok":
                continue
            for text in _texts(doc):
                for m in _ADDR.finditer(text):
                    wallet = m.group(0).lower()
                    if wallet in exclude or _NOT_A_WALLET.search(text[max(0, m.start() - 7):m.start()]):
                        continue
                    source = doc.url or f"local:{doc.extra.get('file_name', doc.doc_id)}"
                    key = (wallet, source)
                    if key in rows:
                        continue
                    a, b = max(0, m.start() - 60), min(len(text), m.end() + 60)
                    rows[key] = {"wallet": wallet, "source_url": source, "source_type": doc.source_type,
                                 "author": doc.author_handle or doc.author_name or "",
                                 "published_at": doc.published_at or "",
                                 "context": " ".join(text[a:b].split()),
                                 "first_seen_at": doc.published_at or doc.fetched_at or now_iso()}
    return sorted(rows.values(), key=lambda r: (r["wallet"], r["source_url"]))


# ---------------------------------------------------------------- 钱包线索：短链接 → 个人主页 → 钱包

LEAD_FIELDS = ["wallet", "via", "handle", "profile_url", "short_link", "source_url", "author", "published_at"]
PROFILE_FIELDS = ["profile_url", "handle", "wallet", "status", "short_link", "source_url"]
SHORT_HOSTS = ("t.co",)
PROFILE_HOSTS = ("polymarket.com", "www.polymarket.com")
_SHORT = re.compile(r"https?://t\.co/[A-Za-z0-9]+")
_DIRECT = re.compile(r"https?://(?:www\.)?polymarket\.com/[^\s\"'<>)\]]+", re.I)
_LOCALE = r"(?:[a-z]{2}(?:-[a-z]{2,4})?/)?"
_PROFILE_ADDR = re.compile(rf"^/{_LOCALE}profile/(0[xX][0-9a-fA-F]{{40}})/?$")
_PROFILE_HANDLE = re.compile(rf"^/{_LOCALE}@([A-Za-z0-9_.\-]{{1,80}})/?$")
_HANDLE_IS_ADDR = re.compile(r"^(0[xX][0-9a-fA-F]{40})(?:-\d+)?$")
_META_REFRESH = re.compile(r"""http-equiv=["']?refresh["']?[^>]*?url=([^"'>\s]+)""", re.I)
_JS_REPLACE = re.compile(r"""location\.replace\(["']([^"']+)["']\)""")


def _source(doc: Document) -> str:
    return doc.url or f"local:{doc.extra.get('file_name', doc.doc_id)}"


def _ok_docs(docs: Iterable[Document]) -> Iterable[Document]:
    for top in docs:
        for doc in top.iter_documents():
            if doc.status == "ok":
                yield doc


def _pieces(doc: Document) -> Iterable[str]:
    """逐个文字片段和它的链接。不用整段拼起来的文字：前一个片段末尾的地址会和后一个片段的开头粘在一起。"""
    if doc.title:
        yield doc.title
    for b in doc.blocks:
        for s in b.spans:
            yield s.text
            if s.link:
                yield s.link


def short_links(docs: Iterable[Document]) -> dict[str, list[Document]]:
    """资料里出现的短链接 → 提到它的资料（按出现的先后，不重复）。http 开头的统一成 https。"""
    found: dict[str, list[Document]] = {}
    for doc in _ok_docs(docs):
        for text in _pieces(doc):
            for m in _SHORT.finditer(text):
                link = "https://" + m.group(0).split("://", 1)[1]
                holders = found.setdefault(link, [])
                if all(d is not doc for d in holders):
                    holders.append(doc)
    return found


def direct_profile_links(docs: Iterable[Document]) -> dict[str, list[Document]]:
    """正文或链接里直接写出来的 Polymarket 个人主页地址（没有经过短链接的）。"""
    found: dict[str, list[Document]] = {}
    for doc in _ok_docs(docs):
        for text in _pieces(doc):
            for m in _DIRECT.finditer(text):
                url = m.group(0).rstrip(".,;:!?，。；：！？")
                if profile_ref(url):
                    holders = found.setdefault(url, [])
                    if all(d is not doc for d in holders):
                        holders.append(doc)
    return found


def profile_ref(url: str) -> tuple[str, str] | None:
    """Polymarket 个人主页的地址 → ("wallet", 小写地址) 或 ("handle", 用户名)；别的一律 None。"""
    if not isinstance(url, str) or "\\" in url:             # 浏览器把反斜杠当成斜杠，这里的解析不会：两边看到的主机不一样，不认
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in PROFILE_HOSTS:
        return None
    m = _PROFILE_ADDR.match(parts.path)
    if m:
        return "wallet", m.group(1).lower()
    m = _PROFILE_HANDLE.match(parts.path)
    if not m:
        return None
    as_addr = _HANDLE_IS_ADDR.match(m.group(1))            # 没起名字的账号，用户名就是“地址-注册时间”
    return ("wallet", as_addr.group(1).lower()) if as_addr else ("handle", m.group(1))


class BadAnswer(NetworkError):
    """对方回了话，但没有给出能用的结果。status 是 HTTP 状态码，retry_after 是它给的 Retry-After（原文，可能是空的）。

    refused：只是这一条被拒绝（没有跳转目标，或者 429、403、5xx 以外的错误状态），别的条目照常能问：记成带期限的
    refused。429、403、5xx 说的是对方现在整体不答：不进缓存，下次再试；问到第几次停由 AskGuard 决定。"""

    def __init__(self, message: str, resp: httpx.Response):
        super().__init__(message)
        self.status, self.retry_after = resp.status_code, resp.headers.get("Retry-After") or ""

    @property
    def refused(self) -> bool:
        return self.status not in (403, 429) and self.status < 500


NO_RETRY: frozenset[int] = frozenset()                     # 429、5xx 不在 HTTP 层重试：停还是接着问，由外面的循环决定
STOP_AFTER = 3


def retry_after_note(value: str) -> str:
    """对方给的 Retry-After → 一句话。只认秒数和 HTTP 日期两种写法，别的内容不转述。"""
    text = value.strip()
    if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,3})?", text):
        return f"对方要求等 {text} 秒再试（Retry-After）"
    try:
        when = parsedate_to_datetime(text).astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError, OverflowError):
        return "对方没有说要等多久（没有可用的 Retry-After）"
    return f"对方要求等到 {when:%Y-%m-%dT%H:%M:%SZ} 再试（Retry-After）"


class AskGuard:
    """逐条去问的循环什么时候停：限流（429）一次就停；403、5xx、连不上，连续 STOP_AFTER 次就停。
    中间只要有一条得到了回答（包括“没有这个人”“这一条被拒绝”），就从头数起。"""

    def __init__(self, doing: str):
        self.doing, self.in_a_row, self.reason = doing, 0, ""

    def answered(self) -> None:
        self.in_a_row = 0

    def failed(self, exc: NetworkError) -> None:
        self.in_a_row += 1
        retry_after = getattr(exc, "retry_after", "")
        if getattr(exc, "status", None) == 429:
            self.reason = f"{self.doing}时被限流了（HTTP 429），已停止：{retry_after_note(retry_after)}"
        elif self.in_a_row >= STOP_AFTER:
            self.reason = (f"{self.doing}时连续 {self.in_a_row} 次没有问成，已停止：{exc}"
                           + (f"；{retry_after_note(retry_after)}" if retry_after else ""))


def expand(http: Http, link: str) -> str | None:
    """短链接指向哪里。只读第一跳，不去访问它指向的网站。不是短链接的一律拒绝（不拿任意地址去发请求）。

    只有 404 和 410 算“没有这个短链接”，返回 None（调用方可以把它记进缓存）。别的回应——限流、拒绝、5xx、跳转却没给目标、
    200 却找不到跳转目标（拦截页或警告页）——都抛 BadAnswer；连不上抛 NetworkError。"""
    parts = urlsplit(link)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in SHORT_HOSTS:
        raise ValueError(f"不是短链接：{redact(link)[:60]}")
    resp = http.request("GET", link, follow_redirects=False, retry_statuses=NO_RETRY)
    code = resp.status_code
    if code in (404, 410):
        return None
    if 300 <= code < 400:
        target = resp.headers.get("Location") or ""
        if target:
            return urljoin(link, target)
        raise BadAnswer(f"短链接服务返回 HTTP {code}，但没有给出跳转目标", resp)
    if code == 200:                                        # 对浏览器它回一个带 meta refresh 的页面
        m = _META_REFRESH.search(resp.text) or _JS_REPLACE.search(resp.text)
        if m:
            return html.unescape(m.group(1).replace("\\/", "/"))
        raise BadAnswer("短链接服务返回了一个没有跳转目标的页面（可能是拦截页）", resp)
    raise BadAnswer(f"短链接服务返回 HTTP {code}", resp)


def resolve_handle(http: Http, search_url: str, handle: str) -> tuple[str | None, str]:
    """用户名 → (钱包地址, 状态)。状态：resolved | not_found | ambiguous | refused。

    只认名字完全相同（不分大小写）的用户：一个都没有是 not_found；不止一个是 ambiguous——先数人头再看钱包，
    两个同名用户里只有一个有钱包也算不止一个；都不猜。接口一次最多回 20 条，满 20 条时规则不变。
    接口拒绝这个名字（429、403 以外的 4xx）、回应的形状不认识（不是 JSON、最外层不是对象、profiles 不是列表）是 refused：
    不能当成“没有这个人”。429、403、5xx 抛 BadAnswer，连不上抛 NetworkError：这次没有问成。"""
    resp = http.get(search_url, params={"q": handle, "search_profiles": "true", "limit_per_type": 20},
                    retry_statuses=NO_RETRY)
    if resp.status_code != 200:
        problem = BadAnswer(f"用户搜索接口返回 HTTP {resp.status_code}", resp)
        if problem.refused:
            return None, "refused"
        raise problem
    try:
        data = resp.json()
    except ValueError:
        return None, "refused"
    if not isinstance(data, dict):
        return None, "refused"
    profiles = data.get("profiles")
    if profiles is None:                                   # 没有这个键或是 null：没有搜到用户
        profiles = []
    if not isinstance(profiles, list):
        return None, "refused"
    owners = {str(p.get("proxyWallet") or "").strip().lower() for p in profiles
              if isinstance(p, dict) and str(p.get("name") or "").lower() == handle.lower()}
    if len(owners) > 1:
        return None, "ambiguous"
    wallet = next(iter(owners), "")
    return (wallet, "resolved") if is_wallet(wallet) else (None, "not_found")


# ---- 查询缓存（link_cache.json）

NEGATIVE = ("not_found", "ambiguous", "refused")           # 这几种结果有期限：对方以后可能改名、注册，或者不再拒绝


def _age_days(stamp: object, now: datetime) -> float | None:
    try:
        then = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (now - then).total_seconds() / 86400


def link_target(hit: object) -> str:
    """缓存里一个短链接的结果 → 目标地址。没有这个短链接、被拒绝、还没问过的，都是空字符串。"""
    return hit if isinstance(hit, str) else ""


def read_cache(path: str | Path, negative_days: float, now: datetime | None = None) -> tuple[dict, dict[str, dict]]:
    """读缓存并逐项校验，返回（短链接 → 目标，用户名 → {wallet, status, checked_at}）。读不了、不合格的都当作没有缓存：

    - 最外层必须是对象；短链接的目标是字符串（空字符串表示“没有这个短链接”），或者被拒绝的
      {"status": "refused", "checked_at": …}。
    - 用户名条目：resolved 的钱包必须是合法地址；not_found / ambiguous / refused 的钱包必须为空。别的状态一律不认。
    - 否定结果要有查询时间，超过 negative_days 天（或时间在未来）的作废，下次重新问。"""
    now = now or datetime.now(timezone.utc)

    def fresh(stamp: object) -> bool:
        age = _age_days(stamp, now)
        return age is not None and -1 <= age <= negative_days
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    data = data if isinstance(data, dict) else {}
    raw_links = data.get("links") if isinstance(data.get("links"), dict) else {}
    raw_handles = data.get("handles") if isinstance(data.get("handles"), dict) else {}
    links: dict[str, str | dict] = {}
    for key, hit in raw_links.items():
        if isinstance(hit, str):
            links[key] = hit
        elif isinstance(hit, dict) and hit.get("status") == "refused" and fresh(hit.get("checked_at")):
            links[key] = {"status": "refused", "checked_at": hit["checked_at"]}
    handles: dict[str, dict] = {}
    for key, hit in raw_handles.items():
        if not isinstance(key, str) or not isinstance(hit, dict):
            continue
        wallet, status, stamp = hit.get("wallet"), hit.get("status"), hit.get("checked_at")
        if status == "resolved" and is_wallet(wallet):
            handles[key] = {"wallet": wallet, "status": status, "checked_at": stamp if isinstance(stamp, str) else ""}
        elif status in NEGATIVE and wallet == "" and fresh(stamp):
            handles[key] = {"wallet": "", "status": status, "checked_at": stamp}
    return links, handles


def dump_cache(links: Mapping[str, str | dict], handles: Mapping[str, dict]) -> str:
    return json.dumps({"links": dict(links), "handles": dict(handles)}, ensure_ascii=False, indent=1, sort_keys=True)


def build_leads(text_rows: list[dict], profiles: list[dict]) -> list[dict]:
    """把正文里写明的地址和个人主页得到的地址合成一张线索表。profiles 的每一项：
    {kind, value, wallet, status, profile_url, short_link, docs}。"""
    rows: dict[tuple[str, str, str], dict] = {}
    for r in text_rows:
        if not is_wallet(r["wallet"]):                     # 线索文件的 wallet 列会直接交给别的程序：只放格式正确的地址
            continue
        rows[(r["wallet"], "text", r["source_url"])] = {
            "wallet": r["wallet"], "via": "text", "handle": "", "profile_url": "", "short_link": "",
            "source_url": r["source_url"], "author": r["author"], "published_at": r["published_at"]}
    for p in profiles:
        if not is_wallet(p.get("wallet")):
            continue
        via = "link" if p["kind"] == "wallet" else "profile"
        for doc in p["docs"]:
            key = (p["wallet"], via, _source(doc))
            rows.setdefault(key, {
                "wallet": p["wallet"], "via": via, "handle": p["value"] if p["kind"] == "handle" else "",
                "profile_url": p["profile_url"], "short_link": p["short_link"], "source_url": _source(doc),
                "author": doc.author_handle or doc.author_name or "", "published_at": doc.published_at or ""})
    return sorted(rows.values(), key=lambda r: (r["wallet"], r["via"], r["source_url"]))
