"""第三轮独立审查的回归测试，按主题排列。除了注明“钉住已有行为”的几处，每个测试在修复前都会失败。

全部离线：第三方工具是假的执行器，网络是 httpx.MockTransport；登录信息之类的值都是用乘法拼出来的假值。
opencli 的出错样例（X.oc_err）照 OpenCLI 1.8.6 源码里的真实形状现造：标准输出是空的，标准错误里是一段 YAML。
"""

import json

import httpx
import pytest

import test_review_round2 as R2
import test_wallet_leads as TW
from pm_information import wallets

W2, W4 = TW.W2, TW.W4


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
