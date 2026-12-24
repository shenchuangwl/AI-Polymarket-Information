"""默认适配器：X 官方嵌入接口（免密钥）。只能拿到作者、日期和可能被截断的文字，完整度标 partial。"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime

from bs4 import BeautifulSoup, NavigableString, Tag

from ..http import Http
from ..model import Block, Document, Span, now_iso
from .urls import XUrl, parse_x_url

DEFAULT_ENDPOINT = "https://publish.x.com/oembed"
_TCO = re.compile(r"^https?://t\.co/\w+$")


def _kind(text: str) -> str:
    return {"@": "mention", "#": "hashtag", "$": "cashtag"}.get(text[:1], "link")


def _spans_from_p(p: Tag) -> list[Span]:
    spans: list[Span] = []
    for node in p.children:
        if isinstance(node, NavigableString):
            spans.append(Span(str(node)))
        elif isinstance(node, Tag):
            if node.name == "br":
                spans.append(Span("\n"))
            elif node.name == "a":
                text = node.get_text()
                spans.append(Span(text, link=node.get("href"), kind=_kind(text)))
            else:
                spans.append(Span(node.get_text()))
    return [s for s in spans if s.text]


def _parse_date(text: str) -> str | None:
    try:
        return datetime.strptime(text.strip(), "%B %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def status_doc(xurl: XUrl, status: str, note: str = "", http_status: int | None = None,
               adapter: str = "oembed") -> Document:
    """没有正文的结果（不可用、不存在、不是帖子、出错）也用 Document 表示，状态写清楚。"""
    doc_id = xurl.post_id or "url-" + hashlib.sha256(xurl.original.encode()).hexdigest()[:12]
    doc = Document(doc_id=doc_id, source_type="x_post", url=xurl.canonical or xurl.original, status=status,
                   adapter=adapter, completeness="partial", fetched_at=now_iso(), author_handle=xurl.user)
    if note:
        doc.warnings.append(note)
    if http_status is not None:
        doc.extra["http_status"] = http_status
    return doc


def fetch_oembed(http: Http, url: str | XUrl, endpoint: str = DEFAULT_ENDPOINT) -> Document:
    xurl = url if isinstance(url, XUrl) else parse_x_url(url)
    if xurl.kind != "post":
        return status_doc(xurl, "not_a_post", xurl.reason)
    # 403 表示作者限制：不重试。429、5xx 由 Http 按服务端提示退避。
    resp = http.get(endpoint, params={"omit_script": "1", "dnt": "1", "url": xurl.canonical})
    code = resp.status_code
    if code == 403:
        return status_doc(xurl, "unavailable", "嵌入接口返回 403：作者限制了嵌入或帖子受保护", code)
    if code == 404:
        return status_doc(xurl, "not_found", "嵌入接口返回 404：帖子不存在或已删除", code)
    if code != 200:
        return status_doc(xurl, "error", f"嵌入接口返回 HTTP {code}", code)
    try:
        data = resp.json()
    except ValueError:
        return status_doc(xurl, "error", "嵌入接口返回的不是 JSON", code)
    if not isinstance(data, dict):
        return status_doc(xurl, "error", "嵌入接口返回的内容格式不对（不是对象）", code)
    html = data.get("html") or ""
    if not isinstance(html, str) or not html.strip():
        return status_doc(xurl, "error", "嵌入接口返回了空内容", code)
    soup = BeautifulSoup(html, "html.parser")
    quote = soup.find("blockquote")
    p = quote.find("p") if quote else None
    spans = _spans_from_p(p) if p else []
    author_url = data.get("author_url") or ""
    handle = author_url.rstrip("/").rsplit("/", 1)[-1] if author_url else xurl.user
    published = None
    if quote:
        links = [a for a in quote.find_all("a") if a.parent is quote]
        if links:
            published = _parse_date(links[-1].get_text())
    doc = Document(doc_id=xurl.post_id, source_type="x_post",
                   url=f"https://x.com/{handle or xurl.user}/status/{xurl.post_id}", status="ok", adapter="oembed",
                   completeness="partial", author_name=data.get("author_name"), author_handle=handle,
                   published_at=published, fetched_at=now_iso(), extra={"http_status": code})
    if spans:
        doc.blocks.append(Block("paragraph", spans))
    text = "".join(s.text for s in spans).strip()
    if not text:
        doc.warnings.append("嵌入接口没有返回文字")
    elif _TCO.match(text):
        doc.flags.append("article_link_only")
        doc.warnings.append("这是长文（Article）或纯链接帖：嵌入接口只给了一个短链接，没有正文。"
                            "要完整内容，请在浏览器里打开帖子另存为 .mhtml，再用 --html 交给本工具")
    doc.flags.append("text_may_be_truncated")
    return doc
