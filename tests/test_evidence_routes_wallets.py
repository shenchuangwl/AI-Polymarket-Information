from pm_information import config, evidence, routes, wallets
from pm_information.importers.markdown import import_markdown, parse_markdown
from pm_information.model import Block, Document, Span

MD = """---
source: https://x.com/sample_user/status/1900000000000000001
author: Sample Author
handle: sample_user
date: 2026-03-01
---
# 两边都买的做法

第一段有 **粗体** 和 [链接](https://example.org/a)，
同一段的第二行。

## 规则
- 当 YES + NO < 1 时两边都买，每套成本 0.95
- 持有到结算
1. 先买便宜的一边
2. 再买另一边

> 引用的一句话

| 参数 | 数值 |
|---|---|
| 份数 | 20 |

```
code line
```
"""


def md_doc(tmp_path, text=MD, name="note.md") -> Document:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return import_markdown(p)


def test_markdown_import_keeps_structure_and_source(tmp_path):
    doc = md_doc(tmp_path)
    assert (doc.url, doc.author_handle, doc.published_at) == ("https://x.com/sample_user/status/1900000000000000001",
                                                               "sample_user", "2026-03-01")
    assert doc.title == "两边都买的做法" and doc.doc_id.startswith("md-") and doc.completeness == "full"
    assert [b.type for b in doc.blocks] == ["heading1", "paragraph", "heading2", "bulleted", "bulleted", "numbered",
                                            "numbered", "quote", "paragraph", "paragraph", "code"]
    para = doc.blocks[1]
    assert para.text() == "第一段有 粗体 和 链接， 同一段的第二行。"
    assert [(s.text, s.bold, s.link) for s in para.spans][1:4:2] == [("粗体", True, None),
                                                                     ("链接", False, "https://example.org/a")]
    assert doc.blocks[9].text() == "份数 | 20"


def test_markdown_without_source_warns(tmp_path):
    doc = md_doc(tmp_path, "just a line\n")
    assert doc.url is None and doc.warnings and doc.title == "note"
    assert parse_markdown("```\nnever closed")[1][0].type == "code"


def test_evidence_ids_are_stable_and_carry_the_source(tmp_path):
    doc = md_doc(tmp_path)
    items = evidence.build([doc])
    again = evidence.build([doc, doc])
    assert [i["id"] for i in items] == [i["id"] for i in again]                 # 同一份资料只生成一次，编号不变
    first = items[1]
    assert first["id"].startswith("E-") and first["id"].endswith("-001") and first["block_type"] == "heading1"
    assert items[0]["block_type"] == "title" and items[0]["id"].endswith("-000")
    assert {i["source_url"] for i in items} == {doc.url} and items[1]["author"] == "sample_user"
    path = tmp_path / "evidence.jsonl"
    evidence.write_jsonl(items, path)
    assert evidence.load_jsonl(path)[first["id"]]["snippet"] == "两边都买的做法"


def test_evidence_includes_embedded_posts_with_their_own_source():
    child = Document(doc_id="1800000000000000005", source_type="x_post", url="https://x.com/q/status/1800000000000000005",
                     author_handle="q", blocks=[Block("paragraph", [Span("quoted evidence text")])])
    top = Document(doc_id="1900000000000000001", source_type="x_post", url="https://x.com/u/status/1900000000000000001",
                   author_handle="u", blocks=[Block("paragraph", [Span("outer evidence text")]),
                                               Block("embedded_post", child=child), Block("paragraph", [Span("ok")])])
    items = evidence.build([top])
    assert [(i["author"], i["snippet"]) for i in items] == [("u", "outer evidence text"), ("q", "quoted evidence text")]
    assert items[0]["id"] != items[1]["id"]


def _evidence(tmp_path):
    items = evidence.build([md_doc(tmp_path)])
    by_text = {i["snippet"]: i["id"] for i in items}
    return {i["id"]: i for i in items}, by_text


def test_check_passes_when_every_claim_is_cited_and_numbers_match(tmp_path):
    ev, ids = _evidence(tmp_path)
    rule = next(v for k, v in ids.items() if k.startswith("当 YES"))
    table = next(v for k, v in ids.items() if k.startswith("份数"))
    text = (f"# 整合\n\n> 编者说明：这一行不是结论，可以没有编号，也可以写 123。\n\n"
            f"- 作者称两边合计低于 1 时买入，每套成本 0.95 [{rule}]\n"
            f"1. 每次 20 份 [{table}]\n\n| 项 | 值 |\n|---|---|\n| 份数 | 20 [{table}] |\n")
    res = evidence.check(text, ev)
    assert res.ok and res.conclusions == 3 and res.citations == 3


def test_check_reports_missing_citation_unknown_id_and_wrong_number(tmp_path):
    ev, ids = _evidence(tmp_path)
    rule = next(v for k, v in ids.items() if k.startswith("当 YES"))
    text = (f"- 没有编号的结论\n- 编号不存在 [E-nothere-001]\n- 每套成本 0.97 [{rule}]\n"
            f"- 每套成本 0.95，千分位 1,000 [{rule}]\n")
    res = evidence.check(text, ev)
    assert not res.ok and len(res.problems) == 4
    assert "没有证据编号" in res.problems[0] and "不存在" in res.problems[1]
    assert "0.97" in res.problems[2] and "1000" in res.problems[3]
    assert not evidence.check("# 只有标题\n", ev).ok


RULES = config.load_toml_resource("routes.toml")


def test_routes_classify_with_basis():
    a = routes.classify_text("当 YES + NO < 1 时两边都买，配对成本低于 1，持有到结算。", RULES)
    assert a["primary"] == "A" and any("配对成本" in b["label"] for h in a["hits"] for b in h.basis)
    b = routes.classify_text("Leg 1 buys after a violent dump, then the second leg hedges; exit early with take-profit.", RULES)
    assert b["primary"] == "B"
    c = routes.classify_text("A market making bot: post-only maker orders on both sides, earn the rebate and the spread.",
                             RULES)
    assert c["primary"] == "C"
    x = routes.classify_text("I found a bot wallet on Polymarket, check the profile.", RULES)
    assert x["primary"] == "X" and x["hits"][0].basis
    none = routes.classify_text("lorem ipsum", RULES)
    assert none["primary"] == "X" and none["hits"][0].basis[0]["label"] == "没有命中任何路线规则"


def test_routes_report_lists_every_document(tmp_path):
    rows = routes.classify_docs([md_doc(tmp_path)], RULES)
    assert rows[0]["primary"] == "A" and rows[0]["basis"]
    md = routes.to_markdown(rows, RULES)
    assert "归类依据" in md and "路线 A" in md


def test_wallets_exclude_hashes_and_contracts():
    cfg = config.load_config()
    wallet = "0x" + "ab12" * 10
    tx_hash = "0x" + "cd34" * 16
    contract = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
    doc = Document(doc_id="1", source_type="x_post", url="https://x.com/u/status/1", author_handle="u",
                   published_at="2026-03-01",
                   blocks=[Block("paragraph", [Span(f"wallet {wallet.upper().replace('0X', '0x')} made money; tx {tx_hash}; "
                                                    f"ctf {contract}; short 0x1234"),
                                               Span("profile", link=f"https://polymarket.com/profile/{wallet}")])])
    rows = wallets.extract([doc, doc], cfg)
    assert [r["wallet"] for r in rows] == [wallet]
    assert set(rows[0]) == set(wallets.FIELDS) and rows[0]["first_seen_at"] == "2026-03-01"
    assert wallets.is_wallet(rows[0]["wallet"]) and "made money" in rows[0]["context"]
