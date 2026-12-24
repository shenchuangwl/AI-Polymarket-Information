"""经 cli.main 端到端：x search --source cli、x save --adapter cli、doctor 的后端一行。第三方工具全部是假的执行器。"""

import csv
import json
import logging
from pathlib import Path

import httpx
import pytest

import test_cli as TC
from fixtures import xcli as X
from pm_information import cli
from pm_information.x import search as xs

PID, PID2, PID3 = "1900000000000000101", "1900000000000000102", "1900000000000000103"
FAKE_AUTH = "a1b2c3d4e5" * 4
FAKE_CT0 = "0f1e2d3c4b" * 16
HIT = "Polymarket BTC 5min bot results"
MISS = "unrelated chatter about the weather"


def run(args, tmp_path, tools, capsys, cfg: str | None = None, transport=TC.world, verbose: bool = False):
    extra = []
    if cfg is not None:
        f = tmp_path / "local.toml"
        f.write_text(cfg, encoding="utf-8")
        extra = ["--config", str(f)]
    if verbose:
        extra.append("--verbose")
    code = cli.main(["--out-dir", str(tmp_path / "out"), *extra, *args], transport=httpx.MockTransport(transport),
                    sleep=lambda seconds: None, runner=tools, which=tools.which)
    return code, capsys.readouterr()


def rows(tmp_path, name="search_results.csv") -> list[dict]:
    with open(tmp_path / "out" / "x" / name, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def stored(tmp_path) -> list[str]:
    return sorted(p.stem for p in (tmp_path / "out" / "store" / "docs").glob("*.json"))


def three_searches() -> X.FakeTools:
    return X.FakeTools(installed=("opencli",)).on(
        "opencli", "search",
        X.out([X.oc_post(PID, HIT), X.oc_post(PID2, MISS, author="other_user")]),
        X.out([X.oc_post(PID, HIT, likes=99), X.oc_post(PID3, "Polymarket crypto 5-minute markets", author="third_user",
                                                        views="1,234")]),
        X.out([]))


# ---------------------------------------------------------------- x search --source cli

def test_search_through_the_backend_writes_table_links_and_store(tmp_path, capsys):
    tools = three_searches()
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 0, out.err
    assert "已登录" in out.out and "只读" in out.out and "opencli" in out.out and "3 次" in out.out and "6 秒" in out.out
    table = rows(tmp_path)
    assert list(table[0]) == xs.SEARCH_FIELDS and xs.SEARCH_FIELDS[-2:] == ["likes", "views"]
    assert [(r["post_id"], r["query"], r["matched"]) for r in table] == [
        (PID, "polymarket crypto 5min", "yes"), (PID, "polymarket btc 5min", "yes"), (PID, "polymarket bitcoin 5min", "yes"),
        (PID2, "", "no"), (PID3, "polymarket crypto 5min", "yes")]                  # 同一条帖子只算一次；不命中的也留一行
    assert {r["source"] for r in table} == {"cli:opencli:search"} and {r["status"] for r in table} == {"ok"}
    assert {r["completeness"] for r in table} == {"partial"}
    assert (table[0]["likes"], table[0]["views"], table[4]["views"]) == ("12", "3456", "1234")
    assert table[0]["url"] == f"https://x.com/sample_user/status/{PID}" and len(table[0]["excerpt"]) <= 141
    links = (tmp_path / "out" / "x" / "search_links.txt").read_text(encoding="utf-8").splitlines()
    assert links == [f"https://x.com/sample_user/status/{PID}", f"https://x.com/third_user/status/{PID3}"]
    assert stored(tmp_path) == [PID, PID3]                                           # 默认只存命中的
    assert "命中关键词 2 条" in out.out and "search_links.txt" in out.out
    assert tools.subs() == [("opencli", "search")] * 3
    assert [c[3] for c in tools.calls] == ["polymarket crypto 5min", "polymarket btc 5min", "polymarket bitcoin 5min"]
    assert not list((tmp_path / "out").rglob("*.out")) and "invented bio" not in json.dumps(
        [p.read_text(encoding="utf-8") for p in (tmp_path / "out").rglob("*") if p.is_file()])   # 原始输出不落盘


@pytest.mark.parametrize("save,expected", [("all", [PID, PID2, PID3]), ("none", []), ("matched", [PID, PID3])])
def test_save_option_controls_what_goes_into_the_store(tmp_path, capsys, save, expected):
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli", "--save", save], tmp_path,
                    three_searches(), capsys)
    assert code == 0 and stored(tmp_path) == expected


def test_engagement_changes_do_not_count_as_new_content(tmp_path, capsys):
    """互动数每次都变：它们不进 Document，所以同一条帖子再存一次是“没有变化”。"""
    def tools(likes):
        return X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([X.oc_post(PID, HIT, likes=likes)]))
    args = ["x", "search", "--query", "polymarket btc 5min", "--source", "cli"]
    code, out = run(args, tmp_path, tools(5), capsys)
    assert code == 0 and "新存 1 条" in out.out
    code, out = run(args, tmp_path, tools(5000), capsys)
    assert code == 0 and "没有变化 1 条" in out.out and rows(tmp_path)[0]["likes"] == "5000"


def test_timeline_fallback_when_site_search_is_unavailable(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "search", X.tw_err()).on(
        "twitter", "user-posts", X.tw_ok([X.tw_post(PID, "Polymarket BTC 5min markets are live", screen="Polymarket"),
                                          X.tw_post(PID2, "something else entirely", screen="Polymarket")]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 0, out.err
    assert tools.subs() == [("twitter", "search"), ("twitter", "user-posts")]        # 只发起 1 次搜索调用
    assert "不是全站搜索" in out.out and "站内搜索不可用" in out.out and "1 个账号" in out.out
    table = rows(tmp_path)
    assert {r["source"] for r in table} == {"cli:twitter-cli:user-posts"}
    assert [(r["post_id"], r["matched"]) for r in table][-1] == (PID2, "no") and table[0]["matched"] == "yes"
    assert tools.calls[1][1:] == ["user-posts", "Polymarket", "-n", "20", "--json"]


def test_auto_switches_to_the_other_tool_before_falling_back_to_timelines(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("twitter-cli")).on("twitter", "search", X.tw_err()) \
        .on("opencli", "search", X.out([X.oc_post(PID, HIT)]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 0, out.err
    assert tools.subs() == [("agent-reach", "doctor"), ("twitter", "search")] + [("opencli", "search")] * 3
    assert "不是全站搜索" not in out.out and {r["source"] for r in rows(tmp_path)} == {"cli:opencli:search"}
    assert "my_private_handle" not in out.out + out.err


def test_named_backend_is_not_swapped_and_no_fallback_accounts_is_exit_3(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools().on("twitter", "search", X.tw_err())
    cfg = '[x.cli]\nbackend = "twitter-cli"\nfallback_accounts = []\n'
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 3 and "fallback_accounts" in out.err and "--links" in out.err
    assert tools.subs() == [("twitter", "search")]                                   # 指定了工具：不换工具


def test_missing_tools_exit_2_with_install_hints_and_no_process(tmp_path, capsys):
    tools = X.FakeTools(installed=())
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 2 and "npm install -g @jackwener/opencli" in out.err and "twitter-cli" in out.err
    assert "--links" in out.err and tools.calls == []


def test_not_logged_in_is_exit_2(tmp_path, capsys):
    tools = X.FakeTools(installed=("twitter",))                                      # 没有 cookie：一次进程都不启动
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 2 and "TWITTER_AUTH_TOKEN" in out.err and tools.calls == []
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.Completed(1, "Error: not logged in. Please log in to x.com in your browser.\n", ""))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 2 and "登录" in out.err and len(tools.calls) == 1


def test_rate_limit_stops_the_run_and_keeps_what_was_fetched(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools().on("opencli", "search", X.out([X.oc_post(PID, HIT)]),
                             X.Completed(1, json.dumps({"ok": False, "error": {"code": "rate_limited",
                                                                             "message": "HTTP 429 Too Many Requests"}}), ""),
                             X.out([X.oc_post(PID3, HIT)]))
    cfg = '[x.cli]\nbackend = "auto"\n'
    tools.on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("twitter", "search", X.tw_ok([X.tw_post(PID2, HIT)]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 3 and "限流" in out.err
    assert tools.subs() == [("agent-reach", "doctor"), ("opencli", "search"), ("opencli", "search")]   # 不发第三次，也不换工具
    assert {r["post_id"] for r in rows(tmp_path)} == {PID} and "已取回" in out.err


def test_partial_failure_is_exit_4_and_keeps_the_rest(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(PID, HIT)]), X.Completed(0, "<html>surprise</html>", ""),
        X.out([X.oc_post(PID3, HIT, author="third_user")]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 4 and "polymarket btc 5min" in out.err and len(tools.calls) == 3
    assert {r["post_id"] for r in rows(tmp_path)} == {PID, PID3}


def test_every_call_failing_is_exit_3(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.Completed(0, "<html>surprise</html>", ""))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 3 and "格式不认识" in out.err


def test_zero_results_is_a_normal_outcome(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 0 and "取回 0 条" in out.out
    assert rows(tmp_path) == [] and (tmp_path / "out" / "x" / "search_links.txt").read_text(encoding="utf-8") == ""


def test_backend_is_off_by_default_even_when_the_tools_are_installed(tmp_path, capsys):
    """出厂默认关闭：不选它，就不查找工具、不启动进程，提示里给出三条办法。"""
    tools = X.FakeTools()                                                            # 三个工具都“装着”，没有准备任何输出
    code, out = run(["x", "search", "--timeframe", "5m"], tmp_path, tools, capsys)
    assert code == 2 and "X_BEARER_TOKEN" in out.err and "--links" in out.err and "--source cli" in out.err
    assert tools.calls == [] and tools.looked_up == []


def test_enabled_in_private_config_makes_auto_pick_the_backend_unless_a_token_exists(tmp_path, capsys, monkeypatch):
    cfg = '[x.cli]\nenabled = true\nbackend = "opencli"\n'
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([X.oc_post(PID, HIT)]))
    code, out = run(["x", "search", "--query", "polymarket btc 5min"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 0 and len(tools.calls) == 1 and "本机 opencli" in out.out
    monkeypatch.setenv("X_BEARER_TOKEN", "FAKE_X_TOKEN_abc123XYZ")
    asked = []

    def api(req):
        asked.append(req.url.host)
        return httpx.Response(200, json={"data": []})
    tools = X.FakeTools(installed=("opencli",))
    code, out = run(["x", "search", "--query", "polymarket btc 5min"], tmp_path, tools, capsys, cfg=cfg, transport=api)
    assert code == 0 and asked == ["api.x.com"] and tools.calls == [] and "X 官方 API" in out.out


def test_conflicting_source_options_are_usage_errors(tmp_path, capsys):
    links = tmp_path / "links.txt"
    links.write_text(f"https://x.com/u/status/{PID}\n", encoding="utf-8")
    tools = X.FakeTools()
    for args in (["--source", "cli", "--links", str(links)], ["--source", "links"], ["--source", "api"],
                 ["--source", "api", "--links", str(links)]):
        code, out = run(["x", "search", "--timeframe", "5m", *args], tmp_path, tools, capsys)
        assert code == 2 and "参数错误" in out.err, args
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "links", "--links", str(links)], tmp_path, tools,
                    capsys)
    assert code == 0 and "来源：链接清单" in out.out                                    # 明确写 links 也可以
    code, out = run(["x", "search", "--timeframe", "5m"], tmp_path, tools, capsys, cfg='[x]\nsearch_source = "fax"\n')
    assert code == 2 and "search_source" in out.err
    assert tools.calls == []


def test_too_many_calls_are_refused_before_anything_runs(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",))
    cfg = '[x.cli]\nmax_calls_per_run = 2\n'
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 2 and "max_calls_per_run" in out.err and tools.calls == []
    code, out = run(["x", "search", "--query=-rf", "--source", "cli"], tmp_path, tools, capsys)
    assert code == 2 and "检索词" in out.err and tools.calls == []


def test_remote_queries_and_since_widen_and_narrow_the_search(tmp_path, capsys):
    """发给 X 的检索词可以和本地关键词不同；--since 在本地按发布时间筛掉更早的帖子。"""
    cfg = '[x.cli]\nbackend = "opencli"\n[x.cli.remote_queries]\n"5m" = ["polymarket 5m", "polymarket 5 minute"]\n'
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search",
        X.out([X.oc_post(PID, HIT), X.oc_post(PID2, HIT, author="old_user", created="Tue Dec 01 10:00:00 +0000 2026")]),
        X.out([X.oc_post(PID3, HIT, author="third_user", created="garbage")]))
    code, out = run(["x", "search", "--timeframe", "5m", "--source", "cli", "--since", "2026-12-20"], tmp_path, tools,
                    capsys, cfg=cfg)
    assert code == 0, out.err
    assert [c[3] for c in tools.calls] == ["polymarket 5m", "polymarket 5 minute"]
    assert {r["post_id"] for r in rows(tmp_path)} == {PID, PID3}                      # 更早的去掉；时间不明的留下并提示
    assert "早于 2026-12-20" in out.out
    code, out = run(["x", "search", "--source", "cli", "--since", "last week"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 2 and "--since" in out.err


def test_cookies_never_reach_any_output(tmp_path, capsys, monkeypatch):
    """假的工具在标准错误和错误消息里回显登录信息：标准输出、标准错误、日志和输出目录里都不能出现。"""
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    monkeypatch.setattr(logging.getLogger("pm_information"), "handlers", [])          # 让调试日志写到被捕获的标准错误
    leak = f"debug: auth_token={FAKE_AUTH} ct0={FAKE_CT0} first half {FAKE_CT0[:80]}"

    def echo(argv, env):
        assert env["TWITTER_CT0"] == FAKE_CT0
        return X.tw_ok([X.tw_post(PID, "Polymarket BTC 5min " + "notes")], stderr=leak)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "search", X.tw_err("api_error", f"bad request for ct0={FAKE_CT0}", stderr=leak)) \
        .on("twitter", "user-posts", echo)
    code, out = run(["x", "search", "--query", "polymarket btc 5min", "--query", "polymarket eth 5min", "--source", "cli"],
                    tmp_path, tools, capsys, verbose=True)
    assert code == 3, out.err                                                         # 两次检索都出错
    files = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (tmp_path / "out").rglob("*") if p.is_file())
    for text in (out.out, out.err, files):
        assert FAKE_AUTH not in text and FAKE_CT0 not in text and FAKE_CT0[:80] not in text
    assert "本机工具" in out.err and "private-home-dir" not in out.out + out.err       # 调试日志有命令行，没有绝对路径


# ---------------------------------------------------------------- x save --adapter cli

URL = f"https://x.com/sample_user/status/{PID}"


def test_save_one_post_through_each_tool(tmp_path, capsys, monkeypatch):
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "thread", X.out([X.oc_post(PID, "The full text of the post.\n\nSecond paragraph.", retweets=4,
                                              url=URL, media_urls=[X.VIDEO], media_posters=[X.POSTER]),
                                    X.oc_post(PID2, "a reply", author="replier", in_reply_to=PID)]))
    code, out = run(["x", "save", URL + "?s=20", "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0, out.err
    assert "完整度：full（适配器 cli）" in out.out and "paragraph 2，video 1" in out.out and "本机 opencli" in out.out
    assert stored(tmp_path) == [PID] and tools.calls[0][1:4] == ["twitter", "thread", PID]
    saved = json.loads((tmp_path / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8"))
    assert saved["adapter"] == "cli" and "a reply" not in json.dumps(saved) and "invented bio" not in json.dumps(saved)
    code, out = run(["x", "save", URL, "--adapter", "cli", "--thread"], tmp_path, tools, capsys)
    assert code == 0 and "--thread" in out.out and "暂不支持" in out.out
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "tweet", X.tw_ok([X.tw_post(PID, "The full text of the post.", likes=1,
                                               media=[{"type": "video", "url": X.VIDEO, "width": 1, "height": 1}])]))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path / "tw", tools, capsys)
    assert code == 0 and "完整度：full（适配器 cli）" in out.out and tools.calls[0][1:] == ["tweet", PID, "-n", "1", "--json"]
    tools.on("twitter", "tweet", X.tw_ok([X.tw_post(PID, "The full text of the post.", likes=77777,
                                                    media=[{"type": "video", "url": X.VIDEO, "width": 1, "height": 1}])]))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path / "tw", tools, capsys)
    assert code == 0 and "内容没有变化" in out.out                                      # 点赞数变了，内容没变


def test_missing_and_protected_posts_are_normal_results(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "tweet", X.tw_err())
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0 and "不存在或已删除" in out.out and "清单" in out.out
    tools.on("twitter", "tweet", X.tw_err("api_error", "This account is protected"))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0 and "不可用" in out.out and "嵌入接口" not in out.out
    manifest = json.loads((tmp_path / "out" / "store" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest[PID]["status"] == "unavailable" and manifest[PID]["adapter"] == "cli"
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "thread", X.out([]))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path / "oc", tools, capsys)
    assert code == 0 and "不存在或已删除" in out.out


def test_wrong_post_or_tool_error_is_exit_4_and_nothing_else_is_saved(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "thread", X.out([X.oc_post(PID2, "someone else's post")]))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 4 and "编号对不上" in out.out + out.err and not (tmp_path / "out" / "store" / "docs").exists()
    tools.on("opencli", "thread", X.Completed(0, "<html>surprise</html>", ""))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 4 and "格式不认识" in out.out + out.err
    tools.on("opencli", "thread", X.timeout_error())
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 3 and "接口不可用" in out.err


def test_article_triggers_a_second_call_and_falls_back_to_the_link(tmp_path, capsys, monkeypatch):
    link = "https://t.co/AbCdEf1234"
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "thread", X.out([X.oc_post(PID, link, url=URL)])) \
        .on("opencli", "article", X.out([X.oc_article(PID)]))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0, out.err
    assert tools.subs() == [("opencli", "thread"), ("opencli", "article")]
    saved = json.loads((tmp_path / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8"))
    assert (saved["source_type"], saved["title"], saved["completeness"]) == ("x_article", "An invented long read", "full")
    assert "order_unverified" in saved["flags"] and [b["type"] for b in saved["blocks"]] == ["paragraph", "paragraph"]
    tools.on("opencli", "article", X.Completed(1, "", "boom"))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path / "b", tools, capsys)
    assert code == 0 and "完整度：partial" in out.out and "--html" in out.out            # 长文没取到：只存短链接并指路
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "tweet", X.tw_ok([X.tw_post(PID, link)])).on(
        "twitter", "article", X.tw_ok(X.tw_post(PID, link, articleTitle="Invented title", articleText="Para one.\n\nPara two.")))
    code, out = run(["x", "save", URL, "--adapter", "cli", "--dry-run"], tmp_path / "c", tools, capsys)
    doc = json.loads(out.out)                                                         # --dry-run：标准输出只有 JSON
    assert code == 0 and doc["title"] == "Invented title" and doc["completeness"] == "full"
    assert tools.subs() == [("twitter", "tweet"), ("twitter", "article")] and "本机 twitter-cli" in out.err


def test_backend_copy_sits_between_the_embed_and_the_saved_page(tmp_path, capsys):
    """先用后端存，再用默认适配器存同一条：嵌入接口的截断版不覆盖后端取回的全文。"""
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "thread", X.out([X.oc_post(PID, "The complete text that the embed endpoint would cut short.", url=URL)]))
    assert run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)[0] == 0
    code, out = run(["x", "save", URL], tmp_path, tools, capsys)
    assert code == 0 and "已有更完整的版本" in out.out
    text = (tmp_path / "out" / "store" / "docs" / f"{PID}.md").read_text(encoding="utf-8")
    assert "The complete text" in text


# ---------------------------------------------------------------- doctor

def test_doctor_reports_the_backend_without_starting_anything_by_default(tmp_path, capsys):
    tools = X.FakeTools()
    code, out = run(["doctor"], tmp_path, tools, capsys)
    assert code == 0 and "X 本机后端" in out.out and "未启用" in out.out and "必需的接口全部可用" in out.out
    assert tools.calls == [] and tools.looked_up == []


def test_doctor_states_when_enabled_and_never_shows_the_account(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(logging.getLogger("pm_information"), "handlers", [])
    on = "[x.cli]\nenabled = true\n"
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI"))
    code, out = run(["doctor"], tmp_path, tools, capsys, cfg=on, verbose=True)
    line = next(x for x in out.out.splitlines() if x.startswith("X 本机后端"))
    assert code == 0 and "可用" in line and "opencli" in line and "agent-reach 报告 ok" in line and "只读" in line
    assert tools.subs() == [("agent-reach", "doctor")]                                # 不读任何帖子
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter", "agent-reach")).on("agent-reach", "doctor", X.agent_reach("twitter-cli")) \
        .on("twitter", "status", X.tw_status(True))
    code, out2 = run(["doctor"], tmp_path, tools, capsys, cfg=on, verbose=True)
    line = next(x for x in out2.out.splitlines() if x.startswith("X 本机后端"))
    assert code == 0 and "可用" in line and "twitter-cli" in line
    assert tools.subs() == [("agent-reach", "doctor"), ("twitter", "status")]
    tools.on("twitter", "status", X.tw_status(False))
    code, out3 = run(["doctor"], tmp_path, tools, capsys, cfg=on)
    assert code == 0 and "未登录" in next(x for x in out3.out.splitlines() if x.startswith("X 本机后端"))
    code, out4 = run(["doctor"], tmp_path, X.FakeTools(installed=()), capsys, cfg=on)
    assert code == 0 and "未安装" in next(x for x in out4.out.splitlines() if x.startswith("X 本机后端"))
    code, out5 = run(["doctor"], tmp_path, X.FakeTools(installed=("opencli",)), capsys, cfg=on)
    assert code == 0 and "登录状态要到第一次检索才知道" in out5.out
    everything = "".join(o.out + o.err for o in (out, out2, out3, out4, out5))
    files = "".join(p.read_text(encoding="utf-8", errors="replace") for p in tmp_path.rglob("*") if p.is_file())
    assert "my_private_handle" not in everything + files and "My Private Name" not in everything + files
    assert "private-home-dir" not in everything


def test_doctor_exit_code_ignores_the_optional_backend(tmp_path, capsys):
    def down(req):
        raise httpx.ConnectError("no route to host")
    on = "[x.cli]\nenabled = true\n"
    tools = X.FakeTools(installed=("opencli",))
    assert run(["doctor"], tmp_path, tools, capsys, cfg=on, transport=down)[0] == 3   # 必需的接口不通才是 3
    assert run(["doctor"], tmp_path, X.FakeTools(installed=()), capsys, cfg=on)[0] == 0


def _verify_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("verify_newstd", Path(TC.ROOT) / "scripts" / "verify_newstd.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_verification_script_keeps_the_backend_step_opt_in(tmp_path):
    mod = _verify_script()
    script = (Path(TC.ROOT) / "scripts" / "verify_newstd.py").read_text(encoding="utf-8")
    assert "--x-backend" in script and 'default="off"' in script and "x-cli-search" in script

    def must_not_run(*a, **k):
        raise AssertionError("默认 off：不能执行任何命令")
    assert mod.cli_search_step(tmp_path, "off", run=must_not_run) == (None, {"reason": "没有用 --x-backend 启用"})


def test_verification_step_drives_the_real_command_and_reports_counts_only(tmp_path, capsys, monkeypatch):
    """验证脚本的可选步骤直接跑真实的命令行（工具是假的）：摘要里只有计数、工具名和方式。"""
    mod = _verify_script()

    def runner_for(tools):
        def fake_run(out, *args, env=None):
            code = cli.main(["--out-dir", str(out), *args], transport=httpx.MockTransport(TC.world),
                            sleep=lambda seconds: None, runner=tools, which=tools.which)
            cap = capsys.readouterr()
            return code, cap.out + cap.err
        return fake_run
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(PID, HIT), X.oc_post(PID2, MISS, author="other_user")]), X.out([]))
    ok, detail = mod.cli_search_step(tmp_path / "a", "opencli", run=runner_for(tools))
    assert ok is True, detail
    assert detail == {"exit_code": 0, "backend": "opencli", "tools": ["opencli"], "mode": "search", "posts": 2,
                      "matched_posts": 1, "matched_by_query": {"polymarket crypto 5min": 1, "polymarket btc 5min": 1},
                      "verify_links_exit_code": 0, "link_statuses": {"ok": 1}}
    assert "sample_user" not in json.dumps(detail) and str(tmp_path) not in json.dumps(detail)
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "search", X.tw_err()).on(
        "twitter", "user-posts", X.tw_ok([X.tw_post(PID, "Polymarket BTC 5min markets are live", screen="Polymarket")]))
    ok, detail = mod.cli_search_step(tmp_path / "b", "twitter-cli", run=runner_for(tools))
    assert ok is True and detail["mode"] == "timeline_fallback" and detail["tools"] == ["twitter-cli"]   # 不能写成站内搜索
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.out([X.oc_post(PID2, MISS)]))
    ok, detail = mod.cli_search_step(tmp_path / "c", "opencli", run=runner_for(tools))
    assert ok is False and detail["matched_posts"] == 0 and detail["verify_links_exit_code"] == -1       # 一条都没命中：不通过
    ok, detail = mod.cli_search_step(tmp_path / "d", "auto", run=runner_for(X.FakeTools(installed=())))
    assert ok is None and detail["exit_code"] == 2                                                        # 没装：跳过
    monkeypatch.delenv("TWITTER_AUTH_TOKEN")
    ok, detail = mod.cli_search_step(tmp_path / "e", "twitter-cli", run=runner_for(X.FakeTools(installed=("twitter",))))
    assert ok is None and "登录" in detail["reason"]                                                      # 没登录：跳过


def test_media_only_posts_are_not_mistaken_for_articles(tmp_path, capsys, monkeypatch):
    """正文只有一个短链接、但带着媒体的帖子：短链接指的是媒体，不是长文，不能多调用一次去读长文。"""
    link = "https://t.co/AbCdEf1234"
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "thread", X.out([X.oc_post(PID, link, url=URL, media_urls=[X.IMAGE], media_posters=[X.IMAGE])]))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0 and tools.subs() == [("opencli", "thread")] and "完整度：full" in out.out
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "tweet", X.tw_ok([X.tw_post(PID, "Read my long piece " + link,
                                               urls=[f"http://x.com/i/article/{PID2}"])])).on(
        "twitter", "article", X.tw_ok(X.tw_post(PID, link, articleTitle="Invented title", articleText="Body text.")))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path / "tw", tools, capsys)
    assert code == 0 and tools.subs() == [("twitter", "tweet"), ("twitter", "article")]   # 链接指向长文：读长文
    assert "x_article" in (tmp_path / "tw" / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8")


def test_a_post_that_merely_links_to_an_article_stays_a_normal_post(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on(
        "twitter", "tweet", X.tw_ok([X.tw_post(PID, "Worth reading, someone's long piece https://t.co/AbCdEf1234",
                                               urls=[f"https://x.com/other_user/article/{PID2}"])])).on(
        "twitter", "article", X.tw_err("not_found", "Twitter API error (HTTP 404): not an article"))
    code, out = run(["x", "save", URL, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0 and "完整度：full" in out.out and "长文" in out.out            # 读不到长文：照普通帖保存，并说明
    saved = json.loads((tmp_path / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8"))
    assert saved["source_type"] == "x_post" and "article_link_only" not in saved["flags"]
    assert "Worth reading" in json.dumps(saved)


def test_an_article_address_always_reads_the_article(tmp_path, capsys):
    """给的就是长文地址（/article/）：不靠帖子正文的样子来猜，一定去读长文。"""
    article_url = f"https://x.com/sample_user/article/{PID}"
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "thread", X.out([X.oc_post(PID, "A preview sentence of the long read, not just a link", url=URL)])) \
        .on("opencli", "article", X.out([X.oc_article(PID)]))
    code, out = run(["x", "save", article_url, "--adapter", "cli"], tmp_path, tools, capsys)
    assert code == 0 and tools.subs() == [("opencli", "thread"), ("opencli", "article")]
    saved = json.loads((tmp_path / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8"))
    assert (saved["source_type"], saved["completeness"], saved["url"]) == ("x_article", "full", URL)
    assert saved["published_at"] == "2026-12-22T10:28:02Z" and "preview sentence" not in json.dumps(saved)
    tools.on("opencli", "thread", X.out([]))                                          # 帖子本身没读到，长文读到了
    code, out = run(["x", "save", article_url, "--adapter", "cli"], tmp_path / "alone", tools, capsys)
    assert code == 0 and "完整度：partial" in out.out and "帖子本身" in out.out
    alone = json.loads((tmp_path / "alone" / "out" / "store" / "docs" / f"{PID}.json").read_text(encoding="utf-8"))
    assert alone["source_type"] == "x_article" and alone["title"] == "An invented long read"
    tools.on("opencli", "article", X.Completed(1, "", "boom"))                        # 两样都没有：照常报“不存在”
    code, out = run(["x", "save", article_url, "--adapter", "cli"], tmp_path / "none", tools, capsys)
    assert code == 0 and "不存在或已删除" in out.out
