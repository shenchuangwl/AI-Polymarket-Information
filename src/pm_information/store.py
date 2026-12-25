"""本地存储：每个 Document 一份 JSON 和一份 Markdown，按编号去重，另有一份清单。

同一编号只存一份：内容没变不重写；新内容不如已有的完整（例如已有 full，又来一份 partial）时保留已有的。
完整度相同时再看适配器：保存的网页和官方 API（结构最全）> 本机会话后端（纯文字）> 嵌入接口（可能被截断）。
几条命令可以同时往同一个输出目录里存：改清单时用文件锁轮流来（见 write_lock）。
"""

from __future__ import annotations

import errno
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .model import Document, now_iso
from .render import to_markdown

try:
    import fcntl
except ImportError:                                        # Windows 上没有
    fcntl = None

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
    """先写临时文件，再一次换上去：别人读到的总是完整的一份。临时文件名带进程号，同时执行的命令不会互相拿走。"""
    global files_written
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:                                  # 写不下、被中断：下次的进程号不同，不会再盖住它，当场删掉
        tmp.unlink(missing_ok=True)
        raise
    files_written += 1


LOCK_NAME = ".lock"
_NO_LOCKS_HERE = frozenset({errno.ENOLCK, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})      # 有的网络盘不支持文件锁


@contextmanager
def write_lock(folder: Path) -> Iterator[None]:
    """改 folder 里几条命令共用的文件（读出来、改一条、整份写回）时用：同时执行的命令轮流来，谁的改动都不会被盖掉。

    只包住读写本地文件的那一小步，不能在里面联网，也不能再套一层（同一个进程里也会等自己）。
    锁跟着打开的文件走，进程结束、出错、被 kill -9 时系统都会放开；锁文件是空的，留着不删：删了，正在等的和后来的就各锁各的。
    没有 fcntl 的系统、不支持文件锁的磁盘上不加锁，照常执行。"""
    if fcntl is None:
        yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / LOCK_NAME, "ab") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
        except OSError as exc:
            if exc.errno not in _NO_LOCKS_HERE:
                raise
        yield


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
        with write_lock(self.root):                        # 从读清单到写回清单都在锁里：和已有的那份比较时，它不会正在被别的命令改
            return self._save(doc)

    def _save(self, doc: Document) -> SaveResult:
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
