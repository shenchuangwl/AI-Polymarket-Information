"""第三轮独立审查的回归测试，按主题排列。除了注明“钉住已有行为”的几处，每个测试在修复前都会失败。

全部离线：第三方工具是假的执行器，网络是 httpx.MockTransport；登录信息之类的值都是用乘法拼出来的假值。
opencli 的出错样例（X.oc_err）照 OpenCLI 1.8.6 源码里的真实形状现造：标准输出是空的，标准错误里是一段 YAML。
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time

import httpx
import pytest

import test_cli as TC
import test_github as TG
import test_review_round2 as R2
import test_wallet_leads as TW
from fixtures import xcli as X
from pm_information import cli, wallets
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


def test_nothing_more_is_asked_anywhere_once_the_short_link_service_limits_us(tmp_path, capsys):
    TW.fill_store(tmp_path, [TW.post("101", "a https://t.co/aaa111 b https://polymarket.com/@Sample-Trader")])
    world = Asked(lambda n, req: httpx.Response(429))
    code, out = export(tmp_path, capsys, world)
    assert code == 3 and world.log == ["t.co/aaa111"]      # 停就是停：也不再去查用户名
    assert profile_statuses(tmp_path) == {"Sample-Trader": "handle_not_resolved"}


@pytest.mark.parametrize("answer", [lambda n, req: httpx.Response(403), lambda n, req: httpx.Response(503)])
@pytest.mark.parametrize("docs,flag", [(R2.many_links(40), "--expand-links"), (handles(10), "--resolve-profiles")])
def test_three_refusals_or_server_errors_in_a_row_stop_the_run(tmp_path, capsys, docs, flag, answer):
    TW.fill_store(tmp_path, docs)
    world = Asked(answer)
    code, out = export(tmp_path, capsys, world, flag)
    assert code == 3 and len(world.log) == 3 and "连续 3 次" in out.err and "HTTP" in out.err
    assert R2.wallet_file(tmp_path, "wallet_leads.csv").is_file()
    assert R2.cache_of(tmp_path) == {"links": {}, "handles": {}}


def test_an_unreachable_service_is_given_up_after_three_links(tmp_path, capsys):
    TW.fill_store(tmp_path, R2.many_links(40))
    world = Asked(refuse_connection)
    code, out = export(tmp_path, capsys, world, "--expand-links")
    assert code == 3 and len(set(world.log)) == 3 and "连续 3 次" in out.err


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


def github_collect(tmp_path, capsys, *args, stop_on: str):
    """采集两个仓库，读到 stop_on 时模拟 Ctrl-C。"""
    server = TG.FakeGitHub()

    def handler(req):
        if req.url.path == stop_on:
            raise KeyboardInterrupt
        return server(req)
    folder = tmp_path / "out" / "github"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "candidates.json").write_text(json.dumps({"timeframe": "5m", "candidates": [
        {"full_name": n, "category": "strategy", "sources": ["search"]} for n in ("new/name", "b/two")]}), encoding="utf-8")
    return R2.run(["github", "collect", *args], tmp_path, capsys, transport=handler, cfg="[github]\nworkers = 1\n")


def test_github_collect_resumes_unless_everything_is_being_refreshed(tmp_path, capsys):
    code, out = github_collect(tmp_path, capsys, stop_on="/repos/b/two")
    assert code == 1 and "保留" in interrupted_note(out) and "接着做" in interrupted_note(out)
    code, out = github_collect(tmp_path, capsys, "--refresh", stop_on="/repos/b/two")
    assert code == 1 and "从头开始" in interrupted_note(out)      # 带着 --refresh 重新执行，就是全部重新采集
    code, out = github_collect(tmp_path / "none", capsys, stop_on="/repos/new/name")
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


def terminate_while_busy(tmp_path, command: str) -> tuple[int, str, int]:
    """启动真实的子进程，等它卡在第三方工具或网络上，发 SIGTERM。返回（退出码，标准错误，它启动的工具进程号）。"""
    script, flag = tmp_path / "child.py", tmp_path / "busy"
    script.write_text(CHILD, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(TC.ROOT / "src"), str(TC.ROOT / "tests")]),
           "PM_INFO_NO_DOTENV": "1", "PM_INFO_NO_AGENT_REACH": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    child = subprocess.Popen([sys.executable, "-B", str(script), str(tmp_path), str(flag), command], cwd=tmp_path, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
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
