"""钱包线索：展开帖子里的短链接，认出 Polymarket 个人主页，再把用户名换成钱包地址。网络全部模拟。"""

import csv
import io
import json

import httpx
import pytest

from pm_information import cli, config, wallets
from pm_information.model import Block, Document, Span
from pm_information.store import Store

W1 = "0x" + "ab12" * 10                 # 写在正文里的地址
W2 = "0x" + "cd34" * 10                 # 短链接指向 /profile/<地址>
W3 = "0x" + "ef56" * 10                 # 短链接指向 /@<地址>-<数字>
W4 = "0x" + "9a8b" * 10                 # 用户名 sample-trader 查到的地址
SEARCH = "https://gamma-api.polymarket.com/public-search"

TARGETS = {
    "aaa111": f"https://polymarket.com/profile/{W2}",
    "bbb222": f"https://polymarket.com/@{W3}-1766020654989?via=share",
    "ccc333": "https://polymarket.com/zh/@Sample-Trader",
    "ddd444": "https://polymarket.com/event/btc-updown-5m-1792333500",
    "eee555": "https://example.org/some/page",
    "fff666": "https://polymarket.com/@nobody-here",
    "ggg777": "https://polymarket.com/@twins",
}
PROFILES = {
    "sample-trader": [{"name": "sample-trader.fan", "proxyWallet": "0x" + "11" * 20},
                      {"name": "Sample-Trader", "proxyWallet": W4.upper().replace("0X", "0x")}],
    "nobody-here": [{"name": "nobody-here-2", "proxyWallet": "0x" + "22" * 20}],
    "twins": [{"name": "twins", "proxyWallet": "0x" + "33" * 20}, {"name": "TWINS", "proxyWallet": "0x" + "44" * 20}],
}


class World:
    """t.co 只回 301 加 Location；公开的用户搜索按名字回几条。别的主机一概不该被访问。"""

    def __init__(self, broken: set[str] | None = None, meta_refresh: set[str] | None = None):
        self.calls: list[str] = []
        self.broken = broken or set()
        self.meta_refresh = meta_refresh or set()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        self.calls.append(f"{host}{path}")
        if host == "t.co":
            code = path.strip("/")
            if code in self.broken:
                raise httpx.ConnectError("connection refused")
            if code not in TARGETS:
                return httpx.Response(404)
            if code in self.meta_refresh:
                return httpx.Response(200, text=f'<head><noscript><META http-equiv="refresh" content="0;URL={TARGETS[code]}">'
                                                '</noscript><title>x</title></head>')
            return httpx.Response(301, headers={"Location": TARGETS[code]})
        if host == "gamma-api.polymarket.com" and path == "/public-search":
            return httpx.Response(200, json={"profiles": PROFILES.get(req.url.params["q"].lower(), [])})
        raise AssertionError(f"不该访问 {host}{path}：短链接只读第一跳，不跟过去")


def post(doc_id: str, text: str, links: list[str] = (), status: str = "ok") -> Document:
    spans = [Span(text)] + [Span("link", link=u, kind="link") for u in links]
    return Document(doc_id=doc_id, source_type="x_post", url=f"https://x.com/someone/status/{doc_id}", status=status,
                    author_handle="someone", published_at="2026-12-20T00:00:00Z", blocks=[Block("paragraph", spans)])


def fill_store(tmp_path, docs) -> None:
    store = Store(tmp_path / "out")
    for d in docs:
        store.save(d)


def run(args, tmp_path, world, capsys):
    code = cli.main(["--out-dir", str(tmp_path / "out"), *args], transport=httpx.MockTransport(world),
                    sleep=lambda seconds: None)
    return code, capsys.readouterr()


def read_csv(path) -> list[dict]:
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


# ---------------------------------------------------------------- 纯函数

def test_short_links_come_from_text_and_link_spans_of_ok_documents_only():
    docs = [post("1", "see https://t.co/aaa111 and https://t.co/aaa111, also http://t.co/bbb222.", ["https://t.co/ccc333"]),
            post("2", "gone https://t.co/zzz999", status="unavailable"),
            post("3", "not short: https://t.com/abc https://example.org/t.co/abc")]
    docs.append(Document(doc_id="4", source_type="x_post", url="https://x.com/someone/status/4",
                         blocks=[Block("paragraph", [Span("glued https://t.co/ddd444"), Span("next piece")])]))
    found = wallets.short_links(docs)
    assert list(found) == ["https://t.co/aaa111", "https://t.co/bbb222", "https://t.co/ccc333", "https://t.co/ddd444"]
    assert [d.doc_id for d in found["https://t.co/aaa111"]] == ["1"]


@pytest.mark.parametrize("url, expected", [
    (f"https://polymarket.com/profile/{W2}", ("wallet", W2)),
    (f"https://polymarket.com/profile/{W2.upper().replace('0X', '0x')}/", ("wallet", W2)),
    (f"https://polymarket.com/@{W3}-1766020654989?via=share", ("wallet", W3)),
    (f"https://www.polymarket.com/@{W3}", ("wallet", W3)),
    ("https://polymarket.com/@Sample-Trader", ("handle", "Sample-Trader")),
    ("https://polymarket.com/zh/@Sample-Trader?tab=positions", ("handle", "Sample-Trader")),
    ("https://polymarket.com/zh-hant/@x_1.y", ("handle", "x_1.y")),
    ("https://polymarket.com/@0x1d0034134e339a309700ff2d34e99fa2d48b031", ("handle", "0x1d0034134e339a309700ff2d34e99fa2d48b031")),
    ("https://polymarket.com/event/btc-updown-5m-1792333500", None),
    ("https://polymarket.com/", None),
    ("https://polymarket.com.evil.example/@Sample-Trader", None),
    ("https://example.org/@Sample-Trader", None),
    ("not a url", None),
])
def test_profile_ref_recognises_addresses_and_handles_on_polymarket_only(url, expected):
    assert wallets.profile_ref(url) == expected


def test_expand_reads_the_first_hop_only(make_http):
    world = World(meta_refresh={"ccc333"})
    http = make_http(world)
    assert wallets.expand(http, "https://t.co/aaa111") == TARGETS["aaa111"]
    assert wallets.expand(http, "https://t.co/ccc333") == TARGETS["ccc333"]          # 200 加 meta refresh 的写法也认
    assert wallets.expand(http, "https://t.co/nope00") is None                       # 404：没有这个短链接
    assert world.calls == ["t.co/aaa111", "t.co/ccc333", "t.co/nope00"]              # 没有跟到目标主机去


def test_expand_refuses_links_that_are_not_short_links(make_http):
    world = World()
    with pytest.raises(ValueError):
        wallets.expand(make_http(world), "https://example.org/aaa111")
    assert world.calls == []


def test_resolve_handle_needs_exactly_one_exact_name(make_http):
    http = make_http(World())
    assert wallets.resolve_handle(http, SEARCH, "Sample-Trader") == (W4, "resolved")       # 大小写不同也算同名，地址统一成小写
    assert wallets.resolve_handle(http, SEARCH, "nobody-here") == (None, "not_found")      # 只有名字相近的，不算
    assert wallets.resolve_handle(http, SEARCH, "twins") == (None, "ambiguous")            # 两个同名的，不猜


def test_resolve_handle_rejects_malformed_addresses(make_http):
    def world(req):
        return httpx.Response(200, json={"profiles": [{"name": "odd", "proxyWallet": "0x1234"}]})
    assert wallets.resolve_handle(make_http(world), SEARCH, "odd") == (None, "not_found")


# ---------------------------------------------------------------- 命令行

def docs_for_cli():
    return [post("101", f"wallet {W1} did well, profile https://t.co/aaa111", ["https://t.co/bbb222"]),
            post("102", "top trader https://t.co/ccc333 market https://t.co/ddd444 blog https://t.co/eee555"),
            post("103", "who https://t.co/fff666 and https://t.co/ggg777 again https://t.co/aaa111")]


def test_export_without_flags_makes_no_request_and_keeps_the_old_file(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    world = World()
    code, out = run(["wallets", "export"], tmp_path, world, capsys)
    assert code == 0 and world.calls == []
    rows = (tmp_path / "out" / "wallets" / "wallet_mentions.csv").read_text(encoding="utf-8").splitlines()
    assert rows[0] == "wallet,source_url,source_type,author,published_at,context,first_seen_at"
    assert [r.split(",")[0] for r in rows[1:]] == [W1]
    assert not (tmp_path / "out" / "wallets" / "wallet_leads.csv").exists()


def test_expand_links_adds_wallets_found_behind_short_links(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    world = World()
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, world, capsys)
    assert code == 0
    assert sorted(c for c in world.calls) == sorted(f"t.co/{k}" for k in TARGETS)                # 每个短链接只问一次，不查用户名
    leads = read_csv(tmp_path / "out" / "wallets" / "wallet_leads.csv")
    assert list(leads[0]) == wallets.LEAD_FIELDS
    got = {(r["wallet"], r["via"]) for r in leads}
    assert got == {(W1, "text"), (W2, "link"), (W3, "link")}
    w2 = [r for r in leads if r["wallet"] == W2]
    assert {r["source_url"] for r in w2} == {"https://x.com/someone/status/101", "https://x.com/someone/status/103"}
    assert w2[0]["profile_url"] == TARGETS["aaa111"] and w2[0]["short_link"] == "https://t.co/aaa111"
    profiles = read_csv(tmp_path / "out" / "wallets" / "profile_links.csv")
    by_handle = {r["handle"]: r for r in profiles if r["handle"]}
    assert by_handle["Sample-Trader"]["status"] == "handle_not_resolved" and by_handle["Sample-Trader"]["wallet"] == ""
    assert "短链接 7 个" in out.out and "个人主页 5 个" in out.out and "--resolve-profiles" in out.out
    # 旧文件照旧，只有正文里写明的地址
    old = (tmp_path / "out" / "wallets" / "wallet_mentions.csv").read_text(encoding="utf-8").splitlines()
    assert [r.split(",")[0] for r in old[1:]] == [W1]


def test_resolve_profiles_turns_handles_into_wallets_and_reports_the_rest(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    world = World()
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, world, capsys)         # 隐含 --expand-links
    assert code == 0
    leads = read_csv(tmp_path / "out" / "wallets" / "wallet_leads.csv")
    assert {(r["wallet"], r["via"], r["handle"]) for r in leads} == {
        (W1, "text", ""), (W2, "link", ""), (W3, "link", ""), (W4, "profile", "Sample-Trader")}
    profiles = {r["handle"] or r["wallet"]: r["status"] for r in read_csv(tmp_path / "out" / "wallets" / "profile_links.csv")}
    assert profiles == {W2: "wallet_in_link", W3: "wallet_in_link", "Sample-Trader": "resolved",
                        "nobody-here": "not_found", "twins": "ambiguous"}
    assert world.calls.count("gamma-api.polymarket.com/public-search") == 3
    assert "查到钱包 1 个" in out.out and "没查到 1 个" in out.out and "同名多个 1 个" in out.out
    txt = (tmp_path / "out" / "wallets" / "wallet_leads.txt").read_text(encoding="utf-8").split()
    assert txt == sorted({W1, W2, W3, W4})


def test_second_run_uses_the_cache_and_asks_nothing_again(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    first = World()
    assert run(["wallets", "export", "--resolve-profiles"], tmp_path, first, capsys)[0] == 0
    second = World()
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, second, capsys)
    assert code == 0 and second.calls == []
    assert "新展开 0 个" in out.out
    cache = json.loads((tmp_path / "out" / "wallets" / "link_cache.json").read_text(encoding="utf-8"))
    assert cache["links"]["https://t.co/aaa111"] == TARGETS["aaa111"] and cache["handles"]["sample-trader"]["wallet"] == W4


def test_failed_links_are_counted_and_retried_next_time(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, World(broken={"aaa111"}), capsys)
    assert code == 0 and "失败 1 个" in out.out
    leads = read_csv(tmp_path / "out" / "wallets" / "wallet_leads.csv")
    assert W2 not in {r["wallet"] for r in leads} and W3 in {r["wallet"] for r in leads}
    world = World()
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, world, capsys)            # 失败的不进缓存，下次再试
    assert code == 0 and world.calls == ["t.co/aaa111"]
    assert W2 in {r["wallet"] for r in read_csv(tmp_path / "out" / "wallets" / "wallet_leads.csv")}


def test_every_link_failing_is_reported_as_service_unavailable(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, World(broken=set(TARGETS)), capsys)
    assert code == 3 and "短链接" in out.err
    assert (tmp_path / "out" / "wallets" / "wallet_leads.csv").exists()                         # 已有的结果先写出再报错


def test_max_links_limits_new_requests_and_says_how_many_were_left(tmp_path, capsys):
    fill_store(tmp_path, docs_for_cli())
    world = World()
    code, out = run(["wallets", "export", "--expand-links", "--max-links", "3"], tmp_path, world, capsys)
    assert code == 0 and len(world.calls) == 3 and "还有 4 个没有展开" in out.out


def test_excluded_contract_addresses_do_not_become_leads(tmp_path, capsys, monkeypatch):
    contract = config.load_config()["wallets"]["exclude"][1]
    monkeypatch.setitem(TARGETS, "aaa111", f"https://polymarket.com/profile/{contract}")
    fill_store(tmp_path, docs_for_cli())
    code, out = run(["wallets", "export", "--expand-links"], tmp_path, World(), capsys)
    assert code == 0
    assert contract not in {r["wallet"] for r in read_csv(tmp_path / "out" / "wallets" / "wallet_leads.csv")}


def test_profile_links_written_out_in_full_are_used_without_expanding(tmp_path, capsys):
    fill_store(tmp_path, [post("201", "follow https://polymarket.com/@Sample-Trader, and", [f"https://polymarket.com/@{W3}-17"])])
    world = World()
    code, out = run(["wallets", "export", "--resolve-profiles"], tmp_path, world, capsys)
    assert code == 0 and world.calls == ["gamma-api.polymarket.com/public-search"]               # 没有短链接可展开
    leads = read_csv(tmp_path / "out" / "wallets" / "wallet_leads.csv")
    assert {(r["wallet"], r["via"], r["short_link"]) for r in leads} == {
        (W3, "text", ""), (W3, "link", ""), (W4, "profile", "")}          # 地址写在链接里：按正文提取本来就认，两种来源都记

