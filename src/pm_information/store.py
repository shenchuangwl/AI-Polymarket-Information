"""本地存储：每个 Document 一份 JSON 和一份 Markdown，按编号去重，另有一份清单。

同一编号只存一份：内容没变不重写；新内容不如已有的完整（例如已有 full，又来一份 partial）时保留已有的。
完整度相同时再看适配器：保存的网页和官方 API（结构最全）> 本机会话后端（纯文字）> 嵌入接口（可能被截断）。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .model import Document, now_iso
from .render import to_markdown

_RANK = {"full": 2, "partial": 1}
_ADAPTER_RANK = {"oembed": 1, "cli": 2}                    # 其余（html、api、markdown……）都是 3


def _rank(completeness: str | None, adapter: str | None) -> tuple[int, int]:
    return _RANK.get(completeness or "", 0), _ADAPTER_RANK.get(adapter or "", 3)


@dataclass
class SaveResult:
    action: str               # created | updated | unchanged | kept_existing | recorded
    doc_id: str
    json_path: Path | None
    md_path: Path | None


def _safe_id(doc_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", doc_id)[:120]


files_written = 0                                          # 这个进程写成了多少个文件：命令被中断时，据此说明有没有东西留下来


def write_atomic(path: Path, text: str) -> None:
    global files_written
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    files_written += 1


class Store:
    def __init__(self, out_dir: str | os.PathLike):
        self.root = Path(out_dir) / "store"
        self.docs_dir = self.root / "docs"
        self.manifest_path = self.root / "manifest.json"

    # ---- 清单 ----
    def manifest(self) -> dict:
        if self.manifest_path.is_file():
            return json.loads(self.manifest_path.read_text(encoding="utf-8"))
        return {}

    def _write_manifest(self, manifest: dict) -> None:
        write_atomic(self.manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))

    # ---- 读写 ----
    def save(self, doc: Document) -> SaveResult:
        manifest = self.manifest()
        key = _safe_id(doc.doc_id)
        prev = manifest.get(key)
        json_path, md_path = self.docs_dir / f"{key}.json", self.docs_dir / f"{key}.md"
        entry = {"url": doc.url, "status": doc.status, "adapter": doc.adapter, "completeness": doc.completeness,
                 "source_type": doc.source_type, "content_hash": doc.content_hash(), "saved_at": now_iso(),
                 "json": None, "md": None}
        if doc.status != "ok":
            # 不可用、不存在、不是帖子：只在清单里记一笔，不覆盖已保存的正文
            if prev and prev.get("status") == "ok":
                return SaveResult("kept_existing", key, self.root / prev["json"], self.root / prev["md"])
            manifest[key] = entry
            self._write_manifest(manifest)
            return SaveResult("recorded", key, None, None)
        if prev and prev.get("status") == "ok" and json_path.is_file():
            if prev.get("content_hash") == entry["content_hash"]:
                return SaveResult("unchanged", key, json_path, md_path)
            if _rank(prev.get("completeness"), prev.get("adapter")) > _rank(doc.completeness, doc.adapter):
                return SaveResult("kept_existing", key, json_path, md_path)
            action = "updated"
        else:
            action = "created"
        write_atomic(json_path, doc.to_json())
        write_atomic(md_path, to_markdown(doc))
        entry["json"], entry["md"] = f"docs/{key}.json", f"docs/{key}.md"
        manifest[key] = entry
        self._write_manifest(manifest)
        return SaveResult(action, key, json_path, md_path)

    def load(self, doc_id: str) -> Document | None:
        path = self.docs_dir / f"{_safe_id(doc_id)}.json"
        if not path.is_file():
            return None
        return Document.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def iter_docs(self) -> Iterator[Document]:
        for key, entry in sorted(self.manifest().items()):
            if entry.get("status") == "ok" and entry.get("json"):
                doc = self.load(key)
                if doc is not None:
                    yield doc
