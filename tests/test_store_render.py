from fixtures import build as B
from pm_information.model import Block, Document, Span
from pm_information.render import to_markdown
from pm_information.store import Store
from pm_information.x.saved_html import parse_saved_html

PID = "1900000000000000001"


def doc(completeness="partial", text="hello", status="ok") -> Document:
    return Document(doc_id=PID, source_type="x_post", url=f"https://x.com/u/status/{PID}", status=status,
                    adapter="oembed", completeness=completeness, author_handle="u",
                    blocks=[Block("paragraph", [Span(text)])] if status == "ok" else [])


def test_same_id_is_stored_once(tmp_path):
    store = Store(tmp_path)
    first = store.save(doc())
    assert first.action == "created" and first.md_path.is_file() and first.json_path.is_file()
    assert store.save(doc()).action == "unchanged"
    assert store.save(doc(text="edited")).action == "updated"
    assert len(list((tmp_path / "store" / "docs").glob("*.json"))) == 1
    assert store.load(PID).plain_text() == "edited"


def test_full_copy_is_not_replaced_by_a_partial_one(tmp_path):
    store = Store(tmp_path)
    store.save(doc("full", "the whole text"))
    assert store.save(doc("partial", "the wh…")).action == "kept_existing"
    assert store.load(PID).plain_text() == "the whole text"
    assert store.save(doc(status="unavailable")).action == "kept_existing"     # 后来变成不可用，也不丢已有正文


def test_status_only_results_are_recorded_in_the_manifest(tmp_path):
    store = Store(tmp_path)
    res = store.save(doc(status="unavailable"))
    assert res.action == "recorded" and res.json_path is None
    assert store.manifest()[PID]["status"] == "unavailable" and list(store.iter_docs()) == []


def test_round_trip_keeps_nested_documents(tmp_path):
    quote = B.quote_card("Q", "quoted_user", "inner words", post_id="1800000000000000005")
    parsed = parse_saved_html(B.page(B.post("sample_user", PID, "outer", quote=quote)), target_id=PID)
    store = Store(tmp_path)
    store.save(parsed)
    loaded = store.load(PID)
    assert loaded.blocks[1].child.plain_text() == "inner words" and loaded.content_hash() == parsed.content_hash()


def test_markdown_keeps_order_and_marks_video():
    d = Document(doc_id=PID, source_type="x_article", url="https://x.com/u/status/1", title="T", author_handle="u",
                 completeness="full", adapter="html",
                 cover=Block("image", media_id="C1", url="https://pbs.twimg.com/media/C1?format=jpg&name=orig"),
                 blocks=[Block("heading2", [Span("H")]), Block("bulleted", [Span("a")]),
                         Block("numbered", [Span("n1")]), Block("numbered", [Span("n2")]),
                         Block("paragraph", [Span("see "), Span("site", link="https://example.org"), Span(" b", bold=True)]),
                         Block("video", media_id="9", poster="https://pbs.twimg.com/amplify_video_thumb/9/img/p.jpg"),
                         Block("embedded_post", child=Document(doc_id="2", source_type="x_post", author_handle="q",
                                                              url="https://x.com/q/status/2",
                                                              blocks=[Block("paragraph", [Span("quoted")])]))])
    md = to_markdown(d)
    order = [md.index(x) for x in ("![图片 C1]", "## H", "- a", "1. n1", "2. n2", "see [site](https://example.org)",
                                   "[视频 9]", "> 引用帖 @q", "> quoted")]
    assert order == sorted(order) and "amplify_video_thumb" not in md and "**b**" in md
    assert "2. n2\n\nsee [site]" in md                                           # 列表后面空一行
