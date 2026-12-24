"""导入本地 Markdown（例如 Notion 导出、另存的官方文档段落、已有的路线文档），保留来源。

文件开头可以写一段元数据（两行 --- 之间，每行 键: 值），支持的键：
source / 来源（原文网址）、author / 作者、handle / 账号、date / 日期、title / 标题。
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from ..model import Block, Document, Span, now_iso

_META_KEYS = {"source": "url", "来源": "url", "url": "url", "author": "author_name", "作者": "author_name",
              "handle": "author_handle", "账号": "author_handle", "date": "published_at", "日期": "published_at",
              "published_at": "published_at", "title": "title", "标题": "title"}
_INLINE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)|\[([^\]]+)\]\(([^)\s]+)\)|\*\*([^*]+)\*\*|(?<!\*)\*([^*\n]+)\*(?!\*)")
_LIST = re.compile(r"^\s*(?:[-*+]|(\d+)[.)])\s+(.*)$")


def inline_spans(text: str) -> list[Span]:
    spans: list[Span] = []
    pos = 0
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            spans.append(Span(text[pos:m.start()]))
        if m.group(2):                                    # 行内图片：保留为链接
            spans.append(Span(m.group(1) or "图片", link=m.group(2), kind="link"))
        elif m.group(4):
            label = m.group(3)
            kind = {"@": "mention", "#": "hashtag", "$": "cashtag"}.get(label[:1], "link")
            spans.append(Span(label, link=m.group(4), kind=kind))
        elif m.group(5):
            spans.append(Span(m.group(5), bold=True))
        elif m.group(6):
            spans.append(Span(m.group(6), italic=True))
        pos = m.end()
    if pos < len(text):
        spans.append(Span(text[pos:]))
    return [s for s in spans if s.text]


def _front_matter(lines: list[str]) -> tuple[dict, int]:
    if not lines or lines[0].strip() != "---":
        return {}, 0
    meta: dict[str, str] = {}
    for i in range(1, min(len(lines), 40)):
        if lines[i].strip() == "---":
            return meta, i + 1
        m = re.match(r"^([^:：]*)[:：](.*)$", lines[i])     # 半角、全角冒号哪个在前就按哪个分，值里可以再有冒号（网址、时间）
        key, value = (m.group(1), m.group(2)) if m else (lines[i], "")
        field = _META_KEYS.get(key.strip().lower())
        if field and value.strip():
            meta[field] = value.strip()
    return {}, 0


def parse_markdown(text: str) -> tuple[dict, list[Block]]:
    lines = text.replace("\r\n", "\n").split("\n")
    meta, start = _front_matter(lines)
    blocks: list[Block] = []
    para: list[str] = []
    code: list[str] | None = None

    def flush() -> None:
        if para:
            joined = " ".join(p.strip() for p in para).strip()
            if joined:
                blocks.append(Block("paragraph", inline_spans(joined)))
            para.clear()

    for raw in lines[start:]:
        line = raw.rstrip()
        if code is not None:
            if line.strip().startswith("```"):
                blocks.append(Block("code", [Span("\n".join(code))]))
                code = None
            else:
                code.append(raw)
            continue
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            code = []
            continue
        if not stripped:
            flush()
            continue
        if re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", stripped):
            flush()
            blocks.append(Block("divider"))
            continue
        h = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if h:
            flush()
            level = min(len(h.group(1)), 3)
            blocks.append(Block(f"heading{level}", inline_spans(h.group(2).strip())))
            continue
        if stripped.startswith(">"):
            flush()
            blocks.append(Block("quote", inline_spans(stripped.lstrip("> ").strip())))
            continue
        m = _LIST.match(line)
        if m:
            flush()
            blocks.append(Block("numbered" if m.group(1) else "bulleted", inline_spans(m.group(2).strip())))
            continue
        if stripped.startswith("|"):
            flush()
            if not re.fullmatch(r"\|?[\s:|-]+\|?", stripped):
                cells = [c.strip() for c in stripped.strip("|").split("|")]
                blocks.append(Block("paragraph", inline_spans(" | ".join(cells))))
            continue
        img = re.fullmatch(r"!\[([^\]]*)\]\((\S+)\)", stripped)
        if img:
            flush()
            blocks.append(Block("image", url=img.group(2), note=img.group(1) or None))
            continue
        para.append(line)
    flush()
    if code is not None:
        blocks.append(Block("code", [Span("\n".join(code))]))
    blocks = [b for b in blocks if b.type in ("divider", "image") or b.text().strip()]
    return meta, blocks


def import_markdown(path: str | os.PathLike, *, source_url: str | None = None, author: str | None = None,
                    handle: str | None = None, published_at: str | None = None) -> Document:
    p = Path(path)
    data = p.read_bytes()
    meta, blocks = parse_markdown(data.decode("utf-8", "replace"))
    title = meta.get("title")
    if not title:
        first = next((b for b in blocks if b.type == "heading1"), None)
        title = first.text().strip() if first is not None else p.stem
    doc = Document(doc_id="md-" + hashlib.sha256(data).hexdigest()[:12], source_type="markdown",
                   url=source_url or meta.get("url"), adapter="markdown", completeness="full", title=title,
                   author_name=author or meta.get("author_name"), author_handle=handle or meta.get("author_handle"),
                   published_at=published_at or meta.get("published_at"), fetched_at=now_iso(), blocks=blocks,
                   source_sha256=hashlib.sha256(data).hexdigest(), extra={"file_name": p.name})
    if not doc.url:
        doc.warnings.append("没有写来源网址：在文件开头的元数据里加 source: <网址>，或用 --source-url 指定")
    return doc
