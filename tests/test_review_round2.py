"""第二轮独立审查的回归测试，按审查条目的编号排列。除了注明“钉住已有行为”的几处，每个测试在修复前都会失败。

全部离线：第三方工具是假的执行器，网络是 httpx.MockTransport；登录信息之类的值都是用乘法拼出来的假值。
"""

import csv
import io
import json
import os
import subprocess
import sys

import httpx
import pytest

import test_cli as TC
from fixtures import xcli as X
from pm_information import cli, config
from pm_information.log import redact, register_secret
from pm_information.x import cli_backend as cb
from pm_information.x import urls as xurls
from pm_information.x.urls import parse_x_url

REAL_RUNNER = cb.default_runner                            # 收集测试时取到的是原来的函数；conftest 的保险只在测试期间换掉模块属性
CFG = config.load_config()
PID, PID2, PID3 = "1900000000000000101", "1900000000000000102", "1900000000000000103"
URL = f"https://x.com/sample_user/status/{PID}"
ARTICLE_URL = f"https://x.com/sample_user/article/{PID}"
FAKE_AUTH = "a1b2c3d4e5" * 4                               # 假的登录信息：用乘法拼出来，文件里没有完整的值
FAKE_CT0 = "0f1e2d3c4b" * 16
COOKIE_ENV = {"TWITTER_AUTH_TOKEN": FAKE_AUTH, "TWITTER_CT0": FAKE_CT0}
HIT = "Polymarket BTC 5min bot results"


def backend(tools: X.FakeTools, clock=None, environ=None, **xcli) -> cb.CliBackend:
    cfg = {**CFG, "x": {**CFG["x"], "cli": {**CFG["x"]["cli"], **xcli}}}
    kw = {"sleep": clock.sleep, "clock": clock.clock} if clock is not None else {"sleep": lambda s: None}
    return cb.CliBackend(cfg, runner=tools, which=tools.which, environ={} if environ is None else environ, **kw)


def run(args, tmp_path, capsys, tools=None, cfg: str | None = None, transport=TC.world, sleep=None):
    extra = []
    if cfg is not None:
        f = tmp_path / "local.toml"
        f.write_text(cfg, encoding="utf-8")
        extra = ["--config", str(f)]
    kw = {"runner": tools, "which": tools.which} if tools is not None else {}
    code = cli.main(["--out-dir", str(tmp_path / "out"), *extra, *args], transport=httpx.MockTransport(transport),
                    sleep=sleep or (lambda seconds: None), **kw)
    return code, capsys.readouterr()


def with_cookies(monkeypatch) -> None:
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)


def files_under(path) -> str:
    return "".join(p.read_text(encoding="utf-8", errors="replace") for p in path.rglob("*") if p.is_file())


def read_csv(path) -> list[dict]:
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


# ---------------------------------------------------------------- 2 给的是长文地址、长文没读到

def test_article_address_without_its_body_is_partial_and_keeps_the_tool_error(tmp_path, capsys):
    """帖子读到了（一句导语），读长文时工具输出看不懂：不能标成 full 的普通帖，被吞掉的错误要写进告警。"""
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "thread", X.out([X.oc_post(PID, "A teaser sentence for the long read", url=URL)])) \
        .on("opencli", "article", X.Completed(0, "<html>format changed</html>", ""))
    doc = backend(tools).fetch_post(parse_x_url(ARTICLE_URL))
    assert (doc.status, doc.completeness) == ("ok", "partial") and "article_link_only" in doc.flags
    assert any("工具出错" in w and "格式不认识" in w for w in doc.warnings)
    assert any("--html" in w for w in doc.warnings)
    code, out = run(["x", "save", ARTICLE_URL, "--adapter", "cli"], tmp_path, capsys, tools)
    assert code == 0 and "完整度：partial" in out.out and "工具出错" in out.out
    saved = json.loads((tmp_path / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8"))
    assert saved["completeness"] == "partial" and "article_link_only" in saved["flags"]


def test_not_an_article_and_a_tool_error_are_told_apart():
    """帖子里的链接指向一篇长文：工具明确说“没有这篇长文”时照普通帖保存；工具出错时不知道是不是长文，不能标 full。"""
    post = X.tw_post(PID, "Worth reading, a long piece https://t.co/AbCdEf1234",
                     urls=[f"https://x.com/other_user/article/{PID2}"])
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "tweet", X.tw_ok([post])).on(
        "twitter", "article", X.tw_err("not_found", f"Tweet {PID} has no article content"))
    doc = backend(tools, environ=dict(COOKIE_ENV)).fetch_post(parse_x_url(URL))
    assert doc.completeness == "full" and not any("工具出错" in w for w in doc.warnings)
    tools.on("twitter", "article", X.tw_err("api_error", "--max must be greater than 0"))
    doc = backend(tools, environ=dict(COOKIE_ENV)).fetch_post(parse_x_url(URL))
    assert doc.completeness == "partial" and "article_link_only" not in doc.flags
    assert any("工具出错" in w and "api_error" in w for w in doc.warnings)
    assert doc.source_type == "x_post" and "Worth reading" in doc.plain_text()


def test_article_error_is_kept_when_the_post_itself_was_not_returned():
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "thread", X.out([])) \
        .on("opencli", "article", X.Completed(0, "<html>format changed</html>", ""))
    doc = backend(tools).fetch_post(parse_x_url(ARTICLE_URL))
    assert doc.status == "not_found" and any("读长文" in w and "格式不认识" in w for w in doc.warnings)


# ---------------------------------------------------------------- 3 先脱敏再截断；单引号键名

def test_error_text_is_redacted_before_it_is_cut():
    secret = "5e7a91c3d2" * 16                             # 假值，跨过第 200 个字符
    register_secret(secret)
    message = "request failed, header value was " + "x" * 150 + " " + secret
    text = str(cb._classify("twitter-cli", "search", "api_error", message))
    assert secret[:12] not in text and len(text) < 400
    code_text = str(cb._classify("twitter-cli", "search", "x" * 30 + secret, "boom"))
    assert secret[:8] not in code_text


@pytest.mark.parametrize("template", [
    "{{'x-csrf-token': '{v}'}}",
    "{{'user-agent': 'Mozilla/5.0 (X11)', 'ct0': '{v}', 'accept': '*/*'}}",
    "{{'cookie': 'auth_token=abc123abc123abc1; ct0={v}'}}",
    "{{'api_key': \"{v}\"}}",
    "TWITTER_CT0='{v}'",
    'export TWITTER_CT0="{v}"',
    "dict(password='{v}')",
])
def test_python_and_shell_quoting_of_secret_values_is_redacted(template):
    value = "7c6b5a4d3e" * 16                              # 只在这里用的假值：没有登记成密钥，只能靠键名认出来
    out = redact(template.format(v=value))
    assert value not in out and value[:30] not in out and "***" in out


def test_values_with_spaces_inside_single_quotes_are_redacted_whole():
    out = redact("{'client_secret': 'two words 9f8e7d and more', 'page': 3}")
    assert "9f8e7d" not in out and "two words" not in out and "'page': 3" in out


def test_tool_error_that_echoes_request_headers_does_not_leak_half_a_cookie(tmp_path, capsys, monkeypatch):
    """工具的错误消息用 Python 字典的写法回显请求头，Cookie 值正好跨过第 200 个字符：标准错误和输出目录里都不能有它的任何一截。"""
    with_cookies(monkeypatch)
    message = ("HTTP 429 Too Many Requests; request headers were {'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) "
               "Chrome/131', 'x-twitter-active-user': 'yes', 'x-csrf-token': '%s'}" % FAKE_CT0)
    assert message.index(FAKE_CT0) < 200 < message.index(FAKE_CT0) + len(FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "search",
        X.tw_ok([X.tw_post(PID, "Polymarket BTC 5min recap", created_iso=None, createdAt=X.hours_ago(1))]),
        X.tw_err("rate_limited", message))
    code, out = run(["x", "collect", "--query", "a", "--query", "b"], tmp_path, capsys, tools)
    assert code == 3
    for text in (out.out, out.err, files_under(tmp_path / "out")):
        assert FAKE_CT0[:12] not in text
    assert "aborted" in files_under(tmp_path / "out")      # 确实走到了“先写盘再报错”那条路


QUOTED_SECRET = "Zq8" + "k3v9x2m7p1" * 6                  # 假值，63 个字符：比错误消息里引用的长度（40）长


@pytest.mark.parametrize("args,cfg", [
    (["x", "search", "--timeframe", "5m"], '[x]\nsearch_source = "{v}"\n'),
    (["x", "search", "--timeframe", "5m", "--source", "cli"], '[x.cli]\nsave = "{v}"\n'),
    (["x", "search", "--timeframe", "5m", "--source", "cli"], '[x.cli]\nbackend = "{v}"\n'),
    (["x", "collect", "--account", "{v}"], None),
    (["x", "search", "--source", "cli", "--query=-{v}"], None),
])
def test_values_quoted_in_usage_errors_are_redacted_before_they_are_cut(tmp_path, capsys, monkeypatch, args, cfg):
    """把密钥错写进配置或参数时，报错里引用的是截短的值：先截短的话，剩下的半截不等于登记过的密钥，会原样打出来。"""
    monkeypatch.setenv("GITHUB_TOKEN", QUOTED_SECRET)      # 启动时登记成密钥
    tools = X.FakeTools(installed=("opencli",))
    code, out = run([a.format(v=QUOTED_SECRET) for a in args], tmp_path, capsys, tools,
                    cfg=cfg.format(v=QUOTED_SECRET) if cfg else None)
    assert code == 2 and QUOTED_SECRET[:12] not in out.err and tools.calls == []


# ---------------------------------------------------------------- 4 退出码非 0 但标准输出能解析

@pytest.mark.parametrize("tool,stdout", [
    ("opencli", "[]"),
    ("opencli", json.dumps([X.oc_post(PID)])),
    ("twitter-cli", '{"ok": true, "data": []}'),
    ("twitter-cli", json.dumps({"ok": True, "data": [X.tw_post(PID)]})),
])
def test_non_zero_exit_without_an_error_object_is_an_error_not_a_result(tool, stdout):
    with pytest.raises(cb.BackendError, match="退出码 1"):
        cb.parse_output(tool, "search", cb.Completed(1, stdout, "boom\n"))
    assert cb.parse_output(tool, "search", cb.Completed(0, stdout, "boom\n")) is not None      # 退出码 0 照常


def test_non_zero_exit_uses_stderr_only_to_classify_never_to_report():
    with pytest.raises(cb.BackendNotLoggedIn) as e:
        cb.parse_output("opencli", "search", cb.Completed(1, "[]", "Error: not logged in as my_private_handle\n"))
    assert "my_private_handle" not in str(e.value)
    with pytest.raises(cb.BackendUnavailable):                                   # 限流：必须能让整次运行停下
        cb.parse_output("opencli", "search", cb.Completed(2, "[]", "HTTP 429 Too Many Requests\n"))
    with pytest.raises(cb.BackendError) as e:
        cb.parse_output("opencli", "thread", cb.Completed(1, "[]", "bridge disconnected for my_private_handle\n"))
    assert "my_private_handle" not in str(e.value) and type(e.value) is cb.BackendError


def test_failed_read_is_not_recorded_as_a_missing_post(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "thread", cb.Completed(1, "[]", "Error: bridge disconnected"))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, capsys, tools)
    assert code == 4 and "不存在" not in out.out and "退出码 1" in out.out + out.err
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", cb.Completed(1, "[]", "Error: bridge disconnected"))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path / "s", capsys, tools)
    assert code == 3 and "取回 0 条" in out.out and "退出码 1" in out.err       # 三次检索都失败：不是“0 条结果，退出码 0”


# ---------------------------------------------------------------- 9 错误分类的三处漏洞

@pytest.mark.parametrize("code,message,expected", [
    ("429", "Request failed", cb.BackendUnavailable),
    ("HTTP_429", "Request failed", cb.BackendUnavailable),
    ("http-429", "", cb.BackendUnavailable),
    ("api_error", "upstream said HTTP_429", cb.BackendUnavailable),
    ("401", "Request failed", cb.BackendNotLoggedIn),
    ("status_403", "Request failed", cb.BackendNotLoggedIn),
    ("503", "upstream", cb.BackendUnavailable),
    ("ERROR_502", "", cb.BackendUnavailable),
    ("api_error", "request failed: status_code=500", cb.BackendUnavailable),
    ("1429", "not a status code", cb.BackendError),
    ("api_error", "took 429 ms to answer", cb.BackendError),
])
def test_bare_and_underscored_status_codes_are_classified(code, message, expected):
    assert type(cb._classify("twitter-cli", "search", code, message)) is expected


def test_a_bare_429_stops_the_run_before_the_next_call(tmp_path, capsys, monkeypatch):
    with_cookies(monkeypatch)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "search", X.tw_ok([X.tw_post(PID, HIT)]), X.tw_err("429", "Request failed"),
        X.tw_ok([X.tw_post(PID3, HIT)]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, capsys, tools)
    assert code == 3 and "限流" in out.err and len(tools.calls) == 2             # 第三个检索词不再发出


@pytest.mark.parametrize("tool,sub", [("twitter-cli", "tweet"), ("opencli", "thread"), ("twitter-cli", "article"),
                                      ("twitter-cli", "search"), ("twitter-cli", "user-posts")])
@pytest.mark.parametrize("message", [
    "Your account is suspended and is not permitted to access this feature",
    "Authorization: Denied by access control: Missing TwitterUserNotSuspended",
    "To protect our users from spam, your account is temporarily locked",
])
def test_own_account_suspension_is_a_login_problem_not_an_unavailable_post(tool, sub, message):
    assert type(cb._classify(tool, sub, "api_error", message)) is cb.BackendNotLoggedIn


def test_posts_by_suspended_or_protected_authors_are_still_unavailable(tmp_path, capsys, monkeypatch):
    for message in ("This post is from a suspended account", "This account is protected", "Tweet withheld in your country"):
        exc = cb._classify("twitter-cli", "tweet", "api_error", message)
        assert type(exc) is cb.PostMissing and exc.status == "unavailable"
    with_cookies(monkeypatch)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "tweet", X.tw_err("api_error", "Your account is suspended and is not permitted to access this feature"))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, capsys, tools)
    assert code == 2 and "登录" in out.err and not (tmp_path / "out" / "store").exists()   # 不是“帖子不可用，退出码 0”


@pytest.mark.parametrize("message", ["Chrome executable not found", "Browser bridge extension not found, please install it",
                                     "command not found: node"])
def test_not_found_wording_alone_means_neither_unsupported_search_nor_a_missing_post(message):
    assert type(cb._classify("opencli", "search", "", message)) is cb.BackendError
    assert type(cb._classify("opencli", "thread", "", message)) is cb.BackendError       # 读单条同理：不能记成“帖子不存在”


def test_explicit_not_found_is_still_recognised():
    assert type(cb._classify("twitter-cli", "search", "not_found", "")) is cb.SearchUnsupported
    assert type(cb._classify("twitter-cli", "search", "api_error", "Twitter API error (HTTP 404): ")) is cb.SearchUnsupported
    assert type(cb._classify("twitter-cli", "search", "404", "")) is cb.SearchUnsupported
    for code, message in (("not_found", ""), ("api_error", "Tweet not found"), ("", "This post has been deleted")):
        exc = cb._classify("twitter-cli", "tweet", code, message)
        assert type(exc) is cb.PostMissing and exc.status == "not_found"
    exc = cb._classify("twitter-cli", "tweet", "api_error", "Twitter API error (HTTP 404): ")
    assert type(exc) is cb.EndpointNotFound                                      # 第三轮改的口径：接口 404 是工具出错


def test_search_error_about_a_missing_browser_does_not_switch_tools(tmp_path, capsys, monkeypatch):
    """opencli 报“找不到浏览器”：这不是“站内搜索返回 404”，不能换工具，也不能改读时间线。"""
    with_cookies(monkeypatch)
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("opencli", "search", X.oc_no_extension())
    code, out = run(["x", "search", "--query", "polymarket btc 5min", "--source", "cli"], tmp_path, capsys, tools)
    assert code == 3 and "404" not in out.out + out.err and "不是全站搜索" not in out.out
    assert tools.subs() == [("agent-reach", "doctor"), ("opencli", "search")]


# ---------------------------------------------------------------- 10 只有 X 自己的长文地址才触发读长文

@pytest.mark.parametrize("url,expected", [
    (f"https://x.com/sample_user/article/{PID}", True),
    (f"http://x.com/i/article/{PID}", True),
    (f"https://twitter.com/i/article/{PID}?s=20", True),
    (f"x.com/sample_user/article/{PID}/", True),
    ("https://www.example-news.com/article/2026/btc", False),
    (f"https://example.org/?next=https://x.com/i/article/{PID}", False),
    (f"https://x.com.evil.example/i/article/{PID}", False),
    (f"https://x.com/sample_user/status/{PID}?ref=/article/", False),
    ("https://x.com/sample_user/article/not-a-number", False),
    ("", False), (None, False), ({"url": "x"}, False),
])
def test_article_addresses_are_recognised_by_host_and_path(url, expected):
    assert xurls.is_article_url(url) is expected


def test_ordinary_links_containing_article_do_not_trigger_the_article_call():
    post = X.tw_post(PID, "Good read https://t.co/AbCdEf1234",
                     urls=["https://www.example-news.com/article/2026/btc",
                           f"https://example.org/?next=https://x.com/i/article/{PID2}"])
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "tweet", X.tw_ok([post]))      # 没有为 article 准备输出
    doc = backend(tools, environ=dict(COOKIE_ENV)).fetch_post(parse_x_url(URL))
    assert tools.subs() == [("twitter", "tweet")] and doc.completeness == "full"
    assert not any("长文" in w for w in doc.warnings)
    doc = backend(tools, environ=dict(COOKIE_ENV)).fetch_post(parse_x_url(URL + "?ref=/article/"))
    assert len(tools.calls) == 2 and doc.source_type == "x_post"                            # 地址参数里的字样不算


# ---------------------------------------------------------------- 11 列表里带媒体的纯链接帖

def test_media_only_posts_in_a_listing_are_not_flagged_as_article_links():
    item = cb.to_item("twitter-cli", "search", X.tw_post(PID, "https://t.co/AbCdEf1234",
                                                          media=[{"type": "photo", "url": X.IMAGE}]))
    assert [b.type for b in item.doc.blocks] == ["paragraph", "image"]
    assert item.doc.flags == ["cli_listing"]
    item = cb.to_item("opencli", "search", X.oc_post(PID, "https://t.co/AbCdEf1234", media_urls=[X.VIDEO],
                                                    media_posters=[X.POSTER]))
    assert "article_link_only" not in item.doc.flags


# ---------------------------------------------------------------- 13 字段形状不对

def odd_urls(pid: str) -> dict:
    return X.tw_post(pid, "text", urls=[{"url": "https://t.co/a", "expanded": "https://example.org"}])


def test_odd_field_shapes_count_as_invalid_items_instead_of_crashing():
    huge = X.tw_post(PID2, "text", likes="9" * 310)                             # 转成数字会溢出
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "search", X.tw_ok([odd_urls(PID), huge, X.tw_post(PID3, "fine")]), X.tw_ok([odd_urls(PID)]))
    b = backend(tools, environ=dict(COOKIE_ENV))
    assert [i.doc.doc_id for i in b.search("twitter-cli", "q", 5)] == [PID3] and b.stats["items_invalid"] == 2
    with pytest.raises(cb.BackendError, match="格式"):                           # 全部无效：输出格式不认识
        b.search("twitter-cli", "q", 5)


def test_reading_one_post_with_an_odd_shape_is_a_tool_error_not_a_crash():
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "tweet", X.tw_ok([odd_urls(PID)]))
    doc = backend(tools, environ=dict(COOKIE_ENV)).fetch_post(parse_x_url(URL))
    assert doc.status == "error" and any("格式不认识" in w for w in doc.warnings)


def test_retweets_do_not_hide_a_page_of_unreadable_items():
    retweet = X.tw_post(PID, "RT @a: x", is_retweet=True)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "search", X.tw_ok([retweet, {"author": {}}, {"id": PID2}]), X.tw_ok([retweet, retweet]))
    b = backend(tools, environ=dict(COOKIE_ENV))
    with pytest.raises(cb.BackendError, match="编号或正文"):                     # 1 条转推加 2 条缺字段：非转推的全都无效
        b.search("twitter-cli", "q", 5)
    assert b.stats == {"retweets_skipped": 1, "items_invalid": 2}
    assert b.search("twitter-cli", "q", 5) == []                                 # 全是转推：0 条，不算出错


def test_quoted_post_with_a_non_numeric_id_is_dropped_with_a_warning():
    item = cb.to_item("opencli", "search", X.oc_post(PID, "outer text", quoted={"id": "../../etc x", "author": "q",
                                                                               "text": "quoted words"}))
    assert [b.type for b in item.doc.blocks] == ["paragraph"] and any("引用" in w for w in item.doc.warnings)
    assert "../" not in item.doc.to_json() and "quoted words" not in item.doc.to_json()
    good = cb.to_item("opencli", "search", X.oc_post(PID, "outer text", quoted=X.oc_quote(PID2)))
    assert good.doc.blocks[-1].child.doc_id == PID2 and not good.doc.warnings


def test_one_odd_item_does_not_throw_away_what_a_collect_run_already_fetched(tmp_path, capsys, monkeypatch):
    with_cookies(monkeypatch)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "search",
        X.tw_ok([X.tw_post(PID, "Polymarket BTC 5min recap", created_iso=None, createdAt=X.hours_ago(2))]),
        X.tw_ok([X.tw_post(PID2, "Polymarket BTC 5min again", created_iso=None, createdAt=X.hours_ago(2))]),
        X.tw_ok([odd_urls(PID3)]))
    code, out = run(["x", "collect", "--query", "a", "--query", "b", "--query", "c"], tmp_path, capsys, tools)
    assert code == 4 and "TypeError" not in out.err and "格式" in out.err
    digest = next((tmp_path / "out" / "x" / "collect").glob("*/digest.json"))
    assert {e["post_id"] for e in json.loads(digest.read_text(encoding="utf-8"))["items"]} == {PID, PID2}


# ---------------------------------------------------------------- 14 [x.cli] 的数值范围

@pytest.mark.parametrize("key,value", [
    ("min_interval_seconds", float("nan")), ("min_interval_seconds", float("inf")), ("min_interval_seconds", -1),
    ("min_interval_seconds", 1.5),
    ("timeout_seconds", 0), ("timeout_seconds", -5), ("timeout_seconds", float("inf")), ("timeout_seconds", float("nan")),
    ("max_calls_per_run", 0), ("max_calls_per_run", -3), ("max_calls_per_run", 2.5), ("max_calls_per_run", float("inf")),
    ("max_calls_per_run", True),
])
def test_backend_numbers_out_of_range_are_configuration_errors(key, value):
    with pytest.raises(config.ConfigError, match=key):
        backend(X.FakeTools(), **{key: value})


def test_reasonable_backend_numbers_are_accepted(clock):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([]))
    b = backend(tools, clock=clock, min_interval_seconds=2, timeout_seconds=0.5, max_calls_per_run=1)
    assert (b.gap, b.timeout, b.max_calls) == (2.0, 0.5, 1)


@pytest.mark.parametrize("line,word", [("min_interval_seconds = nan", "不小于 2"), ("min_interval_seconds = 1", "不小于 2"),
                                       ("timeout_seconds = -inf", "大于 0"), ("max_calls_per_run = 0", "正整数")])
def test_bad_backend_numbers_in_a_config_file_are_exit_2_and_start_nothing(tmp_path, capsys, line, word):
    tools = X.FakeTools(installed=("opencli",))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, capsys, tools,
                    cfg=f"[x.cli]\n{line}\n")
    assert code == 2 and "参数错误" in out.err and line.split()[0] in out.err and word in out.err
    assert tools.calls == [] and tools.looked_up == []


# ---------------------------------------------------------------- 15 检索词和账号名里的控制字符

@pytest.mark.parametrize("query", ["a\x1b[31mb", "tab\there", "a\x0bb", "a\u2028b", "a\u2029b", "del\x7f", "a\x85b",
                                   "bell\x07", "nul\x00", "trailing newline\n", "\u2028leading separator"])
def test_control_characters_in_queries_are_rejected(query):
    with pytest.raises(cb.InvalidArgument):
        cb.clean_query(query)
    with pytest.raises(cb.InvalidArgument):
        cb.build_argv("opencli", "search", query=query, count=5)


def test_plain_queries_with_operators_and_other_scripts_still_pass():
    for query in ('polymarket "btc 5min" OR kalshi -giveaway min_faves:10', "比特币 5 分钟", "  padded  "):
        assert cb.clean_query(query) == query.strip()


@pytest.mark.parametrize("user", ["a\tb", "ab\x1b", "ab\u2028c", "\x00ab", "a\x7f",        # 这一行本来就过不去（钉住）
                                  "name\n", "name\u2028", "\tname", "name\x1f"])             # 两头的以前会被悄悄去掉
def test_control_characters_in_account_names_are_rejected(user):
    with pytest.raises(cb.InvalidArgument):
        cb.clean_handle(user)
    assert cb.clean_handle("  @Some_User ") == "Some_User"                       # 普通空格照旧去掉


# ---------------------------------------------------------------- 16 子进程的环境

def test_child_environment_drops_everything_named_like_a_credential():
    harmless = {"PATH": "/usr/bin", "HOME": "/srv/fake-home", "HTTPS_PROXY": "http://proxy.example:8080",
                "XDG_CONFIG_HOME": "/x", "NODE_OPTIONS": "--max-old-space-size=512", "LANG": "C.UTF-8",
                "MONKEY_BUSINESS": "1", "KEYBOARD_LAYOUT": "us"}
    sensitive = {name: f"fake-value-{i}" for i, name in enumerate([
        "ETHERSCAN_API_KEY", "OPENAI_APIKEY", "AWS_SECRET_ACCESS_KEY", "DB_PASSWORD", "MYSQL_PASSWD", "SESSION_COOKIE",
        "GOOGLE_APPLICATION_CREDENTIALS", "WALLET_PRIVATE_KEY", "npm_config_authToken", "Some_Api_Key", "HF_TOKEN",
        "X_BEARER_TOKEN", "NOTION_TOKEN", "NOTION_PARENT_ID", "GITHUB_TOKEN", "GH_TOKEN"])}
    environ = {**harmless, **sensitive, **COOKIE_ENV}
    for tool in ("opencli", "agent-reach"):
        assert cb.child_env(environ, tool) == {**harmless, "NO_COLOR": "1"}
    assert cb.child_env(environ, "twitter-cli", COOKIE_ENV) == {**harmless, "NO_COLOR": "1", **COOKIE_ENV}
    assert cb.child_env(environ, "opencli", COOKIE_ENV) == {**harmless, "NO_COLOR": "1"}   # 登录信息只给 twitter-cli


# ---------------------------------------------------------------- 23 真的启动一个子进程（Python 自己，不是第三方工具）

def test_the_real_runner_is_what_these_tests_call():
    assert REAL_RUNNER.__name__ == "default_runner" and REAL_RUNNER.__module__ == cb.__name__
    assert cb.default_runner is not REAL_RUNNER            # 保险还在：模块属性此刻是“一调用就报错”的替身


def test_default_runner_returns_exit_code_stdout_and_stderr_and_passes_only_the_given_environment():
    script = ("import os, sys; print('out:' + os.environ.get('MARK', '?') + ':' + str(os.environ.get('HOME')));"
              " print('err-line', file=sys.stderr); sys.exit(3)")
    done = REAL_RUNNER([sys.executable, "-c", script], {"MARK": "from-test"}, 30.0)
    assert (done.returncode, done.stdout.strip(), done.stderr.strip()) == (3, "out:from-test:None", "err-line")


def test_default_runner_survives_output_that_is_not_utf8():
    script = "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe caf\\xe9\\n'); sys.stderr.buffer.write(b'\\x80\\x81')"
    done = REAL_RUNNER([sys.executable, "-c", script], {}, 30.0)
    assert done.returncode == 0 and done.stdout.startswith("ok ") and "\ufffd" in done.stdout and "\ufffd" in done.stderr


def test_default_runner_gives_the_child_an_empty_stdin():
    """标准输入接空设备：工具想交互式提问时立刻读到文件结尾，不会挂住等人输入。"""
    done = REAL_RUNNER([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], {}, 30.0)
    assert done.returncode == 0 and done.stdout.strip() == "''"


def test_default_runner_kills_the_child_on_timeout_and_the_backend_reports_a_timeout(tmp_path):
    pid_file = tmp_path / "child.pid"
    script = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"

    def slow(argv, env, timeout):                          # 真的执行，只是把要启动的程序换成 Python 自己
        return REAL_RUNNER([sys.executable, "-c", script], env, timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        slow([], {}, 1.5)
    child = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):                # 进程已经被杀掉并回收
        os.kill(child, 0)
    tools = X.FakeTools(installed=("opencli",))
    b = cb.CliBackend({**CFG, "x": {**CFG["x"], "cli": {**CFG["x"]["cli"], "timeout_seconds": 1.5}}}, runner=slow,
                      which=tools.which, environ={}, sleep=lambda s: None)
    with pytest.raises(cb.BackendUnavailable, match="没有返回"):
        b.search("opencli", "q", 5)


# ---------------------------------------------------------------- 5 中断或意外出错时，已取回的先写盘

import json as _json                                                              # noqa: E402
from datetime import datetime, timezone                                           # noqa: E402

from pm_information.x import collect as xc                                        # noqa: E402
from pm_information.x import search as xs                                         # noqa: E402


def interrupt_on_wait(nth: int):
    """假的等待函数：第 nth 次等待（相邻两次调用之间的间隔）时模拟使用者按下 Ctrl-C。"""
    seen = {"n": 0}

    def sleep(seconds: float) -> None:
        seen["n"] += 1
        if seen["n"] >= nth:
            raise KeyboardInterrupt
    return sleep


def day_dir(tmp_path):
    return tmp_path / "out" / "x" / "collect" / datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load(tmp_path, name) -> dict:
    return _json.loads((day_dir(tmp_path) / name).read_text(encoding="utf-8"))


def recent(pid: str, text: str = "Polymarket BTC 5min recap", author: str = "sample_user", **kw) -> dict:
    return X.oc_post(pid, text, author=author, created=X.hours_ago(2), **kw)


def test_interrupt_during_collect_keeps_what_was_fetched(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([recent(PID)]))
    code, out = run(["x", "collect", "--query", "a", "--query", "b", "--query", "c"], tmp_path, capsys, tools,
                    sleep=interrupt_on_wait(2))
    assert code == 1 and "已中断" in out.err and len(tools.calls) == 2           # 第三次调用之前的等待里被打断
    assert [e["post_id"] for e in load(tmp_path, "digest.json")["items"]] == [PID]
    assert "中断" in load(tmp_path, "collect_summary.json")["aborted"]
    assert (day_dir(tmp_path) / "digest.md").is_file() and (tmp_path / "out" / "store" / "docs" / f"{PID}.json").is_file()


def test_interrupt_during_cli_search_keeps_what_was_fetched(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([X.oc_post(PID, HIT)]))
    code, out = run(["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "b", "--query", "c"],
                    tmp_path, capsys, tools, sleep=interrupt_on_wait(2))
    assert code == 1 and "已中断" in out.err and len(tools.calls) == 2
    assert {r["post_id"] for r in read_csv(tmp_path / "out" / "x" / "search_results.csv")} == {PID}
    assert (tmp_path / "out" / "x" / "search_links.txt").read_text(encoding="utf-8").strip().endswith(PID)


@pytest.mark.parametrize("command", ["collect", "search"])
def test_unexpected_error_still_writes_what_was_fetched_before_it(tmp_path, capsys, command):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([recent(PID, HIT)]), RuntimeError("boom"))
    args = ["x", "collect"] if command == "collect" else ["x", "search", "--source", "cli"]
    code, out = run([*args, "--query", "polymarket btc 5min", "--query", "b"], tmp_path, capsys, tools)
    assert code == 1 and "RuntimeError" in out.err and "已取回 1 条" in out.err
    if command == "collect":
        assert [e["post_id"] for e in load(tmp_path, "digest.json")["items"]] == [PID]
        assert "RuntimeError" in load(tmp_path, "collect_summary.json")["aborted"]
    else:
        assert {r["post_id"] for r in read_csv(tmp_path / "out" / "x" / "search_results.csv")} == {PID}


def test_abort_reason_written_to_the_summary_is_redacted_before_it_is_cut(tmp_path, capsys, monkeypatch):
    with_cookies(monkeypatch)
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([recent(PID, HIT)]), RuntimeError("x" * 190 + " " + FAKE_CT0))
    code, out = run(["x", "collect", "--query", "polymarket btc 5min", "--query", "b"], tmp_path, capsys, tools)
    assert code == 1 and load(tmp_path, "collect_summary.json")["aborted"].startswith("RuntimeError: xxx")
    assert FAKE_CT0[:8] not in files_under(tmp_path / "out") and FAKE_CT0[:8] not in out.err


# ---------------------------------------------------------------- 6 检索全部失败、只读到账号时间线

def test_collect_says_so_when_every_search_failed_and_only_timelines_were_read(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.Completed(0, "<html>changed</html>", "")).on(
        "opencli", "tweets", X.out([recent(PID, author="Watched_One")]))
    code, out = run(["x", "collect", "--query", "polymarket btc 5min", "--query", "polymarket eth 5min",
                     "--account", "Watched_One"], tmp_path, capsys, tools)
    assert code == 4
    digest, summary = load(tmp_path, "digest.json"), load(tmp_path, "collect_summary.json")
    assert digest["mode"] == summary["mode"] == "accounts_only"                  # 不能写成 search
    assert (digest["search_ok"], digest["search_failed"]) == (0, 2)
    assert (summary["search_ok"], summary["search_failed"], summary["failures"]) == (0, 2, 2)
    head = (day_dir(tmp_path) / "digest.md").read_text(encoding="utf-8").split("| # |")[0]
    assert "检索全部失败" in head and "只来自账号时间线" in head and "不是全站搜索" in head
    assert [e["post_id"] for e in digest["items"]] == [PID]


def test_collect_records_search_counts_and_flags_partial_failures(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([recent(PID)]), X.Completed(0, "<html>changed</html>", ""), X.out([]))
    code, out = run(["x", "collect", "--query", "a", "--query", "b", "--query", "c"], tmp_path, capsys, tools)
    digest, summary = load(tmp_path, "digest.json"), load(tmp_path, "collect_summary.json")
    assert code == 4 and digest["mode"] == "search"
    assert (digest["search_ok"], digest["search_failed"]) == (2, 1) == (summary["search_ok"], summary["search_failed"])
    head = (day_dir(tmp_path) / "digest.md").read_text(encoding="utf-8").split("| # |")[0]
    assert "检索全部失败" not in head and "3 个检索词里有 1 个检索失败" in head
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([recent(PID)]))
    code, out = run(["x", "collect", "--query", "a"], tmp_path / "ok", capsys, tools)
    digest = load(tmp_path / "ok", "digest.json")
    assert code == 0 and (digest["mode"], digest["search_ok"], digest["search_failed"]) == ("search", 1, 0)
    assert "失败" not in (day_dir(tmp_path / "ok") / "digest.md").read_text(encoding="utf-8")


def test_gather_mode_depends_on_successful_searches():
    assert xs.CliGather().mode == "accounts_only" and xs.CliGather(search_ok=1).mode == "search"
    assert xs.CliGather(search_ok=0, fallback_accounts=1).mode == "timeline_fallback"
    meta = {"date": "2026-12-24", "hours_window": 48, "mode": "accounts_only", "tools": ["opencli"], "search_ok": 0,
            "search_failed": 2}
    assert "检索全部失败" in xc.digest_markdown([], meta)


# ---------------------------------------------------------------- 12 点名的账号不按关键词过滤；同一个账号只读一次

def tw_recent(pid: str, text: str, screen: str = "Polymarket") -> dict:
    return X.tw_post(pid, text, screen=screen, created_iso=None, createdAt=X.hours_ago(2))


def test_named_account_is_not_keyword_filtered_even_when_it_is_also_a_fallback_account(tmp_path, capsys, monkeypatch):
    with_cookies(monkeypatch)
    posts = X.tw_ok([tw_recent(PID, "Polymarket BTC 5min recap"), tw_recent(PID2, "Election odds update")])
    for i, name in enumerate(("Polymarket", "polymarket")):                      # 账号名不分大小写
        tools = X.FakeTools(installed=("twitter",)).on("twitter", "search", X.tw_err()).on("twitter", "user-posts", posts)
        code, out = run(["x", "collect", "--query", "polymarket btc 5min", "--account", name], tmp_path / str(i), capsys,
                        tools)
        assert code == 0, out.err
        assert tools.subs() == [("twitter", "search"), ("twitter", "user-posts")]          # 同一个账号只读一次
        assert tools.calls[1][1:] == ["user-posts", "Polymarket", "-n", "20", "--json"]     # 两个条数里取大的
        counts = load(tmp_path / str(i), "collect_summary.json")["counts"]
        assert (counts["fallback_not_matched"], counts["selected"]) == (0, 2)             # 点名的账号：两条都留下


def test_other_fallback_accounts_are_still_filtered_and_named_accounts_are_read_once(tmp_path, capsys, monkeypatch):
    with_cookies(monkeypatch)
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "search", X.tw_err()).on(
        "twitter", "user-posts",
        X.tw_ok([tw_recent(PID, "Election odds update")]),                                  # Polymarket（点名的）
        X.tw_ok([tw_recent(PID2, "Something unrelated", "Other_One"),
                 tw_recent(PID3, "Polymarket BTC 5min notes", "Other_One")]),               # Other_One（只是后备）
        X.tw_ok([tw_recent("1900000000000000104", "Lunch", "Third_One")]))                  # Third_One（只是点名）
    cfg = '[x.cli]\nfallback_accounts = ["Polymarket", "Other_One"]\n'
    code, out = run(["x", "collect", "--query", "polymarket btc 5min", "--account", "Third_One", "--account", "Polymarket",
                     "--account", "third_one"], tmp_path, capsys, tools, cfg=cfg)
    assert code == 0, out.err
    assert [c[2] for c in tools.calls[1:]] == ["Polymarket", "Other_One", "Third_One"]
    assert load(tmp_path, "collect_summary.json")["counts"]["fallback_not_matched"] == 1
    assert {e["post_id"] for e in load(tmp_path, "digest.json")["items"]} == {PID, PID3, "1900000000000000104"}


def test_readme_explains_how_operators_interact_with_the_local_filter():
    readme = (TC.ROOT / "README.md").read_text(encoding="utf-8")
    assert "点名的账号不按关键词过滤" in readme and "不理解 X 的搜索运算符" in readme


# ---------------------------------------------------------------- 19 命令行的 --links 优先于配置里的默认来源

@pytest.mark.parametrize("source", ["cli", "api"])
def test_links_on_the_command_line_win_over_the_configured_default_source(tmp_path, capsys, source):
    links = tmp_path / "links.txt"
    links.write_text(f"https://x.com/sample_user/status/{PID}\n", encoding="utf-8")
    tools = X.FakeTools(installed=("opencli",))
    code, out = run(["x", "search", "--query", "polymarket btc 5min", "--links", str(links)], tmp_path, capsys, tools,
                    cfg=f'[x]\nsearch_source = "{source}"\n')
    assert code == 0 and "来源：链接清单" in out.out and tools.calls == [] and tools.looked_up == []
    code, out = run(["x", "search", "--query", "polymarket btc 5min", "--links", str(links), "--source", source],
                    tmp_path, capsys, tools)
    assert code == 2                                                             # 命令行上两个都明确给了：仍然是参数错误


# ---------------------------------------------------------------- 22 第三方文字写进 CSV 和 Markdown

@pytest.mark.parametrize("first", ["=", "+", "-", "@"])
def test_formula_like_text_cells_get_a_leading_quote_in_csv(first):
    formula = first + 'HYPERLINK("http://evil.example","x")'
    row = {"query": "q", "url": "https://x.com/a/status/1", "post_id": "1", "status": "ok", "author": first + "cmd",
           "excerpt": formula, "likes": -5, "matched_terms": "q→q"}
    parsed = read_text_csv(xs.to_csv([row], xs.SEARCH_FIELDS))[0]
    assert parsed["excerpt"] == "'" + formula and parsed["author"] == "'" + first + "cmd"
    assert (parsed["url"], parsed["post_id"], parsed["likes"]) == ("https://x.com/a/status/1", "1", "-5")   # 不是自由文字的列不动
    plain = read_text_csv(xs.to_csv([{**row, "excerpt": "plain = text", "author": "a_user"}], xs.SEARCH_FIELDS))[0]
    assert plain["excerpt"] == "plain = text" and plain["author"] == "a_user"


def read_text_csv(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


def test_post_text_starting_with_an_equals_sign_is_neutralised_end_to_end(tmp_path, capsys):
    from pm_information.model import Block, Document, Span
    from pm_information.store import Store
    wallet = "0x" + "ab12" * 10
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(PID, "=1+1 Polymarket BTC 5min " + wallet)]))
    code, out = run(["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--save", "none"], tmp_path,
                    capsys, tools)
    assert code == 0 and read_csv(tmp_path / "out" / "x" / "search_results.csv")[0]["excerpt"].startswith("'=1+1")
    Store(tmp_path / "out").save(Document(doc_id="77", source_type="x_post", url="https://x.com/u/status/77",
                                          author_name="@Display Name", blocks=[Block("paragraph", [Span(f"={wallet} won")])]))
    assert run(["wallets", "export"], tmp_path, capsys)[0] == 0
    row = read_csv(tmp_path / "out" / "wallets" / "wallet_mentions.csv")[0]
    assert row["wallet"] == wallet and row["context"].startswith("'=0x") and row["author"] == "'@Display Name"


def test_markdown_table_cells_escape_what_would_render_as_links_images_or_html():
    excerpt = "![img](http://evil.example/p.png) [click](http://evil.example) <script>x</script> `code` a|b back\\slash"
    entry = {"rank": 1, "category": "其他", "author": "a_user", "published_at": "2026-12-24T11:00:00Z",
             "url": "https://x.com/a_user/status/1", "post_id": "1", "metrics": {}, "score": 0, "excerpt": excerpt}
    md = xc.digest_markdown([entry], {"date": "2026-12-24", "hours_window": 48, "mode": "search", "tools": ["opencli"]})
    row = next(line for line in md.splitlines() if line.startswith("| 1 |"))
    for escaped in ("\\!\\[img\\](http://evil.example/p.png)", "\\[click\\](http://evil.example)", "\\<script\\>x\\</script\\>",
                    "\\`code\\`", "a\\|b", "back\\\\slash"):
        assert escaped in row
    assert row.count(" | ") == 6 and row.endswith("| https://x.com/a_user/status/1 |")      # 列数没有被撑破，链接列不动


# ================================================================ 钱包线索（wallets export --expand-links / --resolve-profiles）

from datetime import timedelta                                                    # noqa: E402

import test_wallet_leads as TW                                                    # noqa: E402
from pm_information import wallets                                                # noqa: E402
from pm_information.http import NetworkError                                      # noqa: E402

W2, W4 = TW.W2, TW.W4
WALLET_DIR = ("out", "wallets")


def wallet_file(tmp_path, name):
    return tmp_path.joinpath(*WALLET_DIR, name)


def cache_of(tmp_path) -> dict:
    return _json.loads(wallet_file(tmp_path, "link_cache.json").read_text(encoding="utf-8"))


def leads_txt(tmp_path) -> list[str]:
    return wallet_file(tmp_path, "wallet_leads.txt").read_text(encoding="utf-8").split()


def days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- 1 短链接：只有 404 / 410 算“没有这个链接”

@pytest.mark.parametrize("response", [
    httpx.Response(429), httpx.Response(503), httpx.Response(500), httpx.Response(403), httpx.Response(400),
    httpx.Response(302),                                                         # 跳转，却没有给目标
    httpx.Response(200, text="<html><body>Please verify you are human</body></html>"),      # 拦截页：没有跳转目标
])
def test_expand_reports_anything_but_a_target_or_a_missing_link_as_a_failure(make_http, response):
    http = make_http(lambda req: response, max_retries=0)
    with pytest.raises(NetworkError):
        wallets.expand(http, "https://t.co/aaa111")


@pytest.mark.parametrize("status", [404, 410])
def test_expand_returns_none_only_for_links_that_do_not_exist(make_http, status):
    assert wallets.expand(make_http(lambda req: httpx.Response(status)), "https://t.co/aaa111") is None


@pytest.mark.parametrize("status,failed", [(429, 1), (503, 2), (403, 2)])           # 限流：问到第一个就停
def test_refused_short_links_are_failures_that_are_not_cached_and_are_retried(tmp_path, capsys, status, failed):
    TW.fill_store(tmp_path, [TW.post("101", "profile https://t.co/aaa111 and https://t.co/bbb222")])
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, capsys, transport=lambda req: httpx.Response(status))
    assert code == 3 and "新展开 0 个" in out.out and f"失败 {failed} 个" in out.out and "短链接" in out.err
    assert cache_of(tmp_path)["links"] == {}                                     # 没有被当成“没有目标”写进缓存
    world = TW.World()
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, capsys, transport=world)
    assert code == 0 and sorted(world.calls) == ["t.co/aaa111", "t.co/bbb222"] and W2 in leads_txt(tmp_path)


def test_one_refused_link_does_not_fail_the_run_and_missing_links_are_cached(tmp_path, capsys):
    TW.fill_store(tmp_path, [TW.post("101", "a https://t.co/aaa111 b https://t.co/bbb222 c https://t.co/nope00")])

    def world(req):
        code = req.url.path.strip("/")
        if code == "bbb222":
            return httpx.Response(503)                     # 原来用的是 429：现在限流一次就停，退出码 3（见第三轮的测试）
        return httpx.Response(301, headers={"Location": TW.TARGETS[code]}) if code in TW.TARGETS else httpx.Response(404)
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, capsys, transport=world)
    assert code == 0 and "新展开 2 个" in out.out and "失败 1 个" in out.out and "再执行一次会接着试" in out.out
    assert cache_of(tmp_path)["links"] == {"https://t.co/aaa111": TW.TARGETS["aaa111"], "https://t.co/nope00": ""}


# ---------------------------------------------------------------- 5 展开到一半被中断：缓存留着；每 20 个写一次

def many_links(n: int) -> list:
    return [TW.post("101", " ".join(f"https://t.co/link{i:03d}" for i in range(n)))]


def test_interrupt_while_expanding_keeps_what_was_already_asked(tmp_path, capsys):
    TW.fill_store(tmp_path, many_links(5))
    asked = []

    def world(req):
        if len(asked) == 2:
            raise KeyboardInterrupt
        asked.append(req.url.path)
        return httpx.Response(301, headers={"Location": f"https://polymarket.com/profile/{W2}"})
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, capsys, transport=world)
    assert code == 1 and "已中断" in out.err
    assert sorted(cache_of(tmp_path)["links"]) == ["https://t.co/link000", "https://t.co/link001"]
    later = TW.World()
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, capsys, transport=later)
    assert code == 0 and "用缓存 2 个" in out.out and len(later.calls) == 3      # 重新执行：接着做剩下的


def test_cache_is_written_every_twenty_new_links(tmp_path, capsys):
    TW.fill_store(tmp_path, many_links(45))
    on_disk = []

    def world(req):
        cache = wallet_file(tmp_path, "link_cache.json")
        on_disk.append(len(_json.loads(cache.read_text(encoding="utf-8"))["links"]) if cache.exists() else 0)
        return httpx.Response(404)
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, capsys, transport=world)
    assert code == 0 and len(on_disk) == 45
    assert (on_disk[19], on_disk[20], on_disk[39], on_disk[40]) == (0, 20, 20, 40)   # 第 21、41 次请求时，前 20、40 个已经在盘上
    assert len(cache_of(tmp_path)["links"]) == 45


def test_unexpected_error_while_resolving_still_writes_the_cache(tmp_path, capsys, monkeypatch):
    TW.fill_store(tmp_path, [TW.post("101", "a https://t.co/aaa111 b https://polymarket.com/@Sample-Trader")])

    def boom(http, url, handle):
        raise RuntimeError("boom")
    monkeypatch.setattr(wallets, "resolve_handle", boom)
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=TW.World())
    assert code == 1 and "RuntimeError" in out.err
    assert cache_of(tmp_path)["links"] == {"https://t.co/aaa111": TW.TARGETS["aaa111"]}


# ---------------------------------------------------------------- 7 用户名查询全部失败是退出码 3

TWO_HANDLES = "see https://polymarket.com/@Sample-Trader and https://polymarket.com/@nobody-here"


def refuse(req):
    raise httpx.ConnectError("connection refused")


@pytest.mark.parametrize("transport", [refuse, lambda req: httpx.Response(500), lambda req: httpx.Response(403)])
def test_every_profile_lookup_failing_is_exit_3_after_the_files_are_written(tmp_path, capsys, transport):
    TW.fill_store(tmp_path, [TW.post("101", f"wallet {TW.W1} " + TWO_HANDLES)])
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=transport)
    assert code == 3 and "用户名查询全部失败" in out.err and "查询失败 2 个" in out.out
    assert leads_txt(tmp_path) == [TW.W1]                                        # 结果文件照样先写出
    assert {r["status"] for r in read_csv(wallet_file(tmp_path, "profile_links.csv"))} == {"failed"}
    assert cache_of(tmp_path)["handles"] == {}


def test_some_profile_lookups_failing_is_exit_0_and_says_they_will_be_asked_again(tmp_path, capsys):
    TW.fill_store(tmp_path, [TW.post("101", TWO_HANDLES)])
    asked = []

    def world(req):
        asked.append(req.url.params["q"])
        if req.url.params["q"] == "nobody-here":
            return httpx.Response(500)
        return httpx.Response(200, json={"profiles": TW.PROFILES["sample-trader"]})
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=world)
    assert code == 0 and "查询失败 1 个" in out.out and "再执行一次会接着查" in out.out
    assert list(cache_of(tmp_path)["handles"]) == ["sample-trader"]              # 查询失败的不进缓存
    asked.clear()
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=world)
    # 这次要查的只有它，又失败了；再问一个以前答过的，对方答了：是它自己的问题，不是接口不可用
    assert code == 0 and asked == ["nobody-here", "sample-trader"] and "不算接口不可用" in out.out
    assert list(cache_of(tmp_path)["handles"]) == ["sample-trader"]
    readme = (TC.ROOT / "README.md").read_text(encoding="utf-8")
    assert "查询失败的不进缓存，再执行一次会接着查" in readme


# ---------------------------------------------------------------- 17 缓存文件被改坏；缓存和接口返回的值不能照单全收

@pytest.mark.parametrize("cache", [
    "[]", "null", '"text"', "42", "{{{",
    '{"links": {"https://t.co/aaa111": 123}}',
    '{"links": {"https://t.co/aaa111": null}, "handles": []}',
    '{"links": [], "handles": "x"}',
    '{"handles": {"sample-trader": {}}}',
    '{"handles": {"sample-trader": "resolved"}}',
    '{"handles": {"sample-trader": {"wallet": "not-a-wallet; rm -rf", "status": "resolved"}}}',
    '{"handles": {"sample-trader": {"wallet": "", "status": "resolved"}}}',
    '{"handles": {"sample-trader": {"wallet": "", "status": "made_up"}}}',
    '{"handles": {"sample-trader": {"wallet": 7, "status": "not_found", "checked_at": "2026-12-24T00:00:00Z"}}}',
])
def test_damaged_cache_entries_are_treated_as_missing_not_trusted_and_not_fatal(tmp_path, capsys, cache):
    TW.fill_store(tmp_path, [TW.post("101", "a https://t.co/aaa111 b https://polymarket.com/@Sample-Trader")])
    wallet_file(tmp_path, "x").parent.mkdir(parents=True)
    wallet_file(tmp_path, "link_cache.json").write_text(cache, encoding="utf-8")
    world = TW.World()
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=world)
    assert code == 0, out.err
    assert sorted(world.calls) == ["gamma-api.polymarket.com/public-search", "t.co/aaa111"]     # 坏的条目当作没有缓存：重新问
    assert leads_txt(tmp_path) == sorted({W2, W4}) and all(wallets.is_wallet(w) for w in leads_txt(tmp_path))
    assert cache_of(tmp_path)["handles"]["sample-trader"]["wallet"] == W4       # 写回去的是校验过的内容


@pytest.mark.parametrize("payload", [[{"name": "Sample-Trader"}], {"profiles": {"items": []}}, {"profiles": "none"},
                                     "text", 5])
def test_resolve_handle_reports_an_unexpected_shape_as_refused(make_http, payload):
    http = make_http(lambda req: httpx.Response(200, json=payload))
    assert wallets.resolve_handle(http, TW.SEARCH, "Sample-Trader") == (None, "refused")


def test_resolve_handle_treats_an_absent_or_empty_list_as_not_found(make_http):
    """钉住已有行为：没有 profiles 这个键、或它是 null、是空列表，都是“没有这个人”。"""
    for payload in ({}, {"profiles": None}, {"profiles": []}, {"events": [], "profiles": [{"name": "other"}, "junk", 3]}):
        http = make_http(lambda req, p=payload: httpx.Response(200, json=p))
        assert wallets.resolve_handle(http, TW.SEARCH, "Sample-Trader") == (None, "not_found")


def test_search_answering_in_an_unknown_shape_is_not_cached_as_not_found(tmp_path, capsys):
    TW.fill_store(tmp_path, [TW.post("101", "a https://t.co/aaa111 b https://polymarket.com/@Sample-Trader")])

    def world(req):
        if req.url.host == "t.co":
            return httpx.Response(301, headers={"Location": TW.TARGETS["aaa111"]})
        return httpx.Response(200, json={"profiles": {"items": [{"name": "Sample-Trader", "proxyWallet": W4}]}})
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=world)
    assert code == 0 and "被拒绝 1 个" in out.out and "没查到 0 个" in out.out and out.err == ""
    cached = cache_of(tmp_path)
    assert cached["links"] == {"https://t.co/aaa111": TW.TARGETS["aaa111"]}
    assert cached["handles"]["sample-trader"]["status"] == "refused"             # 带期限的“被拒绝”，不是“没有这个人”


def test_only_well_formed_wallets_reach_the_leads():
    doc = TW.post("101", "x")
    rows = wallets.build_leads(
        [{"wallet": "0xnot-a-wallet", "source_url": "u", "author": "a", "published_at": ""}],
        [{"kind": "handle", "value": "h", "wallet": "not-a-wallet; rm -rf", "status": "resolved", "profile_url": "p",
          "short_link": "", "docs": [doc]},
         {"kind": "wallet", "value": W2, "wallet": W2.upper(), "status": "wallet_in_link", "profile_url": "p",
          "short_link": "", "docs": [doc]},
         {"kind": "wallet", "value": W2, "wallet": W2, "status": "wallet_in_link", "profile_url": "p", "short_link": "",
          "docs": [doc]}])
    assert [r["wallet"] for r in rows] == [W2]


# ---------------------------------------------------------------- 18 同名规则、主机判断、否定结果的缓存期限

def test_two_users_with_the_same_name_are_ambiguous_even_when_one_has_no_wallet(make_http):
    def answer(profiles):
        return make_http(lambda req: httpx.Response(200, json={"profiles": profiles}))
    other = "0x" + "33" * 20
    assert wallets.resolve_handle(answer([{"name": "twins", "proxyWallet": ""}, {"name": "Twins", "proxyWallet": other}]),
                                  TW.SEARCH, "twins") == (None, "ambiguous")
    assert wallets.resolve_handle(answer([{"name": "twins"}, {"name": "twins", "proxyWallet": "0x1234"}]),
                                  TW.SEARCH, "twins") == (None, "ambiguous")
    assert wallets.resolve_handle(answer([{"name": "twins", "proxyWallet": other}, {"name": "TWINS", "proxyWallet": other}]),
                                  TW.SEARCH, "twins") == (other, "resolved")     # 同一个用户列了两次：不算两个人


def test_a_full_page_of_results_follows_the_same_rules(make_http):
    near = [{"name": f"sample-trader-{i}", "proxyWallet": "0x" + f"{i:02d}" * 20} for i in range(20)]
    http = make_http(lambda req: httpx.Response(200, json={"profiles": near}))
    assert wallets.resolve_handle(http, TW.SEARCH, "sample-trader") == (None, "not_found")       # 满 20 条、没有同名
    exact = near[:19] + [{"name": "Sample-Trader", "proxyWallet": W4}]
    http = make_http(lambda req: httpx.Response(200, json={"profiles": exact}))
    assert wallets.resolve_handle(http, TW.SEARCH, "sample-trader") == (W4, "resolved")          # 满 20 条、恰好一个同名


@pytest.mark.parametrize("url", [
    "https://evil.example\\@polymarket.com/@victim",
    "https://polymarket.com\\@evil.example/@victim",
    "https://polymarket.com/@vic\\tim",
    "https://polymarket.com\\/@victim",
    f"https://polymarket.com/profile\\{W2}",
])
def test_profile_addresses_containing_a_backslash_are_rejected(url):
    assert wallets.profile_ref(url) is None


def test_negative_lookup_results_expire_and_are_asked_again(tmp_path, capsys):
    TW.fill_store(tmp_path, TW.docs_for_cli())
    links = {f"https://t.co/{code}": target for code, target in TW.TARGETS.items()}
    handles = {"sample-trader": {"wallet": "", "status": "not_found", "checked_at": days_ago(8)},      # 过期：重新查
               "nobody-here": {"wallet": "", "status": "not_found", "checked_at": days_ago(1)},        # 还新：用缓存
               "twins": {"wallet": "", "status": "ambiguous"}}                                         # 没有查询时间：重新查
    wallet_file(tmp_path, "x").parent.mkdir(parents=True)
    wallet_file(tmp_path, "link_cache.json").write_text(_json.dumps({"links": links, "handles": handles}), encoding="utf-8")
    asked = []

    def world(req):
        asked.append(req.url.params["q"].lower())
        return httpx.Response(200, json={"profiles": TW.PROFILES.get(req.url.params["q"].lower(), [])})
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=world)
    assert code == 0 and sorted(asked) == ["sample-trader", "twins"]
    cached = cache_of(tmp_path)["handles"]
    assert cached["sample-trader"]["status"] == "resolved" and cached["sample-trader"]["wallet"] == W4
    assert cached["twins"]["status"] == "ambiguous" and cached["twins"]["checked_at"] >= days_ago(0.01)
    assert cached["nobody-here"]["checked_at"] == handles["nobody-here"]["checked_at"]
    asked.clear()
    wallet_file(tmp_path, "link_cache.json").write_text(_json.dumps({"links": links, "handles": handles}), encoding="utf-8")
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, capsys, transport=world,
                    cfg="[wallets]\nnegative_cache_days = 30\n")
    assert code == 0 and asked == ["twins"]                                      # 期限可以在配置里改
    assert config.load_config()["wallets"]["negative_cache_days"] == 7


# ---------------------------------------------------------------- 19 --max-links 的检查在写文件之前

def test_negative_max_links_is_rejected_before_anything_is_written(tmp_path, capsys):
    TW.fill_store(tmp_path, TW.docs_for_cli())
    world = TW.World()
    code, out = run(["wallets", "export", "--expand-links", "--max-links", "-1"], tmp_path, capsys, transport=world)
    assert code == 2 and "--max-links" in out.err and out.out == "" and world.calls == []
    assert not wallet_file(tmp_path, "x").parent.exists()
    code, out = run(["wallets", "export", "--expand-links", "--max-links", "0"], tmp_path, capsys, transport=world)
    assert code == 0 and world.calls == [] and "还有 7 个没有展开" in out.out     # 0 是合法的：这次一个都不展开


# ================================================================ 验证脚本、证据编号

# ---------------------------------------------------------------- 8 验证脚本要真的核对命中的链接

import importlib.util                                                             # noqa: E402

from pm_information import evidence                                               # noqa: E402
from pm_information.model import Block, Document, Span                            # noqa: E402

PIDS = [str(1900000000000000300 + i) for i in range(4)]


def verify_script():
    spec = importlib.util.spec_from_file_location("verify_newstd", TC.ROOT / "scripts" / "verify_newstd.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_verify_step(tmp_path, capsys, answers: dict[str, int], posts: int = 4):
    """跑验证脚本的 x-cli-search 步骤：后端（假的）返回 posts 条命中的帖子，嵌入接口按 answers（帖子编号 → 状态码）回答。"""
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(pid, HIT) for pid in PIDS[:posts]]), X.out([]))

    def embed(req):
        pid = req.url.params["url"].rsplit("/", 1)[-1] if req.url.host == "publish.x.com" else ""
        return httpx.Response(answers[pid]) if pid in answers else TC.world(req)

    def fake_run(out, *args, env=None):
        code = cli.main(["--out-dir", str(out), *args], transport=httpx.MockTransport(embed), sleep=lambda seconds: None,
                        runner=tools, which=tools.which)
        cap = capsys.readouterr()
        return code, cap.out + cap.err
    return verify_script().cli_search_step(tmp_path, "opencli", run=fake_run)


@pytest.mark.parametrize("answers,passed,statuses", [
    ({}, True, {"ok": 4}),
    ({PIDS[0]: 404}, True, {"not_found": 1, "ok": 3}),
    ({PIDS[0]: 404, PIDS[1]: 403}, True, {"not_found": 1, "unavailable": 1, "ok": 2}),          # 正好一半：还算通过
    ({PIDS[0]: 404, PIDS[1]: 403, PIDS[2]: 404}, False, {"not_found": 2, "unavailable": 1, "ok": 1}),   # 超过一半核对不上
    ({pid: 404 for pid in PIDS}, False, {"not_found": 4}),                                      # 一条 ok 都没有
    ({pid: 403 for pid in PIDS}, False, {"unavailable": 4}),
    ({PIDS[3]: 500}, False, {"error": 1, "ok": 3}),                                             # 有一条没核对成
    ({pid: 500 for pid in PIDS}, False, {"error": 4}),
])
def test_verification_step_really_checks_the_links_it_found(tmp_path, capsys, answers, passed, statuses):
    ok, detail = run_verify_step(tmp_path, capsys, answers)
    assert ok is passed, detail
    assert detail["link_statuses"] == statuses and detail["matched_posts"] == 4 and detail["exit_code"] == 0


def test_verification_script_documents_the_link_check_rule():
    text = (TC.ROOT / "scripts" / "verify_newstd.py").read_text(encoding="utf-8")
    assert "至少一条 ok" in text and "不超过命中数的一半" in text


# ---------------------------------------------------------------- 20 证据编号：单独存过的帖子优先于嵌在别处的副本

def stored(doc_id: str, *texts: str, child: Document | None = None) -> Document:
    blocks = [Block("paragraph", [Span(t)]) for t in texts]
    if child is not None:
        blocks.append(Block("embedded_post", child=child))
    return Document(doc_id=doc_id, source_type="x_post", url=f"https://x.com/u/status/{doc_id}", author_handle="u",
                    blocks=blocks)


def test_a_stored_post_keeps_its_evidence_when_another_stored_post_quotes_it():
    quoted = stored(PIDS[3], "first paragraph of the quoted post", "second paragraph with fee 7 percent", "third paragraph")
    short_copy = stored(PIDS[3], "second paragraph with fee 7 percent")          # 引用它的帖子里带着的缩短版
    quoting = stored(PIDS[2], "look at this", child=short_copy)
    alone = {i["id"]: i["snippet"] for i in evidence.build([quoted])}
    assert alone[f"E-{PIDS[3]}-001"] == "first paragraph of the quoted post" and len(alone) == 3
    for docs in ([quoting, quoted], [quoted, quoting], iter([quoting, quoted])):  # 资料库按编号排序：引用它的排在前面
        built = {i["id"]: i["snippet"] for i in evidence.build(docs)}
        assert {k: v for k, v in built.items() if k.startswith(f"E-{PIDS[3]}-")} == alone
        assert built[f"E-{PIDS[2]}-001"] == "look at this" and len(built) == 4


def test_a_quoted_post_that_is_not_stored_on_its_own_still_gets_evidence():
    quoting = stored(PIDS[2], "look at this", child=stored(PIDS[3], "only known as a quote"))
    assert [i["id"] for i in evidence.build([quoting])] == [f"E-{PIDS[2]}-001", f"E-{PIDS[3]}-001"]


# ================================================================ 说明文档：没有验证过的四处如实写明

def test_readme_states_what_has_not_been_verified():
    readme = (TC.ROOT / "README.md").read_text(encoding="utf-8")
    limits = readme.split("**已知限制")[1].split("####")[0]
    assert "分不出“没有结果”和“没登录”" in limits and "pm-info doctor" in limits          # opencli 未登录时输出什么没有样本
    assert "引用帖" in limits and "没有验证" in limits and "twitter-cli" in limits         # twitter-cli 的引用帖和长帖
    assert "受保护" in limits and "x verify-links" in limits                              # 登录会话可能读到非公开内容
    wallets_part = readme.split("### 8. 策略路线归类与钱包清单")[1].split("### 9.")[0]
    assert "/@0x<地址>-<数字>" in wallets_part and "没有经过接口核对" in wallets_part      # 用户名长得像地址的直接当成钱包


def test_changelog_records_this_round_after_1_0_0():
    """写在“未发布”还是已经切成某个版本都算：发版时“未发布”一节会变成版本号，测试不能因此失败。"""
    text = (TC.ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    since_1_0_0 = text.split("\n## [1.0.0]")[0]
    for phrase in ("accounts_only", "negative_cache_days", "退出码非 0", "先脱敏再截短", "article_link_only"):
        assert phrase in since_1_0_0, phrase
