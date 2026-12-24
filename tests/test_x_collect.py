"""pm-info x collect：采集 → 去重 → 过滤 → 归类 → 排序 → 要点清单。流程迁移自 x-hotspots-daily；工具全部是假的。"""

import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import test_cli as TC
from fixtures import xcli as X
from pm_information import cli, config
from pm_information.x import cli_backend as cb
from pm_information.x import collect as xc

CFG = config.load_config()
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
FAKE_AUTH = "a1b2c3d4e5" * 4
FAKE_CT0 = "0f1e2d3c4b" * 16


def pid(n: int) -> str:
    return str(1900000000000000200 + n)


def item(n: int, text: str, author: str = "sample_user", hours: float = 1.0, **metrics) -> cb.Item:
    base = {"likes": 0, "retweets": 0, "replies": 0, "quotes": 0, "views": 0, "bookmarks": 0, **metrics}
    raw = X.tw_post(pid(n), text, screen=author, created_iso=(NOW - timedelta(hours=hours)).isoformat(), **base)
    return cb.to_item("twitter-cli", "search", raw)


def settings(**override) -> xc.Settings:
    cfg = {**CFG, "x": {**CFG["x"], "collect": {**CFG["x"]["collect"], **override}}}
    return xc.settings(cfg, "5m")


# ---------------------------------------------------------------- 整理规则

def test_engagement_score_uses_the_reference_formula():
    full = item(1, "x", likes=1, retweets=1, replies=1, quotes=1, bookmarks=1, views=1000)
    assert full.score() == 3 + 5 + 2 + 4 + 3 + 1.0
    sparse = cb.to_item("opencli", "search", X.oc_post(pid(2), "x", likes=10, views=None))      # 缺的按 0
    assert sparse.score() == 30.0


def test_default_settings_follow_the_spec():
    st = settings()
    assert st.queries == ["polymarket crypto 5min", "polymarket btc 5min", "polymarket bitcoin 5min"]   # 缺省用所选周期的关键词
    assert (st.hours_window, st.search_limit, st.account_posts_limit, st.item_count_max) == (48, 20, 10, 15)
    assert st.accounts == [] and [name for name, _ in st.categories] == [
        "短周期策略", "钱包与盈利", "机器人与工具", "手续费与规则", "做市与流动性", "行情评论"]
    assert settings(queries=["my own query"], accounts=["@Some_User"]).queries == ["my own query"]
    with pytest.raises(config.ConfigError, match="正则"):
        settings(categories=[{"name": "坏的", "pattern": "("}])
    with pytest.raises(config.ConfigError, match="noise_pattern"):
        settings(noise_pattern="[")
    with pytest.raises(config.ConfigError, match="categories"):
        settings(categories=[{"name": "缺正则"}])


def test_duplicates_keep_the_higher_score_and_window_and_noise_are_filtered():
    items = [item(1, "Polymarket 5min arbitrage notes", likes=1), item(1, "Polymarket 5min arbitrage notes", likes=50),
             item(2, "Polymarket 5min older than the window", hours=49),
             item(3, "Polymarket 5min just inside the window", author="b_user", hours=47),
             item(4, "Polymarket 5min giveaway join now", author="c_user"),
             item(5, "Polymarket 5min from a muted account", author="Spam_Account")]
    undated = cb.to_item("opencli", "search", X.oc_post(pid(6), "Polymarket 5min no date", created="garbage"))
    entries, counts, selected = xc.build_digest(items + [undated], settings(noise_handles=["spam_account"]), NOW)
    assert [e["post_id"] for e in entries] == [pid(1), pid(3)]
    assert entries[0]["metrics"]["likes"] == 50                                    # 同一条帖子留互动分高的
    assert counts == {"fetched": 7, "unique": 6, "fallback_not_matched": 0, "outside_window": 1, "no_time": 1,
                      "noise": 2, "candidates": 2, "other": 0, "selected": 2}
    assert [i.doc.doc_id for i in selected] == [pid(1), pid(3)]


def test_categories_first_match_wins_and_unmatched_go_last_as_other():
    items = [item(1, "A new bot on github for 5min markets", likes=1),             # 两类都命中：取排在前面的“短周期策略”
             item(2, "This wallet made a profit", author="b_user", likes=5),
             item(3, "Completely unrelated words", author="c_user", likes=5000),   # 分数最高，但没有类别：排在后面
             item(4, "maker rebate and taker fees changed", author="d_user", likes=2)]
    entries, counts, _ = xc.build_digest(items, settings(), NOW)
    assert [(e["rank"], e["category"], e["post_id"]) for e in entries] == [
        (1, "钱包与盈利", pid(2)), (2, "手续费与规则", pid(4)), (3, "短周期策略", pid(1)), (4, xc.OTHER, pid(3))]
    assert counts["other"] == 1 and counts["selected"] == 4


def test_selection_prefers_different_authors_then_fills_by_score():
    posts = [item(1, "5min a1", "author_a", likes=100), item(2, "5min a2", "author_a", likes=90),
             item(3, "5min a3", "Author_A", likes=80), item(4, "5min b", "author_b", likes=50),
             item(5, "5min c", "author_c", likes=40)]
    entries, _, _ = xc.build_digest(posts, settings(item_count_max=3), NOW)
    assert [e["post_id"] for e in entries] == [pid(1), pid(4), pid(5)]            # 第一轮每个作者只取一条
    entries, _, _ = xc.build_digest(posts, settings(item_count_max=4), NOW)
    assert [e["post_id"] for e in entries] == [pid(1), pid(2), pid(4), pid(5)]    # 第二轮按分数补足；最后按分数排
    assert [e["rank"] for e in entries] == [1, 2, 3, 4]


def test_digest_entries_carry_an_excerpt_not_the_full_text():
    long_text = "Polymarket 5min " + "word " * 100 + "THE-VERY-END"
    entries, _, _ = xc.build_digest([item(1, long_text, likes=3, views=1200)], settings(), NOW)
    e = entries[0]
    assert set(e) == {"rank", "category", "author", "published_at", "url", "post_id", "metrics", "score", "excerpt"}
    assert len(e["excerpt"]) == 140 and e["excerpt"].endswith("…") and "THE-VERY-END" not in json.dumps(entries)
    assert e["url"] == f"https://x.com/sample_user/status/{pid(1)}" and e["author"] == "sample_user"
    assert e["metrics"] == {"likes": 3, "retweets": 0, "replies": 0, "quotes": 0, "views": 1200, "bookmarks": 0}
    assert e["score"] == 10.2 and e["published_at"] == "2026-12-24T11:00:00Z"
    md = xc.digest_markdown(entries, {"date": "2026-12-24", "hours_window": 48, "mode": "search", "tools": ["opencli"]})
    assert f"https://x.com/sample_user/status/{pid(1)}" in md and "THE-VERY-END" not in md and "| 1 |" in md
    assert "不是全站搜索" not in md
    assert "不是全站搜索" in xc.digest_markdown([], {"date": "2026-12-24", "hours_window": 48,
                                                "mode": "timeline_fallback", "tools": ["twitter-cli"]})


def test_fallback_posts_must_match_a_query_but_configured_accounts_do_not():
    items = [item(1, "Polymarket BTC 5min recap", "Polymarket"), item(2, "Election odds update", "Polymarket"),
             item(3, "Personal note about lunch", "watched_user")]
    entries, counts, _ = xc.build_digest(items, settings(), NOW, fallback_ids={pid(1), pid(2)},
                                         variants=CFG["x"]["term_variants"])
    assert sorted(e["post_id"] for e in entries) == [pid(1), pid(3)] and counts["fallback_not_matched"] == 1


# ---------------------------------------------------------------- 命令行

def run(args, tmp_path, tools, capsys, cfg: str | None = None):
    extra = []
    if cfg is not None:
        f = tmp_path / "local.toml"
        f.write_text(cfg, encoding="utf-8")
        extra = ["--config", str(f)]
    code = cli.main(["--out-dir", str(tmp_path / "out"), *extra, *args], transport=httpx.MockTransport(TC.world),
                    sleep=lambda seconds: None, runner=tools, which=tools.which)
    return code, capsys.readouterr()


def day_dir(tmp_path):
    return tmp_path / "out" / "x" / "collect" / datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load(tmp_path, name):
    return json.loads((day_dir(tmp_path) / name).read_text(encoding="utf-8"))


COLLECT_CFG = ('[x.cli]\nbackend = "opencli"\n[x.collect]\nqueries = ["polymarket 5min", "polymarket updown"]\n'
               'accounts = ["Watched_One"]\nitem_count_max = 3\n')


def collect_tools() -> X.FakeTools:
    long_text = "Polymarket 5min pair cost notes " + "detail " * 60 + "THE-VERY-END"
    return X.FakeTools(installed=("opencli",)).on(
        "opencli", "search",
        X.out([X.oc_post(pid(1), long_text, author="author_a", likes=40, created=X.hours_ago(2)),
               X.oc_post(pid(2), "This wallet made a profit on 5min markets", author="author_b", likes=30,
                         created=X.hours_ago(3)),
               X.oc_post(pid(3), "Polymarket 5min very old news", author="author_c", likes=999, created=X.hours_ago(100))]),
        X.out([X.oc_post(pid(1), long_text, author="author_a", likes=45, created=X.hours_ago(2)),
               X.oc_post(pid(4), "nothing in particular", author="author_d", likes=500, created=X.hours_ago(1))])
    ).on("opencli", "tweets",
         X.out([X.oc_post(pid(5), "maker rebate and taker fees changed", author="Watched_One", likes=5,
                          created=X.hours_ago(5)),
                X.oc_post(pid(6), "second post by the same author about fees", author="Watched_One", likes=4,
                          created=X.hours_ago(6))]))


def test_collect_writes_digest_summary_and_store(tmp_path, capsys):
    tools = collect_tools()
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path, tools, capsys, cfg=COLLECT_CFG)
    assert code == 0, out.err
    assert tools.subs() == [("opencli", "search"), ("opencli", "search"), ("opencli", "tweets")]
    assert [c[3] for c in tools.calls] == ["polymarket 5min", "polymarket updown", "Watched_One"]
    assert "已登录" in out.out and "只读" in out.out and "3 次" in out.out
    digest = load(tmp_path, "digest.json")
    assert [(e["rank"], e["post_id"], e["category"]) for e in digest["items"]] == [
        (1, pid(1), "短周期策略"), (2, pid(2), "短周期策略"), (3, pid(5), "手续费与规则")]   # “其他”那条分数再高也排在后面，被名额挤掉
    assert digest["items"][0]["metrics"]["likes"] == 45 and digest["hours_window"] == 48
    everything = "".join(p.read_text(encoding="utf-8") for p in day_dir(tmp_path).iterdir())
    assert "THE-VERY-END" not in everything and "invented bio" not in everything       # 清单里只有摘录，没有全文
    md = (day_dir(tmp_path) / "digest.md").read_text(encoding="utf-8")
    assert md.count("https://x.com/") == 3 and "| 类别 |" in md
    summary = load(tmp_path, "collect_summary.json")
    assert summary["counts"] == {"fetched": 7, "unique": 6, "fallback_not_matched": 0, "outside_window": 1, "no_time": 0,
                                 "noise": 0, "candidates": 5, "other": 1, "selected": 3, "retweets_skipped": 0,
                                 "items_invalid": 0}
    assert (summary["tools"], summary["mode"], summary["fallback_used"], summary["calls"]) == (["opencli"], "search",
                                                                                             False, 3)
    assert summary["duration_seconds"] >= 0 and summary["failures"] == 0
    assert sorted(p.stem for p in (tmp_path / "out" / "store" / "docs").glob("*.json")) == [pid(1), pid(2), pid(5)]
    assert "入选 3 条" in out.out and "digest.md" in out.out
    code, out = run(["x", "collect", "--timeframe", "5m", "--save", "none"], tmp_path, collect_tools(), capsys,
                    cfg=COLLECT_CFG)
    assert code == 0 and "没有保存" in out.out                                          # 同一天再跑：覆盖当天目录


def test_collect_with_nothing_in_the_window_is_exit_0_and_says_so(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(pid(1), "Polymarket 5min stale", created=X.hours_ago(500))]))
    code, out = run(["x", "collect", "--query", "polymarket 5min"], tmp_path, tools, capsys)
    assert code == 0 and "入选 0 条" in out.out
    assert load(tmp_path, "digest.json")["items"] == [] and load(tmp_path, "collect_summary.json")["counts"]["selected"] == 0
    assert "0 条" in (day_dir(tmp_path) / "digest.md").read_text(encoding="utf-8")


def test_collect_refuses_when_the_plan_exceeds_the_call_limit(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",))
    cfg = '[x.cli]\nmax_calls_per_run = 3\n[x.collect]\naccounts = ["a_user", "b_user"]\n'
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 2 and "max_calls_per_run" in out.err and "减少" in out.err and tools.calls == []
    code, out = run(["x", "collect", "--account", "not a handle"], tmp_path, tools, capsys)
    assert code == 2 and "账号名" in out.err and tools.calls == []


def test_collect_backend_problems_use_the_usual_exit_codes(tmp_path, capsys):
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path, X.FakeTools(installed=()), capsys)
    assert code == 2 and "npm install" in out.err                                       # 没装
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(pid(1), "Polymarket 5min pair cost", created=X.hours_ago(1))]),
        X.Completed(1, "", "HTTP 429 rate limit exceeded"))
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path, tools, capsys)
    assert code == 3 and "限流" in out.err and len(tools.calls) == 2                    # 遇到限流就停
    assert [e["post_id"] for e in load(tmp_path, "digest.json")["items"]] == [pid(1)]  # 已取回的先写下来
    assert load(tmp_path, "collect_summary.json")["aborted"]
    tools = X.FakeTools(installed=("opencli",)).on(
        "opencli", "search", X.out([X.oc_post(pid(1), "Polymarket 5min pair cost", created=X.hours_ago(1))]),
        X.Completed(0, "<html>surprise</html>", ""), X.out([]))
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path / "partial", tools, capsys)
    assert code == 4 and load(tmp_path / "partial", "collect_summary.json")["failures"] == 1
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "search", X.Completed(0, "<html>surprise</html>", ""))
    assert run(["x", "collect", "--timeframe", "5m"], tmp_path / "all", tools, capsys)[0] == 3


def test_collect_falls_back_to_timelines_and_says_it_is_not_site_search(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TWITTER_AUTH_TOKEN", FAKE_AUTH)
    monkeypatch.setenv("TWITTER_CT0", FAKE_CT0)
    tools = X.FakeTools(installed=("twitter",)).on("twitter", "search", X.tw_err()).on(
        "twitter", "user-posts",
        X.tw_ok([X.tw_post(pid(1), "Polymarket BTC 5min markets recap", screen="Polymarket",
                           created_iso=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()),
                 X.tw_post(pid(2), "Election odds update", screen="Polymarket",
                           created_iso=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()),
                 X.tw_post(pid(3), "RT @x: 5min", screen="Polymarket", is_retweet=True)]))
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path, tools, capsys)
    assert code == 0, out.err
    assert "不是全站搜索" in out.out and tools.subs() == [("twitter", "search"), ("twitter", "user-posts")]
    summary = load(tmp_path, "collect_summary.json")
    assert summary["fallback_used"] is True and summary["mode"] == "timeline_fallback"
    assert summary["counts"]["fallback_not_matched"] == 1 and summary["counts"]["retweets_skipped"] == 1
    assert [e["post_id"] for e in load(tmp_path, "digest.json")["items"]] == [pid(1)]
    assert "不是全站搜索" in (day_dir(tmp_path) / "digest.md").read_text(encoding="utf-8")


def test_collect_reports_bad_patterns_as_configuration_errors(tmp_path, capsys):
    tools = X.FakeTools(installed=("opencli",))
    cfg = '[[x.collect.categories]]\nname = "坏的"\npattern = "(unclosed"\n'
    code, out = run(["x", "collect", "--timeframe", "5m"], tmp_path, tools, capsys, cfg=cfg)
    assert code == 2 and "正则" in out.err and tools.calls == []


def test_readme_has_a_cron_example_for_collect():
    readme = (TC.ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(r"^\d+ \d+ \* \* \* .*pm-info.* x collect .*>> .*2>&1", readme, re.M)
    assert "覆盖当天" in readme
