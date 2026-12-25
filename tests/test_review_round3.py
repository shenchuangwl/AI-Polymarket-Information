"""第三轮独立审查的回归测试，按主题排列。除了注明“钉住已有行为”的几处，每个测试在修复前都会失败。

全部离线：第三方工具是假的执行器，网络是 httpx.MockTransport；登录信息之类的值都是用乘法拼出来的假值。
opencli 的出错样例（X.oc_err）照 OpenCLI 1.8.6 源码里的真实形状现造：标准输出是空的，标准错误里是一段 YAML。
"""

import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace

import httpx
import pytest

import test_cli as TC
import test_github as TG
import test_notion as TN
import test_review_round2 as R2
import test_wallet_leads as TW
from fixtures import xcli as X
from pm_information import cli, evidence, wallets
from pm_information import store as store_mod
from pm_information.http import BadReply, NetworkError
from pm_information.log import redact, register_secret
from pm_information.notion.client import NotionClient
from pm_information.store import Store, write_atomic
from pm_information.x import cli_backend as cb
from pm_information.x import collect as xc

W2, W4 = TW.W2, TW.W4
PID, PID2, PID3 = R2.PID, R2.PID2, R2.PID3
HIT = R2.HIT
README = (TC.ROOT / "README.md").read_text(encoding="utf-8")


def opencli(*searches) -> X.FakeTools:
    return X.FakeTools(installed=("opencli",)).on("opencli", "search", *searches)


# ================================================================ 1 钱包线索：失败分类，遇到限流就停

class Asked:
    """模拟外部世界：每个请求记下“主机/路径”（查用户名时记名字），再交给 answer(第几个请求, 请求) 回答。"""

    def __init__(self, answer):
        self.answer = answer
        self.log: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.log.append(req.url.params.get("q") or f"{req.url.host}{req.url.path}")
        return self.answer(len(self.log), req)


def to_profile(n: int, req: httpx.Request) -> httpx.Response:
    return httpx.Response(301, headers={"Location": f"https://polymarket.com/profile/{W2}"})


def found_user(name: str) -> httpx.Response:
    return httpx.Response(200, json={"profiles": [{"name": name, "proxyWallet": W4}]})


def refuse_connection(n: int, req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def handles(n: int) -> list:
    return [TW.post("101", " ".join(f"https://polymarket.com/@user-{i:03d}" for i in range(n)))]


def export(tmp_path, capsys, world, *args, **kw):
    return R2.run(["wallets", "export", *(args or ["--resolve-profiles"])], tmp_path, capsys, transport=world, **kw)


def profile_statuses(tmp_path) -> dict[str, str]:
    return {r["handle"]: r["status"] for r in R2.read_csv(R2.wallet_file(tmp_path, "profile_links.csv"))}


def test_one_name_that_is_always_refused_does_not_make_every_later_run_exit_3(tmp_path, capsys):
    """1 个好的加 1 个固定 422：以前第二次起每次都报“接口不可用”，尽管接口正常、结果照常写出。"""
    TW.fill_store(tmp_path, [TW.post("101", "a https://polymarket.com/@good_one b https://polymarket.com/@_odd_name_")])
    world = Asked(lambda n, req: found_user("good_one") if req.url.params["q"] == "good_one" else httpx.Response(422))
    code, out = export(tmp_path, capsys, world)
    assert code == 0 and sorted(world.log) == ["_odd_name_", "good_one"] and "被拒绝 1 个" in out.out, out.err
    for _ in range(2):                                     # 同一目录再跑两次：没有新的可问，也不是“接口不可用”
        world.log.clear()
        code, out = export(tmp_path, capsys, world)
        assert code == 0 and world.log == [] and out.err == ""
    assert profile_statuses(tmp_path) == {"good_one": "resolved", "_odd_name_": "refused"}
    kept = R2.cache_of(tmp_path)["handles"]["_odd_name_"]
    assert kept["status"] == "refused" and kept["wallet"] == "" and kept["checked_at"] >= R2.days_ago(0.01)


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html><body>This link may be unsafe</body></html>"),           # 警告页：每次都没有跳转目标
    httpx.Response(302), httpx.Response(400), httpx.Response(451)])
def test_a_link_that_is_always_refused_is_remembered_for_a_while_and_does_not_fail_the_run(tmp_path, capsys, answer):
    TW.fill_store(tmp_path, [TW.post("101", "see https://t.co/warnpage2")])
    world = Asked(lambda n, req: answer)
    for expected in (1, 1, 1):                             # 第一次问一次，之后两次都用缓存
        code, out = export(tmp_path, capsys, world, "--expand-links")
        assert code == 0 and len(world.log) == expected and out.err == "", out.err
    entry = R2.cache_of(tmp_path)["links"]["https://t.co/warnpage2"]
    assert entry["status"] == "refused" and set(entry) == {"status", "checked_at"}
    entry["checked_at"] = R2.days_ago(8)                   # 过了 negative_cache_days（默认 7 天）：重新问
    R2.wallet_file(tmp_path, "link_cache.json").write_text(json.dumps({"links": {"https://t.co/warnpage2": entry}}),
                                                           encoding="utf-8")
    code, out = export(tmp_path, capsys, Asked(to_profile), "--expand-links")
    assert code == 0 and R2.leads_txt(tmp_path) == [W2]


@pytest.mark.parametrize("docs,flag,what", [(R2.many_links(5), "--expand-links", "短链接"), (handles(5), "--resolve-profiles", "用户名")])
def test_everything_being_refused_is_pointed_out(tmp_path, capsys, docs, flag, what):
    """对每一个都回拦截页，或者接口改了格式：按规则都记成 refused、退出码 0，但不能不声不响地几天不再问。"""
    TW.fill_store(tmp_path, docs)
    code, out = export(tmp_path, capsys, Asked(lambda n, req: httpx.Response(200, text="<html>blocked</html>")), flag)
    assert code == 0 and f"5 个{what}全部被拒绝" in out.err and "link_cache.json" in out.err
    code, out = export(tmp_path, capsys, Asked(lambda n, req: httpx.Response(200)), flag)
    assert code == 0 and out.err == ""                     # 第二次都用缓存，没有新问的：不重复提醒


def test_a_few_refusals_among_answers_are_not_pointed_out(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(5))
    world = Asked(lambda n, req: to_profile(n, req) if n == 3 else httpx.Response(200, text="<html>unsafe</html>"))
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 0 and "被拒绝 4 个" in out.out and out.err == ""


def test_cached_refusals_are_validated_like_the_other_negative_results(tmp_path):
    fresh, old, future = R2.days_ago(1), R2.days_ago(8), R2.days_ago(-3)
    path = tmp_path / "link_cache.json"
    path.write_text(json.dumps({
        "links": {"https://t.co/a": {"status": "refused", "checked_at": fresh},
                  "https://t.co/b": {"status": "refused", "checked_at": old},
                  "https://t.co/c": {"status": "refused", "checked_at": future}, "https://t.co/d": {"status": "refused"},
                  "https://t.co/e": {"status": "made_up", "checked_at": fresh}, "https://t.co/f": "https://example.org/",
                  "https://t.co/g": ["refused", fresh]},
        "handles": {"a": {"wallet": "", "status": "refused", "checked_at": fresh},
                    "b": {"wallet": "", "status": "refused", "checked_at": old},
                    "c": {"wallet": W2, "status": "refused", "checked_at": fresh}}}), encoding="utf-8")
    links, names = wallets.read_cache(path, 7)
    assert links == {"https://t.co/a": {"status": "refused", "checked_at": fresh}, "https://t.co/f": "https://example.org/"}
    assert list(names) == ["a"]


def test_a_rate_limit_stops_the_expansion_after_one_request(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(40))
    waits: list[float] = []
    world = Asked(lambda n, req: httpx.Response(429, headers={"Retry-After": "900"}))
    code, out = export(tmp_path, capsys, world, "--expand-links", sleep=waits.append)
    assert code == 3 and len(world.log) == 1               # 以前：每个链接 5 次请求，40 个链接 200 次
    assert max(waits, default=0) < 1                       # 没有替对方“等一等再问”
    assert "限流" in out.out and "限流" in out.err and "900 秒" in out.err and "Retry-After" in out.err
    for name in ("wallet_leads.csv", "wallet_leads.txt", "profile_links.csv", "link_cache.json"):
        assert R2.wallet_file(tmp_path, name).is_file()    # 结果文件和缓存照样先写出
    assert R2.cache_of(tmp_path)["links"] == {}


def test_a_rate_limit_after_some_successes_is_still_exit_3_and_keeps_them(tmp_path, capsys):
    """中途开始限流：以前退出码是 0，输出里也不提限流，剩下的一个个问到底。"""
    TW.fill_store(tmp_path, R2.many_links(40))
    world = Asked(lambda n, req: to_profile(n, req) if n <= 10 else httpx.Response(429))
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 3 and len(world.log) == 11 and "新展开 10 个" in out.out and "29 个" in out.out
    assert "限流" in out.err and len(R2.cache_of(tmp_path)["links"]) == 10 and R2.leads_txt(tmp_path) == [W2]
    later = Asked(to_profile)
    code, out = export(tmp_path, capsys, later, "--expand-links")
    assert code == 0 and len(later.log) == 30              # 重新执行：接着问剩下的


def test_a_rate_limit_stops_the_name_lookups_too(tmp_path, capsys):
    TW.fill_store(tmp_path, handles(10))
    world = Asked(lambda n, req: httpx.Response(429, headers={"Retry-After": "120"}))
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and len(world.log) == 1 and "限流" in out.err and "120 秒" in out.err
    world = Asked(lambda n, req: found_user(req.url.params["q"]) if n <= 2 else httpx.Response(429))
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and len(world.log) == 3 and len(R2.cache_of(tmp_path)["handles"]) == 2
    seen = list(profile_statuses(tmp_path).values())
    assert (seen.count("resolved"), seen.count("failed"), seen.count("handle_not_resolved")) == (2, 1, 7)   # 没问的如实写“没有查”



@pytest.mark.parametrize("answer", [lambda n, req: httpx.Response(403), lambda n, req: httpx.Response(503)])
@pytest.mark.parametrize("docs,flag", [(R2.many_links(40), "--expand-links"), (handles(10), "--resolve-profiles")])
def test_three_refusals_or_server_errors_in_a_row_stop_the_run(tmp_path, capsys, docs, flag, answer):
    TW.fill_store(tmp_path, docs)
    world = Asked(answer)
    code, out = export(tmp_path, capsys, world, flag)
    assert code == 3 and len(world.log) == 3 and "连续 3 次" in out.err and "HTTP" in out.err
    assert R2.wallet_file(tmp_path, "wallet_leads.csv").is_file()
    cache = R2.cache_of(tmp_path)
    assert cache["links"] == {} and cache["handles"] == {} and sorted(map(len, cache["failed"].values())) == [0, 3]


def test_an_unreachable_service_is_given_up_after_three_links(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(40))
    world = Asked(refuse_connection)
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 3 and len(set(world.log)) == 3 and "连续 3 次" in out.err


def test_stopping_on_the_very_last_item_does_not_mention_leftovers(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(3))
    code, out = export(tmp_path, capsys, Asked(lambda n, req: httpx.Response(503)), "--expand-links")
    assert code == 3 and "失败 3 个" in out.out and "没有问的" not in out.out


def test_a_success_in_between_restarts_the_count(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(12))
    world = Asked(lambda n, req: to_profile(n, req) if n % 3 == 0 else httpx.Response(503))
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 0 and len(world.log) == 12 and "失败 8 个" in out.out     # 两次失败、一次成功，循环：不停，也不算全部失败


def test_long_runs_report_progress_every_fifty(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(120) + [TW.post("102", handles(60)[0].plain_text())])
    world = Asked(lambda n, req: httpx.Response(503) if n in (50, 170) else                # 正好第 50 个失败：进度照样输出
                  to_profile(n, req) if req.url.host == "t.co" else found_user(req.url.params["q"]))
    code, out = export(tmp_path, capsys, world)
    assert code == 0
    assert [line.split("（")[0] for line in out.out.splitlines() if "已问" in line] == [
        "短链接：已问 50/120 个", "短链接：已问 100/120 个", "用户名：已问 50/60 个"]


# ---------------------------------------------------------------- 先问没问过的，上次没问成的排到最后；各个主机互不连累

KINDS = {"短链接": ("https://t.co/{}", "--expand-links"), "用户名": ("https://polymarket.com/@{}", "--resolve-profiles")}


def mention(tmp_path, doc: int, kind: str, *names: str) -> None:
    TW.fill_store(tmp_path, [TW.post(str(doc), " ".join(KINDS[kind][0].format(n) for n in names))])


def everyone_but(bad: dict):
    """名字在 bad 里的，固定给出那个状态码（None 是连不上）；别的都正常回答。bad 可以中途改。"""
    def answer(n, req):
        name = req.url.params.get("q") or req.url.path.strip("/")
        if name not in bad:
            return to_profile(n, req) if req.url.host == "t.co" else found_user(name)
        return refuse_connection(n, req) if bad[name] is None else httpx.Response(bad[name])
    return answer


def asked(world) -> list[str]:
    """这次依次问了谁（连不上的会在 HTTP 层重试，只算一次），并清空记录。"""
    names = list(dict.fromkeys(x.rsplit("/", 1)[-1] for x in world.log))
    world.log.clear()
    return names


THREE_BAD = ("good1", "bad1", "good2", "bad2", "good3", "bad3")


@pytest.mark.parametrize("status", [500, 403, None])
@pytest.mark.parametrize("kind", ["短链接", "用户名"])
def test_entries_that_always_fail_do_not_keep_new_ones_waiting(tmp_path, capsys, kind, status):
    """3 个条目对方固定不答：别的都进了缓存，它们就排到最前面，一上来就“连续 3 次”停掉；以前新加的从此问不到，每次都是退出码 3。"""
    mention(tmp_path, 101, kind, *THREE_BAD)
    world = Asked(everyone_but({"bad1": status, "bad2": status, "bad3": status}))
    code, out = export(tmp_path, capsys, world, KINDS[kind][1])
    assert code == 0 and asked(world) == list(THREE_BAD)
    for n in range(1, 5):
        mention(tmp_path, 101 + n, kind, f"new{n}")
        code, out = export(tmp_path, capsys, world, KINDS[kind][1])
        assert asked(world) == [f"new{n}", "bad1", "bad2", "bad3"]       # 新的先问；旧的排在后面，每次照样再试
        assert code == 0 and out.err == "" and "上次也没有问成" in out.out, out.err
        cache = R2.cache_of(tmp_path)
        assert f"https://t.co/new{n}" in cache["links"] or cache["handles"][f"new{n}"]["wallet"] == W4


def test_what_was_not_reached_goes_before_what_failed(tmp_path, capsys):
    """第一次刚开头就连续 3 个没问成而停下：下一次先问没轮到的，不是再撞一遍同样的 3 个。"""
    mention(tmp_path, 101, "用户名", "bad1", "bad2", "bad3", "good1", "good2")
    world = Asked(everyone_but({"bad1": 500, "bad2": 500, "bad3": 500}))
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and asked(world) == ["bad1", "bad2", "bad3"] and "连续 3 次" in out.err
    code, out = export(tmp_path, capsys, world)
    assert code == 0 and asked(world) == ["good1", "good2", "bad1", "bad2", "bad3"]


def test_failed_entries_take_turns(tmp_path, capsys):
    """一直失败的比 3 个多：每次问到第 3 个就停，下一次从没轮到的接着试。恢复正常的那个不会被几个固定失败的一直挡住。"""
    bad = {f"bad{i}": 503 for i in range(1, 6)}
    mention(tmp_path, 101, "短链接", "bad1", "good1", "bad2", "good2", "bad3", "good3", "bad4", "good4", "bad5")
    world = Asked(everyone_but(bad))
    assert export(tmp_path, capsys, world, "--expand-links")[0] == 0 and len(asked(world)) == 9
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 0 and asked(world) == ["bad1", "bad2", "bad3", "good1"]     # 只剩旧的，一个都没问到：再问一个答过的，知道不是主机的问题
    del bad["bad5"]
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 0 and asked(world) == ["bad4", "bad5", "bad1", "bad2", "bad3"]
    assert "https://t.co/bad5" in R2.cache_of(tmp_path)["links"]


def test_failures_have_their_own_column_in_the_cache_and_are_not_results(tmp_path, capsys):
    mention(tmp_path, 101, "短链接", "good1", "bad1")
    mention(tmp_path, 102, "用户名", "good-name", "Bad-Name")
    bad = {"bad1": 503, "Bad-Name": 503}
    world = Asked(everyone_but(bad))
    assert export(tmp_path, capsys, world)[0] == 0
    cache = R2.cache_of(tmp_path)
    assert cache["failed"] == {"links": ["https://t.co/bad1"], "handles": ["bad-name"]}
    assert list(cache["links"]) == ["https://t.co/good1"] and list(cache["handles"]) == ["good-name"]      # 不是查询结果：下次照样问
    bad.clear()
    asked(world)
    assert export(tmp_path, capsys, world)[0] == 0 and asked(world) == ["bad1", "Bad-Name"]
    assert R2.cache_of(tmp_path)["failed"] == {"links": [], "handles": []}      # 问到了就从这一栏拿掉


@pytest.mark.parametrize("column", [None, 5, "https://t.co/good2", [], ["https://t.co/good2"], {"links": "https://t.co/good2"},
                                    {"links": {"https://t.co/good2": "2026-12-25T00:00:00Z"}, "handles": 3}, {"links": None}])
def test_a_damaged_failure_column_is_treated_as_empty(tmp_path, capsys, column):
    mention(tmp_path, 101, "短链接", "good2", "good1")
    path = R2.wallet_file(tmp_path, "link_cache.json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"links": {}, "handles": {}, "failed": column}), encoding="utf-8")
    assert wallets.read_failed(path) == ([], [])
    world = Asked(everyone_but({}))
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 0 and asked(world) == ["good2", "good1"] and out.err == ""


def test_the_failure_column_is_checked_entry_by_entry(tmp_path):
    path = tmp_path / "link_cache.json"
    path.write_text(json.dumps({"failed": {
        "links": [1, None, ["https://t.co/x"], {"a": 1}, "https://evil.example/x", "http://t.co/abc", "https://t.co/a b", "https://t.co/ok2",
                  "https://t.co/ok1", "https://t.co/ok2"],
        "handles": [True, "", "with space", "UPPER", "x" * 81, "../../etc", "ok-name", "ok.name_2"]}}), encoding="utf-8")
    assert wallets.read_failed(path) == (["https://t.co/ok2", "https://t.co/ok1"], ["ok-name", "ok.name_2"])
    assert wallets.read_failed(tmp_path / "missing.json") == ([], [])


@pytest.mark.parametrize("status,links_asked", [(403, 3), (503, 3), (None, 3), (429, 1)])
def test_a_host_that_stops_answering_does_not_stop_the_other_one(tmp_path, capsys, status, links_asked):
    """t.co 问不成，只停 t.co：Polymarket 的用户搜索是另一个主机，名字照常查。429 不用等到第 3 次，这个主机立刻停。"""
    mention(tmp_path, 101, "短链接", "a1", "a2", "a3", "a4", "a5")
    mention(tmp_path, 102, "用户名", "alice", "bob-two")
    world = Asked(everyone_but(dict.fromkeys(("a1", "a2", "a3", "a4", "a5"), status)))
    code, out = export(tmp_path, capsys, world)
    assert asked(world) == ["a1", "a2", "a3"][:links_asked] + ["alice", "bob-two"]
    assert profile_statuses(tmp_path) == {"alice": "resolved", "bob-two": "resolved"}
    assert code == 3 and "展开短链接时" in out.err and "查用户名" not in out.err      # 新加的短链接没问成：仍然是接口不可用


def test_both_hosts_failing_are_both_reported(tmp_path, capsys):
    mention(tmp_path, 101, "短链接", "a1", "a2", "a3")
    mention(tmp_path, 102, "用户名", "alice", "bob-two")
    code, out = export(tmp_path, capsys, Asked(lambda n, req: httpx.Response(429 if req.url.host == "t.co" else 500)))
    assert code == 3 and "展开短链接时被限流了" in out.err and "用户名查询全部失败" in out.err


@pytest.mark.parametrize("new,bad,code,what", [
    ([], {}, 0, "没有新的，旧的全部失败，而以前答过的那个又答了"),
    ([], {"good1": 500, "good2": 500, "good3": 500}, 3, "没有新的，旧的全部失败，以前答过的也不答了"),
    (["n1"], {}, 0, "新的问到了，旧的照旧失败"),
    (["n1"], {"n1": 500}, 3, "新旧全部失败"),
    (["n1", "n2", "n3", "n4"], {"n2": 500, "n3": 500, "n4": 500}, 3, "做到一半对方开始不答：新的也没问成"),
    (["n1", "n2", "n3"], {"n3": 429}, 3, "被限流：前面成功过多少都是 3"),
    (["n1"], {"bad1": 429}, 3, "旧的那个被限流，也是 3"),
])
@pytest.mark.parametrize("kind", ["短链接", "用户名"])
def test_exit_code_tells_stubborn_entries_from_a_service_that_is_down(tmp_path, capsys, kind, new, bad, code, what):
    broken = {"bad1": 500, "bad2": 500, "bad3": 500}
    mention(tmp_path, 101, kind, *THREE_BAD)
    world = Asked(everyone_but(broken))
    assert export(tmp_path, capsys, world, KINDS[kind][1])[0] == 0
    broken.update(bad)
    if new:
        mention(tmp_path, 102, kind, *new)
    got, out = export(tmp_path, capsys, world, KINDS[kind][1])
    assert got == code, (what, out.err)
    assert (out.err == "") is (code == 0) and R2.wallet_file(tmp_path, "wallet_leads.csv").is_file()
    assert ("以前答过的" in out.err) is (code == 3 and "good1" in bad)


def test_stubborn_links_do_not_fail_a_run_whose_new_names_were_all_found(tmp_path, capsys):
    """旧的短链接固定 403，这次新加的是用户名：新条目都查到了，不是接口不可用。1.1.0 在这里也报 3。"""
    mention(tmp_path, 101, "短链接", *THREE_BAD)
    world = Asked(everyone_but({"bad1": 403, "bad2": 403, "bad3": 403}))
    assert export(tmp_path, capsys, world)[0] == 0
    for n in range(1, 4):
        mention(tmp_path, 101 + n, "用户名", f"newname{n}")
        asked(world)
        code, out = export(tmp_path, capsys, world)
        assert code == 0 and asked(world) == ["bad1", "bad2", "bad3", "good1", f"newname{n}"] and out.err == ""
    assert {k: v for k, v in profile_statuses(tmp_path).items() if k} == {f"newname{n}": "resolved" for n in range(1, 4)}


def test_max_links_is_spent_on_new_links_first(tmp_path, capsys):
    mention(tmp_path, 101, "短链接", *THREE_BAD)
    world = Asked(everyone_but({"bad1": 500, "bad2": 500, "bad3": 500}))
    export(tmp_path, capsys, world, "--expand-links")
    mention(tmp_path, 102, "短链接", "new1", "new2")
    asked(world)
    code, out = export(tmp_path, capsys, world, "--expand-links", "--max-links", "2")
    assert code == 0 and asked(world) == ["new1", "new2"] and "还有 3 个没有展开" in out.out


# ---------------------------------------------------------------- 一个主机整个不可用：另一个主机答过，不能替它说“没事”

OTHER = {"短链接": "用户名", "用户名": "短链接"}
DOING = {"短链接": "展开短链接时", "用户名": "查用户名时"}


def hosts(down: dict, stubborn: dict):
    """两个主机。down 里的整个不可用：对谁都给出那个状态码（None 是连不上）；此外 stubborn 里的条目固定不答。两个都可以中途改。"""
    def answer(n, req):
        kind = "短链接" if req.url.host == "t.co" else "用户名"
        if kind not in down:
            return everyone_but(stubborn)(n, req)
        return refuse_connection(n, req) if down[kind] is None else httpx.Response(down[kind])
    return answer


@pytest.mark.parametrize("status", [503, 403, None])
@pytest.mark.parametrize("kind", ["短链接", "用户名"])
def test_a_host_that_is_down_for_days_is_exit_3_on_each_of_them(tmp_path, capsys, kind, status):
    """一个主机连着几天对谁都不答，另一个主机每天都答了新条目。以前从每个条目都失败过一次的那天起，退出码就是 0，
    还说“多半是它们自己的问题，不算接口不可用”。"""
    down = {kind: status}
    world = Asked(hosts(down, {}))
    mention(tmp_path, 101, kind, "old1", "old2", "old3", "old4")
    for day in range(1, 6):
        mention(tmp_path, 101 + day, OTHER[kind], f"fresh{day}")
        code, out = export(tmp_path, capsys, world)
        assert code == 3, (day, out.out)
        assert DOING[kind] in out.err and DOING[OTHER[kind]] not in out.err and "不算接口不可用" not in out.out + out.err
        assert len(asked(world)) == 4                      # 坏的那个主机问 3 个就停；另一个照常
        assert ("分不清" in out.err) is (day > 2)           # 第 3 天起问的都是问过的：说明分不清，不断定是谁的问题
    assert R2.cache_of(tmp_path)["own_fault"] == {"links": [], "handles": []}
    down.clear()
    code, out = export(tmp_path, capsys, world)
    assert code == 0 and out.err == "" and sorted(asked(world)) == ["old1", "old2", "old3", "old4"]
    assert R2.cache_of(tmp_path)["failed"] == {"links": [], "handles": []}


@pytest.mark.parametrize("kind", ["短链接", "用户名"])
def test_an_outage_that_starts_halfway_does_not_make_its_first_victims_stubborn(tmp_path, capsys, kind):
    """第一天问到一半，对方开始不答。最后那 3 个没问成时，这个主机也“答过别的条目”，可那次正是靠它们才判断主机停了的：
    第二天它们又没问成，不能反过来说是它们自己的问题。"""
    down, stubborn = {}, {"b1": 503, "b2": 503, "b3": 503}
    world = Asked(hosts(down, stubborn))
    mention(tmp_path, 101, kind, "a1", "a2", "b1", "b2", "b3")
    assert export(tmp_path, capsys, world)[0] == 3 and asked(world) == ["a1", "a2", "b1", "b2", "b3"]
    down[kind] = 503
    for day in (2, 3, 4):
        mention(tmp_path, 100 + day, OTHER[kind], f"fresh{day}")
        code, out = export(tmp_path, capsys, world)
        assert code == 3 and len(asked(world)) == 5, (day, out.out)            # 3 个旧的、拿来对照的 a1，和另一个主机的那个
    assert R2.cache_of(tmp_path)["own_fault"] == {"links": [], "handles": []}
    down.clear()                                           # 主机好了，它们却还是没问成：这才看得出是它们自己的问题
    mention(tmp_path, 105, kind, "a3")
    code, out = export(tmp_path, capsys, world)
    assert code == 0 and asked(world) == ["a3", "b1", "b2", "b3"] and "不算接口不可用" in out.out
    mention(tmp_path, 106, OTHER[kind], "fresh6")
    assert export(tmp_path, capsys, world)[0] == 0         # 看出来以后，它们不再影响退出码


def test_an_entry_that_was_not_asked_again_is_not_called_stubborn(tmp_path, capsys):
    """第一天 t.co 整个不可用；第二天好了，但 --max-links 只够问新加的那个；第三天又不可用。旧的 3 个从来没有在它好的时候失败过。"""
    down = {"短链接": 503}
    world = Asked(hosts(down, {}))
    mention(tmp_path, 101, "短链接", "s1", "s2", "s3")
    assert export(tmp_path, capsys, world)[0] == 3 and asked(world) == ["s1", "s2", "s3"]
    down.clear()
    mention(tmp_path, 102, "短链接", "fresh")
    assert export(tmp_path, capsys, world, "--resolve-profiles", "--max-links", "1")[0] == 0 and asked(world) == ["fresh"]
    down["短链接"] = 503
    mention(tmp_path, 103, "用户名", "someone")
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and asked(world) == ["s1", "s2", "s3", "fresh", "someone"], out.out


def test_a_rate_limit_says_nothing_about_the_entry_it_hit(tmp_path, capsys):
    """429 说的是主机，不是这个条目：挨了 429 的那一个，不因为前面答过别的就算“自己的问题”。"""
    down, stubborn = {}, {"s1": 503}
    world = Asked(hosts(down, stubborn))
    mention(tmp_path, 101, "短链接", "s1")
    assert export(tmp_path, capsys, world)[0] == 3
    stubborn["s1"] = 429
    mention(tmp_path, 102, "短链接", "fresh")
    asked(world)
    assert export(tmp_path, capsys, world)[0] == 3 and asked(world) == ["fresh", "s1"]
    down["短链接"] = 503
    mention(tmp_path, 103, "用户名", "someone")
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and "短链接一个也没有展开" in out.err, out.out


@pytest.mark.parametrize("status", [500, 403, None])
@pytest.mark.parametrize("kind", ["短链接", "用户名"])
def test_when_only_a_stubborn_entry_is_left_an_answered_one_tells_whether_the_host_is_up(tmp_path, capsys, kind, status):
    """真实数据里有一个用户名，用户搜索每次都回 500。别的都进了缓存之后，每次执行只剩它可问，于是每次都报接口不可用。
    现在这个主机一个回答都没给时，再拿一个以前答过的问一次：它答了，就是那一个自己的问题；它也不答，才是主机不可用。"""
    down, stubborn = {}, {"odd1": status}
    world = Asked(hosts(down, stubborn))
    mention(tmp_path, 101, kind, "good1", "odd1")
    assert export(tmp_path, capsys, world)[0] == 0 and asked(world) == ["good1", "odd1"]
    for _ in range(3):
        code, out = export(tmp_path, capsys, world)
        assert code == 0 and asked(world) == ["odd1", "good1"] and out.err == "" and "不算接口不可用" in out.out, out.err
    down[kind] = status or 503                             # 主机真的坏了：照样是 3，并且说清楚
    mention(tmp_path, 102, OTHER[kind], "fresh1")
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and "以前答过的" in out.err and "不算接口不可用" not in out.out and sorted(asked(world)) == ["fresh1", "good1", "odd1"]
    down.clear()
    assert export(tmp_path, capsys, world)[0] == 0


def test_the_extra_question_is_only_asked_when_it_can_tell_something(tmp_path, capsys):
    """有别的回答、被限流、或者没有以前答过的可问，都不多问。"""
    bad = {"odd1": 500}
    world = Asked(everyone_but(bad))
    mention(tmp_path, 101, "用户名", "odd1")
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and world.log == ["odd1"]             # 还没有哪个答过
    mention(tmp_path, 102, "用户名", "good1")
    world.log.clear()
    assert export(tmp_path, capsys, world)[0] == 0 and world.log == ["good1", "odd1"]
    bad["odd1"] = 429
    world.log.clear()
    assert export(tmp_path, capsys, world)[0] == 3 and world.log == ["odd1"]
    before = R2.cache_of(tmp_path)["handles"]
    bad["odd1"] = 500
    world.log.clear()
    assert export(tmp_path, capsys, world)[0] == 0 and world.log == ["odd1", "good1"]
    assert R2.cache_of(tmp_path)["handles"] == before      # 对照用的那一次不改动缓存里的结果


def old_cache(version: str) -> dict:
    """1.1.0、ccb4cda、3ebba20 写出来的缓存。后两个依次多了 refused 和 failed；都没有 own_fault。"""
    stamp = R2.days_ago(1)
    cache = {"links": {"https://t.co/done": f"https://polymarket.com/profile/{W2}", "https://t.co/gone": ""},
             "handles": {"known": {"wallet": W4, "status": "resolved", "checked_at": stamp},
                         "nobody": {"wallet": "", "status": "not_found", "checked_at": stamp}}}
    if version != "1.1.0":
        cache["links"]["https://t.co/warn"] = {"status": "refused", "checked_at": stamp}
        cache["handles"]["_odd_"] = {"wallet": "", "status": "refused", "checked_at": stamp}
    if version == "3ebba20":
        cache["failed"] = {"links": ["https://t.co/bad1", "https://t.co/bad2", "https://t.co/bad3"], "handles": ["bad-name"]}
    return cache


def write_cache(tmp_path, cache: dict) -> None:
    path = R2.wallet_file(tmp_path, "link_cache.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache), encoding="utf-8")


@pytest.mark.parametrize("version", ["1.1.0", "ccb4cda", "3ebba20"])
def test_caches_written_by_earlier_versions_are_still_used(tmp_path, capsys, version):
    before = old_cache(version)
    write_cache(tmp_path, before)
    known = [("短链接", k.rsplit("/", 1)[-1]) for k in before["links"]] + [("用户名", k) for k in before["handles"]]
    for i, (kind, name) in enumerate(known):
        mention(tmp_path, 101 + i, kind, name)
    world = Asked(hosts({}, {}))
    code, out = export(tmp_path, capsys, world)
    assert code == 0 and world.log == [] and out.err == ""                 # 问过的都不再问
    assert R2.leads_txt(tmp_path) == sorted([W2, W4])
    after = R2.cache_of(tmp_path)
    assert (after["links"], after["handles"]) == (before["links"], before["handles"])
    assert after["failed"] == before.get("failed", {"links": [], "handles": []}) and after["own_fault"] == {"links": [], "handles": []}


def test_failures_from_an_earlier_cache_are_sorted_out_at_once(tmp_path, capsys):
    """旧缓存只写着“上次没问成”，看不出当时主机好不好。拿缓存里答过的那个再问一次就知道：主机不可用是 3，主机是好的就是它们自己的问题。"""
    write_cache(tmp_path, old_cache("3ebba20"))
    bad = ["https://t.co/bad1", "https://t.co/bad2", "https://t.co/bad3"]
    down = {"短链接": 503}
    world = Asked(hosts(down, {"bad1": 403, "bad2": 403, "bad3": 403}))
    mention(tmp_path, 101, "短链接", "bad1", "bad2", "bad3")
    mention(tmp_path, 102, "用户名", "name1")
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and "以前答过的" in out.err and R2.cache_of(tmp_path)["own_fault"]["links"] == []
    down.clear()
    mention(tmp_path, 103, "用户名", "name2")
    code, out = export(tmp_path, capsys, world)
    assert code == 0 and out.err == "" and "不算接口不可用" in out.out
    assert sorted(R2.cache_of(tmp_path)["own_fault"]["links"]) == bad == sorted(R2.cache_of(tmp_path)["failed"]["links"])


@pytest.mark.parametrize("column,code", [
    ({"links": ["https://t.co/bad1"], "handles": []}, 0),  # 对照：写得对的，另一个主机答过就不影响退出码
    (None, 3), (5, 3), (["https://t.co/bad1"], 3), ({"links": "https://t.co/bad1"}, 3), ({"links": {"https://t.co/bad1": 1}}, 3),
    ({"links": [1, None, ["https://t.co/bad1"], "http://t.co/bad1", "https://t.co/bad1 "]}, 3), ({"handles": ["https://t.co/bad1"]}, 3)])
def test_a_damaged_own_fault_column_excuses_nobody(tmp_path, capsys, column, code):
    write_cache(tmp_path, {"links": {}, "handles": {}, "failed": {"links": ["https://t.co/bad1"], "handles": []}, "own_fault": column})
    mention(tmp_path, 101, "短链接", "bad1")
    mention(tmp_path, 102, "用户名", "someone")
    got, out = export(tmp_path, capsys, Asked(hosts({"短链接": 503}, {})))
    assert got == code, out.err


def test_own_fault_without_an_entry_in_the_failed_column_means_nothing(tmp_path, capsys):
    """手改过的缓存：own_fault 里有、failed 里没有。它就是一个没问过的条目，没问成照样算。"""
    write_cache(tmp_path, {"links": {}, "handles": {}, "failed": {"links": [], "handles": []},
                           "own_fault": {"links": ["https://t.co/s1"], "handles": []}})
    mention(tmp_path, 101, "短链接", "s1")
    world = Asked(hosts({"短链接": 503}, {}))
    for n in range(3):
        mention(tmp_path, 102 + n, "用户名", f"someone{n}")
        assert export(tmp_path, capsys, world)[0] == 3, n
    assert R2.cache_of(tmp_path)["own_fault"]["links"] == []


def test_readme_says_that_the_other_host_does_not_excuse_a_host_that_is_down():
    part = README.split("### 8. 策略路线归类与钱包清单")[1].split("### 9.")[0]
    for phrase in ("`own_fault`", "同一个主机答过别的条目", "一个回答都没给", "连着几天"):
        assert phrase in part, phrase


# ---------------------------------------------------------------- 跳转到一个不是地址的东西：是这一条的问题，不是连不上

BAD_TARGETS = {
    "端口不全": "http://[::1", "端口不是数字": "https://example.com:port/", "控制字符": "http://exam\x7fple.com/",
    "太长": "https://example.com/" + "a" * 70000, "不是 IP": "https://[not-an-ip]/",              # 以前当成“连不上”，重试 4 次
    "坏的国际化域名": "https://xn--/", "邮件地址": "mailto:someone@example.org", "脚本": "javascript:alert(1)", "缺斜杠": "https:foo",
    "半个括号": ":x://[", "右半个括号": "http://]"}           # 从“坏的国际化域名”起：以前整条命令崩掉


@pytest.mark.parametrize("target", BAD_TARGETS.values(), ids=BAD_TARGETS)
def test_a_redirect_to_something_that_is_not_an_address_is_a_refusal_of_that_link(tmp_path, capsys, target):
    """httpx 不跟随跳转时也会解析目标。解析不了的，以前前 5 种每次执行都发 5 个请求、等约 15 秒；其余几种更糟：退出码 1，
    后面的链接一个也问不到，线索文件不写，而且每次执行都停在同一条上。"""
    mention(tmp_path, 101, "短链接", "weird1", "good1")
    world = Asked(lambda n, req: httpx.Response(301, headers={"Location": target}) if req.url.path == "/weird1" else to_profile(n, req))
    waits: list[float] = []
    code, out = export(tmp_path, capsys, world, "--expand-links", sleep=waits.append)
    assert code == 0 and out.err == "" and world.log == ["t.co/weird1", "t.co/good1"] and max(waits, default=0) < 1, out.err
    assert "被拒绝 1 个" in out.out and "失败 0 个" in out.out and R2.leads_txt(tmp_path) == [W2]
    cache = R2.cache_of(tmp_path)
    assert cache["links"]["https://t.co/weird1"]["status"] == "refused" and cache["failed"]["links"] == []
    world.log.clear()
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 0 and world.log == []                   # 7 天内不再问


def garbled(status: int = 200, **headers) -> httpx.Response:
    """说自己是 gzip 压缩的，内容却不是。"""
    return httpx.Response(status, headers={"Content-Encoding": "gzip", **headers}, stream=httpx.ByteStream(b"this is not gzip"))


@pytest.mark.parametrize("kind,answer", [
    ("短链接", lambda req: garbled()), ("短链接", lambda req: garbled(301, Location="https://polymarket.com/@someone")),
    ("用户名", lambda req: garbled()), ("用户名", lambda req: httpx.Response(302, headers={"Location": str(req.url)})),      # 一直跳回自己
])
def test_an_answer_that_cannot_be_read_is_a_refusal_of_that_entry(tmp_path, capsys, kind, answer):
    """压缩的内容解不开、一直在跳转：对方回了话，只是没法用。以前整条命令以退出码 1 中止，什么文件也不写，
    后面的条目问不到，而且每次执行都停在同一条上。"""
    mention(tmp_path, 101, kind, "weird1", "good1")
    good = everyone_but({})
    world = Asked(lambda n, req: answer(req) if "weird1" in str(req.url) else good(n, req))
    waits: list[float] = []
    code, out = export(tmp_path, capsys, world, sleep=waits.append)
    assert code == 0 and out.err == "" and max(waits, default=0) < 1, out.err
    assert "good1" in world.log[-1] and "被拒绝 1 个" in out.out and len(R2.leads_txt(tmp_path)) == 1
    cache = R2.cache_of(tmp_path)
    hit = cache["links"]["https://t.co/weird1"] if kind == "短链接" else cache["handles"]["weird1"]
    assert hit["status"] == "refused" and cache["failed"] == {"links": [], "handles": []}
    world.log.clear()
    assert export(tmp_path, capsys, world)[0] == 0 and world.log == []


def test_a_garbled_or_endless_answer_is_our_own_kind_of_error(make_http, clock):
    """别的命令也一样：按 NetworkError 处理（退出码 3，或者只算这一条失败），不重试，也不说成“无法连接”。"""
    for answer, why in ((lambda n, req: garbled(), "内容解不开"),
                        (lambda n, req: httpx.Response(302, headers={"Location": str(req.url)}), "一直在跳转")):
        world = Asked(answer)
        with pytest.raises(BadReply) as e:
            make_http(world).get("https://example.org/a")
        assert why in str(e.value) and "无法连接" not in str(e.value) and clock.sleeps == []
        assert len(world.log) == (1 if why == "内容解不开" else 21)      # 跟随跳转最多 20 次，之后不再从头来一遍


@pytest.mark.parametrize("follow", [None, False])
@pytest.mark.parametrize("target", ["https://example.com:port/", "mailto:someone@example.org", "https://xn--/", ":x://["])
def test_a_bad_redirect_is_not_retried_and_not_called_unreachable(make_http, clock, follow, target):
    seen: list[str] = []

    def world(req):
        seen.append(str(req.url))
        return httpx.Response(302, headers={"Location": target})
    with pytest.raises(BadReply) as e:
        make_http(world).get("https://example.org/a", follow_redirects=follow)
    assert isinstance(e.value, NetworkError) and len(seen) == 1 and clock.sleeps == []      # 别的命令照旧按 NetworkError 处理
    assert "无法连接" not in str(e.value) and target not in str(e.value)


def test_our_own_bad_address_and_a_dropped_connection_are_not_called_bad_redirects(make_http):
    """钉住已有行为：要访问的地址自己写错了（例如配置里的端口），或者连接断了，不能说成对方的跳转有问题。"""
    with pytest.raises(httpx.InvalidURL):
        make_http(to_profile).get("https://example.org:port/")
    seen: list[int] = []

    def dropped(req):
        seen.append(1)
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
    with pytest.raises(NetworkError) as e:
        make_http(dropped).get("https://example.org/")
    assert type(e.value) is NetworkError and len(seen) == 5          # 连接问题照旧重试


def test_a_user_search_that_redirects_to_nowhere_refuses_that_name(make_http):
    http = make_http(lambda req: httpx.Response(302, headers={"Location": "https://example.com:port/"}))
    assert wallets.resolve_handle(http, TW.SEARCH, "Sample-Trader") == (None, "refused")


def test_readme_describes_the_queue():
    part = README.split("### 8. 策略路线归类与钱包清单")[1].split("### 9.")[0]
    for phrase in ("先问没问过的", "排到最后", "`failed`", "只停这个主机", "不论前面成功过多少", "上次就没问成的"):
        assert phrase in part, phrase


@pytest.mark.parametrize("value,expected", [
    ("900", "900 秒"), (" 30 ", "30 秒"), ("2.5", "2.5 秒"), ("Fri, 25 Dec 2026 12:00:00 GMT", "2026-12-25T12:00:00Z"),
    ("", "没有说"), ("soon", "没有说"), ("<script>alert(1)</script>", "没有说"), ("nan", "没有说")])
def test_retry_after_is_reported_in_our_own_words(value, expected):
    text = wallets.retry_after_note(value)
    assert expected in text and "script" not in text and "soon" not in text


# ================================================================ 2 采集清单要写明残缺；中断提示按命令分别给

def collect(tmp_path, capsys, tools, **kw):
    return R2.run(["x", "collect", "--query", "a", "--query", "b", "--query", "c"], tmp_path, capsys, tools, **kw)


def head_of(tmp_path, name: str = "digest.md") -> str:
    return (R2.day_dir(tmp_path) / name).read_text(encoding="utf-8").split("| # |")[0]


def three_posts() -> X.FakeTools:
    return opencli(X.out([R2.recent(PID)]), X.out([R2.recent(PID2, author="b_user")]), X.out([R2.recent(PID3, author="c_user")]))


@pytest.mark.parametrize("how,code,word", [("限流", 3, "限流"), ("中断", 1, "已中断"), ("意外", 1, "RuntimeError")])
def test_an_aborted_collection_says_so_in_the_digest_itself(tmp_path, capsys, how, code, word):
    """以前只有 collect_summary.json 里写了原因：清单本身看不出只跑了一个检索词。"""
    second = {"限流": X.oc_http(429), "中断": KeyboardInterrupt(), "意外": RuntimeError("bad [link](http://evil.example) <b>|")}
    got, out = collect(tmp_path, capsys, opencli(X.out([R2.recent(PID)]), second[how]))
    assert got == code
    digest, summary = R2.load(tmp_path, "digest.json"), R2.load(tmp_path, "collect_summary.json")
    assert word in digest["aborted"] and digest["aborted"] == summary["aborted"]
    assert summary["digest_files"] == ["digest.json", "digest.md"]
    line = next(x for x in head_of(tmp_path).splitlines() if "中止" in x)
    assert "这次采集中止（" in line and "清单不完整" in line and word in line
    if how == "意外":                                       # 原因里的第三方文字要转义，不能渲染成链接或 HTML
        assert "\\[link\\]" in line and "\\<b\\>\\|" in line and "[link](" not in line


def test_an_error_without_a_message_still_counts_as_aborted(tmp_path, capsys):
    """原因是空字符串的话，残缺的清单会被当成做完了的。"""
    code, out = collect(tmp_path, capsys, opencli(X.out([R2.recent(PID)]), cb.BackendUnavailable("")))
    assert code == 3 and R2.load(tmp_path, "digest.json")["aborted"] == "BackendUnavailable" and "中止" in head_of(tmp_path)


def test_a_complete_collection_carries_no_such_mark(tmp_path, capsys):
    code, out = collect(tmp_path, capsys, three_posts())
    assert code == 0 and R2.load(tmp_path, "digest.json")["aborted"] == "" and "中止" not in head_of(tmp_path)
    assert R2.load(tmp_path, "collect_summary.json")["digest_files"] == ["digest.json", "digest.md"]


def test_an_aborted_rerun_leaves_the_complete_digest_of_the_day_alone(tmp_path, capsys):
    """早上跑完 3 条，当天再跑一次、第 2 个检索词被限流：以前完整的清单被 1 条的残缺清单盖掉。"""
    assert collect(tmp_path, capsys, three_posts())[0] == 0
    day = R2.day_dir(tmp_path)
    before = {n: (day / n).read_bytes() for n in ("digest.json", "digest.md")}
    code, out = collect(tmp_path, capsys, opencli(X.out([R2.recent(PID)]), X.oc_http(429)))
    assert code == 3 and {n: (day / n).read_bytes() for n in before} == before
    aborted = R2.load(tmp_path, "digest.aborted.json")
    assert [e["post_id"] for e in aborted["items"]] == [PID] and "限流" in aborted["aborted"]
    assert "清单不完整" in head_of(tmp_path, "digest.aborted.md")
    assert R2.load(tmp_path, "collect_summary.json")["digest_files"] == ["digest.aborted.json", "digest.aborted.md"]
    assert "digest.aborted.md" in out.err and "没有动" in out.err
    code, out = collect(tmp_path, capsys, opencli(X.out([R2.recent(PID)])))       # 之后又完整跑了一次：照旧覆盖正常的文件名
    assert code == 0 and len(R2.load(tmp_path, "digest.json")["items"]) == 1
    assert R2.load(tmp_path, "collect_summary.json")["digest_files"] == ["digest.json", "digest.md"]


@pytest.mark.parametrize("existing", ["aborted", "broken"])
def test_an_aborted_run_only_steps_aside_for_a_complete_digest(tmp_path, capsys, existing):
    """钉住已有行为：当天那份本来就是残缺的（或者读不了），照旧写正常的文件名。"""
    day = R2.day_dir(tmp_path)
    if existing == "aborted":
        assert collect(tmp_path, capsys, opencli(X.out([R2.recent(PID2)]), X.oc_http(429)))[0] == 3
    else:
        day.mkdir(parents=True)
        (day / "digest.json").write_text("{not json", encoding="utf-8")
    assert collect(tmp_path, capsys, opencli(X.out([R2.recent(PID)]), X.oc_http(429)))[0] == 3
    assert [e["post_id"] for e in R2.load(tmp_path, "digest.json")["items"]] == [PID]
    assert not (day / "digest.aborted.json").exists()


@pytest.mark.parametrize("second,code", [(X.oc_http(429), 3), (KeyboardInterrupt(), 1),
                                         (X.Completed(0, "<html>changed</html>", ""), 4)])
def test_an_incomplete_search_says_so_on_stderr(tmp_path, capsys, second, code):
    """结果表里没有放标记的位置：至少在标准错误里说明。"""
    tools = opencli(X.out([X.oc_post(PID, HIT)]), second, X.out([]))
    got, out = R2.run(["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "b", "--query", "c"],
                      tmp_path, capsys, tools)
    assert got == code and "结果不完整" in out.err and "结果不完整" not in out.out


@pytest.mark.parametrize("answers,line", [
    ([X.oc_not_logged_in()], "出错前已完成 0/3 次检索"), ([X.out([]), X.oc_not_logged_in()], "出错前已完成 1/3 次检索"),
    ([X.out([]), X.Completed(0, "<html>changed</html>", ""), X.oc_http(429)], "出错前已完成 2/3 次检索，其中 1 次没有成"),
    ([X.out([]), KeyboardInterrupt()], "中断前已完成 1/3 次检索"),
    ([X.out([X.oc_post(PID, HIT)]), X.oc_not_logged_in()], "出错前已完成 1/3 次检索"),
])
def test_a_search_that_stops_says_how_far_it_got(tmp_path, capsys, answers, line):
    """不论取回几条都说：0 条也是工具给出的回答，和一次都没做成不一样。"""
    code, out = R2.run(["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "b", "--query", "c"],
                       tmp_path, capsys, opencli(*answers))
    assert code != 0 and line in out.err.splitlines() and "次检索" not in out.out.replace("将发起 3 次检索", ""), out.err
    assert (tmp_path / "out").exists() is ("已取回 1 条" in out.err)       # 一条都没取回，就什么也不写


def test_the_paid_search_says_so_too(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "FAKE_X_TOKEN_abc123XYZ")
    post = {"id": "1900000000000000009", "author_id": "7", "text": "first hit", "created_at": "2026-12-01T00:00:00Z"}

    def api(req):
        return httpx.Response(503) if req.url.params["query"] == "second" else httpx.Response(200, json={"data": [post]})
    code, out = R2.run(["x", "search", "--query", "first", "--query", "second"], tmp_path, capsys, transport=api)
    assert code == 3 and "已取回 1 条" in out.err and "结果不完整" in out.err


INTERRUPT = "已中断"


def interrupted_note(out) -> str:
    return out.err.strip().splitlines()[-1]


def test_interrupt_notes_tell_the_truth_for_commands_that_start_over(tmp_path, capsys):
    """x collect、x search 重新执行是从头开始；什么都没写出来时不说“已保留”。"""
    for i, args in enumerate((["x", "collect"], ["x", "search", "--source", "cli"])):
        run_args = [*args, "--query", "polymarket btc 5min", "--query", "b"]
        code, out = R2.run(run_args, tmp_path / f"some{i}", capsys, opencli(X.out([R2.recent(PID, HIT)]), KeyboardInterrupt()))
        note = interrupted_note(out)
        assert code == 1 and INTERRUPT in note and "从头开始" in note and "接着做" not in out.err and "保留" in note, args
        code, out = R2.run(run_args, tmp_path / f"none{i}", capsys, opencli(X.out([]), KeyboardInterrupt()))
        note = interrupted_note(out)
        assert code == 1 and "没有写出任何文件" in note and "从头开始" in note and "保留" not in out.err, args
        assert not (tmp_path / f"none{i}" / "out").exists()


def test_interrupt_notes_for_commands_that_resume(tmp_path, capsys):
    """钉住已有行为：钱包线索有缓存，重新执行确实会接着做。"""
    TW.fill_store(tmp_path, R2.many_links(5))

    def stop_at_third(n, req):
        if n == 3:
            raise KeyboardInterrupt
        return to_profile(n, req)
    code, out = export(tmp_path, capsys, Asked(stop_at_third), "--expand-links")
    note = interrupted_note(out)
    assert code == 1 and INTERRUPT in note and "保留" in note and "接着做" in note and "从头开始" not in note


def github_collect(tmp_path, capsys, *args, stop_on: str, names=("new/name", "b/two")):
    """按顺序采集 names 里的仓库，读到 stop_on 时模拟 Ctrl-C。"""
    server = TG.FakeGitHub()

    def handler(req):
        if req.url.path == stop_on:
            raise KeyboardInterrupt
        return server(req)
    folder = tmp_path / "out" / "github"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "candidates.json").write_text(json.dumps({"timeframe": "5m", "candidates": [
        {"full_name": n, "category": "strategy", "sources": ["search"]} for n in names]}), encoding="utf-8")
    return R2.run(["github", "collect", *args], tmp_path, capsys, transport=handler, cfg="[github]\nworkers = 1\n")


def test_github_collect_resumes_unless_everything_is_being_refreshed(tmp_path, capsys):
    code, out = github_collect(tmp_path, capsys, stop_on="/repos/b/two")
    assert code == 1 and "保留" in interrupted_note(out) and "接着做" in interrupted_note(out)
    code, out = github_collect(tmp_path, capsys, "--refresh", stop_on="/repos/b/two")
    assert code == 1 and "从头开始" in interrupted_note(out)      # 带着 --refresh 重新执行，就是全部重新采集
    code, out = github_collect(tmp_path / "none", capsys, stop_on="/repos/new/name", names=("new/name",))
    assert code == 1 and "没有写出任何文件" in interrupted_note(out) and "保留" not in interrupted_note(out)


# ================================================================ 3 SIGTERM 与 Ctrl-C 同样收尾

CHILD = '''
"""子进程里跑真实的命令行：第三方工具和网络是假的，信号是真的。参数：临时目录、标记文件、命令。"""
import os, sys, time
from pathlib import Path
import httpx
import test_review_round2 as R2
import test_wallet_leads as TW
from fixtures import xcli as X
from pm_information import cli
from pm_information.x import cli_backend as cb
work, flag, command = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
seen = {"n": 0}

def world(req):
    seen["n"] += 1
    if seen["n"] == 4:                                     # 第 4 个请求迟迟没有回应
        Path(flag).write_text("0")
        time.sleep(60)
    return httpx.Response(301, headers={"Location": "https://polymarket.com/profile/" + TW.W2})

def tool(argv, env, timeout):
    seen["n"] += 1
    if seen["n"] == 1:
        return X.out([R2.recent(R2.PID, R2.HIT)])
    # 第 2 次调用：真的启动一个一直不返回的子进程（Python 自己，不是第三方工具）
    code = f"import os, time; open({flag + '.tmp'!r}, 'w').write(str(os.getpid())); os.rename({flag + '.tmp'!r}, {flag!r}); time.sleep(60)"
    return cb.default_runner([sys.executable, "-c", code], env, 60)

args = {"collect": ["x", "collect", "--query", "polymarket btc 5min", "--query", "b"],
        "search": ["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "b"],
        "wallets": ["wallets", "export", "--expand-links"]}[command]
if command == "wallets":
    TW.fill_store(work, R2.many_links(9))
sys.exit(cli.main(["--out-dir", str(work / "out"), *args], transport=httpx.MockTransport(world), sleep=lambda s: None,
                  runner=tool, which=lambda name: "/fake/" + name if name == "opencli" else None))
'''


def start(args: list[str], folder) -> subprocess.Popen:
    """启动一个真实的 Python 子进程：能导入源码和测试目录里的模块，不读真实的 .env 和登录信息。"""
    paths = [str(TC.ROOT / "src"), str(TC.ROOT / "tests"), os.environ.get("PYTHONPATH", "")]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, paths)),
           "PM_INFO_NO_DOTENV": "1", "PM_INFO_NO_AGENT_REACH": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.Popen([sys.executable, "-B", *args], cwd=folder, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8")


def terminate_while_busy(tmp_path, command: str) -> tuple[int, str, int]:
    """启动真实的子进程，等它卡在第三方工具或网络上，发 SIGTERM。返回（退出码，标准错误，它启动的工具进程号）。"""
    script, flag = tmp_path / "child.py", tmp_path / "busy"
    script.write_text(CHILD, encoding="utf-8")
    child = start([str(script), str(tmp_path), str(flag), command], tmp_path)
    try:
        deadline = time.monotonic() + 30
        while not flag.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert flag.exists(), child.communicate(timeout=5)
        child.send_signal(signal.SIGTERM)
        _, err = child.communicate(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    return child.returncode, err, int(flag.read_text())


@pytest.mark.parametrize("command", ["collect", "search", "wallets"])
def test_sigterm_writes_what_was_fetched_and_ends_the_tool_it_started(tmp_path, command):
    """cron 外面套 timeout、关机、kill 默认发的都是 SIGTERM：以前进程直接消失，一个文件也不写。"""
    code, err, tool_pid = terminate_while_busy(tmp_path, command)
    assert code == 1 and "收到结束信号" in err and "Traceback" not in err, err
    if command == "wallets":
        assert "接着做" in err
        assert sorted(R2.cache_of(tmp_path)["links"]) == [f"https://t.co/link{i:03d}" for i in range(3)]
        return
    assert "从头开始" in err and "已取回 1 条" in err
    if command == "collect":
        assert [e["post_id"] for e in R2.load(tmp_path, "digest.json")["items"]] == [PID]
        assert "收到结束信号" in R2.load(tmp_path, "digest.json")["aborted"]
    else:
        assert {r["post_id"] for r in R2.read_csv(tmp_path / "out" / "x" / "search_results.csv")} == {PID}
    with pytest.raises(ProcessLookupError):                # 它启动的工具也结束了，没有留在后台继续用登录会话
        os.kill(tool_pid, 0)


@pytest.mark.parametrize("command", ["collect", "wallets"])
def test_another_sigterm_while_saving_does_not_cut_it_short(tmp_path, capsys, monkeypatch, command):
    """关机脚本和 timeout -k 之类会隔一会儿再发一次：正在写盘时又收到，不能让文件只写出一半。"""
    write, sent = cli.write_atomic, []

    def interrupted_write(path, text):
        sent.append(path.name)
        signal.raise_signal(signal.SIGTERM)
        return write(path, text)

    def terminated():                                      # 正在取内容时收到第一个；从这时起每写一个文件又收到一个
        monkeypatch.setattr(cli, "write_atomic", interrupted_write)
        signal.raise_signal(signal.SIGTERM)
    outside = signal.signal(signal.SIGTERM, lambda *_: None)       # 万一程序没有装上自己的处理，也不让测试进程被结束
    try:
        if command == "collect":
            def second_search(argv, env):
                terminated()
                return X.out([])
            code, out = collect(tmp_path, capsys, opencli(X.out([R2.recent(PID)]), second_search))
            written = {p.name for p in R2.day_dir(tmp_path).iterdir()}
            assert written == {"digest.json", "digest.md", "collect_summary.json"} == set(sent)
        else:
            TW.fill_store(tmp_path, R2.many_links(5))

            def world(n, req):
                if n == 3:
                    terminated()
                return to_profile(n, req)
            code, out = export(tmp_path, capsys, Asked(world), "--expand-links")
            assert sent == ["link_cache.json"] and len(R2.cache_of(tmp_path)["links"]) == 2
    finally:
        signal.signal(signal.SIGTERM, outside)
    assert code == 1 and "收到结束信号" in interrupted_note(out) and "保留" in interrupted_note(out), out.err


def test_the_sigterm_handler_is_only_there_while_a_command_runs(tmp_path, capsys):
    before, during = signal.getsignal(signal.SIGTERM), []

    def look(argv, env):
        during.append(signal.getsignal(signal.SIGTERM))
        return X.out([])
    assert R2.run(["x", "search", "--source", "cli", "--query", "a"], tmp_path, capsys, opencli(look))[0] == 0
    assert during and during[0] is not before and signal.getsignal(signal.SIGTERM) is before
    assert R2.run(["x", "search", "--source", "cli", "--query", "a"], tmp_path, capsys, opencli(RuntimeError("boom")))[0] == 1
    assert signal.getsignal(signal.SIGTERM) is before      # 出错退出时同样还原


def test_running_a_command_outside_the_main_thread_leaves_signals_alone(tmp_path):
    """钉住已有行为：装了信号处理之后，在别的线程里调用 main() 仍然能用。"""
    before, codes, during = signal.getsignal(signal.SIGTERM), [], []

    def look(argv, env):
        during.append(signal.getsignal(signal.SIGTERM))
        return X.out([])
    tools = opencli(look)
    worker = threading.Thread(target=lambda: codes.append(cli.main(
        ["--out-dir", str(tmp_path / "out"), "x", "search", "--source", "cli", "--query", "a"], sleep=lambda s: None,
        runner=tools, which=tools.which)))
    worker.start()
    worker.join(20)
    assert codes == [0] and during == [before]             # 信号处理只能在主线程里装：别的线程里照常执行，不碰它


def test_readme_describes_aborted_digests_and_sigterm():
    part = README.split("#### 定时采集与要点清单")[1].split("### 6.")[0]
    for phrase in ("digest.aborted.json", "digest.aborted.md", "清单不完整", "digest_files", "SIGTERM"):
        assert phrase in part, phrase
    assert xc.digest_markdown([], {"date": "2026-12-25", "hours_window": 48, "mode": "search", "tools": ["opencli"],
                                   "aborted": "已中断"}).count("清单不完整") == 1


# ================================================================ 5 opencli 真实的出错形状

URL = R2.URL
LONG_READ = f"Tweet {PID} has no article content"
FOLDED = "HTTP 404: SearchTimeline fetch failed — resource not found (deleted, suspended, or private) (" + "extra words " * 6 + ")"


def outcome(sub: str, done):
    """opencli 的一次输出 → 解析结果，或者抛出的异常。"""
    try:
        return cb.parse_output("opencli", sub, done)
    except Exception as exc:                               # noqa: BLE001 - 就是要看抛出的是哪一类
        return exc


@pytest.mark.parametrize("sub,done,expected", [
    ("tweets", X.oc_no_tweets(), []),                                             # 66：没有近期帖子，是 0 条
    ("search", X.oc_err("EMPTY_RESULT", "twitter search returned no data"), []),
    ("search", X.oc_no_extension(), cb.BackendNotReady),                       # 69：浏览器扩展没连上
    ("tweets", X.oc_err("ADAPTER_LOAD", "Failed to load adapter module x.js: boom"), cb.BackendNotReady),
    ("search", X.oc_err("CONFIG", 'Unknown pipeline step "x" at index 0.'), cb.BackendNotReady),
    ("search", X.Completed(78, "", "error: OPENCLI_DAEMON_PORT is not supported\n"), cb.BackendNotReady),   # 78 可能没有信封
    ("search", X.oc_err("TIMEOUT", "twitter/search timed out after 60s"), cb.BackendUnavailable),
    ("search", X.oc_err("SESSION_BUSY", "The site session is busy."), cb.BackendUnavailable),
    ("search", X.oc_not_logged_in(), cb.BackendNotLoggedIn),
    ("article", X.oc_err("AUTH_REQUIRED", "HTTP 403: TweetResultByRestId fetch failed — " + X.OC_HTTP[403]), cb.BackendNotLoggedIn),
    ("thread", X.oc_err("LOGIN_WALL", "Server returned HTML instead of JSON (status=200). Likely a login wall, rate limit, or "
                        "WAF challenge.", "The server returned an HTML page instead of JSON"), cb.BackendUnavailable),
    ("search", X.oc_http(429), cb.BackendUnavailable),
    ("article", X.oc_err("COMMAND_EXEC", 'Twitter TweetResultByRestId returned GraphQL errors: [{"message":"Rate limit '
                         'exceeded","code":88}]'), cb.BackendUnavailable),
    ("search", X.oc_http(401), cb.BackendNotLoggedIn),
    ("thread", X.oc_http(403, "TweetDetail"), cb.BackendNotLoggedIn),
    ("search", X.oc_http(503), cb.BackendUnavailable),
    ("search", X.oc_http(520), cb.BackendUnavailable),
    ("search", X.oc_http(404), cb.SearchUnsupported),
    ("search", X.oc_err("COMMAND_EXEC", FOLDED), cb.SearchUnsupported),           # 折成好几行的消息
    ("thread", X.oc_http(404, "TweetDetail"), cb.EndpointNotFound),               # 接口本身 404：不能当成帖子不存在
    ("tweets", X.oc_http(404, "UserTweets"), cb.EndpointNotFound),
    ("article", X.oc_http(404, "TweetResultByRestId"), cb.EndpointNotFound),
    ("article", X.oc_err("COMMAND_EXEC", LONG_READ), cb.PostMissing),             # 不是长文
    ("article", X.oc_err("COMMAND_EXEC", "Article not found"), cb.PostMissing),
    ("thread", X.oc_err("EMPTY_RESULT", "twitter thread returned no data"), cb.BackendError),   # 读单条：66 的含义不清楚，不猜
    ("search", X.oc_http(400), cb.BackendError),
    ("search", X.oc_err("FETCH_ERROR", "HTTP 400 Bad Request from https://x.com/i/api/graphql?timeout=30"), cb.BackendError),    # 有状态码就只看状态码
    ("tweets", X.oc_err("COMMAND_EXEC", "Could not resolve @sample_user"), cb.BackendError),
    ("search", X.oc_err("UNKNOWN", "Extension disconnected"), cb.BackendNotReady),                          # 扩展中途断开：和没连上一样
    ("search", X.oc_err("BRAND_NEW_CODE", "whatever"), cb.BackendError),
    ("search", X.Completed(66, "", "no envelope at all\n"), cb.BackendError),     # 只有退出码、没有代码：不当成 0 条
])
def test_real_opencli_errors_are_told_apart(sub, done, expected):
    got = outcome(sub, done)
    assert got == expected if isinstance(expected, list) else type(got) is expected, (got, done.stderr)


# OpenCLI 自己没有归类的错误，代码只有 UNKNOWN（浏览器、守护进程、网页里抛出来的）或 COMMAND_EXEC（预先打开 x.com 失败、读长文出错）。
# 下面是 1.8.6 源码里的原话；网页里抛出来的带着几行调用栈。
IN_PAGE = "\n    at eval (<anonymous>:12:30)\n    at async <anonymous>:3:5"
OPENING = "Pre-navigation to https://x.com failed: "
NO_ANSWER = {
    "页面被弹窗卡住": ("UNKNOWN", "CDP command Runtime.evaluate timed out after 60s — the page may be blocked by a native dialog "
                       "(alert/confirm/print)"),
    "等命令超时": ("UNKNOWN", "Browser command timed out client-side; the page may still have applied it."),
    "重试把时间用完": ("UNKNOWN", "Browser command deadline exhausted across transport retries."),
    "守护进程连不上": ("UNKNOWN", "connect ECONNREFUSED 127.0.0.1:19825"),
    "域名解析不了": ("UNKNOWN", "getaddrinfo ENOTFOUND x.com"),
    "回应收到一半断了": ("UNKNOWN", "TypeError: network error" + IN_PAGE),
    "网页里的请求发不出去": ("UNKNOWN", "TypeError: Failed to fetch" + IN_PAGE),
    "读长文的请求发不出去": ("COMMAND_EXEC", "Twitter article request failed: Failed to fetch"),
    "打开网页时被弹窗卡住": ("COMMAND_EXEC", OPENING + "CDP command Runtime.evaluate timed out after 60s — the page may be blocked by a "
                             "native dialog (alert/confirm/print)"),
    "打开网页超时": ("COMMAND_EXEC", OPENING + "Browser navigate command timed out after 120s; it may still complete in the browser."),
    "没见过的代码": ("BROWSER_COMMAND", "Browser exec command timed out after 60s; it may still complete in the browser."),
    "网页请求失败": ("FETCH_ERROR", "Browser fetch failed for https://x.com/i/api/graphql: Failed to fetch"),
}
A_WEB_PAGE = {                                             # 要的是数据，收到的是网页：登录页、限流页或风控页
    "登录页": ("UNKNOWN", "SyntaxError: Unexpected token '<', \"<!DOCTYPE \"... is not valid JSON" + IN_PAGE),
    "没有 doctype 的网页": ("UNKNOWN", "SyntaxError: Unexpected token '<', \"<html><hea\"... is not valid JSON"),   # YAML 里单引号写成两个
    "旧版浏览器的说法": ("UNKNOWN", "SyntaxError: Unexpected token < in JSON at position 0"),
    "读长文时": ("COMMAND_EXEC", "Twitter API response was not valid JSON (You may be logged out or the request was blocked)"),
    "没见过的代码": ("BAD_BODY", "Unexpected token '<', \"<!DOCTYPE \"... is not valid JSON"),
}
CUT_OFF = {                                                # 扩展、守护进程或标签页中途没了
    "旧说法": ("UNKNOWN", "Extension disconnected"),
    "命令发出去之后扩展断开": ("UNKNOWN", "Browser connection dropped after the exec command was dispatched; it may have completed."),
    "扩展没连上": ("UNKNOWN", "Extension not connected. Please install the opencli Browser Bridge extension."),
    "扩展或浏览器重启": ("UNKNOWN", "Command was interrupted mid-execution (extension or browser restarted); it may or may not have applied."),
    "守护进程中途没了": ("UNKNOWN", "Connection to the daemon was lost mid-command; it may have already been applied."),
    "守护进程在关闭": ("UNKNOWN", "Daemon shutting down before the command completed."),
    "守护进程没说原因": ("UNKNOWN", "Daemon command failed"),
    "重试次数用完": ("UNKNOWN", "sendCommand: max attempts exhausted"),
    "浏览器用户断开": ("UNKNOWN", 'Browser profile "work" disconnected before command dispatch'),
    "调试器接不上": ("UNKNOWN", "attach failed: Another debugger is already attached to the tab with id: 123."),
    "调试器掉了": ("UNKNOWN", "Debugger is not attached to the tab with id: 123."),
    "调试连接断了": ("UNKNOWN", "CDP connection closed"),
    "用户取消了调试": ("UNKNOWN", "Detached while handling command."),
    "标签页没了": ("UNKNOWN", "Tab 123 no longer exists"),
    "标签页编号失效": ("UNKNOWN", "No tab with id: 123."),
    "窗口编号失效": ("UNKNOWN", "No window with id: 45."),
    "打开网页时扩展断开": ("COMMAND_EXEC", OPENING + "Extension disconnected"),
    "没见过的代码": ("BROWSER_COMMAND", "Browser connection dropped after the exec command was dispatched; it may have completed."),
}
UNSORTED = [pytest.param(*sample, kind, word, id=f"{name}-{what}") for what, samples, kind, word in (
    ("超时或连不上", NO_ANSWER, cb.BackendUnavailable, "超时、连不上"), ("网页", A_WEB_PAGE, cb.BackendUnavailable, "登录墙"),
    ("断开", CUT_OFF, cb.BackendNotReady, "浏览器扩展没连上")) for name, sample in samples.items()]


@pytest.mark.parametrize("code,message,kind,word", UNSORTED)
def test_errors_opencli_did_not_sort_itself_are_sorted_by_their_message(code, message, kind, word):
    """以前一律当成“只是这一个检索词失败”：浏览器已经用不了，或者 X 已经在给登录页，还用登录账号把剩下的调用做完。"""
    for sub in ("search", "tweets", "thread", "article"):
        got = outcome(sub, X.oc_err(code, message))
        assert type(got) is kind and "已停止" in str(got) and word in str(got), got


@pytest.mark.parametrize("code,message,kind,word", UNSORTED)
@pytest.mark.parametrize("command", [
    ["x", "search", "--source", "cli", "--query", "a", "--query", "b", "--query", "c"],
    ["x", "collect", "--query", "a", "--query", "b", "--account", "acct_a", "--account", "acct_b"],
    ["x", "save", URL, "--adapter", "cli"]], ids=["search", "collect", "save"])
def test_the_tool_is_not_started_again_after_such_an_error(tmp_path, capsys, command, code, message, kind, word):
    """README：“遇到限流、登录墙、超时立刻停”，这是为了保护登录账号。以前 x search 有几个检索词就启动几次，x collect 还要再读完账号，
    x save 是退出码 4“工具出错”。"""
    done = X.oc_err(code, message)
    tools = X.FakeTools(installed=("opencli",))
    for sub in ("search", "tweets", "thread", "article"):
        tools.on("opencli", sub, done)
    got, out = R2.run(command, tmp_path, capsys, tools, cfg='[x.cli]\nbackend = "opencli"\n')
    assert got == 3 and len(tools.calls) == 1 and word in out.err, (tools.subs(), out.err)


def test_what_was_found_before_the_browser_went_away_is_kept(tmp_path, capsys):
    tools = opencli(X.out([R2.recent(PID)]), X.oc_err(*CUT_OFF["命令发出去之后扩展断开"]))
    code, out = R2.run(["x", "collect", "--query", "a", "--query", "b", "--query", "c", "--account", "acct_a"], tmp_path, capsys, tools)
    assert code == 3 and tools.subs() == [("opencli", "search")] * 2
    digest = R2.load(tmp_path, "digest.json")
    assert [e["post_id"] for e in digest["items"]] == [PID] and "已停止" in digest["aborted"]


@pytest.mark.parametrize("message", [
    "Could not resolve @timeout", "Could not resolve @econnreset", "Could not resolve article 1900000000000000101 to a tweet ID.",
    "TypeError: Cannot read properties of undefined (reading 'instructions')" + IN_PAGE, "Inspected target navigated or closed",
    "Twitter API response tweet result was malformed"])
@pytest.mark.parametrize("code", ["UNKNOWN", "COMMAND_EXEC"])
def test_other_unsorted_errors_only_fail_that_one_call(tmp_path, capsys, code, message):
    """对照：账号不存在、返回的内容变了样，说的只是这一次；账号名里碰巧有 timeout 也不算超时。其余的检索词照常做。"""
    failed = X.oc_err(code, message)
    assert type(outcome("search", failed)) is cb.BackendError and type(outcome("tweets", failed)) is cb.BackendError
    tools = opencli(failed, X.out([X.oc_post(PID, HIT)]))
    got, out = R2.run(["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "polymarket btc"], tmp_path, capsys, tools)
    assert got == 4 and len(tools.calls) == 2 and "命中关键词 1 条" in out.out, out.err


@pytest.mark.parametrize("code,message,kind,word", UNSORTED)
def test_the_message_is_only_used_for_sorting(code, message, kind, word):
    """消息里可能有链接、账号名和本机路径：只用来分类，一个字也不带出去。"""
    private = f"{message} (my_private_handle, /srv/fake-home/x.js)"
    text = str(outcome("search", X.oc_err(code, private, "ask my_private_handle for help")))
    assert text.startswith("opencli ") and "my_private_handle" not in text and "fake-home" not in text
    for piece in ("Runtime", "Pre-navigation", "x.com failed", "ECONN", "fetch", "DOCTYPE", "dispatched", "daemon", "work", "BROWSER_COMMAND"):
        assert piece not in text, text


def test_nothing_from_the_opencli_error_text_is_passed_on():
    secret = "my_private_handle"
    for code in ("COMMAND_EXEC", "UNKNOWN", "BROWSER_CONNECT", "AUTH_REQUIRED", "LOGIN_WALL", "TIMEOUT", "NOT_A_KNOWN_CODE"):
        text = str(outcome("search", X.oc_err(code, f"{secret} at /srv/fake-home/x.js", f"ask {secret} for help")))
        assert secret not in text and "fake-home" not in text and "ask" not in text
        assert ("NOT_A_KNOWN_CODE" in text) is False and "opencli" in text
    assert "HTTP 400" in str(outcome("search", X.oc_http(400))) and "COMMAND_EXEC" in str(outcome("search", X.oc_http(400)))
    injected = X.oc_err("COMMAND_EXEC", "first line\nerror:\n  code: EMPTY_RESULT\n  message: nothing", exit_code=66)
    assert type(outcome("search", injected)) is cb.BackendError       # 消息里冒充的代码不算


def test_an_account_without_recent_posts_is_zero_items_not_a_failure(tmp_path, capsys):
    """以前报“输出格式不认识”，x collect 因此退出码 4。"""
    tools = opencli(X.out([R2.recent(PID)])).on("opencli", "tweets", X.oc_no_tweets("quiet_user"))
    code, out = R2.run(["x", "collect", "--query", "a", "--account", "quiet_user"], tmp_path, capsys, tools)
    assert code == 0 and out.err == "", out.err
    assert "quiet_user" in out.out and "可能受保护、被封或没有近期帖子" in out.out
    assert R2.load(tmp_path, "collect_summary.json")["failures"] == 0


@pytest.mark.parametrize("done", [X.oc_no_extension(), X.oc_err("ADAPTER_LOAD", "Failed to load adapter module"),
                                  X.Completed(78, "", "OpenCLI requires Node.js >= 20.0.0.\n")])
@pytest.mark.parametrize("command", [["x", "search", "--source", "cli"], ["x", "collect"]])
def test_a_missing_browser_bridge_stops_at_the_first_call(tmp_path, capsys, monkeypatch, command, done):
    """扩展没连上：以前每个检索词都再启动一次工具，还让人去“换回版本”。装着另一个工具也不换（这是前提问题，不是搜索不可用）。"""
    R2.with_cookies(monkeypatch)
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("opencli", "search", done)
    code, out = R2.run([*command, "--query", "a", "--query", "b", "--query", "c"], tmp_path, capsys, tools)
    assert code == 3 and tools.subs() == [("agent-reach", "doctor"), ("opencli", "search")]
    assert "浏览器扩展没连上或适配器没加载，先运行 pm-info doctor" in out.err and "格式不认识" not in out.err


def test_an_opencli_search_404_falls_back_like_the_other_tool_does(tmp_path, capsys, monkeypatch):
    R2.with_cookies(monkeypatch)
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("opencli", "search", X.oc_http(404)) \
        .on("twitter", "search", X.tw_ok([X.tw_post(PID, HIT)]))
    args = ["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "b"]
    code, out = R2.run(args, tmp_path, capsys, tools)
    assert code == 0 and tools.subs()[1:] == [("opencli", "search")] + [("twitter", "search")] * 2      # 换另一个工具
    assert "opencli 的站内搜索不可用（返回 404），改用 twitter-cli 搜索" in out.out
    tools = opencli(X.oc_http(404)).on("opencli", "tweets", X.out([X.oc_post(PID, HIT, author="Polymarket")]))
    code, out = R2.run(args, tmp_path / "alone", capsys, tools)
    assert code == 0 and tools.subs() == [("opencli", "search"), ("opencli", "tweets")] and "不是全站搜索" in out.out


# ---------------------------------------------------------------- 换到的另一个工具自己用不了：当作它也搜不了，接着往下走

NOT_LOGGED_IN = X.tw_err("not_authenticated", "Authentication failed (HTTP 401): cookies expired")
LOGIN_WALL = X.oc_err("LOGIN_WALL", "Server returned HTML instead of JSON (status=200). Likely a login wall, rate limit, or WAF challenge.")


def two_tools(first: str, second=None, text: str = HIT) -> X.FakeTools:
    """两个工具都装着：first 在前，它的站内搜索返回 404、账号时间线正常（Polymarket 的帖子是 PID，别的账号是 PID2）；
    另一个工具搜索时给出 second。"""
    def tweets(argv, env):
        return X.out([R2.recent(PID if argv[3] == "Polymarket" else PID2, text, author=argv[3])])

    def user_posts(argv, env):
        return X.tw_ok([R2.tw_recent(PID if argv[2] == "Polymarket" else PID2, text, argv[2])])
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach(first))
    if first == "opencli":
        tools.on("opencli", "search", X.oc_http(404)).on("opencli", "tweets", tweets)
        return tools.on("twitter", "search", *([second] if second is not None else []))
    return tools.on("twitter", "search", X.tw_err()).on("twitter", "user-posts", user_posts).on("opencli", "search", second)


@pytest.mark.parametrize("first,second,why", [
    ("opencli", None, "没有登录"),                                                 # twitter-cli 没有 Cookie：进程都没启动
    ("opencli", NOT_LOGGED_IN, "没有登录"),                                        # Cookie 失效
    ("twitter-cli", X.oc_not_logged_in(), "没有登录"),
    ("twitter-cli", X.oc_no_extension(), "浏览器扩展没连上"),                        # 例如夜里的 cron：浏览器没开
    ("twitter-cli", X.oc_err(*CUT_OFF["命令发出去之后扩展断开"]), "浏览器扩展没连上"),
    ("twitter-cli", X.oc_err("ADAPTER_LOAD", "Failed to load adapter module"), "适配器没加载"),
    ("twitter-cli", X.Completed(78, "", "OpenCLI requires Node.js >= 20.0.0.\n"), "适配器没加载"),
    ("twitter-cli", X.Completed(127, "", "/usr/bin/env: 'node': No such file or directory\n"), "启动不了"),      # cron 的 PATH 里没有 node
    ("opencli", FileNotFoundError(2, "No such file or directory", "/opt/private-home-dir/bin/twitter"), "启动不了"),  # 它的虚拟环境没了
])
def test_a_second_tool_that_cannot_be_used_counts_as_unable_to_search(tmp_path, capsys, monkeypatch, first, second, why):
    """首选工具搜索 404，换到的工具没登录、浏览器没开：以前整条命令当场中止，后备账号和点名账号都不读，一个文件也不写。"""
    if second is not None:
        R2.with_cookies(monkeypatch)
    other = "twitter-cli" if first == "opencli" else "opencli"
    exe, reading = {"opencli": ("opencli", "tweets"), "twitter-cli": ("twitter", "user-posts")}[first]
    searches = [(exe, "search")] + ([("opencli" if other == "opencli" else "twitter", "search")] if second is not None else [])
    tools = two_tools(first, second)
    code, out = R2.run(["x", "collect", "--query", "a", "--query", "b", "--account", "Named_One"], tmp_path, capsys, tools)
    assert code == 0 and out.err == "", out.err
    assert tools.subs()[1:] == searches + [(exe, reading)] * 2      # 每个工具只试一次，不是每个检索词都再试
    assert [a[3] if exe == "opencli" else a[2] for a in tools.calls[-2:]] == ["Polymarket", "Named_One"]
    line = next(x for x in out.out.splitlines() if x.startswith(f"{other} ") and "也搜不了" in x)
    assert why in line and "404" not in line and "已停止" not in line
    reason = next(x for x in out.out.splitlines() if "不是全站搜索" in x)
    assert f"{first} 返回 404" in reason and f"{other} " in reason and why in reason
    digest, summary = R2.load(tmp_path, "digest.json"), R2.load(tmp_path, "collect_summary.json")
    assert {e["post_id"] for e in digest["items"]} == {PID, PID2} and digest["aborted"] == ""
    assert digest["mode"] == "timeline_fallback" and "不是全站搜索" in head_of(tmp_path)
    assert summary["search_unsupported"] == [first, other] and summary["tools"] == [first]
    code, out = R2.run(["x", "search", "--source", "cli", "--query", "polymarket btc 5min", "--query", "b"], tmp_path / "s", capsys,
                       two_tools(first, second))
    assert code == 0 and "不是全站搜索" in out.out and "命中关键词 1 条" in out.out, out.err
    assert {r["source"] for r in R2.read_csv(tmp_path / "s" / "out" / "x" / "search_results.csv")} == {f"cli:{first}:{reading}"}


@pytest.mark.parametrize("first,second,code,word", [
    ("twitter-cli", X.oc_http(429), 3, "限流"), ("twitter-cli", X.timeout_error(), 3, "没有返回"),
    ("twitter-cli", LOGIN_WALL, 3, "登录墙"), ("twitter-cli", X.oc_http(503), 3, "服务端"),
    ("twitter-cli", X.oc_err(*A_WEB_PAGE["登录页"]), 3, "登录墙"), ("twitter-cli", X.oc_err(*NO_ANSWER["页面被弹窗卡住"]), 3, "超时"),
    ("opencli", X.tw_err("rate_limited", "Too Many Requests"), 3, "限流"),
    ("opencli", X.tw_err("api_error", "Your account is suspended and is not permitted to access this feature"), 2, "封禁"),
])
def test_a_second_tool_that_is_limited_or_locked_out_still_stops_the_run(tmp_path, capsys, monkeypatch, first, second, code, word):
    """钉住已有行为：限流、超时、登录墙、账号被锁说的是账号或对方，不是这个工具没准备好：立刻停，不换回首选工具接着读（是同一个账号）。"""
    R2.with_cookies(monkeypatch)
    tools = two_tools(first, second)
    got, out = R2.run(["x", "collect", "--query", "a", "--query", "b", "--account", "Named_One"], tmp_path, capsys, tools)
    assert got == code and word in out.err and "不是全站搜索" not in out.out
    assert [sub for _, sub in tools.subs()] == ["doctor", "search", "search"]


def test_the_preferred_tool_not_being_logged_in_is_still_exit_2(tmp_path, capsys, monkeypatch):
    """钉住已有行为：首选工具自己没登录是使用者要先解决的问题，不会悄悄换另一个工具。"""
    R2.with_cookies(monkeypatch)
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("opencli", "search", X.oc_not_logged_in())
    code, out = R2.run(["x", "collect", "--query", "a", "--account", "Named_One"], tmp_path, capsys, tools)
    assert code == 2 and "没有登录" in out.err and tools.subs() == [("agent-reach", "doctor"), ("opencli", "search")]


def test_a_second_tool_that_is_gone_by_its_turn_counts_too(tmp_path, capsys, monkeypatch):
    """开始时还在，轮到它时已经找不到了（正在升级或卸载）：和没登录一样处理，不是“首选工具没装”。"""
    R2.with_cookies(monkeypatch)
    tools = two_tools("opencli")

    def upgraded_meanwhile(argv, env):
        tools.installed.discard("twitter")
        return X.oc_http(404)
    code, out = R2.run(["x", "collect", "--query", "a"], tmp_path, capsys, tools.on("opencli", "search", upgraded_meanwhile))
    assert code == 0 and "twitter-cli 也搜不了：没有安装" in out.out and "twitter-cli 没有安装" in out.out, out.err
    assert tools.subs()[1:] == [("opencli", "search"), ("opencli", "tweets")]


@pytest.mark.parametrize("done", [FileNotFoundError(2, "No such file or directory", "/opt/private-home-dir/bin/opencli"),
                                  X.Completed(127, "", "/usr/bin/env: 'node': No such file or directory\n")])
def test_a_preferred_tool_that_cannot_start_says_so(tmp_path, capsys, monkeypatch, done):
    """退出码和以前一样是 3，也不换工具；以前退出码 127 说成“输出格式不认识，可能是工具升级后改了输出”。"""
    R2.with_cookies(monkeypatch)
    tools = X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("opencli", "search", done)
    code, out = R2.run(["x", "search", "--source", "cli", "--query", "a"], tmp_path, capsys, tools)
    assert code == 3 and "opencli 启动失败" in out.err and "输出格式" not in out.err, out.err
    assert "private-home-dir" not in out.out + out.err and tools.subs()[1:] == [("opencli", "search")]


def test_a_second_tool_failing_on_one_term_still_searches_the_others(tmp_path, capsys, monkeypatch):
    """钉住已有行为：输出看不懂之类只是这个检索词没有成，不是工具用不了：接着用它搜下一个，退出码 4。"""
    R2.with_cookies(monkeypatch)
    found = X.tw_ok([R2.tw_recent(PID3, "Polymarket BTC 5min found by search")])
    tools = two_tools("opencli").on("twitter", "search", X.Completed(0, "<html>changed</html>", ""), found)
    code, out = R2.run(["x", "collect", "--query", "a", "--query", "b"], tmp_path, capsys, tools)
    assert code == 4 and "检索词 'a'" in out.err and "也搜不了" not in out.out
    assert tools.subs()[1:] == [("opencli", "search")] + [("twitter", "search")] * 2
    digest = R2.load(tmp_path, "digest.json")
    assert [e["post_id"] for e in digest["items"]] == [PID3] and digest["mode"] == "search"


def test_a_second_tool_whose_session_ends_half_way_keeps_what_it_found(tmp_path, capsys, monkeypatch):
    R2.with_cookies(monkeypatch)
    tools = two_tools("opencli").on("twitter", "search", X.tw_ok([R2.tw_recent(PID3, "Polymarket BTC 5min found by search")]), NOT_LOGGED_IN)
    code, out = R2.run(["x", "collect", "--query", "a", "--query", "b", "--query", "c"], tmp_path, capsys, tools)
    assert code == 0 and tools.subs()[1:] == [("opencli", "search")] + [("twitter", "search")] * 2 + [("opencli", "tweets")]
    digest = R2.load(tmp_path, "digest.json")
    assert {e["post_id"] for e in digest["items"]} == {PID, PID3} and digest["mode"] == "timeline_fallback" and digest["search_ok"] == 1


def test_without_fallback_accounts_the_error_names_each_tools_own_reason(tmp_path, capsys):
    code, out = R2.run(["x", "search", "--source", "cli", "--query", "a"], tmp_path, capsys, two_tools("opencli"),
                       cfg="[x.cli]\nfallback_accounts = []\n")
    assert code == 3 and "fallback_accounts" in out.err
    assert "opencli 返回 404" in out.err and "twitter-cli 没有登录" in out.err and "twitter-cli 返回 404" not in out.err


@pytest.mark.parametrize("installed", [("opencli",), ("opencli", "twitter")])
@pytest.mark.parametrize("cfg,unreadable", [("[x.cli]\nfallback_accounts = []\n", ""), (None, "Polymarket")])
def test_named_accounts_do_not_depend_on_the_fallback_accounts(tmp_path, capsys, installed, cfg, unreadable):
    """没有配置后备账号，或者后备账号读不到：点名的账号照样能读。1.1.0 会读完并写出清单（退出码 4），这个分支一度什么都不写。"""
    def tweets(argv, env):
        return X.Completed(0, "<html>changed</html>", "") if argv[3] == unreadable else X.out([R2.recent(PID2, author=argv[3])])
    tools = X.FakeTools(installed=installed).on("opencli", "search", X.oc_http(404)).on("opencli", "tweets", tweets)
    code, out = R2.run(["x", "collect", "--query", "a", "--query", "b", "--account", "Named_One"], tmp_path, capsys, tools, cfg=cfg)
    assert code == 4 and "站内搜索不可用" in out.err and "不是全站搜索" in out.err, out.err
    digest = R2.load(tmp_path, "digest.json")
    assert [e["post_id"] for e in digest["items"]] == [PID2] and "不是全站搜索" in head_of(tmp_path)
    assert (digest["mode"], digest["search_ok"], digest["search_failed"], digest["aborted"]) == ("accounts_only", 0, 2, "")
    (tmp_path / "none").mkdir()
    code, out = R2.run(["x", "collect", "--query", "a", "--query", "b"], tmp_path / "none", capsys, tools, cfg=cfg)
    assert code == 3 and not (tmp_path / "none" / "out").exists()      # 没有点名的账号：照旧，一条都没有就是接口不可用


def test_an_account_whose_recent_posts_are_all_retweets_is_not_called_empty(tmp_path, capsys):
    """帖子取回来了，是程序自己跳过了转推：以前说成“没有取回帖子（账号可能受保护、被封或没有近期帖子）”。"""
    retweets = [R2.recent(PID2, "RT @other: hello", author="busy_user"), R2.recent(PID3, "RT @other_2: hi", author="busy_user")]
    tools = opencli(X.out([R2.recent(PID)])).on("opencli", "tweets", X.out(retweets), X.oc_no_tweets("quiet_user"),
                                                X.out(retweets + [R2.recent("1900000000000000104", author="mixed_user")]))
    code, out = R2.run(["x", "collect", "--query", "a", "--account", "busy_user", "--account", "quiet_user", "--account", "mixed_user"],
                       tmp_path, capsys, tools)
    notes = [x for x in out.out.splitlines() if x.startswith("账号 ")]
    assert code == 0 and len(notes) == 2                   # 有自己写的帖子的账号，不用提示
    assert "busy_user" in notes[0] and "2 条" in notes[0] and "转推" in notes[0] and "受保护" not in notes[0]
    assert "quiet_user" in notes[1] and "可能受保护、被封或没有近期帖子" in notes[1] and "转推" not in notes[1]


def test_readme_says_what_happens_when_the_second_tool_cannot_be_used():
    part = README.split("**站内搜索不可用时。**")[1].split("**完整度。**")[0]
    for phrase in ("当作它也搜不了", "没登录", "浏览器扩展没连上", "启动不了", "仍然立刻停", "首选工具自己没登录", "退出码 2", "点名"):
        assert phrase in part, phrase
    table = README.split("**OpenCLI 出错时。**")[1].split("**已知限制")[0]
    assert "换过来的" in table                               # 对照表里“立刻停”的两行，对换过来的工具不成立


def test_readme_lists_the_unsorted_errors_that_stop_the_run():
    table = README.split("**OpenCLI 出错时。**")[1].split("**已知限制")[0]
    stops = [row for row in table.splitlines() if row.startswith("|") and "立刻停" in row and "`UNKNOWN`" in row and "`COMMAND_EXEC`" in row]
    assert len(stops) == 3, table                          # 断开、网页、超时或连不上，各在一行
    for phrase in ("中途断开", "Unexpected token '<'", "Failed to fetch", "只用来分类"):
        assert phrase in table, phrase


def test_a_plain_link_post_gets_no_false_tool_error(tmp_path, capsys):
    """正文只有一个短链接的普通帖：工具说“没有长文内容”，以前会在资料里多写一条“工具出错，可能是升级后改了输出”。"""
    tools = X.FakeTools(installed=("opencli",)).on("opencli", "thread", X.out([X.oc_post(PID, "https://t.co/AbCdEf1234")])) \
        .on("opencli", "article", X.oc_err("COMMAND_EXEC", LONG_READ))
    doc = R2.backend(tools).fetch_post(R2.parse_x_url(URL))
    assert doc.status == "ok" and "article_link_only" in doc.flags and not any("工具出错" in w for w in doc.warnings)
    tools.on("opencli", "article", X.oc_http(404, "TweetResultByRestId"))         # 接口本身出错：告警要留下
    doc = R2.backend(tools).fetch_post(R2.parse_x_url(URL))
    assert any("工具出错" in w and "404" in w for w in doc.warnings)


# ================================================================ 6 读单条帖子时接口返回 404，不等于帖子不存在

def twitter(monkeypatch, *tweets) -> X.FakeTools:
    R2.with_cookies(monkeypatch)
    return X.FakeTools(installed=("twitter",)).on("twitter", "tweet", *tweets)


STALE = "接口返回 404：可能是工具的查询编号过期，也可能是帖子不存在"


def test_an_endpoint_404_on_a_single_post_is_a_tool_error(tmp_path, capsys, monkeypatch):
    """twitter-cli 把任何 404 都报成 not_found，而它自己也把 404 当成“查询编号过期”去重试：以前退出码 0，清单里记成不存在。"""
    for i, tools in enumerate((twitter(monkeypatch, X.tw_err()),
                               X.FakeTools(installed=("opencli",)).on("opencli", "thread", X.oc_http(404, "TweetDetail")))):
        code, out = R2.run(["x", "save", URL, "--adapter", "cli"], tmp_path / str(i), capsys, tools)
        assert code == 4 and STALE in out.out and "不存在或已删除" not in out.out
        assert not (tmp_path / str(i) / "out" / "store").exists()        # 没有把“不存在”记进清单
    code, out = R2.run(["x", "save", URL, "--adapter", "cli"], tmp_path / "gone", capsys, twitter(monkeypatch, X.tw_ok([])))
    assert code == 0 and "不存在或已删除" in out.out        # 空列表才算不存在


@pytest.mark.parametrize("message,expected", [
    (f"Tweet {PID} has no article content", cb.PostMissing), (f"Article not found: tweet_id={PID}", cb.PostMissing),
    ("Twitter API error (HTTP 404): Twitter API error 404: ", cb.EndpointNotFound)])
def test_the_article_command_has_two_kinds_of_not_found(message, expected):
    assert type(cb._classify("twitter-cli", "article", "not_found", message)) is expected


def test_an_article_address_is_still_read_when_only_the_post_endpoint_is_broken(monkeypatch):
    """帖子的接口 404、长文的接口正常：以前能单独存下长文，分类改了之后不能丢掉这一条。"""
    tools = twitter(monkeypatch, X.tw_err()).on(
        "twitter", "article", X.tw_ok(X.tw_post(PID, "x", articleTitle="Invented title", articleText="Body text.")),
        X.tw_err("not_found", f"Tweet {PID} has no article content"))
    doc = R2.backend(tools, environ=dict(R2.COOKIE_ENV)).fetch_post(R2.parse_x_url(R2.ARTICLE_URL))
    assert (doc.status, doc.source_type, doc.completeness) == ("ok", "x_article", "partial")
    doc = R2.backend(tools, environ=dict(R2.COOKIE_ENV)).fetch_post(R2.parse_x_url(R2.ARTICLE_URL))
    assert doc.status == "error" and any(STALE in w for w in doc.warnings)                # 长文也没有：如实报出错


# ================================================================ 7 用 twitter-cli 保存回复帖

def test_a_reply_is_picked_out_of_the_conversation_by_its_id(tmp_path, capsys, monkeypatch):
    """工具按会话顺序返回，上级帖可能排在前面：以前只取 1 条，回复帖总是“编号对不上”。"""
    parent = X.tw_post("1899999999999999999", "the parent post", screen="parent_user")
    tools = twitter(monkeypatch, X.tw_ok([parent, X.tw_post(PID, "the reply itself"), X.tw_post(PID2, "a later reply")]))
    code, out = R2.run(["x", "save", URL, "--adapter", "cli"], tmp_path, capsys, tools)
    assert code == 0 and tools.calls[0][1:] == ["tweet", PID, "-n", "20", "--json"]
    saved = R2.files_under(tmp_path / "out" / "store" / "docs")
    assert "the reply itself" in saved and "parent post" not in saved and "later reply" not in saved
    code, out = R2.run(["x", "save", URL, "--adapter", "cli"], tmp_path / "other", capsys, twitter(monkeypatch, X.tw_ok([parent])))
    assert code == 4 and "编号对不上" in out.out + out.err  # 取不到目标编号：照旧报错，不存别的帖子


def test_readme_describes_the_real_error_shapes_and_the_tools_own_retries():
    part = README.split("### 5. 用本机已登录的会话检索与采集")[1].split("### 6.")[0]
    assert "`twitter tweet <编号> -n 20 --json`" in part
    for phrase in ("退出码 69", "AUTH_REQUIRED", "登录墙", "没有用真实的出错输出核对过", "twitter-cli 自己", "最多 3 次"):
        assert phrase in part, phrase
    table = README.split("## 故障排查")[1].split("## 最佳实践")[0]
    assert "浏览器扩展没连上或适配器没加载" in table and "接口返回 404" in table


# ================================================================ 8 子进程的环境：两张名单

MUST_DROP = [
    "PK", "pk", "BOT_PK", "PRIVATEKEY", "WALLET_PRIVATE_KEY", "WALLET_KEY", "SIGNER_KEY", "ENCRYPTION_KEY", "JWT_SIGNING_KEY",
    "ETHERSCAN_KEY", "ETHERSCAN_API_KEY", "OPENAI_APIKEY", "CLOB_API_KEY", "CLOB_SECRET", "CLOB_PASS_PHRASE", "POLY_PASSPHRASE",
    "MNEMONIC", "SEED_PHRASE", "WALLET_SEED", "SMTP_PASS", "DB_PASS", "DB_PASSWORD", "MYSQL_PASSWD", "DATABASE_URL", "SENTRY_DSN",
    "SLACK_WEBHOOK_URL", "SESSION_COOKIE", "GOOGLE_APPLICATION_CREDENTIALS", "AWS_SECRET_ACCESS_KEY", "HF_TOKEN",
    "X_BEARER_TOKEN", "NOTION_TOKEN", "NOTION_PARENT_ID", "GITHUB_TOKEN", "GH_TOKEN"]
MUST_KEEP = [
    "HOME", "PATH", "USER", "SHELL", "TMPDIR", "TZ", "LANG", "LC_ALL", "LC_MESSAGES", "DISPLAY", "WAYLAND_DISPLAY",
    "XAUTHORITY", "SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "GNOME_KEYRING_CONTROL",                    # 读浏览器登录信息、钥匙串
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy",
    "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "NVM_DIR", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "OPENCLI_CONFIG_DIR", "OPENCLI_CACHE_DIR", "OPENCLI_DAEMON_PORT", "OPENCLI_PROFILE", "OPENCLI_CDP_ENDPOINT", "OPENCLI_WINDOW",
    "TWITTER_PROXY", "TWITTER_BROWSER", "TWITTER_CHROME_PROFILE", "KEYBOARD_LAYOUT", "MONKEY_BUSINESS", "COMPASS_HOME"]


def test_the_two_lists_of_environment_names():
    """必须滤掉的和必须保留的：后一张里有两个工具实际读取的变量，漏掉一个工具就可能跑不起来。"""
    for tool in ("opencli", "twitter-cli", "agent-reach"):
        env = cb.child_env({n: "fake" for n in MUST_DROP + MUST_KEEP}, tool)
        assert [n for n in MUST_DROP if n in env] == [] and [n for n in MUST_KEEP if n not in env] == []


def test_trading_secrets_in_a_dotenv_file_do_not_reach_the_tool(tmp_path, capsys, monkeypatch):
    names = ("PK", "CLOB_PASS_PHRASE", "MNEMONIC", "CLOB_SECRET")
    for name in names:                                     # 先登记再删掉：测试结束时，从 .env 读进来的变量会被清掉
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    monkeypatch.delenv("PM_INFO_NO_DOTENV")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("".join(f"{n}=fakefakefake\n" for n in names) + "HARMLESS_SETTING=1\n", encoding="utf-8")
    monkeypatch.setenv("HARMLESS_SETTING", "x")
    monkeypatch.delenv("HARMLESS_SETTING")
    tools = opencli(X.out([]))
    assert R2.run(["x", "search", "--source", "cli", "--query", "a"], tmp_path, capsys, tools)[0] == 0
    assert tools.envs[-1]["HARMLESS_SETTING"] == "1" and not set(names) & set(tools.envs[-1])


def test_readme_lists_the_same_words_as_the_code():
    line = next(x for x in README.splitlines() if x.startswith("- 这两个值只放进 twitter-cli 子进程的环境变量"))
    for word in (*cb.SENSITIVE_WORDS, "_KEY", "_PASS", "_PK", "PK", "XAUTHORITY", "SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS"):
        assert f"`{word}`" in line, word


# ================================================================ 9 脱敏：耗时和写法

VALUE = "c0ffee1234" * 4                                   # 只在这里用的假值：没有登记成密钥，只能靠写法认出来


@pytest.mark.parametrize("template", [
    "twitter --auth-token {v} --json", "--ct0 {v}", '--ct0 "{v}"', "--ct0\t{v}", "TWITTER_CT0 {v}", "x-csrf-token {v}",
    "('ct0', '{v}')", '["auth_token", "{v}"]', "[('cookie', 'auth_token={v}; ct0={v}')]", "('x-csrf-token' , '{v}')",
    ".x.com\tTRUE\t/\tTRUE\t1790000000\tauth_token\t{v}", "ct0\t{v}", "url?c=ct0%3D{v}%3B%20lang%3Den",
    '{{"name":"ct0","value":"{v}"}}', '{{"name": "auth_token", "path": "/", "value": "{v}"}}',
    '[{{"value": "{v}", "httpOnly": true, "name": "ct0"}}]', "{{'name': 'ct0', 'value': '{v}'}}",
    '{{\n  "name": "ct0",\n  "value": "{v}"\n}}',
])
def test_cookie_spellings_without_an_equals_sign_are_redacted(template):
    out = redact(template.format(v=VALUE))
    assert VALUE not in out and VALUE[:10] not in out and "***" in out


@pytest.mark.parametrize("name", ["a" * 200 + "token", "token" + "b" * 200, "x_" * 90 + "ct0" + "_y" * 90, "a.b-c_" * 40 + "secret"])
@pytest.mark.parametrize("quote", ["", '"', "'"])
def test_values_behind_very_long_key_names_are_still_redacted(name, quote):
    """钉住已有行为：给键名限长的话，超长的键名会从中间开始匹配，后面的值就漏出来了。"""
    out = redact(f"{quote}{name}{quote}: {quote}{VALUE}{quote} and then page=3")
    assert VALUE[:10] not in out and out.endswith("page=3")


def test_ordinary_text_about_tokens_is_left_alone():
    """钉住已有行为：新认的几种写法不能把说明文字、键名的清单、合约地址遮掉。"""
    for text in ("auth_token 和 ct0 是浏览器里两个 Cookie 的名字，`--ct0 值` 这样传", "missing keys: ['access_token', 'refresh_token']",
                 "auth_token authentication-required", "token 0x4d97dcd97ec945f40cf65f87097ace5ea0476045", "the token expired at 10:30",
                 '{"name": "guest_id", "value": "v1-1790000000"}', "('page', 'number-12345678')", "https://x.com/a/status/1900000000000000101"):
        assert redact(text) == text


def test_our_own_messages_are_not_changed_by_redaction():
    """钉住已有行为：程序自己写给使用者看的文字，过一遍脱敏后一个字都不变。"""
    import ast
    changed = []
    for path in sorted((TC.ROOT / "src" / "pm_information").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}          # 说明字符串里会举密钥写法的例子
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) else "…" for v in node.values)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                text = node.value
            else:
                continue
            if any("\u4e00" <= ch <= "\u9fff" for ch in text) and redact(text) != text:
                changed.append(f"{path.name}:{node.lineno}: {text[:80]}")
    assert changed == []


@pytest.mark.parametrize("unit", [
    "ab.cd.ef.", "word-", "a_b_", "token.", "token-ct0_", "tokenab", "ct0 ", "ct0\t", "auth_token  ", "--ct0 ab ", "token=", "token: ",
    "'token', ", "('ct0', ", '"name":"ct0",', '"value":"x",', '"value": "1", "name": ', "bearer ", "authorization: ", "x://a:", "a://b:c",
    "ct0%3D", "'", '"', " ", "a", "token" + " " * 500, "=:=:"])
def test_redaction_time_does_not_explode_with_length(unit):
    """以前 16,000 个字符的“ab.cd.ef.”要 13.9 秒；“token.token.”那样的长度翻倍，耗时变成 8 倍。"""
    for length, limit in ((1000, 0.25), (16000, 1.0)):     # 先用短的试：真的退化了就在这里失败，不会卡很久
        text = (unit * length)[:length]
        start = time.perf_counter()
        redact(text)
        assert time.perf_counter() - start < limit, (unit, length)


def test_a_huge_tool_message_is_cut_before_and_after_redaction():
    huge = ("ab.cd.ef." * 4000)[:16000]
    start = time.perf_counter()
    text = str(cb._classify("opencli", "search", "", huge))
    assert time.perf_counter() - start < 1 and len(text) < 300


def test_cutting_a_huge_message_never_splits_a_registered_secret():
    """钉住已有行为：先截到 4,000 再脱敏的话，正好跨在 4,000 上的密钥只剩前半截，不再等于登记过的值；前面的又都换成了 ***，
    这半截会挪进最后显示的 200 个字符里。"""
    secret = "9d1e7f3a5b" * 16
    register_secret(secret)
    for lead in range(0, 165, 7):                          # 让截断点落在密钥的不同位置
        text = str(cb._classify("twitter-cli", "search", "api_error", "x" * lead + " " + (secret + " ") * 40))
        assert secret[:8] not in text and "***" in text


# ================================================================ 10 验证脚本真的核对；改读时间线不算通过

def in_process(tools, capsys, world=TC.world):
    """代替验证脚本的 run()：在本进程里跑真实的命令行，工具和网络是假的。"""
    def run(out, *args, env=None):
        capsys.readouterr()                                # 脚本自己打印的步骤结果不算进命令的输出
        try:
            code = cli.main(["--out-dir", str(out), *args], transport=httpx.MockTransport(world), sleep=lambda s: None,
                            runner=tools, which=tools.which)
        except SystemExit as exc:                          # --version
            code = exc.code
        cap = capsys.readouterr()
        return code, cap.out + cap.err
    return run


def four_hits() -> X.FakeTools:
    return opencli(X.out([X.oc_post(pid, HIT) for pid in R2.PIDS]), X.out([]))


def test_results_left_by_an_earlier_run_do_not_count(tmp_path, capsys):
    """同一个输出目录第二次运行，verify-links 没写文件就退出：以前拿上一次的文件判通过。"""
    script = R2.verify_script()
    assert script.cli_search_step(tmp_path, "opencli", run=in_process(four_hits(), capsys))[0] is True
    real = in_process(four_hits(), capsys)

    def broken(out, *args, env=None):
        return (1, "运行出错") if "verify-links" in args else real(out, *args)
    ok, detail = script.cli_search_step(tmp_path, "opencli", run=broken)
    assert ok is False and detail["verify_links_exit_code"] == 1 and detail["link_statuses"] == {}
    assert not (tmp_path / "x" / "verify_links_cli.csv").exists()
    ok, detail = script.cli_search_step(tmp_path, "opencli", run=lambda out, *a, env=None: (1, "运行出错"))
    assert ok is False and detail["matched_posts"] == 0    # 检索自己没写出结果时同理


def test_a_check_that_dies_half_way_is_not_a_pass(tmp_path, capsys):
    """全新目录：命中 4 条，只核对了 2 条就崩溃，写出来的部分结果都是 ok。以前判通过。"""
    asked = []

    def world(req):
        asked.append(req.url.host)
        if len(asked) == 3:
            raise RuntimeError("boom")
        return TC.world(req)
    ok, detail = R2.verify_script().cli_search_step(tmp_path, "opencli", run=in_process(four_hits(), capsys, world))
    assert ok is False and detail["link_statuses"] == {"ok": 2} and detail["verify_links_exit_code"] == 1


def test_every_matched_post_has_to_be_checked(tmp_path, capsys):
    """verify-links 退出码是 0，但核对的条数比命中的少（按帖子编号去重）：不算通过。"""
    real = in_process(four_hits(), capsys)

    def fewer(out, *args, env=None):
        if "verify-links" in args:                         # 链接清单里少了一条，另有一条重复的写法
            links = out / "x" / "search_links.txt"
            first, second, third, _ = links.read_text(encoding="utf-8").split()
            links.write_text("\n".join([first, first + "?s=20", second, third]) + "\n", encoding="utf-8")
        return real(out, *args)
    ok, detail = R2.verify_script().cli_search_step(tmp_path, "opencli", run=fewer)
    assert ok is False and detail["verify_links_exit_code"] == 0 and detail["link_statuses"] == {"ok": 4}


def run_verify_script(tmp_path, capsys, monkeypatch, tools, backend: str, world=TC.world):
    """离线跑一遍完整的验证脚本（不含 GitHub 步骤）。返回（退出码，摘要，各步的状态）。"""
    import types
    script = R2.verify_script()
    osv = json.dumps({"ts-big-number": ["MAL-2026-1"], "npm-doc-builder": ["MAL-2026-2"]})
    monkeypatch.setattr(script, "run", in_process(tools, capsys, world))
    monkeypatch.setattr(script.cli_search_step, "__defaults__", (script.run, tools.which))
    monkeypatch.setattr(script, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=osv)))      # 查 OSV 的那一步不联网
    monkeypatch.setattr(sys, "argv", ["verify_newstd.py", "--out-dir", str(tmp_path), "--skip-github", "--x-backend", backend])
    code = script.main()
    summary = json.loads((tmp_path / "verify_newstd_summary.json").read_text(encoding="utf-8"))
    return code, summary, {s["step"]: s["status"] for s in summary["steps"]}


def timeline_only(monkeypatch) -> X.FakeTools:
    R2.with_cookies(monkeypatch)
    return X.FakeTools(installed=("twitter",)).on("twitter", "search", X.tw_err()).on(
        "twitter", "user-posts", X.tw_ok([X.tw_post(PID, HIT, screen="Polymarket")]))


def test_reading_timelines_instead_of_searching_is_degraded_not_passed(tmp_path, capsys, monkeypatch):
    code, summary, steps = run_verify_script(tmp_path, capsys, monkeypatch, timeline_only(monkeypatch), "twitter-cli")
    assert steps["x-cli-search"] == "degraded" and steps["github"] == "skipped", summary
    assert {v for k, v in steps.items() if k not in ("x-cli-search", "github")} == {"passed"}
    assert summary["result"] == "degraded" and code == 4
    assert "degraded" in capsys.readouterr().out


def test_a_real_site_search_still_passes_and_a_failure_still_wins(tmp_path, capsys, monkeypatch):
    code, summary, steps = run_verify_script(tmp_path / "a", capsys, monkeypatch, four_hits(), "opencli")
    assert (code, summary["result"], steps["x-cli-search"]) == (0, "passed_with_skips", "passed"), summary

    def no_osv(req):                                       # 别的步骤没通过：整体是 failed，不会被 degraded 盖住
        return httpx.Response(500) if req.url.host == "api.osv.dev" else TC.world(req)
    code, summary, steps = run_verify_script(tmp_path / "b", capsys, monkeypatch, timeline_only(monkeypatch), "twitter-cli", no_osv)
    assert steps["doctor"] == "failed" and steps["x-cli-search"] == "degraded" and (code, summary["result"]) == (1, "failed")


def test_a_fallback_whose_links_do_not_check_out_is_failed_not_degraded(tmp_path, capsys, monkeypatch):
    """钉住已有行为：核对不上的照旧是未通过，degraded 不是放宽。"""
    gone = in_process(timeline_only(monkeypatch), capsys, lambda req: httpx.Response(404))
    ok, detail = R2.verify_script().cli_search_step(tmp_path, "twitter-cli", run=gone)
    assert ok is False and detail["mode"] == "timeline_fallback" and detail["link_statuses"] == {"not_found": 1}


def test_a_check_that_reports_failure_after_writing_everything_is_not_a_pass(tmp_path, capsys):
    """4 条都核对完、写出来全是 ok，核对命令却以 1 退出：不算通过。去掉“退出码为 0”这个条件时，只有这条会失败。"""
    real = in_process(four_hits(), capsys)

    def failing(out, *args, env=None):
        code, text = real(out, *args)
        return (1 if "verify-links" in args else code), text
    ok, detail = R2.verify_script().cli_search_step(tmp_path, "opencli", run=failing)
    assert ok is False and detail["verify_links_exit_code"] == 1 and detail["link_statuses"] == {"ok": 4} and detail["matched_posts"] == 4


@pytest.mark.parametrize("second", [None, NOT_LOGGED_IN])
def test_a_broken_site_search_is_degraded_even_when_the_other_tool_is_logged_out(tmp_path, capsys, monkeypatch, second):
    """opencli 的站内搜索 404，twitter-cli 装着但没登录（或 Cookie 失效）：以前这一步记成 skipped，整体 passed_with_skips、退出码 0，
    比只装 opencli 时（degraded）还宽。1.1.0 同场景是 failed。"""
    if second is not None:
        R2.with_cookies(monkeypatch)
    code, summary, steps = run_verify_script(tmp_path, capsys, monkeypatch, two_tools("opencli", second), "auto")
    assert (steps["x-cli-search"], summary["result"], code) == ("degraded", "degraded", 4), summary


def test_a_broken_site_search_with_nothing_useful_in_the_timelines_is_failed(tmp_path, capsys):
    ok, detail = R2.verify_script().cli_search_step(tmp_path, "auto", run=in_process(two_tools("opencli", text="weather report"), capsys))
    assert ok is False and detail["matched_posts"] == 0 and detail["mode"] == "timeline_fallback"


@pytest.mark.parametrize("tools,what", [
    (lambda: opencli(X.oc_http(404)).on("opencli", "tweets", X.oc_not_logged_in()), "站内搜索不可用之后，读账号时才报没有登录"),
    (lambda: opencli(X.out([X.oc_post(PID, HIT)]), X.oc_not_logged_in()), "检索到一半会话失效"),
])
def test_exit_2_is_not_a_skip_once_the_tool_has_answered(tmp_path, capsys, tools, what):
    """退出码 2、文字里也有“没有登录”，但工具明明用过了：不是“本机没有可用的工具”。"""
    used = tools()                                         # 只装了这一个：真要是“没有可用的工具”，就会记成跳过
    ok, detail = R2.verify_script().cli_search_step(tmp_path, "opencli", run=in_process(used, capsys), which=used.which)
    assert detail["exit_code"] == 2 and ok is False, what


FIRST_ANSWERS = {"退出码 66": X.oc_err("EMPTY_RESULT", "twitter search returned no data"), "空的列表": X.out([]),
                 "这个词没有成": X.oc_err("COMMAND_EXEC", "Twitter API response payload is malformed")}


@pytest.mark.parametrize("backend", ["auto", "opencli"])
@pytest.mark.parametrize("first", FIRST_ANSWERS.values(), ids=FIRST_ANSWERS)
def test_an_empty_answer_is_an_answer_too(tmp_path, capsys, monkeypatch, backend, first):
    """第一个词搜到 0 条，第二个词时会话失效：工具明明用上了。以前看的是结果文件在不在，0 条时不写文件，就记成“本机没有可用的工具”，
    整体以退出码 0 结束。"""
    tools = opencli(first, X.oc_not_logged_in())
    code, summary, steps = run_verify_script(tmp_path, capsys, monkeypatch, tools, backend)
    assert steps["x-cli-search"] == "failed" and summary["result"] == "failed" and code == 1, summary
    assert tools.subs() == [("opencli", "search")] * 2


@pytest.mark.parametrize("backend", ["auto", "opencli"])
def test_a_tool_that_never_answered_is_still_a_skip(tmp_path, capsys, monkeypatch, backend):
    """对照：一开始就没登录，一次检索也没有做成。"""
    tools = opencli(X.oc_not_logged_in())
    code, summary, steps = run_verify_script(tmp_path, capsys, monkeypatch, tools, backend)
    assert steps["x-cli-search"] == "skipped" and summary["result"] == "passed_with_skips" and code == 0, summary
    assert tools.subs() == [("opencli", "search")]


def test_only_a_machine_without_any_usable_tool_is_skipped(tmp_path, capsys, monkeypatch):
    """auto 只用排在最前面的工具：它没登录、另一个好好的，不能说成“本机没有可用的工具”而跳过。"""
    def tools(second):
        return X.FakeTools().on("agent-reach", "doctor", X.agent_reach("OpenCLI")).on("opencli", "search", X.oc_not_logged_in()) \
            .on("twitter", "search", second)
    script = R2.verify_script()
    assert script.X_TOOLS == {tool: cb.TOOLS[tool] for tool in cb.BACKENDS}
    step = script.cli_search_step
    R2.with_cookies(monkeypatch)
    ok, detail = step(tmp_path / "a", "auto", run=in_process(tools(X.tw_ok([X.tw_post(PID, HIT)])), capsys))
    assert ok is False and detail["exit_code"] == 2 and "opencli 没有登录" in detail["reason"] and "本机还有 twitter-cli" in detail["reason"]
    ok, detail = step(tmp_path / "b", "auto", run=in_process(tools(NOT_LOGGED_IN), capsys))
    assert ok is None and "登录" in detail["reason"]        # 两个都没登录：确实没有可用的，才是跳过
    ok, detail = step(tmp_path / "c", "auto", run=in_process(X.FakeTools(installed=()), capsys))
    assert ok is None and detail["exit_code"] == 2


@pytest.mark.parametrize("backend,installed,reason", [
    ("opencli", ("opencli",), ""), ("twitter-cli", ("twitter",), ""), ("twitter-cli", (), ""),                  # 空的：跳过
    ("opencli", ("opencli", "twitter"), "opencli 没有登录"), ("twitter-cli", ("opencli", "twitter"), "twitter-cli 没有登录"),
    ("twitter-cli", ("opencli",), "twitter-cli 没有安装"), ("opencli", ("twitter",), "opencli 没有安装"),
])
def test_a_named_tool_that_cannot_be_used_is_a_skip_only_when_no_other_is_installed(tmp_path, capsys, backend, installed, reason):
    """点名用哪个就只用哪个：不会为了弄清另一个能不能用，擅自去用它的登录会话。但本机还装着另一个，就不能说“没有可用的工具”而跳过。"""
    tools = X.FakeTools(installed=installed).on("opencli", "search", X.oc_not_logged_in())
    ok, detail = R2.verify_script().cli_search_step(tmp_path, backend, run=in_process(tools, capsys), which=tools.which)
    assert ok is (False if reason else None) and detail["exit_code"] == 2 and detail["backend"] == backend, detail
    other = "twitter-cli" if backend == "opencli" else "opencli"
    if reason:
        assert reason in detail["reason"] and f"本机还有 {other}" in detail["reason"]
    else:
        assert "本机没有可用的工具" in detail["reason"] and other not in detail["reason"]
    assert {exe for exe, _ in tools.subs()} <= {"opencli" if backend == "opencli" else "twitter"}


def test_naming_a_logged_out_tool_does_not_end_as_passed(tmp_path, capsys):
    """整个脚本：以前是 passed_with_skips、退出码 0。"""
    with pytest.MonkeyPatch.context() as mp:
        code, summary, steps = run_verify_script(tmp_path, capsys, mp, X.FakeTools(installed=("opencli", "twitter")), "twitter-cli")
    assert (steps["x-cli-search"], summary["result"], code) == ("failed", "failed", 1), summary


def test_script_and_readme_say_when_the_step_is_skipped():
    script = (TC.ROOT / "scripts" / "verify_newstd.py").read_text(encoding="utf-8").split("from __future__")[0]
    for text in (script, README.split("## 复现验证")[1].split("## 常见问题")[0]):
        assert "没装，或装着的都没登录" in text and "站内搜索不可用时不会记" in text and "检索到一半才报没登录" in text


def test_readme_no_longer_says_that_releases_are_unverified():
    """两次发布之后都用 wheel 装过、跑过，发版步骤也执行过两次：“发布之后补验”已经过时。"""
    assert "补验" not in README and "pip install <文件名>.whl` 安装。" in README


def test_script_and_readme_describe_the_degraded_result():
    script = (TC.ROOT / "scripts" / "verify_newstd.py").read_text(encoding="utf-8").split("from __future__")[0]
    part = README.split("## 复现验证")[1].split("## 常见问题")[0]
    for text in (script, part):
        assert "degraded" in text and "退出码" in text and "4" in text and "条数等于命中" in text


# ================================================================ 11 README 写的重试次数和等待时间与代码一致

def always_limited(tmp_path, capsys, *args) -> tuple[int, list[float]]:
    """对方一直回 429、要求等 900 秒：这条命令发了几个请求，每次等多久（只看 10 秒以上的，不算限速的间隔）。"""
    waits: list[float] = []
    world = Asked(lambda n, req: httpx.Response(429, headers={"Retry-After": "900"}))
    R2.run(list(args), tmp_path, capsys, transport=world, sleep=waits.append)
    return len(world.log), [w for w in waits if w >= 10]


def test_the_readme_states_how_often_and_how_long_we_really_wait(tmp_path, capsys, monkeypatch):
    """以前写“按对方给的时间等待后重试，次数有限”：对方要求等 900 秒时，实际每次只等 60 秒就再问，而且是每一条都这样来一遍。"""
    monkeypatch.setenv("X_BEARER_TOKEN", "FAKE_X_TOKEN_abc123XYZ")
    monkeypatch.setenv("NOTION_TOKEN", "FAKE_NOTION_TOKEN_abc123")
    monkeypatch.setenv("NOTION_PARENT_ID", "FAKE_PARENT_abc123")
    links = tmp_path / "links.txt"
    links.write_text("".join(f"https://x.com/sample_user/status/{pid}\n" for pid in R2.PIDS[:3]), encoding="utf-8")
    page = str(TC.ROOT / "tests" / "fixtures" / "sample_article.mhtml")
    assert always_limited(tmp_path, capsys, "x", "batch", str(links)) == (3 * 5, [60] * 3 * 4)
    assert always_limited(tmp_path, capsys, "x", "search", "--query", "a", "--query", "b") == (5, [60] * 4)      # 官方 API
    assert always_limited(tmp_path, capsys, "x", "save", TC.URL, "--html", page, "--to", "notion") == (5, [60] * 4)
    assert always_limited(tmp_path, capsys, "github", "search", "--timeframe", "5m") == (5, [120] * 4)
    part = README.split("- 任何途径下都不发帖")[1].split("- 不克隆、不安装")[0]
    for phrase in ("立刻停", "最多请求 5 次", "最多等 60 秒", "GitHub 是 120 秒", "不会等满", "按每一条算", "`x batch`", "`github collect`"):
        assert phrase in part, phrase
    assert "次数有限" not in part


def test_github_collect_waits_as_long_as_it_is_told_before_one_more_round():
    from pm_information.github.collect import GitHub
    from pm_information.http import Http
    waits: list[float] = []
    world = Asked(lambda n, req: httpx.Response(429, headers={"Retry-After": "900"}))
    http = Http(transport=httpx.MockTransport(world), max_wait=120.0, sleep=waits.append)
    assert GitHub(http, "token-for-test", sleep=waits.append).get("/repos/a/b")[0] == 429
    assert len(world.log) == 10 and waits == [120] * 4 + [900] + [120] * 4
    part = README.split("- 任何途径下都不发帖")[1].split("- 不克隆、不安装")[0]
    assert "再试一轮" in part and "约 1 小时" in part


# ================================================================ 12 几条命令同时写同一个输出目录

GO_TOGETHER = '''
import sys, time
from pathlib import Path
work, me = Path(sys.argv[1]), sys.argv[2]

def ready():                                               # 导入完成后等一声令下，几个进程一起开始
    (work / (me + ".ready")).touch()
    while not (work / "go").exists():
        time.sleep(0.002)
'''
BATCH = GO_TOGETHER + '''
import httpx
import test_cli as TC
from pm_information import cli
ready()
sys.exit(cli.main(["--out-dir", str(work / "out"), "x", "batch", str(work / (me + ".txt"))],
                  transport=httpx.MockTransport(TC.world), sleep=lambda seconds: None))
'''
SAME_FILE = GO_TOGETHER + '''
from pm_information.store import write_atomic
ready()
for _ in range(60):
    write_atomic(work / "results" / "same.csv", me * 50000)
'''


def together(tmp_path, script: str, names) -> list[tuple[int, str]]:
    """每个名字启动一个真实的进程，都准备好了再一起开始。返回每个进程的（退出码，标准错误）。"""
    (tmp_path / "together.py").write_text(script, encoding="utf-8")
    running = [start([str(tmp_path / "together.py"), str(tmp_path), name], tmp_path) for name in names]
    try:
        deadline = time.monotonic() + 60
        while not all((tmp_path / f"{name}.ready").exists() for name in names) and time.monotonic() < deadline \
                and all(p.poll() is None for p in running):
            time.sleep(0.01)
        (tmp_path / "go").touch()
        errors = [p.communicate(timeout=60)[1] for p in running]
    finally:
        for p in running:
            if p.poll() is None:
                p.kill()
                p.communicate()
    return [(p.returncode, err) for p, err in zip(running, errors)]


def test_commands_saving_at_the_same_time_lose_nothing(tmp_path, capsys):
    """例如 cron 的任务还没做完，又手工执行了一条。以前清单是不加锁的读、改、写，后写的把先写的盖掉：正文还在磁盘上，清单里却没有，
    证据包、路线归类和钱包提取都看不到它，几条命令却都以退出码 0 结束。"""
    ids = {name: [str(1900000000000000000 + n * 1000 + i) for i in range(30)] for n, name in enumerate("abc")}
    for name, some in ids.items():
        (tmp_path / f"{name}.txt").write_text("".join(f"https://x.com/sample_user/status/{i}\n" for i in some), encoding="utf-8")
    done = together(tmp_path, BATCH, ids)
    everything = sorted(i for some in ids.values() for i in some)
    folder = tmp_path / "out" / "store"
    assert sorted(json.loads((folder / "manifest.json").read_text(encoding="utf-8"))) == everything
    assert [code for code, _ in done] == [0, 0, 0], done
    assert sorted(p.name for p in (folder / "docs").iterdir()) == sorted(f"{i}.{kind}" for i in everything for kind in ("json", "md"))
    # 没有留下临时文件；锁文件是空的，不会被当成内容
    assert {p.name for p in folder.iterdir()} == {"docs", "manifest.json", ".lock"} and (folder / ".lock").read_bytes() == b""
    code, out = R2.run(["evidence", "build"], tmp_path, capsys)
    assert code == 0 and "来自 90 份资料" in out.out, out.err


def test_several_processes_writing_one_file_do_not_trip_over_each_other(tmp_path):
    """结果表这类整份重写的文件：留下后写完的那一份，而且总是完整的。以前临时文件名是固定的，会互相拿走。"""
    done = together(tmp_path, SAME_FILE, "abc")
    assert [code for code, _ in done] == [0, 0, 0], done
    assert [p.name for p in (tmp_path / "results").iterdir()] == ["same.csv"]
    text = (tmp_path / "results" / "same.csv").read_text(encoding="utf-8")
    assert len(text) == 50000 and len(set(text)) == 1


@pytest.mark.parametrize("problem", [KeyboardInterrupt(), OSError(errno.ENOSPC, "No space left on device")], ids=["中断", "磁盘满"])
def test_a_write_that_fails_leaves_the_old_file_and_nothing_else(tmp_path, monkeypatch, problem):
    """临时文件名带进程号，下一次不会再盖住它：没换上去的要当场删掉。"""
    def fails(*_args):
        raise problem
    write_atomic(tmp_path / "a.json", "old")
    monkeypatch.setattr(store_mod.os, "replace", fails)
    with pytest.raises(type(problem)):
        write_atomic(tmp_path / "a.json", "new")
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"] and (tmp_path / "a.json").read_text(encoding="utf-8") == "old"


def test_an_evidence_file_is_replaced_as_a_whole(tmp_path):
    """它以前是直接在原处改写的：写到一半出错，原来那份就没有了；同时有人在读，读到的是半份。"""
    path = tmp_path / "evidence" / "evidence.jsonl"
    evidence.write_jsonl([{"id": "E-1-001", "snippet": "old"}], path)
    with pytest.raises(UnicodeEncodeError):
        evidence.write_jsonl([{"id": "E-1-001", "snippet": "half a character: \ud83d"}], path)
    assert evidence.load_jsonl(path)["E-1-001"]["snippet"] == "old" and [p.name for p in path.parent.iterdir()] == [path.name]


HOLD_THE_LOCK = '''
import sys, time
from pathlib import Path
from pm_information.store import write_lock
with write_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(60)
'''


@pytest.mark.parametrize("name", ["manifest.json", "notion_state.json"])
def test_saving_waits_for_the_lock_and_a_killed_process_gives_it_up(tmp_path, make_http, name):
    store = Store(tmp_path)
    client = NotionClient(make_http(TN.FakeNotion()), "test-token-value", state_path=store.root / "notion_state.json")
    save, args = {"manifest.json": (store.save, ()), "notion_state.json": (client.save, ("parent-id",))}[name]
    holder = start(["-c", HOLD_THE_LOCK, str(store.root)], tmp_path)
    try:
        assert holder.stdout.readline().strip() == "locked", holder.communicate(timeout=5)
        saving = threading.Thread(target=save, args=(TW.post("101", "text"), *args), daemon=True)
        saving.start()
        saving.join(0.3)
        assert saving.is_alive() and [p.name for p in store.root.iterdir()] == [".lock"]
        holder.kill()                                      # kill -9：来不及做任何收尾
        saving.join(20)
        assert not saving.is_alive() and list(json.loads((store.root / name).read_text(encoding="utf-8"))) == ["101"]
    finally:
        holder.kill()
        holder.communicate()


def is_locked(folder) -> bool:
    import fcntl
    if not (folder / ".lock").exists():
        return False
    with open(folder / ".lock", "ab") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def test_nothing_is_locked_while_we_wait_for_the_network(tmp_path, capsys, make_http):
    """钉住：锁只包住读写本地文件的那一小步。等对方回答时也占着锁，别的命令就要干等几分钟。"""
    folder, locked = tmp_path / "out" / "store", []

    def watch(answer):
        def world(*request):
            locked.append(is_locked(folder))
            return answer(*request)
        return world
    links = tmp_path / "links.txt"
    links.write_text("".join(f"https://x.com/sample_user/status/{i}\n" for i in (PID, PID2, PID3)), encoding="utf-8")
    assert R2.run(["x", "batch", str(links)], tmp_path, capsys, transport=watch(TC.world))[0] == 0
    client = NotionClient(make_http(watch(TN.FakeNotion())), "test-token-value", state_path=folder / "notion_state.json")
    assert client.save(TN.big_doc(250), "parent-id").action == "created"
    assert (folder / ".lock").exists() and len(locked) == 3 + 4 and not any(locked)


@pytest.mark.parametrize("answer", [None, 502], ids=["正常", "建页的回应丢了"])
def test_pushes_at_the_same_time_each_keep_their_own_page(tmp_path, make_http, answer):
    """推送一条要好几个请求，这期间另外两条命令也各推送完一条，标题还相同。以前只在开头读一次记录：写回时把别人的盖掉，下次再推送就建出
    第二个页面；建页的结果不确定、按标题去找时，又会把别人刚建的页面认成自己的，正文就不写了。"""
    server, state = TN.FakeNotion(), tmp_path / "store" / "notion_state.json"
    first, *others = docs = [replace(TN.big_doc(n), doc_id=doc_id) for doc_id, n in (("101", 120), ("102", 3), ("103", 3))]

    def push(doc, handler=server) -> str:
        return NotionClient(make_http(handler), "test-token-value", state_path=state).save(doc, "parent-id").action

    def meanwhile(req):
        if req.method != "GET" and others:                 # 建页时一次，接着的那个请求（追加内容，或者按标题去找）时又一次
            assert push(others.pop(0)) == "created"
            if answer and req.url.path == "/v1/pages":
                return httpx.Response(answer)
        return server(req)
    assert push(first, meanwhile) == "created" and not others
    remembered = json.loads(state.read_text(encoding="utf-8"))
    assert sorted(remembered) == ["101", "102", "103"] and len({e["page_id"] for e in remembered.values()}) == 3
    assert all(e["done"] and len(server.pages[e["page_id"]]) == e["total"] for e in remembered.values())
    assert [push(doc) for doc in docs] == ["exists"] * 3 and len(server.pages) == 3


def test_without_file_locks_saving_works_as_before(tmp_path, monkeypatch):
    """Windows 上没有 fcntl：不加锁，也不能因此用不了。"""
    code = "import sys; sys.modules['fcntl'] = None; from pm_information import cli, store; print(store.fcntl)"
    child = start(["-c", code], tmp_path)
    assert child.communicate(timeout=60)[0].strip() == "None" and child.returncode == 0
    monkeypatch.setattr(store_mod, "fcntl", None)
    store = Store(tmp_path)
    assert store.save(TW.post("101", "text")).action == "created" and list(store.manifest()) == ["101"]
    assert {p.name for p in store.root.iterdir()} == {"docs", "manifest.json"}


@pytest.mark.parametrize("number,works", [(errno.ENOLCK, True), (errno.EOPNOTSUPP, True), (errno.ENOSYS, True), (errno.EIO, False)])
def test_a_disk_that_does_not_support_locks_can_still_be_written_to(tmp_path, monkeypatch, number, works):
    """有的网络盘不支持文件锁：和没有 fcntl 一样，不加锁照常存。别的错误不能当成这种情况放过去。"""
    def flock(*_args):
        raise OSError(number, os.strerror(number))
    monkeypatch.setattr(store_mod.fcntl, "flock", flock)
    store = Store(tmp_path)
    if works:
        assert store.save(TW.post("101", "text")).action == "created" and list(store.manifest()) == ["101"]
        return
    with pytest.raises(OSError):
        store.save(TW.post("101", "text"))
    assert store.manifest() == {}


def test_readme_says_what_may_run_at_the_same_time():
    part = README.split("## 输出文件与字段")[1].split("## 复现验证")[0]
    for phrase in ("同时执行", "`out/store/.lock`", "`fcntl`", "不加锁", "`wallets export`", "后写完的", "两个页面"):
        assert phrase in part, phrase
    account = README.split("**保护账号的四个限制。**")[1].split("\n")[0]
    assert "每条命令各算各的" in account and "不要同时执行" in account
