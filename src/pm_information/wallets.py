"""从资料库里提取钱包地址 → wallet_mentions.csv。交易哈希（64 位）和已知合约地址不会混进来。"""

from __future__ import annotations

import re
from typing import Iterable, Mapping

from .model import Document, now_iso

FIELDS = ["wallet", "source_url", "source_type", "author", "published_at", "context", "first_seen_at"]
_ADDR = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{40}(?![0-9A-Za-z])")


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
                    if wallet in exclude:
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
