"""写入 Notion：块的顺序与限制、限速、等待、中断续写、重复执行。服务端用 MockTransport 模拟。"""

import json
import re

import httpx
import pytest

from fixtures import build as B
from pm_information.model import Block, Document, Span
from pm_information.notion import blocks as nb
from pm_information.notion.client import NotionClient, NotionError
from pm_information.x.saved_html import parse_saved_html

ME, PID = "sample_user", "1900000000000000001"
URL = f"https://x.com/{ME}/status/{PID}"


def big_doc(n_paragraphs: int = 250) -> Document:
    doc = Document(doc_id=PID, source_type="x_article", url=URL, adapter="html", completeness="full", title="Long one",
                   author_name="Sample Author", author_handle=ME, published_at="2026-03-02T09:30:00.000Z")
    doc.blocks = [Block("paragraph", [Span(f"paragraph number {i}")]) for i in range(n_paragraphs)]
    return doc


def sample_doc() -> Document:
    body = (B.para(B.span("Opening.")) + B.section(B.simple_tweet(ME, "1800000000000000007", "earlier post",
                                                                  media=B.video("1900000000000000555")))
            + B.h2("Part") + B.ul("one", "two") + B.section(B.image("SampleImageAAA01"))
            + B.section(B.video("1900000000000000777")) + B.section(B.gif("SampleGifAAAA001"))
            + B.para(B.span("Bold", "font-weight: bold;") + B.inline_link("link", "https://example.org/a")))
    return parse_saved_html(B.page(B.article(ME, PID, "Title", body, cover=B.image("CoverImageAAAA1"))), target_id=PID)


# ---------------------------------------------------------------- 块

def test_page_order_link_embed_divider_body_metadata():
    children = nb.doc_to_blocks(sample_doc())
    kinds = [c["type"] for c in children]
    assert kinds[:4] == ["paragraph", "embed", "divider", "image"]            # 原帖链接、原帖嵌入、分隔线、封面图
    assert children[0]["paragraph"]["rich_text"][0]["text"]["link"]["url"] == URL
    assert children[1]["embed"]["url"] == URL
    assert children[3]["image"]["external"]["url"].startswith("https://pbs.twimg.com/media/CoverImageAAAA1")
    body = kinds[4:kinds.index("divider", 4)]
    assert body == ["paragraph",                                  # Opening.
                    "embed", "quote", "quote", "paragraph",       # 引用帖留在原位：嵌入、署名、文字、它的视频说明
                    "heading_2", "bulleted_list_item", "bulleted_list_item", "image",
                    "embed", "paragraph",                          # 没有 mp4 的视频：嵌入原帖 + 说明
                    "video",                                       # GIF 有 mp4 地址：视频块
                    "paragraph"]
    tail = children[kinds.index("divider", 4) + 1:]
    assert all(c["type"] == "bulleted_list_item" for c in tail)
    meta = " ".join(c["bulleted_list_item"]["rich_text"][0]["text"]["content"] for c in tail)
    assert "作者" in meta and "发布时间" in meta and "获取时间" in meta and "完整度" in meta


def test_video_is_never_replaced_by_its_poster():
    children = nb.doc_to_blocks(sample_doc())
    urls = [c["image"]["external"]["url"] for c in children if c["type"] == "image"]
    assert len(urls) == 2 and not any("video_thumb" in u for u in urls)        # 1 张封面图 + 1 张正文图
    notes = [c["paragraph"]["rich_text"][0]["text"]["content"] for c in children if c["type"] == "paragraph"]
    assert notes.count(nb.VIDEO_NOTE) == 2                                     # 正文视频 + 引用帖里的视频
    mp4 = Document(doc_id="1", source_type="x_post", url=URL,
                   blocks=[Block("video", media_id="7", url="https://video.twimg.com/ext_tw_video/7/vid/a.mp4")])
    assert [c["type"] for c in nb.doc_to_blocks(mp4)][3] == "video"


def test_rich_text_keeps_bold_italic_links_and_splits_long_text():
    spans = [Span("B", bold=True), Span("I", italic=True), Span("L", link="https://example.org/a"),
             Span("x" * 4500), Span("bad", link="/relative")]
    items = nb.rich_text(spans, 2000)
    assert items[0]["annotations"] == {"bold": True, "italic": False}
    assert items[1]["annotations"] == {"bold": False, "italic": True}
    assert items[2]["text"]["link"] == {"url": "https://example.org/a"}
    assert [len(i["text"]["content"]) for i in items[3:6]] == [2000, 2000, 500]
    assert "link" not in items[6]["text"]                                      # 不是 http(s) 的链接不发给 Notion


def test_regression_more_than_100_blocks_are_sent_in_batches():
    doc = big_doc(250)
    reqs = nb.build_requests(doc, {"type": "page_id", "page_id": "p"})
    sizes = [len(r["json"]["children"]) for r in reqs]
    assert sum(sizes) == 250 + 3 + 5 and max(sizes) <= 100 and len(reqs) == 3
    assert reqs[0]["method"] == "POST" and all(r["method"] == "PATCH" for r in reqs[1:])
    assert nb.validate_requests(reqs) == []
    assert reqs[0]["json"]["properties"]["title"]["title"][0]["text"]["content"] == f"@{ME}：Long one"


def test_validation_reports_broken_limits():
    bad = [{"json": {"children": [nb._paragraph("x", 2000)] * 101}},
           {"json": {"children": [{"type": "paragraph", "paragraph": {"rich_text": [{"text": {"content": "y" * 2001}}]}}]}}]
    problems = nb.validate_requests(bad)
    assert len(problems) == 2 and "101" in problems[0] and "2000" in problems[1]


def test_block_with_more_than_100_rich_text_items_is_split():
    spans = [Span(f"w{i} ", bold=(i % 2 == 0)) for i in range(230)]
    blocks = nb._text_blocks("paragraph", spans, 2000)
    assert [len(b["paragraph"]["rich_text"]) for b in blocks] == [100, 100, 30]


# ---------------------------------------------------------------- 模拟的 Notion 服务端

class FakeNotion:
    def __init__(self, parent_kind: str = "page"):
        self.pages: dict[str, list[dict]] = {}
        self.titles: dict[str, str] = {}
        self.parents: dict[str, dict] = {}
        self.log: list[tuple[str, str]] = []
        self.faults: list = []                 # [(方法, 路径正则, 第几次命中, 动作)]
        self.hits: dict[int, int] = {}
        self.parent_kind = parent_kind

    def fault(self, method: str, pattern: str, nth: int, action) -> None:
        self.faults.append((method, re.compile(pattern), nth, action))

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path, method = req.url.path, req.method
        self.log.append((method, path))
        assert req.headers["Notion-Version"] == "2025-09-03" and req.headers["Authorization"].startswith("Bearer ")
        due = []
        for i, (m, rx, nth, action) in enumerate(self.faults):
            if m == method and rx.search(path):
                self.hits[i] = self.hits.get(i, 0) + 1
                if self.hits[i] == nth:
                    due.append(action)
        for action in due[:1]:
            out = action(self, req)
            if out is not None:
                return out
        if method == "GET" and re.fullmatch(r"/v1/pages/[\w-]+", path):
            return httpx.Response(200 if self.parent_kind == "page" else 404, json={"id": "parent"})
        if method == "GET" and re.fullmatch(r"/v1/databases/[\w-]+", path):
            return httpx.Response(200, json={"id": "db", "data_sources": [{"id": "ds-1"}]})
        if method == "GET" and path == "/v1/data_sources/ds-1":
            return httpx.Response(200, json={"properties": {"标题": {"type": "title"}, "Tags": {"type": "multi_select"}}})
        if method == "POST" and path == "/v1/pages":
            return self._create(json.loads(req.content))
        m = re.fullmatch(r"/v1/blocks/([\w-]+)/children", path)
        if m and method == "PATCH":
            self.pages[m.group(1)] += json.loads(req.content)["children"]
            return httpx.Response(200, json={"results": []})
        if m and method == "GET":
            blocks = self.pages[m.group(1)]
            start = int(req.url.params.get("start_cursor") or 0)
            chunk = blocks[start:start + 100]
            more = start + 100 < len(blocks)
            return httpx.Response(200, json={"results": chunk, "has_more": more,
                                             "next_cursor": str(start + 100) if more else None})
        if method == "POST" and path == "/v1/search":
            q = json.loads(req.content)["query"]
            hits = [{"id": pid, "parent": self.parents[pid],
                     "properties": {"title": {"type": "title", "title": [{"plain_text": t}]}}}
                    for pid, t in self.titles.items() if t == q]
            return httpx.Response(200, json={"results": hits})
        return httpx.Response(404, json={"message": "not found"})

    def _create(self, body: dict) -> httpx.Response:
        pid = f"page-{len(self.pages) + 1}"
        self.pages[pid] = list(body["children"])
        self.parents[pid] = body["parent"]
        prop = next(iter(body["properties"].values()))
        self.titles[pid] = prop["title"][0]["text"]["content"]
        return httpx.Response(200, json={"id": pid, "url": f"https://www.notion.so/{pid}"})


@pytest.fixture
def client_factory(make_http, tmp_path):
    def factory(server, **kw):
        http = make_http(server, min_interval={"api.notion.com": 1 / 3}, **kw)
        return NotionClient(http, "test-token-value", state_path=tmp_path / "notion_state.json")
    return factory


def texts(blocks: list[dict]) -> list[str]:
    out = []
    for b in blocks:
        rt = b.get(b["type"], {}).get("rich_text")
        out.append(rt[0]["text"]["content"] if rt else b["type"])
    return out


def test_write_respects_limits_rate_and_order(client_factory, clock):
    server = FakeNotion()
    doc = big_doc(250)
    outcome = client_factory(server).save(doc, "parent-id")
    assert outcome.action == "created" and outcome.blocks_written == outcome.blocks_total == 258
    written = server.pages[outcome.page_id]
    assert texts(written) == texts(nb.doc_to_blocks(doc))                       # 块数和顺序与本地一致
    writes = [x for x in server.log if x[0] in ("POST", "PATCH")]
    assert writes == [("POST", "/v1/pages"), ("PATCH", "/v1/blocks/page-1/children"),
                      ("PATCH", "/v1/blocks/page-1/children")]
    n = len(server.log)
    assert sum(clock.sleeps) >= (n - 1) / 3 - 1e-6                               # 平均每秒不超过 3 次请求


def test_rerun_does_not_create_a_second_page(client_factory):
    server = FakeNotion()
    client = client_factory(server)
    first = client.save(big_doc(30), "parent-id")
    before = len(server.log)
    again = client.save(big_doc(30), "parent-id")
    assert again.action == "exists" and again.page_id == first.page_id and len(server.pages) == 1
    assert len(server.log) == before                                             # 重复执行连请求都不用发
    changed = big_doc(31)
    assert client.save(changed, "parent-id").action == "exists_changed" and len(server.pages) == 1


def test_429_and_529_wait_for_retry_after(client_factory, clock):
    server = FakeNotion()
    server.fault("PATCH", "children", 1, lambda s, r: httpx.Response(429, headers={"Retry-After": "4"}))
    server.fault("PATCH", "children", 3, lambda s, r: httpx.Response(529, headers={"Retry-After": "2"}))
    outcome = client_factory(server).save(big_doc(250), "parent-id")
    assert outcome.blocks_written == 258 and len(server.pages["page-1"]) == 258  # 没有丢，也没有重复
    assert 4.0 in clock.sleeps and 2.0 in clock.sleeps


def test_503_after_the_write_landed_is_not_sent_twice(client_factory):
    server = FakeNotion()

    def landed_but_503(s, req):                                                  # 服务端其实已经写入，只是响应成了 503
        s.pages["page-1"] += json.loads(req.content)["children"]
        return httpx.Response(503)
    server.fault("PATCH", "children", 1, landed_but_503)
    outcome = client_factory(server).save(big_doc(250), "parent-id")
    assert outcome.blocks_written == 258 and len(server.pages["page-1"]) == 258
    assert texts(server.pages["page-1"]) == texts(nb.doc_to_blocks(big_doc(250)))


def test_503_before_the_write_is_retried(client_factory):
    server = FakeNotion()
    server.fault("PATCH", "children", 1, lambda s, r: httpx.Response(503))
    outcome = client_factory(server).save(big_doc(250), "parent-id")
    assert len(server.pages["page-1"]) == 258 and outcome.blocks_written == 258


def test_interrupted_write_resumes_from_the_unwritten_blocks(client_factory):
    server = FakeNotion()

    def crash(s, req):
        raise httpx.ConnectError("connection lost")
    for nth in (2, 3, 4, 5, 6):                                                  # 第 2 批起一直断线
        server.fault("PATCH", "children", nth, crash)
    client = client_factory(server)
    with pytest.raises(NotionError, match="断点"):
        client.save(big_doc(250), "parent-id")
    assert len(server.pages["page-1"]) == 200                                    # 前两批已写入
    server.faults.clear()
    outcome = client.save(big_doc(250), "parent-id")
    assert outcome.action == "resumed" and len(server.pages) == 1
    assert texts(server.pages["page-1"]) == texts(nb.doc_to_blocks(big_doc(250)))


def test_create_page_503_then_found_by_search_is_not_created_twice(client_factory):
    server = FakeNotion()

    def created_but_503(s, req):
        s._create(json.loads(req.content))
        return httpx.Response(503)
    server.fault("POST", "/v1/pages$", 1, created_but_503)
    outcome = client_factory(server).save(big_doc(120), "parent-id")
    assert len(server.pages) == 1 and len(server.pages[outcome.page_id]) == 128


def test_database_parent_uses_the_data_source_and_its_title_property(client_factory):
    server = FakeNotion(parent_kind="database")
    outcome = client_factory(server).save(big_doc(5), "db-id")
    assert server.parents[outcome.page_id] == {"type": "data_source_id", "data_source_id": "ds-1"}
    assert server.titles[outcome.page_id] == f"@{ME}：Long one"


def test_rejected_write_reports_the_status(client_factory):
    server = FakeNotion()
    server.fault("POST", "/v1/pages$", 1, lambda s, r: httpx.Response(400, json={"message": "body failed validation"}))
    with pytest.raises(NotionError, match="400"):
        client_factory(server).save(big_doc(3), "parent-id")
