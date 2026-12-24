"""从资料库里提取钱包地址 → wallet_mentions.csv。交易哈希（64 位）、已知合约地址、
区块浏览器 /token/ 和 /tx/ 链接里的地址不会混进来。0x 和 0X 开头的都认，统一成小写。

钱包线索（wallet_leads.csv）在此之外再做两步，都要联网、都只读公开内容、不用登录：
1. 帖子里的短链接（t.co）只读第一跳，看它指向哪里；指向 Polymarket 个人主页的留下。
2. 个人主页是 /profile/<地址> 或 /@<地址>-<数字> 的，地址就在链接里；是 /@<用户名> 的，
   用 Polymarket 公开的用户搜索按名字查，只有恰好一个同名用户时才采用它的钱包地址。"""

from __future__ import annotations

import html
import re
from typing import Iterable, Mapping
from urllib.parse import urljoin, urlsplit

from .http import Http
from .log import redact
from .model import Document, now_iso

FIELDS = ["wallet", "source_url", "source_type", "author", "published_at", "context", "first_seen_at"]
_ADDR = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_NOT_A_WALLET = re.compile(r"/(?:token|tx)/$", re.I)       # 区块浏览器的代币页、交易页：路径里的是合约地址或哈希


def is_wallet(value: str) -> bool:
    return bool(re.fullmatch(r"0x[0-9a-f]{40}", value))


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


def expand(http: Http, link: str) -> str | None:
    """短链接指向哪里。只发一次请求、只读第一跳，不去访问它指向的网站。查不到（404 等）返回 None；
    连不上抛 NetworkError，由调用方计数。不是短链接的一律拒绝（不拿任意地址去发请求）。"""
    parts = urlsplit(link)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in SHORT_HOSTS:
        raise ValueError(f"不是短链接：{redact(link)[:60]}")
    resp = http.request("GET", link, follow_redirects=False)
    if 300 <= resp.status_code < 400:
        target = resp.headers.get("Location") or ""
        return urljoin(link, target) if target else None
    if resp.status_code == 200:                            # 对浏览器它回一个带 meta refresh 的页面
        m = _META_REFRESH.search(resp.text) or _JS_REPLACE.search(resp.text)
        if m:
            return html.unescape(m.group(1).replace("\\/", "/"))
    return None


def resolve_handle(http: Http, search_url: str, handle: str) -> tuple[str | None, str]:
    """用户名 → (钱包地址, 状态)。状态：resolved | not_found | ambiguous | failed。
    只认名字完全相同（不分大小写）的用户；一个都没有是 not_found，不止一个是 ambiguous，都不猜。"""
    resp = http.get(search_url, params={"q": handle, "search_profiles": "true", "limit_per_type": 20})
    if resp.status_code != 200:
        return None, "failed"
    try:
        profiles = (resp.json() or {}).get("profiles") or []
    except ValueError:
        return None, "failed"
    same = {str(p.get("proxyWallet") or "").lower() for p in profiles
            if isinstance(p, dict) and str(p.get("name") or "").lower() == handle.lower()}
    same = {w for w in same if is_wallet(w)}
    if len(same) == 1:
        return same.pop(), "resolved"
    return None, ("ambiguous" if same else "not_found")


def build_leads(text_rows: list[dict], profiles: list[dict]) -> list[dict]:
    """把正文里写明的地址和个人主页得到的地址合成一张线索表。profiles 的每一项：
    {kind, value, wallet, status, profile_url, short_link, docs}。"""
    rows: dict[tuple[str, str, str], dict] = {}
    for r in text_rows:
        rows[(r["wallet"], "text", r["source_url"])] = {
            "wallet": r["wallet"], "via": "text", "handle": "", "profile_url": "", "short_link": "",
            "source_url": r["source_url"], "author": r["author"], "published_at": r["published_at"]}
    for p in profiles:
        if not p.get("wallet"):
            continue
        via = "link" if p["kind"] == "wallet" else "profile"
        for doc in p["docs"]:
            key = (p["wallet"], via, _source(doc))
            rows.setdefault(key, {
                "wallet": p["wallet"], "via": via, "handle": p["value"] if p["kind"] == "handle" else "",
                "profile_url": p["profile_url"], "short_link": p["short_link"], "source_url": _source(doc),
                "author": doc.author_handle or doc.author_name or "", "published_at": doc.published_at or ""})
    return sorted(rows.values(), key=lambda r: (r["wallet"], r["via"], r["source_url"]))
