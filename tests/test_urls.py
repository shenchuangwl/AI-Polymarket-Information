import pytest

from pm_information.x.urls import parse_x_url

CANON = "https://x.com/sample_user/status/1900000000000000001"


@pytest.mark.parametrize("url", [
    "https://x.com/sample_user/status/1900000000000000001",
    "https://x.com/sample_user/status/1900000000000000001?s=20",
    "https://twitter.com/sample_user/status/1900000000000000001?s=46&t=abc",
    "http://www.twitter.com/sample_user/status/1900000000000000001/",
    "mobile.twitter.com/sample_user/status/1900000000000000001/photo/1",
    "https://x.com/sample_user/statuses/1900000000000000001",
    "https://x.com/sample_user/article/1900000000000000001",
    "https://x.com/sample_user/article/1900000000000000001/media/1900000000000000002",
    "  https://X.com/sample_user/status/1900000000000000001#m  ",
])
def test_variants_normalize_to_one_address(url):
    x = parse_x_url(url)
    assert (x.kind, x.canonical, x.user, x.post_id) == ("post", CANON, "sample_user", "1900000000000000001")


def test_anonymous_status_path():
    x = parse_x_url("https://x.com/i/web/status/1900000000000000002")
    assert x.kind == "post" and x.canonical == "https://x.com/i/status/1900000000000000002"


@pytest.mark.parametrize("url", ["https://x.com/i/trending/2008938467267428773", "https://x.com/sample_user",
                                 "https://x.com/search?q=polymarket", "https://x.com/home"])
def test_not_a_post_is_a_normal_result(url):
    x = parse_x_url(url)
    assert x.kind == "not_a_post" and x.post_id is None and x.reason


@pytest.mark.parametrize("url", ["", "https://example.com/a/status/1900000000000000001", "ftp://x.com/a/status/19000"])
def test_invalid(url):
    assert parse_x_url(url).kind == "invalid"
