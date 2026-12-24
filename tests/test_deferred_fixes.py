"""上一轮审查里延后处理的次要问题的回归测试。每个测试在修复前都会失败。全部离线。"""

import json
import threading
import time

import httpx
import pytest

import test_cli as TC
import test_github as TG
from pm_information import config, evidence, wallets
from pm_information.github import collect, report
from pm_information.http import Cancelled, Http
from pm_information.model import Block, Document, Span


# ---------------------------------------------------------------- 2 等限速时可以中断

def test_http_backoff_wait_can_be_interrupted():
    http = Http(transport=httpx.MockTransport(lambda r: httpx.Response(503, headers={"Retry-After": "30"})),
                max_retries=2)
    threading.Timer(0.2, http.stop.set).start()
    t0 = time.monotonic()
    with pytest.raises(Cancelled):
        http.get("https://api.github.com/anything")
    assert time.monotonic() - t0 < 5                                     # 没有把 30 秒等完


def test_interrupt_during_a_rate_limit_wait_returns_promptly_and_cancels_the_rest(tmp_path):
    """采集线程在等限速重置（真实情况最长约一小时）时主线程收到中断：正在等的马上放弃，没开始的不再请求。"""
    server = TG.FakeGitHub()
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path.startswith("/repos/new/name"):
            return server(req)
        reset = str(int(time.time()) + 20)                               # 其余仓库全部被限速：按接口的提示要等 20 多秒
        return httpx.Response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset},
                              json={"message": "API rate limit exceeded"})
    gh = collect.GitHub(Http(transport=httpx.MockTransport(handler), max_retries=0), "tok-for-test")
    cands = [{"full_name": n, "category": "strategy", "sources": ["search"]}
             for n in ("new/name", "b/two", "c/three", "d/four", "e/five", "f/six")]
    cfg = {**TG.CFG, "github": {**TG.CFG["github"], "workers": 2}}

    def interrupt(_msg: str) -> None:                                    # 第一个仓库采集完、另外两个线程都在等的时候按下 Ctrl-C
        deadline = time.monotonic() + 3
        while len([p for p in seen if p in ("/repos/b/two", "/repos/c/three")]) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        raise KeyboardInterrupt

    outcome: list[BaseException] = []

    def work() -> None:
        try:
            collect.collect_all(gh, cands, tmp_path, cfg, now=TG.NOW, progress=interrupt)
        except BaseException as exc:                                     # noqa: BLE001 - 这里就是要接住中断
            outcome.append(exc)
    t = threading.Thread(target=work, daemon=True)
    t0 = time.monotonic()
    t.start()
    t.join(10)
    assert not t.is_alive(), "中断后还在等限速重置"
    assert isinstance(outcome[0], KeyboardInterrupt) and time.monotonic() - t0 < 10
    time.sleep(0.3)
    assert not any(p.startswith(("/repos/d/four", "/repos/e/five", "/repos/f/six")) for p in seen)   # 没开始的不再请求
    assert collect.load_record(tmp_path, "new/name")["status"] == "ok"   # 已完成的部分保留


# ---------------------------------------------------------------- 3 证据包与引用检查

def _post(doc_id: str, *texts: str) -> Document:
    return Document(doc_id=doc_id, source_type="x_post", url=f"https://x.com/u/status/{doc_id}", author_handle="u",
                    blocks=[Block("paragraph", [Span(t)]) for t in texts])


def test_hash_without_a_space_is_a_conclusion_not_a_heading():
    ev = {"E-1-001": {"snippet": "fee is 5 percent"}}
    res = evidence.check("# 标题\n\n#标签 手续费 7 [E-1-001]\n#没有出处的结论\n####### 七个井号不是标题\n#\n", ev)
    assert res.conclusions == 3 and len(res.problems) == 3               # 只有“# 加空格”才算标题
    assert "数字 7" in res.problems[0] and "没有证据编号" in res.problems[1]


def test_documents_with_more_than_999_blocks_keep_every_block():
    doc = _post("1900000000000000001", *[f"paragraph number {i} of a very long document" for i in range(1, 1006)])
    items = evidence.build([doc])
    assert len(items) == 1005 and len({i["id"] for i in items}) == 1005   # 原来第 999 条以后的被悄悄丢掉
    assert items[-1]["id"].endswith("-1005") and items[998]["id"].endswith("-999")
    ev = {i["id"]: i for i in items}
    assert evidence.check(f"- 第 1005 段 [{items[-1]['id']}]\n", ev).ok   # 四位序号也能被引用


def test_evidence_ids_depend_only_on_the_document_itself():
    """两份资料编号的后 6 位相同：以前后加入的那份会让已有编号变掉。现在编号只取决于资料自己。"""
    a, b = _post("1900000000000123456", "first document text"), _post("1800000000000123456", "second document text")
    alone = evidence.build([a])[0]["id"]
    assert evidence.build([b, a])[1]["id"] == alone == evidence.build([a, b])[0]["id"]
    assert alone == "E-1900000000000123456-001" and evidence.CITE.findall(f"x [{alone}]") == [alone]
    both = {i["id"]: i for i in evidence.build([a, b])}
    assert len(both) == 2
    with pytest.raises(ValueError, match="冲突"):                         # 去掉符号后相同的两个编号：明确报错，不悄悄合并
        evidence.build([_post("md-ab12", "some text here"), _post("md_ab12", "other text here")])


def test_old_short_ids_in_existing_documents_still_resolve_when_unambiguous():
    a, b = _post("1900000000000123456", "fee is 5 percent"), _post("1800000000000654321", "other 9 words")
    ev = {i["id"]: i for i in evidence.build([a, b])}
    assert evidence.check("- 手续费 5 [E-123456-001]\n", ev).ok           # 旧式编号（后 6 位）：只对应一份资料时照常通过
    assert not evidence.check("- 手续费 6 [E-123456-001]\n", ev).ok       # 数字照样要核对
    clash = {i["id"]: i for i in evidence.build([a, _post("1800000000000123456", "other 5 words")])}
    res = evidence.check("- 手续费 5 [E-123456-001]\n", clash)
    assert not res.ok and "多份资料" in res.problems[0]


# ---------------------------------------------------------------- 4 钱包清单

def test_explorer_token_and_tx_links_are_not_wallets_and_upper_case_prefix_is_recognised():
    cfg = config.load_config()
    wallet, token, holder = "0x" + "ab12" * 10, "0x" + "cd34" * 10, "0x" + "ef56" * 10
    doc = Document(doc_id="1", source_type="x_post", url="https://x.com/u/status/1", author_handle="u", blocks=[
        Block("paragraph", [Span(f"wallet 0X{wallet[2:].upper()} bought; token page https://polygonscan.com/token/{token} "
                                 f"and https://polygonscan.com/tx/{token}"),
                            Span("holder", link=f"https://polygonscan.com/token/{token}?a={holder}"),
                            Span("addr", link=f"https://polygonscan.com/address/{holder}")])])
    rows = wallets.extract([doc], cfg)
    assert [r["wallet"] for r in rows] == [wallet, holder]               # 代币合约不算钱包；持有人参数和 /address/ 算
    assert all(wallets.is_wallet(r["wallet"]) for r in rows)


# ---------------------------------------------------------------- 5 改名的仓库只评估一次；--manual 先校验

def test_a_renamed_repository_listed_under_both_names_is_evaluated_once(tmp_path):
    old = TG.record(requested="Old/Name", full_name="new/name", renamed_from="Old/Name",
                    html_url="https://github.com/new/name", sources=["seed"])
    new = TG.record(requested="new/name", full_name="new/name", html_url="https://github.com/new/name")
    records = [old, TG.record(), new]
    result = report.evaluate_all(records, TG.REQS, TG.CFG, TG.ROUTES, None, timeframe="5m", now=TG.NOW)
    assert sorted(result["key"]["strategy"]) == ["good/bot", "new/name"]         # 只占一个重点项目名额
    assert sorted(result["g"]) == ["good/bot", "new/name"] and "Old/Name" not in result["f"]
    assert result["duplicates"] == {"Old/Name": "new/name"}
    rows = {r["sources"]: r for r in report.f01_rows(records, result, TG.CFG) if r["full_name"] == "new/name"}
    assert rows["seed"]["complete"] == "no" and "同一个仓库" in rows["seed"]["gates"]   # 另一条在评分表里写明原因
    assert rows["search"]["complete"] == "yes"
    paths = report.write_reports(tmp_path, records, result, TG.CFG)
    assert len([k for k in paths if k.startswith("project:")]) == 2
    focused = report.evaluate_all(records, TG.REQS, {**TG.CFG, "github": {**TG.CFG["github"], "key_strategy": 0}},
                                  TG.ROUTES, None, timeframe="5m", now=TG.NOW, focus=["old/name"])
    assert focused["key"]["strategy"] == ["new/name"]                            # 点名用旧名字也找得到


def _evaluate_with_manual(tmp_path, capsys, manual_text: str):
    out = tmp_path / "out" / "github"
    (out / "raw").mkdir(parents=True, exist_ok=True)
    (out / "candidates.json").write_text(json.dumps({"timeframe": "5m", "candidates": [
        {"full_name": "good/bot", "category": "strategy", "sources": ["search"]}]}), encoding="utf-8")
    collect.save_record(tmp_path / "out", TG.record())
    manual = tmp_path / "manual.json"
    manual.write_text(manual_text, encoding="utf-8")
    return TC.run(["github", "evaluate", "--offline", "--manual", str(manual)], tmp_path, capsys=capsys)


def test_manual_review_file_is_validated_before_any_output_is_rewritten(tmp_path, capsys):
    code, out = _evaluate_with_manual(tmp_path, capsys, json.dumps({"good/bot": {"malware_verdict": "clean", "reason": "读过"}}))
    assert code == 0, out.err
    before = {p.name: p.read_bytes() for p in (tmp_path / "out" / "github").iterdir() if p.is_file()}
    for bad in (json.dumps({"good/bot": {"malware_verdict": "safe"}}),               # 不认识的结论词
                json.dumps({"good/bot": "clean"}), json.dumps(["good/bot"]), "{not json"):
        code, out = _evaluate_with_manual(tmp_path, capsys, bad)
        assert code == 2 and "参数错误" in out.err, bad
        after = {p.name: p.read_bytes() for p in (tmp_path / "out" / "github").iterdir() if p.is_file()}
        assert after == before                                                       # 一个输出文件都没有被改写
    assert "clean" in out.err or "review" in out.err or "JSON" in out.err


# ---------------------------------------------------------------- 6 退出码和输入

def test_missing_or_non_utf8_link_lists_are_usage_errors(tmp_path, capsys):
    missing, latin = tmp_path / "none.txt", tmp_path / "latin.txt"
    latin.write_bytes("https://x.com/u/status/1900000000000000001 caf\xe9\n".encode("latin-1"))
    for path in (missing, latin):
        for args in (["x", "batch", str(path)], ["x", "verify-links", str(path)],
                     ["x", "search", "--timeframe", "5m", "--links", str(path)]):
            code, out = TC.run(args, tmp_path, capsys=capsys)
            assert code == 2 and "参数错误" in out.err and "链接清单" in out.err, args


def test_save_with_a_missing_html_file_is_a_usage_error(tmp_path, capsys):
    code, out = TC.run(["x", "save", TC.URL, "--html", str(tmp_path / "nope.mhtml")], tmp_path, capsys=capsys)
    assert code == 2 and "找不到" in out.err and "nope.mhtml" in out.err


def _with_config(tmp_path, text: str):
    f = tmp_path / "user.toml"
    f.write_text(text, encoding="utf-8")
    return ["--config", str(f)]


def test_broken_rule_files_are_usage_errors(tmp_path, capsys):
    rules = tmp_path / "my_routes.toml"
    for body, word in (("[[route]\nid = ", "TOML"),
                       ('[[route]]\nid = "A"\nname = "x"\nterms = [{ label = "l", weight = 1.0, pattern = "(" }]\n', "正则"),
                       ('[[route]]\nid = "A"\nname = "x"\nterms = [{ label = "l", weight = "heavy", pattern = "a" }]\n', "weight"),
                       ('[settings]\nmin_score = "two"\n', "min_score")):
        rules.write_text(body, encoding="utf-8")
        args = _with_config(tmp_path, f'[files]\nroutes = "{rules.as_posix()}"\n')
        code, out = TC.run([*args, "routes"], tmp_path, capsys=capsys)
        assert code == 2 and "参数错误" in out.err and word in out.err and "my_routes.toml" in out.err, body
    reqs = tmp_path / "my_requirements.toml"
    reqs.write_text('[[requirement]]\nreq_id = "X-01"\nevidence_terms = ["[unclosed"]\n', encoding="utf-8")
    args = _with_config(tmp_path, f'[files]\nrequirements = "{reqs.as_posix()}"\n')
    out_dir = tmp_path / "out" / "github"
    out_dir.mkdir(parents=True)
    (out_dir / "candidates.json").write_text(json.dumps({"timeframe": "5m", "candidates": [
        {"full_name": "good/bot", "category": "strategy", "sources": ["search"]}]}), encoding="utf-8")
    collect.save_record(tmp_path / "out", TG.record())
    code, out = TC.run([*args, "github", "evaluate", "--offline"], tmp_path, capsys=capsys)
    assert code == 2 and "正则" in out.err and "my_requirements.toml" in out.err


@pytest.mark.parametrize("text,key", [
    ('[x]\nmax_cost_usd = "a lot"\n', "x.max_cost_usd"),
    ('[x.cli]\nmin_interval_seconds = "fast"\n', "x.cli.min_interval_seconds"),
    ('[x.cli]\nenabled = "yes"\n', "x.cli.enabled"),
    ('[x.cli]\nfallback_accounts = "Polymarket"\n', "x.cli.fallback_accounts"),
    ('[x.cli.remote_queries]\n"5m" = "polymarket 5m"\n', "x.cli.remote_queries.5m"),
    ('[x.collect]\naccounts = [1, 2]\n', "x.collect.accounts"),
    ('[x]\nkeywords = "polymarket"\n', "x.keywords"),
    ('[x.keywords]\n"1h" = "one string"\n', "x.keywords.1h"),
    ('[github]\nworkers = "many"\n', "github.workers"),
    ('[github]\nworkers = true\n', "github.workers"),
    ('[notion]\nmax_text = [2000]\n', "notion.max_text"),
    ('[files]\nroutes = 5\n', "files.routes"),
    ('[x.term_variants]\n"5min" = "(unclosed"\n', "x.term_variants.5min"),
    ('[[x.collect.categories]]\nname = "n"\npattern = 7\n', "x.collect.categories"),
])
def test_wrong_types_and_bad_patterns_in_the_config_are_usage_errors(tmp_path, capsys, text, key):
    code, out = TC.run([*_with_config(tmp_path, text), "routes"], tmp_path, capsys=capsys)
    assert code == 2 and "参数错误" in out.err and key in out.err


def test_reasonable_overrides_still_load(tmp_path):
    f = tmp_path / "ok.toml"
    f.write_text('[x]\nmax_cost_usd = 2\nmin_interval_seconds = 1\n[x.keywords]\n"1h" = ["polymarket crypto 1h"]\n'
                 '[timeframes."1h"]\nseconds = 3600\nlabel = "1 小时"\n[x.cli]\nmin_interval_seconds = 7.5\n'
                 '[x.cli.remote_queries]\n"5m" = ["a", "b"]\n[x.collect]\naccounts = ["Some_User"]\n'
                 '[github.seeds]\nstrategy = []\n[my_own_section]\nanything = 1\n[general]\nmy_note = 5\n'
                 '[github.confidence]\nmy_flag = true\n', encoding="utf-8")
    cfg = config.load_config(f)
    assert cfg["x"]["max_cost_usd"] == 2 and cfg["x"]["keywords"]["1h"] == ["polymarket crypto 1h"]
    assert cfg["x"]["cli"]["min_interval_seconds"] == 7.5 and cfg["github"]["seeds"]["strategy"] == []


def test_github_search_keeps_candidates_found_before_the_rate_limit(tmp_path, capsys):
    asked: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/repositories":
            asked.append(req.url.params["q"])
            if len(asked) >= 3:                                              # 第 3 个检索词被限速
                return httpx.Response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "0"},
                                      json={"message": "API rate limit exceeded"})
            return httpx.Response(200, json={"items": [{"full_name": f"found/repo-{len(asked)}", "stargazers_count": 5}]})
        return TC.world(req)
    code, out = TC.run(["github", "search", "--timeframe", "5m"], tmp_path, transport=handler, capsys=capsys)
    assert code == 3 and "已写入" in out.err and len(asked) == 3
    saved = json.loads((tmp_path / "out" / "github" / "candidates.json").read_text(encoding="utf-8"))
    names = {c["full_name"] for c in saved["candidates"]}
    assert {"found/repo-1", "found/repo-2"} <= names and saved["partial"] is True and len(saved["queries"]) == 2


def test_env_file_handles_bom_export_and_trailing_comments(tmp_path):
    import codecs
    f = tmp_path / ".env"
    f.write_bytes(codecs.BOM_UTF8 + (
        'export A_TOKEN=first-value\nB_TOKEN = second-value   # 行尾注释\nC_TOKEN="quoted # not a comment"  # 真注释\n'
        "D_TOKEN='single # kept'\nE_TOKEN=has#hash-inside\nexport   F_TOKEN=\"x y\"\n# export G_TOKEN=1\n"
        "H_TOKEN=   # 只有注释\n9BAD=value\n").encode("utf-8"))
    env: dict[str, str] = {}
    loaded = config.load_env_file(f, env)
    assert env == {"A_TOKEN": "first-value", "B_TOKEN": "second-value", "C_TOKEN": "quoted # not a comment",
                   "D_TOKEN": "single # kept", "E_TOKEN": "has#hash-inside", "F_TOKEN": "x y"}
    assert loaded == list(env)
    bad = tmp_path / "latin.env"
    bad.write_bytes("A_TOKEN=caf\xe9\n".encode("latin-1"))
    with pytest.raises(config.ConfigError, match="UTF-8"):
        config.load_env_file(bad, {})


# ---------------------------------------------------------------- 7 Notion 的 2000 字符上限按 UTF-16 编码单元计

from pm_information.notion import blocks as nb                                    # noqa: E402

WIDE = "\U00020000"                                        # 基本平面以外的一个汉字：1 个字符，2 个 UTF-16 编码单元


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def test_notion_text_limit_counts_utf16_units_and_never_splits_a_pair():
    text = "a" + WIDE * 1500
    items = nb.rich_text([Span(text, bold=True)], 2000)
    chunks = [i["text"]["content"] for i in items]
    assert [_units(c) for c in chunks] == [1999, 1002] and "".join(chunks) == text    # 第 2000 个单元正好落在一对中间：整对挪到下一段
    assert all(c.encode("utf-8") for c in chunks) and all(i["annotations"]["bold"] for i in items)
    assert [len(i["text"]["content"]) for i in nb.rich_text([Span("x" * 4500)], 2000)] == [2000, 2000, 500]
    assert nb.rich_text([Span("")], 2000) == []


def test_notion_validation_and_title_use_the_same_unit():
    over = [{"json": {"children": [{"type": "paragraph", "paragraph": {"rich_text": [{"text": {"content": WIDE * 1500}}]}}]}}]
    assert len(nb.validate_requests(over)) == 1                                       # 1500 个字符，但是 3000 个编码单元
    doc = Document(doc_id="1", source_type="x_post", url="https://x.com/u/status/1", title=WIDE * 150)
    title = nb.page_title(doc)
    assert _units(title) <= 200 and title == WIDE * 100
    reqs = nb.build_requests(Document(doc_id="1", source_type="x_post", url="https://x.com/u/status/1",
                                      title=WIDE * 150, blocks=[Block("paragraph", [Span(WIDE * 3000)])]),
                             {"type": "page_id", "page_id": "p"})
    assert nb.validate_requests(reqs) == []


def test_a_huge_code_block_becomes_several_code_blocks():
    doc = Document(doc_id="1", source_type="markdown", blocks=[Block("code", [Span("line of code\n" * 20000)])])
    children = [c for c in nb.doc_to_blocks(doc) if c["type"] == "code"]
    assert [len(c["code"]["rich_text"]) for c in children] == [100, 30]               # 原来是一个块里 130 段，超过上限
    assert all(c["code"]["language"] == "plain text" for c in children)
    assert "".join(i["text"]["content"] for c in children for i in c["code"]["rich_text"]) == "line of code\n" * 20000
    assert nb.validate_requests(nb.build_requests(doc, {"type": "page_id", "page_id": "p"})) == []
