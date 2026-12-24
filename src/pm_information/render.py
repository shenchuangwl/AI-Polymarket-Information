"""Document → Markdown（本地阅读用）。顺序与原文一致，嵌入帖留在原来的位置。"""

from __future__ import annotations

import re

from .model import Block, Document, Span


def _span(s: Span) -> str:
    text = s.text
    if not text:
        return ""
    if s.link and text.strip():
        return f"[{text}]({s.link})"
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    core = text.strip()
    if core and s.bold:
        core = f"**{core}**"
    if core and s.italic:
        core = f"*{core}*"
    return lead + core + trail


def spans_md(spans: list[Span]) -> str:
    return "".join(_span(s) for s in spans)


def _block(b: Block, out: list[str], counter: list[int]) -> None:
    text = spans_md(b.spans)
    if b.type != "numbered":
        counter[0] = 0
    if b.type not in ("bulleted", "numbered") and out and re.match(r"^(?:- |\d+\. )", out[-1]):
        out.append("")                                    # 列表结束后空一行，后面的内容才不会被并进列表项
    if b.type == "heading1":
        out += [f"# {text}", ""]
    elif b.type == "heading2":
        out += [f"## {text}", ""]
    elif b.type == "heading3":
        out += [f"### {text}", ""]
    elif b.type == "bulleted":
        out.append(f"- {text}")
    elif b.type == "numbered":
        counter[0] += 1
        out.append(f"{counter[0]}. {text}")
    elif b.type == "quote":
        out += ["> " + text.replace("\n", "\n> "), ""]
    elif b.type == "code":
        out += ["```", b.text(), "```", ""]
    elif b.type == "image":
        out += [f"![图片 {b.media_id or ''}]({b.url or ''})", ""]
    elif b.type in ("video", "gif"):
        label = "视频" if b.type == "video" else "GIF"
        where = b.url or "没有可下载地址，见原帖"
        out += [f"[{label} {b.media_id or ''}]（{where}）", ""]
    elif b.type == "embedded_post" and b.child is not None:
        c = b.child
        head = f"> 引用帖 @{c.author_handle or '?'}"
        if c.published_at:
            head += f" · {c.published_at}"
        if c.url:
            head += f" · {c.url}"
        out.append(head)
        inner: list[str] = []
        cnt = [0]
        for cb in c.blocks:
            _block(cb, inner, cnt)
        out += ["> " + line if line else ">" for line in inner]
        out.append("")
    elif b.type == "divider":
        out += ["---", ""]
    else:
        out += [text, ""]


def to_markdown(doc: Document) -> str:
    out: list[str] = []
    out.append(f"# {doc.title or ('帖子 ' + doc.doc_id)}")
    out.append("")
    if doc.url:
        out.append(f"原帖：{doc.url}")
    meta = [f"作者：{doc.author_name or ''} (@{doc.author_handle})" if doc.author_handle else None,
            f"发布时间：{doc.published_at}" if doc.published_at else None,
            f"获取时间：{doc.fetched_at}" if doc.fetched_at else None,
            f"适配器：{doc.adapter}；完整度：{doc.completeness}"]
    out += [m for m in meta if m]
    if doc.flags:
        out.append("标记：" + "、".join(doc.flags))
    for w in doc.warnings:
        out.append(f"告警：{w}")
    out += ["", "---", ""]
    counter = [0]
    if doc.cover is not None:
        _block(doc.cover, out, counter)
    for b in doc.blocks:
        _block(b, out, counter)
    text = "\n".join(out).rstrip() + "\n"
    return text
