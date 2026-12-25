"""Notion 写入：限速、按服务端提示等待、中断后续写、重复执行不新建页面。

- 每个连接平均每秒不超过 3 次请求（由 Http 的最小间隔保证）。
- 429、529：按 Retry-After 等待后重试（请求没有被处理，重试是安全的）。
- 写入时遇到 5xx 或网络中断：先查询页面现有的子块数，确认没有写入才重试，避免重复。
- 本地状态文件记录 帖子编号 → 页面编号 → 内容哈希 → 已写块数；同一帖子重复执行不会产生第二个页面。
  几条命令可以同时推送不同的内容；同一条内容同时推送两次，还是会建出两个页面（联网期间不占着锁）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..http import Http, NetworkError
from ..model import Document, now_iso
from ..store import write_atomic, write_lock
from .blocks import MAX_CHILDREN, MAX_TEXT, batches, build_requests, doc_to_blocks, page_title, validate_requests

SAFE_RETRY = frozenset({429, 529})
UNSURE = (500, 502, 503, 504)


class NotionError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class SaveOutcome:
    action: str               # created | resumed | exists | exists_changed
    page_id: str
    blocks_total: int
    blocks_written: int
    url: str | None = None


class NotionClient:
    def __init__(self, http: Http, token: str, *, state_path: str | Path, base: str = "https://api.notion.com/v1",
                 version: str = "2025-09-03", max_children: int = MAX_CHILDREN, max_text: int = MAX_TEXT,
                 max_unsure_retries: int = 3):
        self.http, self.base = http, base.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}", "Notion-Version": version,
                        "Content-Type": "application/json"}
        self.state_path = Path(state_path)
        self.max_children, self.max_text = max_children, max_text
        self.max_unsure_retries = max_unsure_retries

    # ---- 本地状态 ----
    def _state(self) -> dict:
        if self.state_path.is_file():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {}

    def _remember(self, doc_id: str, entry: dict) -> None:
        """记下这一条写到了哪里。上次读状态文件之后联过网，别的命令可能也写过：在锁里重新读一遍，只改自己的这一条。"""
        with write_lock(self.state_path.parent):
            state = self._state()
            state[doc_id] = entry
            write_atomic(self.state_path, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))

    # ---- 请求 ----
    def _read(self, path: str, params: dict | None = None) -> Any:
        resp = self.http.get(self.base + path, headers=self.headers, params=params)
        if resp.status_code != 200:
            raise NotionError(f"Notion 读取 {path.split('?')[0]} 失败：HTTP {resp.status_code}", resp.status_code)
        return resp.json()

    def _write(self, method: str, path: str, body: dict):
        """发送一次写入。返回 (响应或 None, 是否结果不确定)。429/529 已在 Http 里按提示重试。"""
        try:
            resp = self.http.request(method, self.base + path, headers=self.headers, json=body,
                                     retry_statuses=SAFE_RETRY, retry_network=False)
        except NetworkError:
            return None, True
        if resp.status_code in UNSURE:
            return resp, True
        if resp.status_code not in (200, 201):
            detail = ""
            try:
                detail = resp.json().get("message", "")
            except ValueError:
                pass
            raise NotionError(f"Notion 写入失败：HTTP {resp.status_code} {detail}".strip(), resp.status_code)
        return resp, False

    def count_children(self, block_id: str) -> int:
        total, cursor = 0, None
        while True:
            params = {"page_size": "100"}
            if cursor:
                params["start_cursor"] = cursor
            data = self._read(f"/blocks/{block_id}/children", params)
            total += len(data.get("results") or [])
            if not data.get("has_more"):
                return total
            cursor = data.get("next_cursor")

    def resolve_parent(self, parent_id: str) -> tuple[dict, str]:
        """目标可以是页面或数据库；数据库按新版的数据源接口处理。返回 (parent, 标题属性名)。"""
        resp = self.http.get(f"{self.base}/pages/{parent_id}", headers=self.headers)
        if resp.status_code == 200:
            return {"type": "page_id", "page_id": parent_id}, "title"
        self._check_access(resp)
        resp = self.http.get(f"{self.base}/databases/{parent_id}", headers=self.headers)
        self._check_access(resp)
        if resp.status_code == 200:
            sources = resp.json().get("data_sources") or []
            if not sources:
                raise NotionError("这个数据库没有数据源，无法写入")
            ds_id = sources[0]["id"]
            ds = self._read(f"/data_sources/{ds_id}")
            title_prop = next((name for name, p in (ds.get("properties") or {}).items() if p.get("type") == "title"),
                              "Name")
            return {"type": "data_source_id", "data_source_id": ds_id}, title_prop
        raise NotionError("找不到 NOTION_PARENT_ID 指向的页面或数据库：请确认编号正确，"
                          "并且已在该位置的“连接”里加上这个集成", resp.status_code)

    @staticmethod
    def _check_access(resp) -> None:
        """令牌被拒绝、限速或服务端故障，都不是“找不到页面”：分开报告，命令行据此给出正确的退出码。"""
        if resp.status_code == 401:
            raise NotionError("Notion 拒绝了令牌（HTTP 401）：请检查 NOTION_TOKEN 是否正确、是否已过期", 401)
        if resp.status_code == 429 or resp.status_code >= 500:
            raise NotionError(f"Notion 暂时不可用（HTTP {resp.status_code}），请稍后重试", resp.status_code)

    @staticmethod
    def _title_of(page: dict) -> str | None:
        for prop in (page.get("properties") or {}).values():
            if isinstance(prop, dict) and prop.get("type") == "title":
                return "".join(t.get("plain_text") if t.get("plain_text") is not None
                               else (t.get("text") or {}).get("content", "") for t in prop.get("title") or [])
        return None

    def _find_created_page(self, title: str, parent: dict) -> str | None:
        """建页请求结果不确定时，按标题查一下是否其实已经建好。

        搜索是模糊匹配，会返回标题相近的其他页面：只认同一个父页面下、标题完全相同、
        并且不是本地状态里已经记给别的帖子的页面。"""
        data = self.http.post(f"{self.base}/search", headers=self.headers,
                              json={"query": title, "filter": {"property": "object", "value": "page"},
                                    "page_size": 20})
        if data.status_code != 200:
            return None
        want = parent.get("page_id") or parent.get("data_source_id")
        taken = {str(e.get("page_id") or "").replace("-", "") for e in self._state().values()}      # 现读：别的命令可能刚建了一页
        for page in data.json().get("results") or []:
            pid = page.get("id") or ""
            if not pid or pid.replace("-", "") in taken or page.get("archived") or page.get("in_trash"):
                continue
            p = page.get("parent") or {}
            got = p.get("page_id") or p.get("data_source_id") or p.get("database_id")
            if not (got and want and got.replace("-", "") == want.replace("-", "")):
                continue
            if (self._title_of(page) or "").strip() != title.strip():
                continue
            return pid
        return None

    # ---- 保存 ----
    def save(self, doc: Document, parent_id: str) -> SaveOutcome:
        children = doc_to_blocks(doc, self.max_text)
        problems = validate_requests([{"json": {"children": part}} for part in batches(children, self.max_children)],
                                     max_children=self.max_children, max_text=self.max_text)
        if problems:
            raise NotionError("写入内容不符合 Notion 限制：" + "；".join(problems))
        entry = self._state().get(doc.doc_id)
        content_hash = doc.content_hash()
        if entry and entry.get("content_hash") != content_hash:
            return SaveOutcome("exists_changed", entry["page_id"], len(children), entry.get("written", 0),
                               entry.get("url"))
        if entry and entry.get("done"):
            return SaveOutcome("exists", entry["page_id"], entry["total"], entry["written"], entry.get("url"))
        if entry:
            action, page_id = "resumed", entry["page_id"]
            written = self.count_children(page_id)         # 以页面上实际的块数为准
        else:
            action = "created"
            parent, title_prop = self.resolve_parent(parent_id)
            first = build_requests(doc, parent, title_prop, max_children=self.max_children,
                                   max_text=self.max_text)[0]
            page_id, url, confirmed = self._create_page(first, parent, page_title(doc, self.max_text))
            entry = {"page_id": page_id, "url": url, "content_hash": content_hash, "total": len(children),
                     "written": 0, "done": False, "updated_at": now_iso()}
            self._remember(doc.doc_id, entry)              # 页面编号一拿到就记下：后面再出错，重跑也不会建第二页
            written = len(first["json"]["children"]) if confirmed else self.count_children(page_id)
            entry.update(written=written, updated_at=now_iso())
            self._remember(doc.doc_id, entry)
        while written < len(children):
            part = children[written:written + self.max_children]
            self._append(page_id, part, written)
            written += len(part)
            entry.update(written=written, updated_at=now_iso())
            self._remember(doc.doc_id, entry)
        entry.update(written=written, total=len(children), done=True, updated_at=now_iso())
        self._remember(doc.doc_id, entry)
        return SaveOutcome(action, page_id, len(children), written, entry.get("url"))

    def _create_page(self, req: dict, parent: dict, title: str) -> tuple[str, str | None, bool]:
        last = None
        for _ in range(self.max_unsure_retries + 1):
            resp, unsure = self._write("POST", "/pages", req["json"])
            if not unsure:
                data = resp.json()
                return data["id"], data.get("url"), True
            last = resp.status_code if resp is not None else None
            found = self._find_created_page(title, parent)
            if found:
                return found, None, False                  # 已建好但响应丢了：块数以页面实际为准
        raise NotionError("Notion 建页多次失败（服务端错误或网络中断），没有建成页面", last or 503)

    def _append(self, page_id: str, part: list[dict], written_before: int) -> None:
        last = None
        for _ in range(self.max_unsure_retries + 1):
            resp, unsure = self._write("PATCH", f"/blocks/{page_id}/children", {"children": part})
            if not unsure:
                return
            last = resp.status_code if resp is not None else None
            if self.count_children(page_id) >= written_before + len(part):
                return                                     # 其实已经写进去了，不重发
        raise NotionError("Notion 追加内容多次失败（服务端错误或网络中断）；已写入的部分保留，重新执行会从断点继续",
                          last or 503)
