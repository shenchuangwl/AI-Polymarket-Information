#!/usr/bin/env python3
"""复现验证：按新标准（检索词 “polymarket crypto 5min”，5 分钟涨跌市场）把主要流程在真实接口上跑一遍。

用法（在仓库目录、已安装本项目的环境里运行）：
  python scripts/verify_newstd.py                 # 全部步骤；GitHub 步骤需要环境变量 GITHUB_TOKEN
  python scripts/verify_newstd.py --quick         # GitHub 只采集前 40 个候选（几分钟内跑完）
  python scripts/verify_newstd.py --skip-github   # 不做 GitHub 步骤
  python scripts/verify_newstd.py --x-backend auto   # 另外用本机已登录的 X 会话检索一遍（可选；默认 off，不启动任何第三方工具）

步骤与判定：
  1 doctor            必需的接口可用
  2 x-search          无令牌时给出清楚的提示（退出码 2）；用链接清单检索两个关键词，至少命中 1 条，每条链接都有明确状态
    x-cli-search      （可选，--x-backend 启用）经本机会话后端检索同样两个关键词：退出码 0，每行有状态且来源以 cli: 开头，
                      至少命中 1 条；再用官方嵌入接口逐条核对命中的链接：核对命令的退出码 0，核对的条数等于命中的条数，
                      至少一条 ok、没有 error，not_found 加 unavailable 不超过命中数的一半。摘要里写明方式
                      （search 或 timeline_fallback）和各状态的数量（link_statuses）。站内搜索不可用、改读了账号时间线
                      （timeline_fallback）的，上面几条都满足也只记 degraded，不记 passed。
                      本机确实没有可用的工具（没装，或装着的都没登录）才记 skipped；站内搜索不可用时不会记 skipped，
                      检索到一半才报没登录（哪怕前面都是 0 条），或者指定的工具没装、没登录而本机还装着另一个时
                      也不会：记 failed，不擅自换过去试
  3 x-batch           把清单里的帖子保存到本地资料库
  4 html-notion       用 HTML 适配器解析自带的样例网页，--dry-run 生成 Notion 请求并通过限制检查
  5 evidence          生成证据包，引用检查能通过，也能发现写错的数字
  6 routes-wallets    路线归类和钱包清单能生成
  7 malware           真实查询 OSV：ts-big-number、npm-doc-builder 命中恶意包记录
  8 github            检索（--timeframe 5m）、采集、评估、出报告，F-01、F-02、G-01 … G-05 齐全

结果写到 <输出目录>/verify_newstd_summary.json（只有计数和状态，不含帖子正文）。
退出码：0 全部必做步骤通过（result 是 passed 或 passed_with_skips）；1 有步骤未通过（failed）；
4 没有未通过的，但有步骤是 degraded：不能当成通过。
链接清单默认用 examples/newstd_x_links_5min.txt（只有公开帖子的链接）；可以用 --links 换成自己的清单。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUERIES = ["polymarket crypto 5min", "polymarket btc 5min"]
X_TOOLS = {"opencli": "opencli", "twitter-cli": "twitter"}      # 本机的 X 工具 → 可执行文件
SAMPLE_URL = "https://x.com/sample_user/status/1900000000000000001"
SAMPLE_PAGE = ROOT / "tests" / "fixtures" / "sample_article.mhtml"
REPORTS = ["F-01_project_scores.csv", "F-02_tech_stack.md", "G-01_match_scores.csv", "G-02_rule_results.csv",
           "G-03_review.md", "G-04_recommendation.md", "G-05_risks.md"]


def run(out: Path, *args: str, env: dict | None = None) -> tuple[int, str]:
    cmd = [sys.executable, "-m", "pm_information", "--out-dir", str(out), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env or os.environ.copy(), cwd=ROOT)
    return proc.returncode, proc.stdout + proc.stderr


def rows(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def x_cli_search(out: Path, tool: str, run) -> tuple[int, str, bool]:
    """用指定的工具（或 auto）检索两个关键词，结果写进 x/search_results_cli.csv。返回（退出码，输出，是不是没有用上工具）。
    没有用上：没装，或者没登录。站内搜索不可用、检索到一半才报没登录的，工具已经回答过，不算；前面几个词都是 0 条也一样。"""
    conf, cli_csv = out / "x_backend.toml", out / "x" / "search_results_cli.csv"
    conf.write_text(f'[x.cli]\nbackend = "{tool}"\n', encoding="utf-8")
    code, text = run(out, "--config", str(conf), "x", "search", *sum((["--query", q] for q in QUERIES), []),
                     "--source", "cli", "--out", str(cli_csv))
    done = re.search(r"已完成 (\d+)/\d+ 次检索", text)        # 命令中途停下来时自己说的。不看结果文件在不在：0 条时不写文件
    answered = "站内搜索不可用" in text or bool(done and int(done.group(1)))
    return code, text, (code == 2 and not answered
                        and any(w in text for w in ("没有找到", "没有安装", "没有登录", "TWITTER_AUTH_TOKEN")))


def cli_search_step(out: Path, backend: str, run=run, which=shutil.which) -> tuple[bool | str | None, dict]:
    """可选步骤：经本机会话后端检索两个关键词，再用官方嵌入接口逐条核对命中的链接。返回（结果，摘要）。
    结果是 True（通过）、False（未通过）、"degraded" 或 None（没有启用，或者本机没有可用的工具：记为跳过）。

    核对的判定：核对命令正常结束，核对的条数等于命中的条数（按帖子编号去重），至少一条 ok（确实存在且公开），
    没有 error（都核对成了），not_found 加 unavailable 不超过命中数的一半（后端返回的帖子，官方接口说不存在或看不了的，
    不能占多数）。各状态的数量写在摘要的 link_statuses 里。

    站内搜索不可用、改读了账号时间线时，方式写 timeline_fallback，别的都满足也只算 "degraded"：接口异常不能判定为通过。
    也不能记为跳过：跳过只留给“本机确实没有可用的工具”，即一个都没装，或者装着的都没登录。指定的工具没装或没登录、
    本机却还装着另一个时，是未通过：另一个能不能用不清楚，也不能擅自去用它的登录会话。
    摘要只有计数、工具名和方式，不含帖子正文、账号名和路径。"""
    if backend == "off":
        return None, {"reason": "没有用 --x-backend 启用"}
    out.mkdir(parents=True, exist_ok=True)
    cli_csv, verify_csv = out / "x" / "search_results_cli.csv", out / "x" / "verify_links_cli.csv"
    for old in (cli_csv, verify_csv, out / "x" / "search_links.txt"):      # 上一次留下的结果不能当成这一次的
        old.unlink(missing_ok=True)
    code, text, unused = x_cli_search(out, backend, run)
    if unused:                                             # 是跳过还是未通过，要看本机的另一个工具
        if backend == "auto":                              # 只用了排在最前面的那个。它没登录时，另一个可能好好的：单独试一下
            first, why = next((t for t in X_TOOLS if f"本机 {t}（" in text), ""), "没有登录"
            others = [t for t in X_TOOLS if first and t != first and not x_cli_search(out, t, run)[2]]
        else:                                              # 点名用一个，就不去用另一个的登录会话：只看装没装
            first, why = backend, "没有登录" if which(X_TOOLS[backend]) else "没有安装"
            others = [t for t, exe in X_TOOLS.items() if t != backend and which(exe)]
        detail = {"exit_code": code, "backend": backend}
        if others:
            return False, {"reason": f"{first} {why}，没有检索；本机还有 {'、'.join(others)}，不能当成没有可用的工具跳过", **detail}
        return None, {"reason": "本机没有可用的工具：没有安装，或装着的都没有登录", **detail}
    found = rows(cli_csv) if cli_csv.is_file() else []
    sources = sorted({r["source"] for r in found})
    timeline = "不是全站搜索" in text or any(src.rsplit(":", 1)[-1] in ("tweets", "user-posts") for src in sources)
    matched = len({r["post_id"] for r in found if r["matched"] == "yes"})
    code_v, verified = -1, []
    if code == 0 and matched:                              # 用官方嵌入接口独立核对：这些帖子是不是确实存在且公开
        code_v, _ = run(out, "x", "verify-links", str(out / "x" / "search_links.txt"), "--out", str(verify_csv))
        verified = rows(verify_csv) if verify_csv.is_file() else []
    link_statuses: dict[str, int] = {}
    for r in verified:
        link_statuses[r["status"]] = link_statuses.get(r["status"], 0) + 1
    doubtful = link_statuses.get("not_found", 0) + link_statuses.get("unavailable", 0)
    links_ok = (code_v == 0 and len({r["post_id"] for r in verified}) == matched
                and link_statuses.get("ok", 0) >= 1 and link_statuses.get("error", 0) == 0 and doubtful * 2 <= matched
                and all(r["status"] for r in verified))
    passed = (code == 0 and matched >= 1 and links_ok
              and all(r["status"] and r["source"].startswith("cli:") for r in found))
    return ("degraded" if passed and timeline else passed), {
                    "exit_code": code, "backend": backend,
                    "tools": sorted({src.split(":")[1] for src in sources if src.count(":") >= 2}),
                    "mode": "timeline_fallback" if timeline else "search",
                    "posts": len({r["post_id"] for r in found}), "matched_posts": matched,
                    "matched_by_query": {q: len({r["post_id"] for r in found if r["query"] == q}) for q in QUERIES},
                    "verify_links_exit_code": code_v, "link_statuses": link_statuses}


def overall(statuses: list[str]) -> tuple[str, int]:
    """各步的状态 → （整体结果，退出码）。未通过的优先；没有未通过、但有 degraded 的，整体也不算通过。"""
    if "failed" in statuses:
        return "failed", 1
    if "degraded" in statuses:
        return "degraded", 4
    return ("passed_with_skips" if "skipped" in statuses else "passed"), 0


def main() -> int:
    ap = argparse.ArgumentParser(description="按新标准复现验证（5 分钟）")
    ap.add_argument("--out-dir", default="out/verify_newstd", help="输出目录")
    ap.add_argument("--links", default=str(ROOT / "examples" / "newstd_x_links_5min.txt"), help="X 帖子链接清单")
    ap.add_argument("--quick", action="store_true", help="GitHub 只采集前 40 个候选")
    ap.add_argument("--skip-github", action="store_true", help="不做 GitHub 步骤")
    ap.add_argument("--x-backend", choices=["off", "auto", "opencli", "twitter-cli"], default="off",
                    help="另外用本机已登录的 X 会话检索一遍（只读）。默认 off：不启动任何第三方工具")
    args = ap.parse_args()
    out = Path(args.out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    steps: list[dict] = []
    summary: dict = {"standard": {"x_queries": QUERIES, "timeframe": "5m", "market_period_seconds": 300},
                     "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "steps": steps}

    def step(name: str, ok: bool | str | None, detail: dict) -> None:
        status = ok if isinstance(ok, str) else "passed" if ok else "skipped" if ok is None else "failed"
        steps.append({"step": name, "status": status, **detail})
        print(f"[{status:^7}] {name}: " + json.dumps(detail, ensure_ascii=False), flush=True)

    code, text = run(out, "--version")
    summary["version"] = text.strip()

    # 1 doctor
    code, text = run(out, "doctor")
    step("doctor", code == 0, {"exit_code": code})

    # 2 x-search
    # “没有令牌”的检查：去掉环境变量还不够，当前目录的 .env 也不能读，否则会真的发起计费的检索
    no_token_env = {**{k: v for k, v in os.environ.items() if k != "X_BEARER_TOKEN"}, "PM_INFO_NO_DOTENV": "1"}
    code_nt, text_nt = run(out, "x", "search", *sum((["--query", q] for q in QUERIES), []), env=no_token_env)
    hint_ok = code_nt == 2 and "--links" in text_nt
    code, text = run(out, "x", "search", *sum((["--query", q] for q in QUERIES), []), "--links", args.links,
                     env=no_token_env)
    result = out / "x" / "search_results.csv"
    found = rows(result) if result.is_file() else []
    checked = rows(out / "x" / "search_results_links_checked.csv") if found else []
    by_query = {q: len({r["post_id"] for r in found if r["query"] == q}) for q in QUERIES}
    statuses: dict[str, int] = {}
    for r in checked:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    matched = len({r["post_id"] for r in found if r["matched"] == "yes"})
    step("x-search", hint_ok and code == 0 and matched >= 1 and all(r["status"] for r in checked),
         {"no_token_exit_code": code_nt, "official_api_search": "未验证（没有令牌）", "links": len(checked),
          "link_statuses": statuses, "matched_posts": matched, "matched_by_query": by_query})

    # 2b x-cli-search（可选）：只有明确用 --x-backend 启用才会用到本机已登录的 X 会话
    step("x-cli-search", *cli_search_step(out, args.x_backend))

    # 3 x-batch
    code, text = run(out, "x", "batch", args.links)
    manifest = out / "store" / "manifest.json"
    saved = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    step("x-batch", code == 0 and any(v["status"] == "ok" for v in saved.values()),
         {"exit_code": code, "saved_ok": sum(1 for v in saved.values() if v["status"] == "ok")})

    # 4 html-notion
    code, text = run(out, "x", "save", SAMPLE_URL, "--html", str(SAMPLE_PAGE))
    code2, text2 = run(out, "x", "save", SAMPLE_URL, "--html", str(SAMPLE_PAGE), "--to", "notion", "--dry-run")
    plan = json.loads(text2[text2.index("{"):text2.rindex("}") + 1]) if code2 == 0 and "{" in text2 else {}
    kinds = [c["type"] for r in plan.get("requests", []) for c in r["json"]["children"]]
    step("html-notion", code == 0 and code2 == 0 and plan.get("problems") == [] and kinds[:3] == ["paragraph", "embed", "divider"],
         {"completeness_full": "完整度：full" in text, "requests": len(plan.get("requests", [])), "blocks": len(kinds),
          "first_blocks": kinds[:3], "problems": plan.get("problems")})

    # 5 evidence
    code, text = run(out, "evidence", "build")
    ev_path = out / "evidence" / "evidence.jsonl"
    items = [json.loads(line) for line in ev_path.read_text(encoding="utf-8").splitlines()] if ev_path.is_file() else []
    cite = next((i for i in items if i["doc_id"] == "1900000000000000001" and "0.99" in i["snippet"]), None)
    good, bad = out / "check_ok.md", out / "check_bad.md"
    ok_code = bad_code = -1
    if cite:
        good.write_text(f"# 检查样例\n\n- 样例长文写道两侧平均成本合计低于 0.99 [{cite['id']}]\n", encoding="utf-8")
        bad.write_text(f"# 检查样例\n\n- 样例长文写道两侧平均成本合计低于 0.97 [{cite['id']}]\n", encoding="utf-8")
        ok_code, _ = run(out, "evidence", "check", str(good))
        bad_code, _ = run(out, "evidence", "check", str(bad))
    step("evidence", code == 0 and ok_code == 0 and bad_code == 4,
         {"items": len(items), "documents": len({i["doc_id"] for i in items}), "check_correct_doc_exit": ok_code,
          "check_wrong_number_exit": bad_code})

    # 6 routes-wallets
    code, _ = run(out, "routes")
    code2, _ = run(out, "wallets", "export")
    routes = json.loads((out / "routes" / "routes.json").read_text(encoding="utf-8")) if code == 0 else []
    wallets = rows(out / "wallets" / "wallet_mentions.csv") if code2 == 0 else []
    primary: dict[str, int] = {}
    for r in routes:
        primary[r["primary"]] = primary.get(r["primary"], 0) + 1
    step("routes-wallets", code == 0 and code2 == 0 and len(routes) > 0,
         {"documents": len(routes), "primary_routes": primary, "wallets": len({w["wallet"] for w in wallets})})

    # 7 malware（真实查询 OSV）
    probe = ("import json,sys\nfrom pm_information import config\nfrom pm_information.github import risk\n"
             "from pm_information.http import Http\ncfg=config.load_config()\nhttp=Http()\n"
             "print(json.dumps({n: risk.osv_package(http, n, 'npm', cfg['osv']['endpoint']) "
             "for n in ('ts-big-number','npm-doc-builder')}))")
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, cwd=ROOT)
    osv = json.loads(proc.stdout) if proc.returncode == 0 else {}
    step("malware", bool(osv) and all(any(i.startswith("MAL-") for i in ids) for ids in osv.values()), {"osv": osv})

    # 8 github
    if args.skip_github:
        step("github", None, {"reason": "用 --skip-github 跳过"})
    elif not os.environ.get("GITHUB_TOKEN"):
        step("github", None, {"reason": "没有 GITHUB_TOKEN：不带令牌每小时只有 60 次请求，不够跑完。设置后重新运行"})
    else:
        codes = {}
        codes["search"], _ = run(out, "github", "search", "--timeframe", "5m")
        collect_args = ["github", "collect", *(["--limit", "40"] if args.quick else [])]
        codes["collect"], _ = run(out, *collect_args)
        if codes["collect"] == 4:                          # 有仓库遇到限速或服务端临时错误：再执行一次，只会重试这些
            codes["collect"], _ = run(out, *collect_args)
        codes["evaluate"], _ = run(out, "github", "evaluate", "--timeframe", "5m")
        codes["report"], _ = run(out, "github", "report")
        gh = out / "github"
        present = [name for name in REPORTS if (gh / name).is_file()]
        s = json.loads((gh / "summary.json").read_text(encoding="utf-8")) if (gh / "summary.json").is_file() else {}
        cand = json.loads((gh / "candidates.json").read_text(encoding="utf-8")) if (gh / "candidates.json").is_file() else {}
        step("github", all(c == 0 for c in codes.values()) and len(present) == len(REPORTS),
             {"exit_codes": codes, "mode": "quick" if args.quick else "full", "queries": len(cand.get("queries", [])),
              "candidates_found": len(cand.get("candidates", [])), "evaluated": s.get("candidates"),
              "by_status": s.get("by_status"), "full_records": s.get("full_records"), "f_complete": s.get("f_complete"),
              "f_not_eliminated": s.get("f_not_eliminated"), "grades": s.get("grades"),
              "key_strategy": s.get("key_strategy"), "key_data": s.get("key_data"), "malware": s.get("malware"),
              "reports": present})

    summary["finished_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    failed, degraded, skipped = ([s["step"] for s in steps if s["status"] == status] or "无"
                                 for status in ("failed", "degraded", "skipped"))
    summary["result"], exit_code = overall([s["status"] for s in steps])
    target = out / "verify_newstd_summary.json"
    target.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"结果：{summary['result']}；未通过 {failed}；降级（degraded，不算通过）{degraded}；跳过 {skipped}。摘要：{target}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
