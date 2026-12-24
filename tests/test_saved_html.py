"""HTML 适配器的离线测试。样例都是自己构造的（tests/fixtures/build.py）。"""

import pytest

from fixtures import build as B
from pm_information.x.saved_html import (EmptyShellError, SavedHtmlError, load_saved_file, orig_image_url,
                                         parse_saved_file, parse_saved_html)

ME, PID = "sample_user", "1900000000000000001"


def types(doc):
    return [b.type for b in doc.blocks]


# ---------------------------------------------------------------- 旧工具 5 类缺陷的回归测试（第 5 类在 test_notion.py）

def test_regression_list_items_and_headings_are_kept():
    body = (B.para(B.span("Intro paragraph.")) + B.h2("Rules") + B.ul("first rule", "second rule")
            + B.ol("step one", "step two") + B.para(B.span("Closing words.")))
    doc = parse_saved_html(B.page(B.article(ME, PID, "A sample long post", body)), target_id=PID)
    assert types(doc) == ["paragraph", "heading2", "bulleted", "bulleted", "numbered", "numbered", "paragraph"]
    assert [b.text() for b in doc.blocks][1:4] == ["Rules", "first rule", "second rule"]
    assert doc.title == "A sample long post" and doc.source_type == "x_article"


def test_regression_video_poster_is_not_an_image_and_nothing_repeats():
    media = B.video("1900000000000000777") + B.image("SampleImageAAA01") + B.image("SampleImageAAA01", size="large")
    doc = parse_saved_html(B.page(B.post(ME, PID, "clip and picture", media=media)), target_id=PID)
    assert types(doc) == ["paragraph", "video", "image"]            # 封面图没有变成图片；同一张图只留一次
    video = doc.media("video")[0]
    assert video.media_id == "1900000000000000777" and video.url is None and "amplify_video_thumb" in video.poster
    assert [b.media_id for b in doc.media("image")] == ["SampleImageAAA01"]


def test_regression_mentions_and_links_do_not_break_lines():
    inner = (B.span("Built with ") + B.inline_link("@some_project", "https://x.com/@some_project")
             + B.span(" and ") + B.inline_link("#tagged", "https://x.com/hashtag/tagged")
             + B.span(" plus $COIN, see ") + B.inline_link("example.org", "https://example.org/a") + B.span("."))
    doc = parse_saved_html(B.page(B.article(ME, PID, "T", B.para(inner))), target_id=PID)
    assert len(doc.blocks) == 1
    text = doc.blocks[0].text()
    assert text == "Built with @some_project and #tagged plus $COIN, see example.org." and "\n" not in text
    kinds = {s.text: s.kind for s in doc.blocks[0].spans if s.link}
    assert kinds == {"@some_project": "mention", "#tagged": "hashtag", "example.org": "link"}


def test_regression_other_authors_with_same_display_name_are_not_merged():
    page = B.page(B.post(ME, PID, "main post", name="Same Name"),
                  B.post("someone_else", "1900000000000000002", "a reply from another account", name="Same Name"),
                  B.post(ME, "1900000000000000003", "author follow-up", name="Same Name"))
    plain = parse_saved_html(page, target_id=PID)
    assert plain.plain_text() == "main post"
    threaded = parse_saved_html(page, target_id=PID, thread=True)
    assert "another account" not in threaded.plain_text()           # 中间隔着别人的回帖：连续性断了，不并入
    page2 = B.page(B.post(ME, PID, "main post"), B.post(ME, "1900000000000000003", "author follow-up"),
                   B.post("someone_else", "1900000000000000002", "a reply from another account"))
    assert parse_saved_html(page2, target_id=PID).plain_text() == "main post"
    merged = parse_saved_html(page2, target_id=PID, thread=True)
    assert merged.plain_text() == "main post\nauthor follow-up"
    assert merged.extra["thread_ids"] == ["1900000000000000003"]


# ---------------------------------------------------------------- 各种内容组合

def test_pure_text_with_line_breaks_and_metadata():
    html = B.page(B.post(ME, PID, "line one<br>line two <span>tail</span>", when="2026-03-01T08:00:00.000Z"))
    doc = parse_saved_html(html, target_id=PID, meta={"sha256": "abc", "saved_at": "2026-03-02T10:00:00Z",
                                                      "kind": "html"})
    assert doc.plain_text() == "line one\nline two tail"
    assert (doc.author_handle, doc.author_name, doc.published_at) == (ME, "Sample Author", "2026-03-01T08:00:00.000Z")
    assert (doc.completeness, doc.adapter, doc.url) == ("full", "html", f"https://x.com/{ME}/status/{PID}")
    assert doc.source_sha256 == "abc" and doc.saved_at == "2026-03-02T10:00:00Z"


def test_images_keep_order_and_use_original_size():
    media = B.image("SampleImageAAA01", "png") + B.image("SampleImageAAA02")
    doc = parse_saved_html(B.page(B.post(ME, PID, "two pictures", media=media)), target_id=PID)
    assert [b.url for b in doc.media("image")] == [
        "https://pbs.twimg.com/media/SampleImageAAA01?format=png&name=orig",
        "https://pbs.twimg.com/media/SampleImageAAA02?format=jpg&name=orig"]


def test_multiple_videos_and_gif():
    media = B.video("1900000000000000777") + B.video("1900000000000000888", "ext_tw_video_thumb") + B.gif("SampleGifAAAA001")
    doc = parse_saved_html(B.page(B.post(ME, PID, "clips", media=media)), target_id=PID)
    assert types(doc) == ["paragraph", "video", "video", "gif"]
    assert [b.media_id for b in doc.blocks[1:]] == ["1900000000000000777", "1900000000000000888", "SampleGifAAAA001"]
    assert doc.blocks[3].url == "https://video.twimg.com/tweet_video/SampleGifAAAA001.mp4"
    assert not doc.media("image")


def test_quoted_post_keeps_its_own_text_and_media():
    quote = B.quote_card("Quoted Person", "quoted_user", "the quoted words",
                         media=B.image("QuotedImageAAA1") + B.video("1900000000000000999"), post_id="1800000000000000005")
    doc = parse_saved_html(B.page(B.post(ME, PID, "my comment", media=B.image("SampleImageAAA01"), quote=quote)),
                           target_id=PID)
    assert types(doc) == ["paragraph", "image", "embedded_post"]
    assert [b.media_id for b in doc.media()] == ["SampleImageAAA01"]        # 引用帖的媒体不进主帖的媒体列表
    child = doc.blocks[2].child
    assert (child.doc_id, child.author_handle) == ("1800000000000000005", "quoted_user")
    assert child.plain_text() == "the quoted words"
    assert [(b.type, b.media_id) for b in child.media()] == [("image", "QuotedImageAAA1"),
                                                             ("video", "1900000000000000999")]
    assert "the quoted words" in doc.plain_text() and "the quoted words" not in doc.plain_text(include_children=False)


def test_quoted_post_without_permalink_is_kept_with_a_warning():
    quote = B.quote_card("Quoted Person", "quoted_user", "no link here")
    doc = parse_saved_html(B.page(B.post(ME, PID, "see this", quote=quote)), target_id=PID)
    child = doc.blocks[1].child
    assert child.url is None and child.doc_id.startswith("quoted-") and child.warnings


def test_article_cover_embedded_post_media_order_and_unknown_block():
    body = (B.para(B.span("Opening.")) + B.section(B.simple_tweet(ME, "1800000000000000007", "earlier post",
                                                                  media=B.video("1900000000000000555"),
                                                                  show_more=True))
            + B.h2("Part one") + B.section(B.image("SampleImageAAA01")) + B.para(B.span("Between."))
            + B.section(B.video("1900000000000000777")) + B.section(B.image("SampleImageAAA02", "png"))
            + '<figure data-block="true">an odd block</figure>'
            + B.para(B.span("Bold part", "font-weight: bold;") + B.span(" then ") + B.span("slanted", "font-style: italic;")))
    doc = parse_saved_html(B.page(B.article(ME, PID, "Title here", body, cover=B.image("CoverImageAAAA1"))),
                           target_id=PID)
    assert doc.cover.media_id == "CoverImageAAAA1"
    assert types(doc) == ["paragraph", "embedded_post", "heading2", "image", "paragraph", "video", "image",
                          "unknown", "paragraph"]
    assert [b.media_id for b in doc.media()] == ["SampleImageAAA01", "1900000000000000777", "SampleImageAAA02"]
    assert "CoverImageAAAA1" not in [b.media_id for b in doc.media()]       # 封面单独记录，不混进正文图片
    child = doc.blocks[1].child
    assert child.doc_id == "1800000000000000007" and child.media("video")[0].media_id == "1900000000000000555"
    assert child.completeness == "partial" and "text_truncated" in child.flags
    assert doc.blocks[7].text() == "an odd block" and any("不认识的块" in w for w in doc.warnings)
    last = doc.blocks[8].spans
    assert [(s.text, s.bold, s.italic) for s in last] == [("Bold part", True, False), (" then ", False, False),
                                                           ("slanted", False, True)]


def test_avatar_and_emoji_are_not_body_images():
    text = 'hello <img alt="🔥" src="https://abs-0.twimg.com/emoji/v2/svg/1f525.svg"> world'
    doc = parse_saved_html(B.page(B.post(ME, PID, text)), target_id=PID)
    assert types(doc) == ["paragraph"] and doc.plain_text() == "hello 🔥 world"


def test_folded_text_is_marked_partial():
    doc = parse_saved_html(B.page(B.post(ME, PID, "cut off", show_more=True)), target_id=PID)
    assert doc.completeness == "partial" and "text_truncated" in doc.flags


# ---------------------------------------------------------------- 三种保存方式与错误

def test_mhtml_file(tmp_path):
    html = B.page(B.post(ME, PID, "saved as single file — 中文", media=B.image("SampleImageAAA01")))
    path = tmp_path / "post.mhtml"
    path.write_bytes(B.mhtml(html))
    text, meta = load_saved_file(path)
    assert meta["kind"] == "mhtml" and meta["saved_at"] == "2026-03-02T10:00:00Z" and len(meta["sha256"]) == 64
    doc = parse_saved_file(path, target_id=PID)
    assert doc.plain_text() == "saved as single file — 中文" and doc.media("image")[0].media_id == "SampleImageAAA01"
    assert doc.extra["saved_file_kind"] == "mhtml" and doc.saved_at == "2026-03-02T10:00:00Z"


def test_complete_page_restores_media_id_from_local_file_name(tmp_path):
    local = ('<div data-testid="tweetPhoto"><img alt="Image" src="./post_files/SampleImageAAA01.jpg"></div>'
             '<div data-testid="tweetPhoto"><img alt="Image" src="post_files/SampleImageAAA02(1).png"></div>'
             '<img src="./post_files/logo.png">')
    path = tmp_path / "post.html"
    path.write_text(B.page(B.post(ME, PID, "saved complete", media=local)), encoding="utf-8")
    doc = parse_saved_file(path, target_id=PID)
    assert [b.url for b in doc.media("image")] == [
        "https://pbs.twimg.com/media/SampleImageAAA01?format=jpg&name=orig",
        "https://pbs.twimg.com/media/SampleImageAAA02?format=png&name=orig"]
    assert "media_url_restored" in doc.flags


def test_copied_outer_html(tmp_path):
    path = tmp_path / "copied.html"
    path.write_text(B.post(ME, PID, "copied from developer tools"), encoding="utf-8")
    _, meta = load_saved_file(path)
    assert meta["kind"] == "outer_html"
    assert parse_saved_file(path).doc_id == PID                     # 没给目标编号时取页面里的第一条


def test_html_only_shell_is_recognised():
    with pytest.raises(EmptyShellError, match="mhtml"):
        parse_saved_html(B.shell_page(), target_id=PID)


def test_wrong_post_and_missing_file(tmp_path):
    with pytest.raises(SavedHtmlError, match="1900000000000000009"):
        parse_saved_html(B.page(B.post(ME, PID, "x")), target_id="1900000000000000009")
    with pytest.raises(SavedHtmlError, match="找不到文件"):
        parse_saved_file(tmp_path / "nope.mhtml")


@pytest.mark.parametrize("src,expected", [
    ("https://pbs.twimg.com/media/SampleImageAAA01?format=jpg&name=small", ("SampleImageAAA01", "jpg")),
    ("https://pbs.twimg.com/media/SampleImageAAA01.png:large", ("SampleImageAAA01", "png")),
    ("https://pbs.twimg.com/media/Sample_Image-AA1?format=webp&name=900x900", ("Sample_Image-AA1", "webp")),
])
def test_image_url_normalisation(src, expected):
    media_id, url, restored = orig_image_url(src)
    assert (media_id, restored) == (expected[0], False)
    assert url == f"https://pbs.twimg.com/media/{expected[0]}?format={expected[1]}&name=orig"


def test_non_media_urls_are_ignored():
    assert orig_image_url("https://pbs.twimg.com/profile_images/1/a_normal.jpg")[0] is None
    assert orig_image_url("data:image/png;base64,AAAA")[0] is None


def test_committed_sample_files_parse_as_documented():
    """README 里用的两个样例文件（自己构造的内容）。"""
    from pathlib import Path
    fixtures = Path(__file__).parent / "fixtures"
    article = parse_saved_file(fixtures / "sample_article.mhtml", target_id=PID)
    assert article.source_type == "x_article" and article.cover.media_id == "CoverImageAAAA1"
    assert types(article) == ["paragraph", "embedded_post", "heading2", "bulleted", "bulleted", "image", "paragraph",
                              "video", "heading2", "numbered", "numbered", "paragraph"]
    assert article.blocks[1].child.media("video")[0].media_id == "1900000000000000555"
    post = parse_saved_file(fixtures / "sample_post.html", target_id="1900000000000000002")
    assert types(post) == ["paragraph", "image", "video", "embedded_post"] and "\n" in post.blocks[0].text()
