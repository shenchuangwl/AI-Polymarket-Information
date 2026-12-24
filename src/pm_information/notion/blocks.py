"""Document → Notion 块。

页面顺序：原帖链接 → 原帖的嵌入块 → 分隔线 → 正文（按原顺序，被引用的帖子留在原位）→ 元数据。
视频必须以视频的形式出现：有 mp4 地址用视频块；没有时用嵌入原帖的块加说明，不用封面图片代替。
长度按 UTF-16 编码单元计（Notion 的算法）：基本平面以外的字符一个算两个，切分时不把一对拆开。
"""

from __future__ import annotations

from typing import Any

from ..model import Block, Document, Span

MAX_CHILDREN = 100
MAX_TEXT = 2000
MAX_RICH_ITEMS = 100
VIDEO_NOTE = "视频，封面见原帖"
GIF_NOTE = "GIF 动图，见原帖"

_TEXT_MAP = {"heading1": "heading_1", "heading2": "heading_2", "heading3": "heading_3", "paragraph": "paragraph",
             "bulleted": "bulleted_list_item", "numbered": "numbered_list_item", "quote": "quote",
             "unknown": "paragraph"}


def _is_http(url: str | None) -> bool:
    return bool(url) and url.startswith(("http://", "https://"))


def units(text: str) -> int:
    """UTF-16 编码单元数。"""
    return len(text) if text.isascii() else len(text.encode("utf-16-le", "surrogatepass")) // 2


def split_units(text: str, limit: int) -> list[str]:
    """切成每段不超过 limit 个 UTF-16 编码单元的几段；占两个单元的字符整个留在同一段里。空文字返回空列表。"""
    if not text:
        return []
    if text.isascii():
        return [text[i:i + limit] for i in range(0, len(text), limit)]
    out: list[str] = []
    start = used = 0
    for i, ch in enumerate(text):
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit:
            out.append(text[start:i])
            start, used = i, 0
        used += width
    out.append(text[start:])
    return out


def rich_text(spans: list[Span], max_text: int = MAX_TEXT) -> list[dict]:
    items: list[dict] = []
    for s in spans:
        for chunk in split_units(s.text, max_text):
            item: dict[str, Any] = {"type": "text", "text": {"content": chunk}}
            if _is_http(s.link):
                item["text"]["link"] = {"url": s.link}
            if s.bold or s.italic:
                item["annotations"] = {"bold": s.bold, "italic": s.italic}
            items.append(item)
    return items


def _plain(text: str, max_text: int = MAX_TEXT, link: str | None = None) -> list[dict]:
    return rich_text([Span(text, link=link)], max_text)


def _text_blocks(kind: str, spans: list[Span], max_text: int) -> list[dict]:
    """一个文字块；富文本超过 100 段时拆成多个同类型的块。"""
    items = rich_text(spans, max_text)
    out = []
    for i in range(0, max(len(items), 1), MAX_RICH_ITEMS):
        out.append({"object": "block", "type": kind, kind: {"rich_text": items[i:i + MAX_RICH_ITEMS]}})
    return out


def _paragraph(text: str, max_text: int, link: str | None = None) -> dict:
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": _plain(text, max_text, link)}}


def _embed(url: str) -> dict:
    return {"object": "block", "type": "embed", "embed": {"url": url}}


def _divider() -> dict:
    return {"object": "block", "type": "divider", "divider": {}}


def _external(kind: str, url: str) -> dict:
    return {"object": "block", "type": kind, kind: {"type": "external", "external": {"url": url}}}


def _media(b: Block, post_url: str | None, max_text: int, embed_already: bool = False) -> list[dict]:
    if b.type == "image":
        return [_external("image", b.url)] if _is_http(b.url) else []
    if _is_http(b.url):                                    # 视频或 GIF，有 mp4 地址
        return [_external("video", b.url)]
    note = VIDEO_NOTE if b.type == "video" else GIF_NOTE
    out = []
    if _is_http(post_url) and not embed_already:
        out.append(_embed(post_url))
    out.append(_paragraph(note, max_text))
    return out


def _body(b: Block, doc: Document, max_text: int) -> list[dict]:
    if b.type in _TEXT_MAP:
        return _text_blocks(_TEXT_MAP[b.type], b.spans, max_text)
    if b.type == "code":                                   # 超过 100 段富文本的代码块拆成几个代码块
        items = _plain(b.text(), max_text)
        return [{"object": "block", "type": "code",
                 "code": {"rich_text": items[i:i + MAX_RICH_ITEMS], "language": "plain text"}}
                for i in range(0, max(len(items), 1), MAX_RICH_ITEMS)]
    if b.type in ("image", "video", "gif"):
        return _media(b, doc.url, max_text)
    if b.type == "divider":
        return [_divider()]
    if b.type == "embedded_post" and b.child is not None:
        c = b.child
        out: list[dict] = []
        embedded = _is_http(c.url)
        if embedded:
            out.append(_embed(c.url))
        head = f"引用帖 @{c.author_handle or '?'}"
        if c.published_at:
            head += f" · {c.published_at}"
        if "text_truncated" in c.flags:
            head += "（保存的网页里正文被折叠，完整内容见引用帖）"
        out += _text_blocks("quote", [Span(head, bold=True)], max_text)
        for cb in c.blocks:
            if cb.type in _TEXT_MAP or cb.type == "code":
                out += _text_blocks("quote", cb.spans, max_text)
            elif cb.type in ("image", "video", "gif"):
                out += _media(cb, c.url, max_text, embed_already=embedded)
            elif cb.type == "embedded_post" and cb.child is not None and _is_http(cb.child.url):
                out.append(_embed(cb.child.url))
        return out
    return []


def doc_to_blocks(doc: Document, max_text: int = MAX_TEXT) -> list[dict]:
    out: list[dict] = []
    if _is_http(doc.url):
        out.append(_paragraph(doc.url, max_text, link=doc.url))
        out.append(_embed(doc.url))
    out.append(_divider())
    if doc.cover is not None and _is_http(doc.cover.url):
        out.append(_external("image", doc.cover.url))
    for b in doc.blocks:
        out += _body(b, doc, max_text)
    out.append(_divider())
    meta = [f"作者：{doc.author_name or ''} (@{doc.author_handle or '?'})",
            f"发布时间：{doc.published_at or '未知'}",
            f"获取时间：{doc.fetched_at or '未知'}",
            f"完整度：{doc.completeness}（适配器：{doc.adapter}）"]
    if doc.flags:
        meta.append("标记：" + "、".join(doc.flags))
    meta += [f"告警：{w}" for w in doc.warnings]
    for line in meta:
        out += _text_blocks("bulleted_list_item", [Span(line)], max_text)
    return out


def page_title(doc: Document, max_text: int = MAX_TEXT) -> str:
    title = doc.title or doc.plain_text(include_children=False).strip().split("\n")[0] or f"帖子 {doc.doc_id}"
    title = " ".join(title.split())
    prefix = f"@{doc.author_handle}：" if doc.author_handle else ""
    return (split_units(prefix + title, min(max_text, 200)) or [""])[0]


def batches(children: list[dict], size: int = MAX_CHILDREN) -> list[list[dict]]:
    return [children[i:i + size] for i in range(0, len(children), size)] or [[]]


def build_requests(doc: Document, parent: dict, title_prop: str = "title", *, max_children: int = MAX_CHILDREN,
                   max_text: int = MAX_TEXT) -> list[dict]:
    """将要发送的全部请求（dry-run 输出的就是它）。追加请求里的 {page_id} 在建页之后替换。"""
    children = doc_to_blocks(doc, max_text)
    parts = batches(children, max_children)
    reqs = [{"method": "POST", "path": "/pages",
             "json": {"parent": parent,
                      "properties": {title_prop: {"title": _plain(page_title(doc, max_text), max_text)}},
                      "children": parts[0]}}]
    for part in parts[1:]:
        reqs.append({"method": "PATCH", "path": "/blocks/{page_id}/children", "json": {"children": part}})
    return reqs


def validate_requests(reqs: list[dict], *, max_children: int = MAX_CHILDREN, max_text: int = MAX_TEXT) -> list[str]:
    """检查每次请求的子块数、每段富文本的长度、每个块的富文本段数。返回问题列表（空表示全部满足）。"""
    problems: list[str] = []
    for i, req in enumerate(reqs):
        children = req["json"].get("children") or []
        if len(children) > max_children:
            problems.append(f"第 {i + 1} 个请求有 {len(children)} 个子块，超过 {max_children}")
        for j, block in enumerate(children):
            body = block.get(block.get("type", ""), {})
            items = body.get("rich_text") or []
            if len(items) > MAX_RICH_ITEMS:
                problems.append(f"第 {i + 1} 个请求第 {j + 1} 个块有 {len(items)} 段富文本，超过 {MAX_RICH_ITEMS}")
            for item in items:
                if units(item["text"]["content"]) > max_text:
                    problems.append(f"第 {i + 1} 个请求第 {j + 1} 个块有一段富文本超过 {max_text} 字符")
            for key in ("embed",):
                if block.get("type") == key and not _is_http(body.get("url")):
                    problems.append(f"第 {i + 1} 个请求第 {j + 1} 个块的地址无效")
    return problems


def summarize(children: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for b in children:
        counts[b["type"]] = counts.get(b["type"], 0) + 1
    return counts
