"""统一内容模型：Document / Block / Span（富文本）。三个 X 适配器和 Markdown 导入都输出它。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

STATUSES = ("ok", "unavailable", "not_found", "not_a_post", "error")
TEXT_TYPES = ("heading1", "heading2", "heading3", "paragraph", "bulleted", "numbered", "quote", "code", "unknown")
MEDIA_TYPES = ("image", "video", "gif")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    link: str | None = None
    kind: str = "text"            # text | mention | hashtag | cashtag | link


@dataclass
class Block:
    type: str                     # TEXT_TYPES + MEDIA_TYPES + embedded_post | divider
    spans: list[Span] = field(default_factory=list)
    media_id: str | None = None
    url: str | None = None        # 图片原图地址；视频的 mp4 地址（没有可下载地址时为空）
    poster: str | None = None     # 视频/GIF 的封面，只作记录，不当图片保存
    child: "Document | None" = None
    note: str | None = None

    def text(self) -> str:
        return "".join(s.text for s in self.spans)


@dataclass
class Document:
    doc_id: str
    source_type: str              # x_post | x_article | markdown
    url: str | None = None
    status: str = "ok"
    adapter: str = ""
    completeness: str = "partial"  # full | partial
    title: str | None = None
    author_name: str | None = None
    author_handle: str | None = None
    published_at: str | None = None
    fetched_at: str | None = None
    saved_at: str | None = None
    cover: Block | None = None
    blocks: list[Block] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    source_sha256: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    # ---- 序列化 ----
    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Document":
        data = dict(data)
        data["cover"] = _block(data.get("cover"))
        data["blocks"] = [_block(b) for b in data.get("blocks") or []]
        return cls(**data)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    # ---- 遍历 ----
    def iter_blocks(self, include_children: bool = False) -> Iterator[Block]:
        for b in self.blocks:
            yield b
            if include_children and b.child is not None:
                yield from b.child.iter_blocks(True)

    def iter_documents(self) -> Iterator["Document"]:
        yield self
        for b in self.blocks:
            if b.child is not None:
                yield from b.child.iter_documents()

    def plain_text(self, include_children: bool = True) -> str:
        parts = [self.title] if self.title else []
        for b in self.blocks:
            if b.type in TEXT_TYPES and b.text().strip():
                parts.append(b.text())
            elif b.type == "embedded_post" and b.child is not None and include_children:
                parts.append(b.child.plain_text())
        return "\n".join(parts)

    def media(self, kind: str | None = None) -> list[Block]:
        """主帖自己的媒体（按出现顺序）；嵌入帖内部的媒体归嵌入帖，不在这里。"""
        return [b for b in self.blocks if b.type in MEDIA_TYPES and (kind is None or b.type == kind)]

    def content_hash(self) -> str:
        data = self.to_dict()
        for volatile in ("fetched_at", "saved_at"):
            data.pop(volatile, None)
        return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _block(data: dict | None) -> Block | None:
    if data is None:
        return None
    data = dict(data)
    data["spans"] = [Span(**s) for s in data.get("spans") or []]
    child = data.get("child")
    data["child"] = Document.from_dict(child) if child else None
    return Block(**data)


def text_block(kind: str, text: str) -> Block:
    return Block(kind, [Span(text)])
