"""官方 API 适配器（需要 X_BEARER_TOKEN，按量计费）。只在用户明确写 --adapter api 或执行 x search 时调用。"""

from __future__ import annotations

from ..http import Http
from ..model import Block, Document, Span, now_iso
from .urls import XUrl, parse_x_url, post_url

DEFAULT_BASE = "https://api.x.com/2"
POST_PARAMS = {
    "tweet.fields": "created_at,author_id,note_tweet,article,entities,attachments,referenced_tweets",
    "expansions": "author_id,attachments.media_keys,referenced_tweets.id,referenced_tweets.id.author_id",
    "media.fields": "type,url,preview_image_url,variants,media_key",
    "user.fields": "username,name",
}


class XApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _best_mp4(media: dict) -> str | None:
    variants = [v for v in media.get("variants") or [] if v.get("content_type") == "video/mp4" and v.get("url")]
    if not variants:
        return None
    return max(variants, key=lambda v: v.get("bit_rate") or 0)["url"]


def _media_block(media: dict) -> Block | None:
    kind = media.get("type")
    key = media.get("media_key")
    if kind == "photo" and media.get("url"):
        return Block("image", media_id=key, url=media["url"])
    if kind in ("video", "animated_gif"):
        url = _best_mp4(media)
        block = Block("gif" if kind == "animated_gif" else "video", media_id=key, url=url,
                      poster=media.get("preview_image_url"))
        if url is None:
            block.note = "接口没有返回 mp4 地址，请在原帖中观看"
        return block
    return None


def _paragraphs(text: str) -> list[Block]:
    return [Block("paragraph", [Span(p)]) for p in (x.strip() for x in text.split("\n\n")) if p]


def document_from_payload(payload: dict, xurl: XUrl | None = None) -> Document:
    """把 /2/tweets/<id> 的返回转换成 Document（独立成函数，方便离线测试）。"""
    data = payload.get("data") or {}
    includes = payload.get("includes") or {}
    users = {u["id"]: u for u in includes.get("users") or [] if "id" in u}
    media = {m["media_key"]: m for m in includes.get("media") or [] if "media_key" in m}
    posts = {t["id"]: t for t in includes.get("tweets") or [] if "id" in t}
    author = users.get(data.get("author_id") or "", {})
    pid = str(data.get("id") or (xurl.post_id if xurl else ""))
    handle = author.get("username") or (xurl.user if xurl else None)
    doc = Document(doc_id=pid, source_type="x_post", url=post_url(handle, pid), adapter="api", completeness="full",
                   author_name=author.get("name"), author_handle=handle, published_at=data.get("created_at"),
                   fetched_at=now_iso())
    article = data.get("article") or {}
    if article:
        doc.source_type = "x_article"
        doc.title = article.get("title")
        body = article.get("plain_text") or article.get("preview_text") or ""
        doc.blocks += _paragraphs(body)
        if not article.get("plain_text"):
            doc.completeness = "partial"
            doc.warnings.append("接口只返回了长文摘要，没有正文")
        # 接口没有给出图文的先后顺序：媒体统一放在文字之后，并如实标注
        doc.flags.append("order_unverified")
    else:
        text = (data.get("note_tweet") or {}).get("text") or data.get("text") or ""
        doc.blocks += _paragraphs(text)
    for key in (data.get("attachments") or {}).get("media_keys") or []:
        block = _media_block(media.get(key) or {})
        if block is not None:
            doc.blocks.append(block)
    for ref in data.get("referenced_tweets") or []:
        if ref.get("type") != "quoted":
            continue
        q = posts.get(ref.get("id") or "")
        if not q:
            doc.warnings.append(f"引用帖 {ref.get('id')} 的内容接口没有返回")
            continue
        qa = users.get(q.get("author_id") or "", {})
        child = Document(doc_id=str(q["id"]), source_type="x_post", url=post_url(qa.get("username"), str(q["id"])),
                         adapter="api", completeness="full", author_name=qa.get("name"),
                         author_handle=qa.get("username"), published_at=q.get("created_at"))
        child.blocks += _paragraphs((q.get("note_tweet") or {}).get("text") or q.get("text") or "")
        for key in (q.get("attachments") or {}).get("media_keys") or []:
            block = _media_block(media.get(key) or {})
            if block is not None:
                child.blocks.append(block)
        doc.blocks.append(Block("embedded_post", child=child))
    return doc


def fetch_post(http: Http, token: str, url: str | XUrl, base: str = DEFAULT_BASE) -> Document:
    xurl = url if isinstance(url, XUrl) else parse_x_url(url)
    if xurl.kind != "post":
        raise XApiError(xurl.reason or "不是帖子地址")
    resp = http.get(f"{base}/tweets/{xurl.post_id}", params=POST_PARAMS, headers=_auth(token))
    if resp.status_code in (401, 403):
        raise XApiError(f"X 官方 API 拒绝了请求（HTTP {resp.status_code}）：请检查 X_BEARER_TOKEN 和账户余额",
                        resp.status_code)
    if resp.status_code != 200:
        raise XApiError(f"X 官方 API 返回 HTTP {resp.status_code}", resp.status_code)
    payload = resp.json()
    if not payload.get("data"):
        detail = "; ".join(e.get("detail", "") for e in payload.get("errors") or [])
        doc = Document(doc_id=xurl.post_id, source_type="x_post", url=xurl.canonical, status="not_found",
                       adapter="api", fetched_at=now_iso())
        doc.warnings.append(detail or "接口没有返回这条帖子")
        return doc
    return document_from_payload(payload, xurl)


def search_recent(http: Http, token: str, query: str, max_results: int = 20, base: str = DEFAULT_BASE) -> list[dict]:
    """最近 7 天搜索。返回 [{post_id, url, author, text, created_at}]。"""
    max_results = max(10, min(int(max_results), 100))
    resp = http.get(f"{base}/tweets/search/recent", headers=_auth(token),
                    params={"query": query, "max_results": str(max_results), "tweet.fields": "created_at,author_id",
                            "expansions": "author_id", "user.fields": "username,name"})
    if resp.status_code in (401, 403):
        raise XApiError(f"X 官方 API 拒绝了请求（HTTP {resp.status_code}）：请检查 X_BEARER_TOKEN 和账户余额",
                        resp.status_code)
    if resp.status_code != 200:
        raise XApiError(f"X 官方 API 返回 HTTP {resp.status_code}", resp.status_code)
    payload = resp.json()
    users = {u["id"]: u for u in (payload.get("includes") or {}).get("users") or []}
    out = []
    for t in payload.get("data") or []:
        user = users.get(t.get("author_id") or "", {})
        out.append({"post_id": str(t["id"]), "url": post_url(user.get("username"), str(t["id"])),
                    "author": user.get("username"), "text": t.get("text") or "", "created_at": t.get("created_at")})
    return out
