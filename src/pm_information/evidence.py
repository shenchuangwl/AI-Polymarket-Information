"""证据包与引用检查。

evidence build：把本地资料库里的每段文字变成一条带编号的证据（来源链接、作者、时间、原文片段、完整度）。
evidence check：检查整合文档里的每条结论都有证据编号、编号存在、结论里的数字能在所引片段里找到。

整合文档的写法约定：
- 标题行、空行、代码块、表格的表头和分隔行不检查；
- 以 “> ” 开头的行是编者说明（方法、推导、提醒），不算结论，不检查；
- 其余每一行（段落、列表项、表格行）都是结论，必须带至少一个 [E-xxxxxx-nnn] 编号。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

from .model import TEXT_TYPES, Document

CITE = re.compile(r"\[(E-[A-Za-z0-9]+-\d{3})\]")
_NUM = re.compile(r"(?<![A-Za-z0-9_])\d+(?:,\d{3})*(?:\.\d+)?")
_URL = re.compile(r"https?://\S+")
MIN_SNIPPET = 4


def _doc_key(doc: Document, used: dict[str, str]) -> str:
    base = re.sub(r"[^A-Za-z0-9]", "", doc.doc_id) or "doc"
    for width in (6, 8, 10, 12, len(base)):
        key = base[-width:]
        if used.get(key, doc.doc_id) == doc.doc_id:
            used[key] = doc.doc_id
            return key
    raise ValueError(f"证据编号冲突：{doc.doc_id}")


def build(docs: Iterable[Document]) -> list[dict]:
    items: list[dict] = []
    used: dict[str, str] = {}
    seen_docs: set[str] = set()
    for top in docs:
        for doc in top.iter_documents():
            if doc.doc_id in seen_docs or doc.status != "ok":
                continue
            seen_docs.add(doc.doc_id)
            key = _doc_key(doc, used)
            common = {"doc_id": doc.doc_id, "source_url": doc.url or f"local:{doc.extra.get('file_name', doc.doc_id)}",
                      "source_type": doc.source_type, "author": doc.author_handle or doc.author_name or "",
                      "published_at": doc.published_at or "", "completeness": doc.completeness}
            seq = 0
            if doc.title:
                items.append({"id": f"E-{key}-000", **common, "block_type": "title", "snippet": doc.title})
            for b in doc.blocks:
                if b.type not in TEXT_TYPES:
                    continue
                text = " ".join(b.text().split())
                if len(text) < MIN_SNIPPET:
                    continue
                seq += 1
                if seq > 999:
                    break
                items.append({"id": f"E-{key}-{seq:03d}", **common, "block_type": b.type, "snippet": text})
    return items


def write_jsonl(items: list[dict], path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items), encoding="utf-8")


def load_jsonl(path: str | Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            out[item["id"]] = item
    return out


def _numbers(text: str) -> set[str]:
    out = set()
    for m in _NUM.finditer(text):
        try:
            value = Decimal(m.group(0).replace(",", ""))
        except InvalidOperation:
            continue
        out.add(format(value.normalize(), "f"))           # 1,000 → 1000；0.950 → 0.95；1.0 → 1
    return out


@dataclass
class CheckResult:
    conclusions: int = 0
    citations: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems and self.conclusions > 0


def check(text: str, evidence: dict[str, dict]) -> CheckResult:
    res = CheckResult()
    lines = text.replace("\r\n", "\n").split("\n")
    in_code, fence_line = False, 0
    for no, raw in enumerate(lines, 1):
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            fence_line = no
            continue
        if in_code or not line or line.startswith("#") or line.startswith(">"):
            continue
        if re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", line) or re.fullmatch(r"\|?[\s:|-]+\|?", line):
            continue
        if line.startswith("|") and no < len(lines) and re.fullmatch(r"\|?[\s:|-]+\|?", lines[no].strip() or "x"):
            continue                                      # 表头
        res.conclusions += 1
        ids = CITE.findall(line)
        if not ids:
            res.problems.append(f"第 {no} 行：结论没有证据编号")
            continue
        res.citations += len(ids)
        missing = [i for i in ids if i not in evidence]
        if missing:
            res.problems.append(f"第 {no} 行：证据编号不存在 {', '.join(missing)}")
            continue
        body = _URL.sub(" ", CITE.sub(" ", line))
        body = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", body)
        cited = " ".join(evidence[i]["snippet"] for i in ids)
        lost = sorted(_numbers(body) - _numbers(cited))
        if lost:
            res.problems.append(f"第 {no} 行：数字 {', '.join(lost)} 在所引片段里找不到")
    if in_code:
        res.problems.append(f"第 {fence_line} 行：代码块没有结束（缺少配对的 ```），它后面的内容都没有检查")
    if res.conclusions == 0:
        res.problems.append("文档里没有任何结论行")
    return res
