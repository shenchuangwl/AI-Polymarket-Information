"""本机会话后端（可选）：只读白名单、参数校验、解析、规范化、登录信息、选工具、间隔。全部用假的执行器，不启动任何真实工具。"""

import os

import pytest


def test_safety_net_blocks_real_tools_and_the_real_cookie_file():
    """本机真的装着这些工具，也真的有 cookie 文件：任何测试都不能碰到它们。"""
    from pm_information.x import cli_backend as cb
    assert "TWITTER_AUTH_TOKEN" not in os.environ and "TWITTER_CT0" not in os.environ
    assert os.environ.get("PM_INFO_NO_AGENT_REACH") == "1" and os.environ.get("PM_INFO_NO_DOTENV") == "1"
    with pytest.raises(AssertionError, match="真实"):
        cb.default_runner(["opencli", "twitter", "search", "x", "--limit", "1", "-f", "json"], {}, 1.0)
    with pytest.raises(AssertionError, match="真实"):
        cb.default_which("opencli")
    assert not cb.AGENT_REACH_CONFIG.exists() and ".agent-reach" not in str(cb.AGENT_REACH_CONFIG)


# ---------------------------------------------------------------- 脱敏

FAKE_AUTH = "a1b2c3d4e5" * 4                               # 假的登录信息：用乘法拼出来，文件里没有完整的值
FAKE_CT0 = "0f1e2d3c4b" * 16


@pytest.mark.parametrize("template", [
    "TWITTER_CT0={v}",
    "twitter_ct0: {v}",
    "ct0={v}",
    "Cookie: auth_token=abc123abc123abc1; ct0={v}",
    "csrf={v}",
    '"ct0": "{v}"',
])
def test_cookie_values_are_redacted_even_when_not_registered(template):
    from pm_information.log import redact
    value = "9e8d7c6b5a" * 16                              # 只在这里用的值：别的测试不会把它登记成密钥
    out = redact(template.format(v=value))
    assert value not in out and value[:40] not in out and "***" in out


def test_twitter_cookie_variables_are_registered_at_startup(monkeypatch):
    from pm_information import config
    from pm_information.log import redact
    assert {"TWITTER_AUTH_TOKEN", "TWITTER_CT0"} <= set(config.SECRET_VARS)
    monkeypatch.setenv("TWITTER_CT0", "plain ct0 value/without shape 7Q")
    config.register_known_secrets()
    assert redact("x plain ct0 value/without shape 7Q y") == "x *** y"


# ---------------------------------------------------------------- 只读白名单与参数校验

from fixtures import xcli as X                                                    # noqa: E402
from pm_information import config                                                 # noqa: E402
from pm_information.http import NetworkError                                      # noqa: E402
from pm_information.x import cli_backend as cb                                    # noqa: E402

CFG = config.load_config()
PID, PID2, PID3 = "1900000000000000101", "1900000000000000102", "1900000000000000103"


def backend(tools: X.FakeTools, clock=None, environ=None, agent_reach_path=None, **xcli) -> cb.CliBackend:
    cfg = {**CFG, "x": {**CFG["x"], "cli": {**CFG["x"]["cli"], **xcli}}}
    kw = {"sleep": clock.sleep, "clock": clock.clock} if clock is not None else {"sleep": lambda s: None}
    return cb.CliBackend(cfg, runner=tools, which=tools.which, environ={} if environ is None else environ,
                         agent_reach_path=agent_reach_path, **kw)


WRITE_COMMANDS = ["post", "tweet-create", "like", "unlike", "follow", "unfollow", "delete", "reply", "retweet",
                  "bookmark", "bookmarks", "dm", "block", "mute", "upload", "login", "logout"]


@pytest.mark.parametrize("tool", ["opencli", "twitter-cli"])
@pytest.mark.parametrize("sub", WRITE_COMMANDS + ["timeline", "profile", "feed", "check-update", "notifications"])
def test_commands_outside_the_table_cannot_be_built(tool, sub):
    with pytest.raises(cb.ReadOnlyViolation):
        cb.build_argv(tool, sub, query="x", user="someone", post_id=PID, count=5)


@pytest.mark.parametrize("argv", [
    ["opencli", "twitter", "post", "hello"],
    ["opencli", "twitter", "like", PID],
    ["opencli", "weibo", "search", "x", "--limit", "5", "-f", "json"],            # 第二个参数必须是 twitter
    ["opencli", "twitter", "timeline", "--limit", "5", "-f", "json"],
    ["opencli", "twitter", "search", "x", "--limit", "5", "-f", "json", "--post"],   # 模板以外多出来的参数
    ["opencli", "twitter", "search", "-x", "--limit", "5", "-f", "json"],
    ["twitter", "feed", "-n", "5", "--json"],
    ["twitter", "post", "hello"],
    ["twitter", "search", "x", "-n", "5", "--json", "--delete"],
    ["twitter", "tweet", "not-a-number", "-n", "20", "--json"],
    ["agent-reach", "check-update"],
    ["agent-reach", "doctor"],
    ["bash", "-c", "true"],
    [],
])
def test_hand_written_commands_are_stopped_before_any_process_starts(argv):
    tools = X.FakeTools()
    with pytest.raises(cb.ReadOnlyViolation):
        backend(tools)._spawn(argv, 5.0)
    assert tools.calls == []


def test_allowed_commands_have_fixed_shapes():
    assert cb.build_argv("opencli", "search", query="polymarket 5min", count=5) == \
        ["opencli", "twitter", "search", "polymarket 5min", "--limit", "5", "-f", "json"]
    assert cb.build_argv("opencli", "tweets", user="@Some_User", count=500)[2:6] == ["tweets", "Some_User", "--limit", "100"]
    assert cb.build_argv("opencli", "thread", post_id=PID)[:4] == ["opencli", "twitter", "thread", PID]
    assert cb.build_argv("opencli", "article", post_id=PID) == ["opencli", "twitter", "article", PID, "-f", "json"]
    assert cb.build_argv("twitter-cli", "search", query="a b", count=0) == ["twitter", "search", "a b", "-n", "1", "--json"]
    assert cb.build_argv("twitter-cli", "user-posts", user="Some_User", count=7) == \
        ["twitter", "user-posts", "Some_User", "-n", "7", "--json"]
    assert cb.build_argv("twitter-cli", "tweet", post_id=PID) == ["twitter", "tweet", PID, "-n", "20", "--json"]
    assert cb.build_argv("twitter-cli", "article", post_id=PID) == ["twitter", "article", PID, "--json"]
    assert cb.build_argv("twitter-cli", "status") == ["twitter", "status", "--json"]
    assert cb.build_argv("agent-reach", "doctor") == ["agent-reach", "doctor", "--json"]
    for (tool, sub) in cb.COMMANDS:                                             # 表里的每一条都能通过第二道检查
        argv = cb.build_argv(tool, sub, query="q", user="u", post_id=PID, count=3)
        assert cb.verify_argv(argv) == (tool, sub)


@pytest.mark.parametrize("kwargs", [
    {"user": "has space"}, {"user": "way_too_long_for_a_handle"}, {"user": "-n"}, {"user": ""}, {"user": "a/b"},
])
def test_bad_account_names_are_rejected(kwargs):
    with pytest.raises(cb.InvalidArgument):
        cb.build_argv("twitter-cli", "user-posts", count=5, **kwargs)


@pytest.mark.parametrize("pid", ["12ab", "1234", "1" * 26, "-1", "", "19000 00001"])
def test_bad_post_ids_are_rejected(pid):
    with pytest.raises(cb.InvalidArgument):
        cb.build_argv("opencli", "thread", post_id=pid)


@pytest.mark.parametrize("query", ["", "   ", "--help", "-n 5", "two\nlines", "nul\x00byte", "x" * 501])
def test_bad_queries_are_rejected(query):
    with pytest.raises(cb.InvalidArgument):
        cb.build_argv("opencli", "search", query=query, count=5)


def test_invalid_arguments_and_setup_problems_are_usage_errors_not_crashes():
    assert issubclass(cb.InvalidArgument, cb.BackendSetupError)
    assert issubclass(cb.BackendNotInstalled, cb.BackendSetupError)
    assert issubclass(cb.BackendNotLoggedIn, cb.BackendSetupError)
    assert issubclass(cb.BackendUnavailable, NetworkError)                      # 复用“接口不可用”的退出码 3
    assert not issubclass(cb.ReadOnlyViolation, (cb.BackendSetupError, cb.BackendError, NetworkError))


# ---------------------------------------------------------------- 解析与规范化

import json                                                                       # noqa: E402

from pm_information import wallets                                                # noqa: E402
from pm_information.log import redact                                             # noqa: E402

COOKIE_ENV = {"TWITTER_AUTH_TOKEN": FAKE_AUTH, "TWITTER_CT0": FAKE_CT0}


def test_opencli_search_items_become_partial_documents_without_private_fields():
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([
        X.oc_post(PID, "First paragraph about Polymarket BTC 5min.\n\nSecond paragraph.", media_urls=[X.VIDEO],
                  media_posters=[X.POSTER],
                  quoted=X.oc_quote(PID2, "quoted words", media_urls=[X.IMAGE], media_posters=[X.IMAGE])),
        X.oc_post(PID3, "image post", author="other_user", media_urls=[X.IMAGE, X.IMAGE, X.GIF],
                  media_posters=[X.IMAGE, X.IMAGE, "https://pbs.twimg.com/tweet_video_thumb/SampleGifAAAA001.jpg"],
                  views="not-a-number", card={"name": "summary", "url": "https://example.org/x", "domain": "example.org"}),
    ]))
    items = backend(tools).search("opencli", "polymarket btc 5min", 5)
    first = items[0].doc
    assert [b.type for b in first.blocks] == ["paragraph", "paragraph", "video", "embedded_post"]
    assert (first.blocks[2].url, first.blocks[2].poster) == (X.VIDEO, X.POSTER)             # 封面不另生成图片块
    assert (first.adapter, first.completeness, first.source_type, first.status) == ("cli", "partial", "x_post", "ok")
    assert first.url == f"https://x.com/sample_user/status/{PID}" and first.author_handle == "sample_user"
    assert first.published_at == "2026-12-22T10:28:02Z" and "cli_listing" in first.flags
    assert first.extra == {"backend": "opencli", "command": "search"}
    child = first.blocks[3].child
    assert (child.author_name, child.author_handle, child.doc_id) == ("Quoted Person", "quoted_user", PID2)
    assert [b.type for b in child.blocks] == ["paragraph", "image"] and child.fetched_at is None
    dumped = first.to_json()
    assert "invented bio" not in dumped and "likes" not in dumped and "views" not in dumped
    assert items[0].metrics["likes"] == 12 and items[0].metrics["views"] == 3456            # views 是字符串，转成整数
    assert items[0].source == "cli:opencli:search"
    second = items[1]
    assert [b.type for b in second.doc.blocks] == ["paragraph", "image", "gif"]             # 同一张图只留一份
    assert second.doc.blocks[1].url == "https://pbs.twimg.com/media/SampleImageAAA01?format=jpg&name=orig"
    assert second.metrics["views"] is None and "example.org" not in second.doc.to_json()    # 转不了留空；卡片丢弃
    assert tools.calls[0][1:] == ["twitter", "search", "polymarket btc 5min", "--limit", "5", "-f", "json"]


def test_opencli_values_written_as_strings_are_understood_too():
    raw = X.oc_post(PID, "text", likes="15", media_urls=f"['{X.VIDEO}']", media_posters=f"['{X.POSTER}']",
                    has_media="True", author="not a handle!", created="not a date")
    item = cb.to_item("opencli", "search", raw)
    assert [b.type for b in item.doc.blocks] == ["paragraph", "video"] and item.metrics["likes"] == 15
    assert item.doc.url == f"https://x.com/i/status/{PID}" and item.doc.author_handle is None   # 不像账号名：用匿名地址
    assert item.doc.published_at is None and any("时间" in w for w in item.doc.warnings)


def test_listing_flags_article_links_and_truncated_text():
    only_link = cb.to_item("opencli", "search", X.oc_post(PID, "https://t.co/AbCdEf1234"))
    assert {"cli_listing", "article_link_only"} <= set(only_link.doc.flags)
    cut = cb.to_item("twitter-cli", "user-posts", X.tw_post(PID, "the text stops here…"))
    assert {"cli_listing", "text_may_be_truncated"} <= set(cut.doc.flags) and cut.doc.completeness == "partial"


def test_twitter_cli_timeline_keeps_expanded_links_and_skips_retweets():
    wallet = "0x" + "ab12" * 10
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "user-posts", X.tw_ok([
        X.tw_post(PID, "profile https://t.co/abc123", urls=[f"https://polymarket.com/profile/{wallet}"]),
        X.tw_post(PID2, "RT @someone: something", is_retweet=True),
        X.tw_post(PID3, "with media", created_iso=None,
                  media=[{"type": "video", "url": X.VIDEO, "width": 720, "height": 1280},
                         {"type": "photo", "url": X.IMAGE, "width": 10, "height": 10},
                         {"type": "animated_gif", "url": X.GIF, "width": 10, "height": 10},
                         {"type": "hologram", "url": "https://example.org/x"}]),
    ]))
    b = backend(tools, environ=dict(COOKIE_ENV))
    items = b.timeline("twitter-cli", "@sample_user", 5)
    assert [i.doc.doc_id for i in items] == [PID, PID3] and b.stats["retweets_skipped"] == 1
    doc = items[0].doc
    assert doc.blocks[0].text() == "profile https://t.co/abc123"                            # 正文不改动
    assert [s.link for s in doc.blocks[-1].spans if s.link] == [f"https://polymarket.com/profile/{wallet}"]
    assert (doc.author_name, doc.author_handle, doc.published_at) == ("Sample Author", "sample_user",
                                                                     "2026-12-22T10:28:02Z")
    assert items[0].metrics == {"likes": 12, "retweets": 3, "replies": 2, "quotes": 1, "views": 3456, "bookmarks": 4}
    assert items[0].source == "cli:twitter-cli:user-posts" and doc.extra == {"backend": "twitter-cli",
                                                                           "command": "user-posts"}
    dumped = doc.to_json()
    assert "profile_images" not in dumped and "700000000000000001" not in dumped and "18:28" not in dumped
    assert [r["wallet"] for r in wallets.extract([doc], CFG)] == [wallet]                   # 钱包清单能从链接里取到地址
    media = items[1].doc
    assert [b.type for b in media.blocks] == ["paragraph", "video", "image", "gif"]
    assert media.published_at == "2026-12-22T10:28:02Z"                                     # 没有 ISO 时间时用 createdAt
    assert any("hologram" in w or "不认识" in w for w in media.warnings)
    assert tools.calls[0][1:] == ["user-posts", "sample_user", "-n", "5", "--json"]


@pytest.mark.parametrize("sub,code,message,expected", [
    ("search", "not_found", "Twitter API error (HTTP 404): Twitter API error 404: ", cb.SearchUnsupported),
    ("tweet", "not_found", "Twitter API error (HTTP 404): Twitter API error 404: ", cb.EndpointNotFound),   # 接口出错，不是“没有这条”
    ("article", "api_error", "This post is from a protected account", cb.PostMissing),
    ("search", "api_error", "Twitter API error (HTTP 429): Too Many Requests", cb.BackendUnavailable),
    ("search", "rate_limited", "slow down", cb.BackendUnavailable),
    ("user-posts", "api_error", "Twitter API error (HTTP 401): Could not authenticate you", cb.BackendNotLoggedIn),
    ("user-posts", "api_error", "Twitter API error (HTTP 403): Forbidden", cb.BackendNotLoggedIn),
    ("search", "not_authenticated", "please log in first", cb.BackendNotLoggedIn),
    ("search", "api_error", "Twitter API error (HTTP 503): Service Unavailable", cb.BackendUnavailable),
    ("search", "network_error", "connection reset", cb.BackendUnavailable),
    ("search", "api_error", "--max must be greater than 0", cb.BackendError),
    ("user-posts", "not_found", "User not found", cb.BackendError),
])
def test_error_envelopes_are_classified(sub, code, message, expected):
    with pytest.raises(expected) as e:
        cb.parse_output("twitter-cli", sub, X.tw_err(code, message))
    assert type(e.value) is expected


def test_error_text_is_short_and_redacted_and_never_includes_stderr():
    done = X.tw_err("api_error", "boom ct0=" + FAKE_CT0 + " " + "z" * 500, stderr="stderr-only-marker " + FAKE_AUTH)
    with pytest.raises(cb.BackendError) as e:
        cb.parse_output("twitter-cli", "search", done)
    msg = str(e.value)
    assert FAKE_CT0 not in msg and FAKE_AUTH not in msg and "stderr-only-marker" not in msg
    assert "api_error" in msg and len(msg) < 400


@pytest.mark.parametrize("tool,stdout", [
    ("twitter-cli", ""), ("twitter-cli", "  \n"), ("twitter-cli", "<html>Bad gateway</html>"),
    ("twitter-cli", '{"data": []}'), ("twitter-cli", '"just a string"'), ("twitter-cli", "[]"),
    ("twitter-cli", '{"ok": true}'), ("twitter-cli", '{"ok": true, "data": "text"}'),
    ("opencli", ""), ("opencli", "<html>"), ("opencli", '{"ok": true, "data": []}'), ("opencli", "42"),
    ("opencli", '["a", "b"]'),
])
def test_unreadable_output_is_an_error_not_an_empty_result(tool, stdout):
    with pytest.raises(cb.BackendError):
        cb.parse_output(tool, "search", cb.Completed(0, stdout, ""))


def test_banners_and_colour_codes_are_tolerated_and_empty_lists_mean_zero():
    payload = json.dumps([X.oc_post(PID)], indent=2)
    noisy = cb.Completed(0, "Checking for updates...\n\x1b[32m" + payload + "\x1b[0m\n", "")
    assert [r["id"] for r in cb.parse_output("opencli", "search", noisy)] == [PID]
    assert cb.parse_output("opencli", "search", X.out([])) == []
    assert cb.parse_output("twitter-cli", "search", X.tw_ok([])) == []
    assert cb.parse_output("twitter-cli", "article", X.tw_ok(X.tw_post(PID, articleTitle="T", articleText="B")))[0]["id"] == PID


def test_login_and_rate_limit_words_in_unreadable_output_are_still_classified():
    """没有认得的错误代码时的兜底：只凭关键词。OpenCLI 1.8.6 真实的出错形状见 test_review_round3.py。"""
    with pytest.raises(cb.BackendNotLoggedIn):
        cb.parse_output("opencli", "search", cb.Completed(1, "Error: not logged in. Please log in to x.com first.\n", ""))
    with pytest.raises(cb.BackendNotLoggedIn):                               # 标准输出是空的：只用标准错误来分类，不转发它
        cb.parse_output("opencli", "search", cb.Completed(1, "", "Error: login required (HTTP 401) for my_private_handle\n"))
    with pytest.raises(cb.BackendUnavailable):
        cb.parse_output("opencli", "search", cb.Completed(1, "", "HTTP 429 rate limit exceeded\n"))
    with pytest.raises(cb.BackendError) as e:
        cb.parse_output("opencli", "search", cb.Completed(1, "", "something odd about my_private_handle\n"))
    assert "my_private_handle" not in str(e.value) and type(e.value) is cb.BackendError


def test_items_without_id_or_text_are_skipped_and_counted_but_all_bad_is_an_error():
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(PID), {"author": "x"}, X.oc_post("", "no id")]), X.out([{"author": "x"}]))
    b = backend(tools)
    assert [i.doc.doc_id for i in b.search("opencli", "q", 5)] == [PID] and b.stats["items_invalid"] == 2
    with pytest.raises(cb.BackendError, match="编号或正文"):
        b.search("opencli", "q", 5)


def test_status_and_doctor_output_is_reduced_to_the_two_facts_we_need():
    assert cb.parse_output("twitter-cli", "status", X.tw_status(True)) == [{"authenticated": True}]
    assert cb.parse_output("agent-reach", "doctor", X.agent_reach("OpenCLI")) == [{"status": "ok",
                                                                                 "active_backend": "OpenCLI"}]


# ---------------------------------------------------------------- 超时、间隔、调用上限

def test_timeout_is_reported_as_unavailable():
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.timeout_error())
    with pytest.raises(cb.BackendUnavailable, match="120"):
        backend(tools).search("opencli", "q", 5)
    assert tools.timeouts == [120.0]


def test_calls_are_spaced_and_the_floor_is_two_seconds(clock):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([]))
    b = backend(tools, clock=clock)
    for q in ("a", "b", "c"):
        b.search("opencli", q, 5)
    assert clock.sleeps == [6.0, 6.0]                                        # 第一次调用前不等，最后一次调用后不等
    fast = type(clock)()
    b = backend(tools, clock=fast, min_interval_seconds=2)
    for q in ("a", "b", "c"):
        b.search("opencli", q, 5)
    assert fast.sleeps == [2.0, 2.0] and b.gap == 2.0
    with pytest.raises(config.ConfigError, match="min_interval_seconds"):     # 低于 2 秒是配置错误，不再悄悄按 2 秒执行
        backend(tools, clock=type(clock)(), min_interval_seconds=0.5)


def test_call_limit_is_checked_before_a_run_and_enforced_during_it():
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([]))
    b = backend(tools, max_calls_per_run=2)
    with pytest.raises(cb.CallLimitExceeded, match="max_calls_per_run"):
        b.plan(3)
    b.plan(2)
    b.search("opencli", "a", 5)
    b.search("opencli", "b", 5)
    with pytest.raises(cb.CallLimitExceeded):
        b.search("opencli", "c", 5)
    assert len(tools.calls) == 2 and b.calls == 2


# ---------------------------------------------------------------- 选哪个工具

def test_named_backend_is_used_alone_and_never_swapped():
    assert backend(X.FakeTools(), backend="twitter-cli").order() == ["twitter-cli"]
    assert backend(X.FakeTools(), backend="OpenCLI").order() == ["opencli"]                 # 写法不敏感
    assert backend(X.FakeTools(), backend="twitter_cli").order() == ["twitter-cli"]
    tools = X.FakeTools(installed=("twitter", "agent-reach"))
    with pytest.raises(cb.BackendNotInstalled, match="opencli"):
        backend(tools, backend="opencli").order()
    assert tools.calls == []
    with pytest.raises(config.ConfigError):
        backend(X.FakeTools(), backend="firefox")


def test_auto_asks_agent_reach_once_and_only_for_the_active_backend():
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI"))
    b = backend(tools)
    assert b.order() == ["opencli", "twitter-cli"] and b.order() == ["opencli", "twitter-cli"]
    assert tools.subs() == [("agent-reach", "doctor")] and tools.timeouts == [60.0]
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("twitter-cli"))
    assert backend(tools).order() == ["twitter-cli", "opencli"]
    tools = X.FakeTools(installed=("twitter", "agent-reach")).on("agent-reach", "doctor", X.agent_reach("OpenCLI"))
    assert backend(tools).order() == ["twitter-cli"]                                       # 它报告的没装：用另一个
    for broken in (X.timeout_error(), cb.Completed(1, "not json", "boom"), cb.Completed(0, "[]", ""),
                   X.agent_reach(None)):
        tools = X.FakeTools().on("agent-reach", "doctor", broken)
        assert backend(tools).order() == ["opencli", "twitter-cli"]                         # 问不到不算错
    tools = X.FakeTools(installed=("twitter",))
    assert backend(tools).order() == ["twitter-cli"] and tools.calls == []
    tools = X.FakeTools(installed=("agent-reach",))
    with pytest.raises(cb.BackendNotInstalled, match="npm install"):
        backend(tools).order()
    assert tools.calls == []                                                               # 一个都没装：不启动任何进程


# ---------------------------------------------------------------- 登录信息

def cookie_file(tmp_path, text=None):
    f = tmp_path / "agent_reach_config.yaml"
    f.write_text(text if text is not None else
                 f"# 假的配置\nother_token: should-not-be-read-1234\ntwitter_auth_token: \"{FAKE_AUTH}\"   # 注释\n"
                 f"twitter_ct0: '{FAKE_CT0}'\nnested:\n  twitter_ct0: wrong-nested-value\n", encoding="utf-8")
    return f


def test_cookies_from_the_environment_win_and_the_file_is_not_opened(tmp_path):
    got = cb.load_cookies(dict(COOKIE_ENV), tmp_path, True)                  # 给的是目录：真去读就会出错
    assert got == COOKIE_ENV
    other = cookie_file(tmp_path, "twitter_auth_token: file-value-aaaa1111\ntwitter_ct0: file-value-bbbb2222\n")
    assert cb.load_cookies(dict(COOKIE_ENV), other, True) == COOKIE_ENV


def test_cookie_file_is_read_when_the_environment_is_incomplete(tmp_path):
    f = cookie_file(tmp_path)
    got = cb.load_cookies({"TWITTER_AUTH_TOKEN": "only-one-of-the-two"}, f, True)
    assert got == COOKIE_ENV                                                 # 两个值来自同一处，不和环境变量混用
    assert redact(f"x {FAKE_AUTH} y {FAKE_CT0[:60]}") .count("***") >= 1 and FAKE_AUTH not in redact(f"x {FAKE_AUTH} y")
    plain = cookie_file(tmp_path, f"twitter_auth_token: {FAKE_AUTH} # c\ntwitter_ct0:   {FAKE_CT0}\n")
    assert cb.load_cookies({}, plain, True) == COOKIE_ENV                    # 不带引号、带行尾注释
    half = cookie_file(tmp_path, f"twitter_auth_token: {FAKE_AUTH}\n")
    assert cb.load_cookies({}, half, True) is None
    assert cb.load_cookies({}, tmp_path / "missing.yaml", True) is None
    assert cb.load_cookies({}, cookie_file(tmp_path), False) is None         # 不允许读文件时不读


@pytest.mark.parametrize("switch", ["PM_INFO_NO_AGENT_REACH", "PM_INFO_NO_DOTENV"])
def test_switches_turn_the_cookie_file_off(tmp_path, switch):
    tools = X.FakeTools(installed=("twitter",))
    b = backend(tools, environ={switch: "1"}, agent_reach_path=cookie_file(tmp_path))
    with pytest.raises(cb.BackendNotLoggedIn, match="TWITTER_AUTH_TOKEN"):
        b.timeline("twitter-cli", "sample_user", 5)
    assert tools.calls == []                                                 # 缺登录信息：一次进程都不启动


def test_cookies_travel_only_in_the_twitter_cli_child_environment(tmp_path):
    others = {"X_BEARER_TOKEN": "bearer-value-123456", "NOTION_TOKEN": "notion-value-123456",
              "NOTION_PARENT_ID": "parent-value-123456", "GITHUB_TOKEN": "github-value-123456",
              "GH_TOKEN": "gh-value-123456"}
    environ = {"PATH": "/usr/bin", **others}
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "user-posts", X.tw_ok([X.tw_post(PID)]))
    b = backend(tools, environ=environ, agent_reach_path=cookie_file(tmp_path))
    b.timeline("twitter-cli", "sample_user", 5)
    env, argv = tools.envs[0], tools.calls[0]
    assert env["TWITTER_AUTH_TOKEN"] == FAKE_AUTH and env["TWITTER_CT0"] == FAKE_CT0
    assert env["NO_COLOR"] == "1" and env["PATH"] == "/usr/bin"
    assert not any(FAKE_AUTH in a or FAKE_CT0 in a for a in argv)            # 不进命令行（ps 看得到）
    assert not set(others) & set(env)                                        # 第三方工具拿不到本项目的其他令牌
    assert "TWITTER_CT0" not in environ and "TWITTER_CT0" not in os.environ  # 不写回环境
    assert argv[0] == "/opt/private-home-dir/bin/twitter"                    # 用 which 找到的绝对路径执行


def test_opencli_never_reads_or_receives_the_cookies(tmp_path):
    tools = X.FakeTools(installed=("opencli", "agent-reach")).on("opencli", "search", X.out([X.oc_post(PID)])) \
        .on("agent-reach", "doctor", X.agent_reach("OpenCLI"))
    b = backend(tools, environ={**COOKIE_ENV, "GITHUB_TOKEN": "github-value-123456"}, agent_reach_path=tmp_path)
    b.search(b.order()[0], "q", 5)                                           # agent_reach_path 是目录：读了就会出错
    for env in tools.envs:
        assert "TWITTER_AUTH_TOKEN" not in env and "TWITTER_CT0" not in env and "GITHUB_TOKEN" not in env


def test_bracketed_log_lines_before_the_json_and_abbreviated_counts_are_understood():
    payload = json.dumps([X.oc_post(PID, views="1.2K", likes="3M")], indent=2)
    noisy = cb.Completed(0, "[info] checking for updates\n{not json either\n" + payload + "\ntrailing note\n", "")
    raw = cb.parse_output("opencli", "search", noisy)
    item = cb.to_item("opencli", "search", raw[0])
    assert (item.metrics["views"], item.metrics["likes"]) == (1200, 3000000)
    assert cb.to_item("opencli", "search", X.oc_post(PID, views="12.5万")).metrics["views"] == 125000


@pytest.mark.parametrize("text,expected", [
    ("Tue Dec 22 10:28:02 +0000 2026", "2026-12-22T10:28:02Z"),
    ("Tue Dec 22 10:28:02 +0900 2026", "2026-12-22T01:28:02Z"),          # 带时区的换算成 UTC
    ("Fri Jan 01 00:30:00 -0500 2027", "2027-01-01T05:30:00Z"),
    ("2026-12-22T10:28:02+00:00", "2026-12-22T10:28:02Z"),
    ("2026-12-22T18:28:02+08:00", "2026-12-22T10:28:02Z"),
    ("2026-12-22T10:28:02Z", "2026-12-22T10:28:02Z"),
    ("2026-12-22 10:28:02", "2026-12-22T10:28:02Z"),                     # 没写时区的按 UTC
    ("Tue Foo 22 10:28:02 +0000 2026", None), ("yesterday", None), ("", None), (None, None),
])
def test_times_are_normalised_to_utc_without_depending_on_the_locale(text, expected):
    assert cb.to_utc(text) == expected
