import httpx
import pytest

from pm_information import config
from pm_information.x import search as xs
from pm_information.x.official_api import XApiError, document_from_payload, fetch_post

CFG = config.load_config()
VARIANTS = CFG["x"]["term_variants"]


def oembed_server(texts: dict[str, str]):
    """按帖子编号返回不同文字的嵌入接口。"""
    def handler(req: httpx.Request) -> httpx.Response:
        url = req.url.params["url"]
        pid = url.rsplit("/", 1)[-1]
        if pid not in texts:
            return httpx.Response(404)
        if texts[pid] == "403":
            return httpx.Response(403)
        html = (f'<blockquote><p lang="en" dir="ltr">{texts[pid]}</p>&mdash; A (@author_{pid[-1]}) '
                f'<a href="https://twitter.com/a/status/{pid}">March 1, 2026</a></blockquote>')
        return httpx.Response(200, json={"html": html, "author_name": "A",
                                         "author_url": f"https://twitter.com/author_{pid[-1]}"})
    return handler


def test_default_keywords_cover_both_timeframes():
    assert xs.keywords_for(CFG, "5m") == ["polymarket crypto 5min", "polymarket btc 5min", "polymarket bitcoin 5min"]
    assert xs.keywords_for(CFG, "15m")[0] == "polymarket crypto 15min"
    assert xs.keywords_for(CFG, "all") == xs.keywords_for(CFG, "5m") + xs.keywords_for(CFG, "15m")
    with pytest.raises(ValueError):
        xs.keywords_for(CFG, "1h")


@pytest.mark.parametrize("text,ok", [
    ("Polymarket crypto 5min markets are live", True),
    ("POLYMARKET BTC 5-minute up/down", True),
    ("polymarket bitcoin 5 min rounds", True),
    ("Polymarket 的 BTC 5分钟涨跌市场", True),
    ("polymarket crypto 15min markets", False),          # 15 分钟不能算成 5 分钟
    ("polymarket crypto 5 million volume", False),
    ("kalshi crypto 5min", False),
    ("polymarket election odds 5min", False),
])
def test_match_query_for_5min(text, ok):
    assert xs.match_query("polymarket crypto 5min", text, VARIANTS)[0] is ok


def test_match_query_reports_the_matched_spelling():
    ok, hits = xs.match_query("polymarket btc 15min", "Polymarket Bitcoin 15-minute market", VARIANTS)
    assert ok and hits == ["polymarket→Polymarket", "btc→Bitcoin", "15min→15-minute"]
    assert xs.match_query("polymarket btc 15min", "Polymarket Bitcoin 5-minute market", VARIANTS)[0] is False


def test_read_links_skips_comments_and_duplicates(tmp_path):
    f = tmp_path / "links.txt"
    f.write_text("# 来源：自己整理\n\nhttps://x.com/a/status/11111111\n- https://x.com/b/status/22222222 备注\n"
                 "https://x.com/a/status/11111111\n", encoding="utf-8")
    assert xs.read_links(f) == ["https://x.com/a/status/11111111", "https://x.com/b/status/22222222"]


def test_cost_guard_refuses_before_any_request():
    assert xs.check_cost(2, 20, 0.005, 1.0) == 0.2
    with pytest.raises(xs.CostLimitError, match="超过上限"):
        xs.check_cost(6, 100, 0.005, 1.0)


def test_search_from_link_list_filters_by_keyword(make_http):
    server = oembed_server({"11111111": "Polymarket BTC 5min bot results", "22222222": "Polymarket crypto 15min guide",
                            "33333333": "403"})
    urls = ["https://x.com/a/status/11111111", "https://twitter.com/a/status/11111111?s=20",
            "https://x.com/b/status/22222222", "https://x.com/c/status/33333333", "https://x.com/d/status/44444444",
            "https://x.com/i/trending/55555555"]
    rows, checks = xs.search_links(make_http(server), urls, ["polymarket crypto 5min", "polymarket btc 5min"],
                                   "https://publish.x.com/oembed", VARIANTS)
    assert [c.status for c in checks] == ["ok", "ok", "ok", "unavailable", "not_found", "not_a_post"]
    assert checks[1].note == "与前面的链接是同一条帖子"
    hits = [(r["query"], r["post_id"]) for r in rows if r["matched"] == "yes"]
    assert hits == [("polymarket crypto 5min", "11111111"), ("polymarket btc 5min", "11111111"),
                    ("polymarket crypto 5min", "11111111"), ("polymarket btc 5min", "11111111")]
    missed = [r["post_id"] for r in rows if r["matched"] == "no"]
    assert missed == ["22222222", "33333333", "44444444", ""]
    table = xs.checks_csv(checks)
    assert table.splitlines()[0] == ",".join(xs.VERIFY_FIELDS) and len(table.splitlines()) == 7


def test_excerpt_is_short():
    assert len(xs._excerpt("word " * 200)) == 141


def test_api_search_marks_matches(make_http):
    def handler(req):
        assert req.headers["Authorization"] == "Bearer tok-for-test" and req.url.params["max_results"] == "10"
        return httpx.Response(200, json={"data": [{"id": "1", "text": "Polymarket BTC 5min", "author_id": "u1",
                                                   "created_at": "2026-03-01T00:00:00Z"},
                                                  {"id": "2", "text": "unrelated", "author_id": "u1"}],
                                         "includes": {"users": [{"id": "u1", "username": "someone"}]}})
    rows = xs.search_api(make_http(handler), "tok-for-test", ["polymarket btc 5min"], max_results=5,
                         base="https://api.x.com/2", variants=VARIANTS)
    assert [(r["url"], r["matched"]) for r in rows] == [("https://x.com/someone/status/1", "yes"),
                                                       ("https://x.com/someone/status/2", "no")]


PAYLOAD = {
    "data": {"id": "100", "author_id": "u1", "created_at": "2026-03-01T00:00:00Z", "text": "short…",
             "note_tweet": {"text": "the full long text\n\nsecond paragraph"},
             "attachments": {"media_keys": ["3_1", "7_2", "16_3"]},
             "referenced_tweets": [{"type": "quoted", "id": "90"}]},
    "includes": {"users": [{"id": "u1", "username": "writer", "name": "Writer"}, {"id": "u2", "username": "other"}],
                 "media": [{"media_key": "3_1", "type": "photo", "url": "https://pbs.twimg.com/media/P1.jpg"},
                           {"media_key": "7_2", "type": "video", "preview_image_url": "https://pbs.twimg.com/p.jpg",
                            "variants": [{"content_type": "application/x-mpegURL", "url": "https://v/x.m3u8"},
                                         {"content_type": "video/mp4", "bit_rate": 800, "url": "https://v/low.mp4"},
                                         {"content_type": "video/mp4", "bit_rate": 2000, "url": "https://v/high.mp4"}]},
                           {"media_key": "16_3", "type": "animated_gif",
                            "variants": [{"content_type": "video/mp4", "url": "https://v/gif.mp4"}]}],
                 "tweets": [{"id": "90", "author_id": "u2", "text": "quoted text"}]}}


def test_api_payload_becomes_a_full_document():
    doc = document_from_payload(PAYLOAD)
    assert (doc.completeness, doc.adapter, doc.author_handle, doc.url) == ("full", "api", "writer",
                                                                           "https://x.com/writer/status/100")
    assert [b.type for b in doc.blocks] == ["paragraph", "paragraph", "image", "video", "gif", "embedded_post"]
    assert doc.blocks[0].text() == "the full long text" and doc.blocks[3].url == "https://v/high.mp4"
    assert doc.blocks[5].child.plain_text() == "quoted text" and doc.blocks[5].child.author_handle == "other"


def test_api_article_is_flagged_when_order_is_unknown():
    payload = {"data": {"id": "5", "author_id": "u1", "article": {"title": "Long read", "plain_text": "a\n\nb"},
                        "attachments": {"media_keys": ["3_1"]}},
               "includes": {"users": [{"id": "u1", "username": "w"}],
                            "media": [{"media_key": "3_1", "type": "photo", "url": "https://pbs.twimg.com/media/P1.jpg"}]}}
    doc = document_from_payload(payload)
    assert doc.source_type == "x_article" and doc.title == "Long read" and "order_unverified" in doc.flags


def test_api_rejection_is_reported(make_http):
    with pytest.raises(XApiError, match="401"):
        fetch_post(make_http(lambda r: httpx.Response(401)), "tok-for-test", "https://x.com/a/status/12345678")
