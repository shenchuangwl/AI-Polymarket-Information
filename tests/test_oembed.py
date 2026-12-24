import httpx

from pm_information.x.oembed import fetch_oembed

URL = "https://x.com/sample_user/status/1900000000000000001"
HTML = ('<blockquote class="twitter-tweet"><p lang="en" dir="ltr">First line<br>second line with '
        '<a href="https://x.com/hashtag/tag">#tag</a> and <a href="https://t.co/abc123">example.org/page</a></p>'
        '&mdash; Sample Author (@sample_user) <a href="https://twitter.com/sample_user/status/1900000000000000001'
        '?ref_src=twsrc">March 1, 2026</a></blockquote>')


def _ok(html=HTML):
    return httpx.Response(200, json={"html": html, "author_name": "Sample Author",
                                     "author_url": "https://twitter.com/sample_user"})


def test_ok_is_partial_with_author_date_and_inline_spans(make_http):
    seen = []

    def handler(req):
        seen.append(req.url)
        return _ok()
    doc = fetch_oembed(make_http(handler), URL + "?s=20")
    assert seen[0].params["url"] == URL and seen[0].params["omit_script"] == "1"
    assert (doc.status, doc.completeness, doc.adapter) == ("ok", "partial", "oembed")
    assert (doc.author_name, doc.author_handle, doc.published_at) == ("Sample Author", "sample_user", "2026-03-01")
    assert doc.plain_text() == "First line\nsecond line with #tag and example.org/page"
    kinds = [(s.kind, s.link) for s in doc.blocks[0].spans if s.link]
    assert kinds == [("hashtag", "https://x.com/hashtag/tag"), ("link", "https://t.co/abc123")]
    assert len(doc.blocks) == 1                           # 提及和链接是行内元素，不会拆成多个块


def test_403_is_unavailable_and_not_retried(make_http):
    calls = []
    doc = fetch_oembed(make_http(lambda r: calls.append(1) or httpx.Response(403)), URL)
    assert doc.status == "unavailable" and len(calls) == 1 and doc.extra["http_status"] == 403


def test_404_is_not_found(make_http):
    assert fetch_oembed(make_http(lambda r: httpx.Response(404)), URL).status == "not_found"


def test_not_a_post_makes_no_request(make_http):
    calls = []
    doc = fetch_oembed(make_http(lambda r: calls.append(1) or _ok()), "https://x.com/i/trending/2008938467267428773")
    assert doc.status == "not_a_post" and not calls


def test_5xx_is_retried_then_reported_as_error(make_http, clock):
    calls = []
    http = make_http(lambda r: calls.append(1) or httpx.Response(503), max_retries=2)
    doc = fetch_oembed(http, URL)
    assert doc.status == "error" and len(calls) == 3 and len(clock.sleeps) == 2


def test_429_waits_for_retry_after(make_http, clock):
    state = {"n": 0}

    def handler(req):
        state["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "7"}) if state["n"] == 1 else _ok()
    assert fetch_oembed(make_http(handler), URL).status == "ok"
    assert clock.sleeps == [7.0]


def test_article_only_returns_a_short_link(make_http):
    html = ('<blockquote><p lang="zxx" dir="ltr"><a href="https://t.co/abc123">https://t.co/abc123</a></p>'
            '&mdash; A (@sample_user) <a href="https://twitter.com/sample_user/status/1">March 2, 2026</a></blockquote>')
    doc = fetch_oembed(make_http(lambda r: _ok(html)), URL)
    assert doc.status == "ok" and "article_link_only" in doc.flags and doc.warnings


def test_empty_body_is_an_error(make_http):
    assert fetch_oembed(make_http(lambda r: httpx.Response(200, json={"html": ""})), URL).status == "error"
