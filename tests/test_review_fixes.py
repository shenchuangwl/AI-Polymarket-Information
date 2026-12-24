"""独立审查发现的问题的回归测试：错误处理、边界数据、密钥脱敏。每个测试在修复前都会失败。全部离线。"""

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

import test_cli as TC
import test_github as TG
import test_notion as TN
from fixtures import build as B
from pm_information import cli
from pm_information.github import collect, report, risk
from pm_information.http import Http
from pm_information.importers.markdown import parse_markdown
from pm_information.log import redact
from pm_information.notion.client import NotionError
from pm_information.x import search as xsearch
from pm_information.x.saved_html import parse_saved_html

ROOT = Path(__file__).resolve().parents[1]
ME, PID = "sample_user", "1900000000000000001"


# ---------------------------------------------------------------- Notion

class FuzzyNotion(TN.FakeNotion):
    """搜索像真实接口那样做模糊匹配，并带回标题属性。"""

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/search":
            q = set(json.loads(req.content)["query"].lower().split())
            hits = [{"id": pid, "parent": self.parents[pid],
                     "properties": {"title": {"type": "title", "title": [{"plain_text": t}]}}}
                    for pid, t in self.titles.items() if q & set(t.lower().split())]
            self.log.append(("POST", "/v1/search"))
            return httpx.Response(200, json={"results": hits})
        return super().__call__(req)


def test_uncertain_page_create_does_not_adopt_another_page_under_the_same_parent(client_factory):
    """建页请求返回 503 且页面没建成；搜索（模糊匹配）返回同一父页面下另一条帖子的页面：不能把它当成刚建的页面。"""
    server = FuzzyNotion()
    first = TN.big_doc(3)
    first.doc_id, first.title = "1900000000000000002", "Long one part 1"
    client = client_factory(server)
    old = client.save(first, "parent-id")
    before = list(server.pages[old.page_id])
    for nth in (1, 2, 3, 4):                               # 这条帖子的建页请求全部 503，什么都没建
        server.fault("POST", "/v1/pages$", nth, lambda s, r: httpx.Response(503))
    with pytest.raises(NotionError):
        client.save(TN.big_doc(3), "parent-id")
    assert server.pages[old.page_id] == before and len(server.pages) == 1


def test_uncertain_page_create_is_remembered_before_counting_blocks(client_factory):
    """页面其实已建好、响应丢了，接着数块数又失败：页面编号要已经记下，重跑时续写，不建第二个页面。"""
    server = FuzzyNotion()

    def created_but_503(s, req):
        s._create(json.loads(req.content))
        return httpx.Response(503)
    server.fault("POST", "/v1/pages$", 1, created_but_503)
    server.fault("GET", "/children$", 1, lambda s, r: httpx.Response(502))      # 数块数的那次读取失败
    client = client_factory(server)
    with pytest.raises(NotionError):
        client.save(TN.big_doc(120), "parent-id")
    outcome = client.save(TN.big_doc(120), "parent-id")
    assert len(server.pages) == 1 and len(server.pages[outcome.page_id]) == 128


@pytest.fixture
def client_factory(make_http, tmp_path):
    from pm_information.notion.client import NotionClient

    def factory(server, **kw):
        http = make_http(server, min_interval={"api.notion.com": 1 / 3}, max_retries=0, **kw)
        return NotionClient(http, "test-token-value", state_path=tmp_path / "notion_state.json")
    return factory


def test_notion_outage_and_bad_token_are_reported_with_the_right_exit_code(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("NOTION_TOKEN", "FAKE_NOTION_TOKEN_abc123XYZ")
    monkeypatch.setenv("NOTION_PARENT_ID", "fake-parent-page-id")

    def world(status):
        def handler(req):
            if req.url.host == "api.notion.com":
                return httpx.Response(status, json={"message": "x"})
            return TC.world(req)
        return handler
    code, out = TC.run(["x", "save", TC.URL, "--to", "notion"], tmp_path, transport=world(503), capsys=capsys)
    assert code == 3 and "接口不可用" in out.err and "找不到 NOTION_PARENT_ID" not in out.err
    code, out = TC.run(["x", "save", TC.URL, "--to", "notion"], tmp_path, transport=world(401), capsys=capsys)
    assert code == 2 and "NOTION_TOKEN" in out.err and "找不到 NOTION_PARENT_ID" not in out.err
    assert "FAKE_NOTION_TOKEN_abc123XYZ" not in out.err + out.out


# ---------------------------------------------------------------- GitHub 采集

def test_collector_does_not_keep_transient_failures_as_final_results(make_http, tmp_path):
    """限速的 403、目录树的 502 都是暂时的：不能存成 blocked 或“完整记录”，下次执行要重新采集。"""
    server = TG.FakeGitHub()
    state = {"limited": True, "tree_down": True}

    def flaky(req):
        path = req.url.path
        if path == "/repos/arch/ived" and state["limited"]:
            return httpx.Response(403, headers={"Retry-After": "1"},
                                  json={"message": "You have exceeded a secondary rate limit"})
        if "/git/trees/" in path and state["tree_down"]:
            return httpx.Response(502)
        return server(req)
    gh = collect.GitHub(make_http(flaky, max_retries=0), "tok-for-test", sleep=lambda s: None)
    cands = [{"full_name": "new/name", "category": "strategy", "sources": ["seed"]},
             {"full_name": "arch/ived", "category": "strategy", "sources": ["search"]}]
    recs = {r["requested"]: r for r in collect.collect_all(gh, cands, tmp_path, TG.CFG, now=TG.NOW)}
    assert recs["arch/ived"]["status"] == "error"                      # 不是 blocked
    assert recs["new/name"]["status"] == "error" and "trees" in recs["new/name"]["collect_note"]
    state.update(limited=False, tree_down=False)
    recs = {r["requested"]: r for r in collect.collect_all(gh, cands, tmp_path, TG.CFG, now=TG.NOW)}
    assert recs["arch/ived"]["status"] == "archived"
    assert (recs["new/name"]["status"], recs["new/name"]["level"]) == ("ok", "deep")
    assert "5m up/down" in recs["new/name"]["readme"]


def test_real_403_is_still_recorded_as_blocked(make_http, tmp_path):
    gh = collect.GitHub(make_http(lambda req: httpx.Response(403, json={"message": "Repository access blocked"})),
                        "tok-for-test", sleep=lambda s: None)
    rec = collect.collect_meta(gh, {"full_name": "dmca/repo"})
    assert rec["status"] == "blocked"


def _collect_cli(tmp_path, capsys, handler, names=("a/one", "b/two")):
    out = tmp_path / "out" / "github"
    out.mkdir(parents=True)
    (out / "candidates.json").write_text(json.dumps({"timeframe": "5m", "candidates": [
        {"full_name": n, "category": "strategy", "sources": ["search"]} for n in names]}), encoding="utf-8")
    return TC.run(["github", "collect"], tmp_path, transport=handler, capsys=capsys)


def test_github_collect_exit_code_reflects_failures(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "FAKE_GITHUB_TOKEN_abc123XYZ")
    code, out = _collect_cli(tmp_path / "a", capsys, lambda req: httpx.Response(401, json={"message": "Bad credentials"}))
    assert code == 2 and "GITHUB_TOKEN" in out.err
    code, out = _collect_cli(tmp_path / "b", capsys, lambda req: httpx.Response(500))
    assert code == 3
    server = TG.FakeGitHub()

    def half(req):
        return httpx.Response(500) if req.url.path.startswith("/repos/b/two") else server(req)
    code, out = _collect_cli(tmp_path / "c", capsys, half, names=("new/name", "b/two"))
    assert code == 4 and "1 个仓库" in out.err


def test_request_spacing_holds_when_many_callers_arrive_together():
    """多个线程同时来取号：每个请求都要排到前一个之后至少一个间隔。用不前进的时钟模拟“大家同时到”。"""
    waits: list[float] = []
    http = Http(transport=httpx.MockTransport(lambda r: httpx.Response(200)), min_interval={"api.github.com": 0.5},
                sleep=waits.append, clock=lambda: 100.0)
    for _ in range(5):
        http._throttle("api.github.com")
    assert sorted(waits) == [0.5, 1.0, 1.5, 2.0]


# ---------------------------------------------------------------- 评估

def test_r07_is_not_passed_when_vulnerabilities_were_not_assessed(make_http):
    def osv(n_ids, detail_status=200, detail=None):
        def handler(req):
            if req.url.path.endswith("/querybatch"):
                qs = json.loads(req.content)["queries"]
                return httpx.Response(200, json={"results": [
                    {"vulns": [{"id": f"GHSA-{i:04d}"} for i in range(n_ids)]} if "version" in q else {} for q in qs]})
            if detail_status != 200:
                return httpx.Response(detail_status)
            vid = req.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=detail if detail is not None else
                                  {"database_specific": {"severity": "CRITICAL" if vid.endswith("0039") else "LOW"}})
        return handler
    rec = TG.record(manifests={"requirements.txt": "pandas==2.2.0\n"})

    def r07(handler):
        result = report.evaluate_all([rec], TG.REQS, TG.CFG, TG.ROUTES, make_http(handler, max_retries=0),
                                     timeframe="5m", now=TG.NOW)
        return next(r for r in result["g"]["good/bot"]["rules"] if r["rule"] == "R-07")
    assert r07(osv(40))["result"] == "fail"                            # 第 40 个才是严重漏洞：也要查到
    assert r07(osv(1, detail_status=503))["result"] == "conditional"   # 查不到严重程度：不能判通过
    vector_only = {"severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}
    assert r07(osv(1, detail=vector_only))["result"] == "conditional"  # 只有向量、没有等级：不能判通过
    assert r07(osv(2))["result"] == "pass"                             # 都查到了、都不是高危：通过


def test_odd_manifests_do_not_abort_the_evaluation(make_http):
    poetry = ('[tool.poetry.dependencies]\npython = "^3.11"\nrequests = "2.31.0"\n'
              'numpy = [{version = "1.26.0", python = "<3.12"}, {version = "2.0.0", python = ">=3.12"}]\n')
    deps = {d["name"]: d["version"] for d in risk.parse_dependencies({"pyproject.toml": poetry})}
    assert deps["requests"] == "2.31.0" and "numpy" in deps
    assert risk.parse_dependencies({"package.json": "[1, 2]"}) == []
    assert risk.parse_dependencies({"pyproject.toml": '[project]\ndependencies = [{name = "x"}, "httpx==0.27.0"]\n'}) \
        == [{"ecosystem": "PyPI", "name": "httpx", "version": "0.27.0", "pinned": True, "manifest": "pyproject.toml"}]
    odd = TG.record(requested="odd/bot", full_name="odd/bot", html_url="https://github.com/odd/bot",
                    manifests={"package.json": json.dumps({"scripts": "echo hi", "dependencies": ["a"]}),
                               "pyproject.toml": poetry})
    assert collect.pick_source_files(odd, 5, 200000)                   # scripts 是字符串时不崩
    result = report.evaluate_all([TG.record(), odd], TG.REQS, TG.CFG, TG.ROUTES,
                                 make_http(TG.osv_server()), timeframe="5m", now=TG.NOW)
    assert set(result["g"]) == {"good/bot", "odd/bot"}


def test_failed_malware_detail_lookup_is_not_reported_as_a_malicious_package(make_http):
    def handler(req):
        if req.url.path.endswith("/querybatch"):
            qs = json.loads(req.content)["queries"]
            return httpx.Response(200, json={"results": [
                {"vulns": [{"id": "MAL-2026-0001"}]} if "version" not in q else {} for q in qs]})
        return httpx.Response(503)                                     # 详情查不到
    deps = risk.parse_dependencies({"package.json": json.dumps({"dependencies": {"axios": "^1.7.0"}})})
    osv = risk.osv_query(make_http(handler, max_retries=0), deps, "https://api.osv.dev/v1")
    assert osv["malicious"] == []
    assert [c["name"] for c in osv["compromised"]] == ["axios"] and osv["compromised"][0]["lookup_failed"]
    verdict = risk.malware_scan(TG.record(manifests={"package.json": json.dumps({"dependencies": {"axios": "^1.7.0"}})}),
                                deps, osv, TG.CFG, lambda *a, **k: "")
    assert verdict["verdict"] == "review"


# ---------------------------------------------------------------- X：批量、检索、链接

def test_batch_keeps_what_it_fetched_when_one_link_fails(tmp_path, capsys):
    links = tmp_path / "links.txt"
    links.write_text("\n".join(f"https://x.com/u/status/190000000000000000{i}" for i in (1, 2, 3, 4)), encoding="utf-8")

    def flaky(req):
        if req.url.host == "publish.x.com" and req.url.params["url"].endswith("3"):
            raise httpx.ConnectError("connection refused")
        if req.url.host == "publish.x.com" and req.url.params["url"].endswith("4"):
            return httpx.Response(200, json=[])                        # 200，但内容不是对象
        return TC.world(req)
    code, out = TC.run(["x", "batch", str(links)], tmp_path, transport=flaky, capsys=capsys)
    assert code == 4
    docs = sorted(p.name for p in (tmp_path / "out" / "store" / "docs").glob("*.json"))
    assert docs == ["1900000000000000001.json", "1900000000000000002.json"]
    rows = xsearch_rows(tmp_path / "out" / "x" / "batch_results.csv")
    assert [r["status"] for r in rows] == ["ok", "ok", "error", "error"]

    def down(req):
        raise httpx.ConnectError("connection refused")
    code, out = TC.run(["x", "verify-links", str(links)], tmp_path / "down", transport=down, capsys=capsys)
    assert code == 3                                                   # 全部连不上：接口不可用
    assert len(xsearch_rows(tmp_path / "down" / "out" / "x" / "verify_links.csv")) == 4


def xsearch_rows(path: Path) -> list[dict]:
    import csv
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def test_paid_search_results_are_written_even_if_a_later_query_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "FAKE_X_TOKEN_abc123XYZ")

    def api(req):
        if req.url.host == "api.x.com":
            if req.url.params["query"] == "second query":
                return httpx.Response(503)
            return httpx.Response(200, json={"data": [{"id": "1900000000000000009", "author_id": "7",
                                                       "text": "first query hit", "created_at": "2026-12-01T00:00:00Z"}],
                                             "includes": {"users": [{"id": "7", "username": "someone"}]}})
        return TC.world(req)
    code, out = TC.run(["x", "search", "--query", "first query", "--query", "second query"], tmp_path, transport=api,
                       capsys=capsys)
    assert code == 3 and "second query" in out.err
    rows = xsearch_rows(tmp_path / "out" / "x" / "search_results.csv")
    assert [r["post_id"] for r in rows] == ["1900000000000000009"]
    assert "FAKE_X_TOKEN_abc123XYZ" not in out.err + out.out


def test_x_api_outage_is_exit_3(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "FAKE_X_TOKEN_abc123XYZ")

    def api(req):
        return httpx.Response(429 if req.url.host == "api.x.com" else 404, headers={"Retry-After": "0"})
    code, out = TC.run(["x", "save", TC.URL, "--adapter", "api"], tmp_path, transport=api, capsys=capsys)
    assert code == 3 and "接口不可用" in out.err


def test_github_search_failures_are_not_reported_as_argument_errors(tmp_path, capsys):
    code, out = TC.run(["github", "search", "--timeframe", "5m"], tmp_path,
                       transport=lambda req: httpx.Response(500), capsys=capsys)
    assert code == 3
    code, out = TC.run(["github", "search", "--timeframe", "5m"], tmp_path,
                       transport=lambda req: httpx.Response(200, text="<html>gateway</html>"), capsys=capsys)
    assert code == 3 and "参数错误" not in out.err
    with pytest.raises(SystemExit) as e:                               # 真正的参数错误还是 2
        TC.run(["github", "search", "--timeframe", "7m"], tmp_path)
    assert e.value.code == 2


def test_links_with_markdown_or_trailing_punctuation_are_still_posts(tmp_path):
    f = tmp_path / "links.txt"
    f.write_text("- [帖子](https://x.com/u/status/1900000000000000001)\n"
                 "看这条 https://x.com/u/status/1900000000000000002。\n"
                 "<https://x.com/u/status/1900000000000000003>\n"
                 "https://x.com/u/status/1900000000000000004.\n"
                 "“https://x.com/u/status/1900000000000000005”\n"
                 "https://x.com/u/status/1900000000000000006?s=20\n", encoding="utf-8")
    links = xsearch.read_links(f)
    assert [xsearch.parse_x_url(u).post_id for u in links] == [f"190000000000000000{i}" for i in range(1, 7)]


def test_saved_page_with_unrecognised_structure_is_not_marked_full():
    body = f'<div data-testid="someNewTextContainer"><span>the text moved here</span></div>'
    art = (f'<article data-testid="tweet"><a href="/{ME}/status/{PID}"><time datetime="2026-03-02T09:30:00.000Z">'
           f'Mar 2</time></a><div data-testid="User-Name"><span>Sample Author</span><span>@{ME}</span></div>{body}'
           f'</article>')
    doc = parse_saved_html(B.page(art), target_id=PID)
    assert doc.blocks == [] and doc.completeness == "partial"
    assert any("没有解析出" in w for w in doc.warnings)
    no_container = B.page(B.article(ME, PID, "Title", B.para(B.span("x"))).replace("longformRichTextComponent", "renamed"))
    doc = parse_saved_html(no_container, target_id=PID)
    assert doc.completeness == "partial"


# ---------------------------------------------------------------- 配置、脱敏、导入、引用检查、旧命令

def test_dotenv_can_be_switched_off_so_the_no_token_check_cannot_spend_money(tmp_path, capsys, monkeypatch):
    (tmp_path / ".env").write_text("X_BEARER_TOKEN=FAKE_X_TOKEN_from_dotenv_123\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PM_INFO_NO_DOTENV", "1")
    calls = []

    def api(req):
        calls.append(req.url.host)
        return httpx.Response(200, json={"data": []})
    code, out = TC.run(["x", "search", "--query", "a b", "--query", "c d"], tmp_path, transport=api, capsys=capsys)
    assert code == 2 and "--links" in out.err and calls == []
    script = (ROOT / "scripts" / "verify_newstd.py").read_text(encoding="utf-8")
    assert "PM_INFO_NO_DOTENV" in script                               # 验证脚本的“无令牌”步骤要用这个开关


@pytest.mark.parametrize("text", [
    "X_BEARER_TOKEN=AAAAsecretvalue123456",
    "export NOTION_TOKEN=abcd1234secretvalue",
    "GITHUB_TOKEN: abcd1234secretvalue",
    '{"token": "abcd1234secretvalue"}',
    '{"access_token":"abcd1234secretvalue", "password": "abcd1234secretvalue"}',
    "Authorization: Basic abcd1234secretvalue==",
    "Authorization: token abcd1234secretvalue",
    "GET https://user:abcd1234secretvalue@example.com/path",
    "https://example.com/api?key=abcd1234secretvalue&x=1",
])
def test_redaction_patterns_cover_common_secret_shapes(text):
    out = redact(text)
    assert "secretvalue" not in out and "***" in out


def test_all_known_secret_variables_are_registered_at_startup(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("NOTION_TOKEN", "plain value/with+odd chars 9Z")          # 没有任何可识别前缀的值
    assert TC.run(["routes"], tmp_path, capsys=capsys)[0] in (0, 2, 4)
    assert redact("x plain value/with+odd chars 9Z y") == "x *** y"
    assert "plain" not in redact("u=plain%20value%2Fwith%2Bodd%20chars%209Z")    # URL 编码后的写法也要挡住


def test_front_matter_with_full_width_colon_keeps_the_source_url():
    meta, _ = parse_markdown("---\n来源：https://example.com/a?b=1\n作者：张三\n日期：2026-12-01 10:30\n---\n\n正文。\n")
    assert meta["url"] == "https://example.com/a?b=1" and meta["author_name"] == "张三"
    assert meta["published_at"].startswith("2026-12-01")
    meta, _ = parse_markdown("---\nsource: https://example.com/c\n---\n\n正文。\n")
    assert meta["url"] == "https://example.com/c"


def test_unclosed_code_fence_is_reported_by_the_citation_check():
    from pm_information import evidence
    ev = {"E-000001-001": {"snippet": "fee is 5 percent"}}
    text = "结论一：手续费 5 [E-000001-001]\n\n```\n示例\n\n没有出处的结论，数字 99\n"
    res = evidence.check(text, ev)
    assert not res.ok and any("代码块" in p for p in res.problems)
    closed = "结论一：手续费 5 [E-000001-001]\n\n```\n示例\n```\n"
    assert evidence.check(closed, ev).ok


def test_legacy_script_respects_to_local_written_with_an_equals_sign(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("save_url", ROOT / "x_to_notion" / "save_url.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = {}
    monkeypatch.setattr("pm_information.cli.main", lambda args: seen.setdefault("args", args) and 0)
    monkeypatch.setenv("NOTION_TOKEN", "FAKE_NOTION_TOKEN_abc123XYZ")
    monkeypatch.setenv("NOTION_PARENT_ID", "fake-parent-page-id")
    monkeypatch.chdir(tmp_path)
    mod.main([TC.URL, "--to=local"])
    assert seen["args"].count("--to") == 0 and "notion" not in seen["args"]
    seen.clear()
    mod.main([TC.URL])
    assert seen["args"][-2:] == ["--to", "notion"]                    # 没写 --to 时保持原来的行为
