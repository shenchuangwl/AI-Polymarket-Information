"""评估流程编排与报告输出：F-01、F-02、G-01 … G-05、重点项目的五段评估、数据获取类对比表。"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from ..http import Http, NetworkError
from ..model import now_iso
from ..store import write_atomic
from . import risk as risk_mod
from .evaluate import LEVEL_NAMES, low_distinction, select_key, stage_f, stage_g, usability
from .search import repo_name

F01_FIELDS = ["rank", "full_name", "category", "status", "level", "eliminated", "gates", "total", "grade",
              "function_total", "f_data", "f_polymarket_api", "f_backtest", "f_execution", "f_risk",
              "activity_total", "last_push", "commits_90d", "contributors", "maintenance_total", "first_response",
              "merged_prs_90d", "open_issue_growth", "license", "license_points", "tests_total", "tests_dir", "ci",
              "coverage", "integration_tests", "integration", "stars", "language", "pushed_at", "days_since_push",
              "commit_sha", "html_url", "renamed_from", "replacement", "sources", "complete"]
G01_FIELDS = ["full_name", "category", "req_id", "description", "must_have", "weight", "t", "s", "ratio", "level",
              "where", "link"]
G02_FIELDS = ["full_name", "category", "rule", "name", "result", "detail"]
STATUS_NAMES = {"ok": "可访问", "archived": "已归档", "not_found": "已返回 404", "blocked": "被限制访问",
                "error": "读取出错"}


def _csv(rows: list[dict], fields: list[str]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


# ---------------------------------------------------------------- 评估

def dedupe_records(records: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """改名前后两个名字都在候选里时，两条记录其实是同一个仓库：只留一条去评估，只占一个重点项目名额。
    留读得最全的那条，一样全时留用现在的名字请求的那条。返回（要评估的记录，{没留下的 requested: 留下的 requested}）。"""
    depth = {"deep": 2, "basic": 1}
    groups: dict[str, list[dict]] = {}
    for r in records:
        if r.get("status") in ("ok", "archived"):
            groups.setdefault((r.get("full_name") or r["requested"]).lower(), []).append(r)
    dropped: dict[str, str] = {}
    for key, same in groups.items():
        if len(same) > 1:
            keep = max(same, key=lambda r: (depth.get(r.get("level"), 0), r["requested"].lower() == key))
            dropped.update({r["requested"]: keep["requested"] for r in same if r is not keep})
    return [r for r in records if r["requested"] not in dropped], dropped


def evaluate_all(records: list[dict], reqs: Mapping, cfg: Mapping, routes_rules: Mapping, http: Http | None,
                 *, timeframe: str = "all", manual: Mapping | None = None, now: datetime | None = None,
                 progress=None, focus: list[str] | tuple[str, ...] = ()) -> dict:
    """阶段 F 初评全部候选；再对策略类前 N 个、数据类前 M 个按阶段 G 深评（会查询 OSV）。"""
    now = now or datetime.now(timezone.utc)
    gcfg = cfg.get("github") or {}
    say = progress or (lambda _m: None)
    every = {r["requested"]: r for r in records}
    records, duplicates = dedupe_records(records)
    f_all = {r["requested"]: stage_f(r, reqs, cfg, now) for r in records if r["status"] in ("ok", "archived")}
    by_name = {r["requested"]: r for r in records}
    wanted = {f.lower() for f in focus}                    # 点名时用的是没留下的那个名字：换成留下的那条
    also = [keep for gone, keep in duplicates.items()
            if {gone.lower(), (every[gone].get("renamed_from") or "").lower()} & wanted]
    sel = select_key(records, f_all, cfg, timeframe, focus=list(focus) + also)
    ranked, filler, min_rel = sel["ranked"], sel["filler"], sel["min_relevance"]
    key = {"strategy": sel["strategy"], "data": sel["data"]}
    endpoint = (cfg.get("osv") or {}).get("endpoint", "https://api.osv.dev/v1")
    max_pkgs = int((cfg.get("osv") or {}).get("max_packages", 60))
    g_all: dict[str, dict] = {}
    for name in key["strategy"] + key["data"]:
        rec = by_name[name]
        deps = risk_mod.parse_dependencies(rec.get("manifests") or {})
        if http is None:
            osv, high = {"malicious": [], "vulns": [], "checked": 0, "error": "未查询 OSV（离线）"}, []
        else:
            try:
                osv = risk_mod.osv_query(http, deps, endpoint, max_pkgs)
            except NetworkError as exc:                    # OSV 连不上：记成查询失败（R-07 有条件），不中断整轮评估
                osv = {"malicious": [], "compromised": [], "vulns": [], "checked": len(deps),
                       "error": f"OSV 连不上：{exc}"}
            high, unassessed = risk_mod.assess_vulns(http, osv, endpoint) if not osv.get("error") else ([], [])
            osv = {**osv, "unassessed": unassessed}
        g_all[name] = stage_g(rec, f_all[name], reqs, cfg, routes_rules, osv, high, timeframe,
                              (manual or {}).get(rec["full_name"]) or (manual or {}).get(name), now)
        say(f"深评 {rec['full_name']}：匹配分 {g_all[name]['match']['match_score']}，"
            f"恶意代码检查 {g_all[name]['malware']['verdict']}")
    return {"evaluated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "timeframe": timeframe, "f": f_all, "g": g_all,
            "key": key, "ranked": ranked, "key_filler": filler, "key_min_relevance": min_rel,
            "on_topic_strategy": sel["on_topic"], "focus": list(focus), "focus_added": sel["focus_added"],
            "duplicates": duplicates,
            "low_distinction": low_distinction([g_all[n] for n in key["strategy"] + key["data"]])}


def f01_rows(records: list[dict], result: Mapping, cfg: Mapping) -> list[dict]:
    repl = (cfg.get("github") or {}).get("replacements") or {}
    repl = {k.lower(): v for k, v in repl.items()}
    rows = []
    for rec in records:
        f = result["f"].get(rec["requested"])
        row = {"full_name": rec["full_name"], "category": rec.get("category", ""), "status": rec["status"],
               "level": rec.get("level", ""), "stars": rec.get("stars", ""), "language": rec.get("language") or "",
               "pushed_at": rec.get("pushed_at") or "", "commit_sha": rec.get("commit_sha", ""),
               "html_url": rec.get("html_url") or f"https://github.com/{rec['requested']}",
               "renamed_from": rec.get("renamed_from") or "", "sources": "|".join(rec.get("sources") or []),
               "replacement": repl.get(rec["requested"].lower(), ""), "license": rec.get("license_spdx") or ""}
        if f:
            fn, a, m, t = f["function"], f["activity"], f["maintenance"], f["tests"]
            row.update({"eliminated": "yes" if f["eliminated"] else "no", "gates": "；".join(f["gates"]),
                        "total": f["total"] if f["complete"] else "", "grade": f["grade"] if f["complete"] else "",
                        "function_total": f["function_total"], **{f"f_{k}": v["score"] for k, v in fn.items()},
                        "activity_total": f["activity_total"], "last_push": a["last_push"],
                        "commits_90d": a["commits_90d"], "contributors": a["contributors"],
                        "days_since_push": a["days_since_push"], "maintenance_total": f["maintenance_total"],
                        "first_response": m["first_response"], "merged_prs_90d": m["merged_prs_90d"],
                        "open_issue_growth": m["open_issue_growth"], "license_points": f["license_points"],
                        "tests_total": f["tests_total"], "tests_dir": t["tests_dir"], "ci": t["ci"],
                        "coverage": t["coverage"], "integration_tests": t["integration"],
                        "integration": f["integration"], "complete": "yes" if f["complete"] else "no"})
        else:
            same = (result.get("duplicates") or {}).get(rec["requested"])
            row.update({"eliminated": "yes", "complete": "no",
                        "gates": f"与 {same} 是同一个仓库（改名前后的两个名字都在候选里），只评估一次" if same
                        else STATUS_NAMES.get(rec["status"], rec["status"])})
        rows.append(row)
    rows.sort(key=lambda r: (r.get("complete") != "yes", r.get("eliminated") == "yes",
                             -(r.get("total") or 0) if isinstance(r.get("total"), (int, float)) else 0,
                             r["full_name"].lower()))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def g01_rows(result: Mapping) -> list[dict]:
    rows = []
    for name in result["key"]["strategy"] + result["key"]["data"]:
        g = result["g"][name]
        for r in g["match"]["rows"]:
            rows.append({"full_name": g["full_name"], "category": g["category"], **r,
                         "must_have": "yes" if r["must_have"] else "no"})
        m = g["match"]
        rows.append({"full_name": g["full_name"], "category": g["category"], "req_id": "TOTAL",
                     "description": f"匹配分 {m['match_score']}；必须项覆盖率 {m['must_coverage']}%；"
                                    f"置信系数 {m['confidence']}；进入推荐 {'是' if g['recommend'] else '否'}"})
    return rows


def g02_rows(result: Mapping) -> list[dict]:
    rows = []
    for name in result["key"]["strategy"] + result["key"]["data"]:
        g = result["g"][name]
        rows += [{"full_name": g["full_name"], "category": g["category"], **r} for r in g["rules"]]
        mal = g["malware"]
        detail = "；".join(f"{x['indicator']}（{x['level']}）{x['detail']}" for x in mal["findings"]) or "未发现迹象"
        if mal.get("review_note"):
            detail += f"；AI 复核：{mal['review_note']}"
        rows.append({"full_name": g["full_name"], "category": g["category"], "rule": "MAL", "name": "恶意代码迹象",
                     "result": {"clean": "pass", "review": "conditional", "fail": "fail"}[mal["verdict"]],
                     "detail": detail})
    return rows


def write_evaluation(out_dir: str | Path, records: list[dict], result: Mapping, cfg: Mapping) -> dict[str, Path]:
    d = Path(out_dir) / "github"
    paths = {"evaluation": d / "evaluation.json", "F-01": d / "F-01_project_scores.csv",
             "G-01": d / "G-01_match_scores.csv", "G-02": d / "G-02_rule_results.csv"}
    write_atomic(paths["evaluation"], json.dumps(result, ensure_ascii=False, indent=1))
    write_atomic(paths["F-01"], _csv(f01_rows(records, result, cfg), F01_FIELDS))
    write_atomic(paths["G-01"], _csv(g01_rows(result), G01_FIELDS))
    write_atomic(paths["G-02"], _csv(g02_rows(result), G02_FIELDS))
    return paths


# ---------------------------------------------------------------- Markdown 报告

def _tf_label(cfg: Mapping, timeframe: str) -> str:
    tfs = cfg.get("timeframes") or {}
    if timeframe == "all":
        return " / ".join(v.get("label", k) for k, v in sorted(tfs.items(), key=lambda kv: (len(kv[0]), kv[0])))
    return (tfs.get(timeframe) or {}).get("label", timeframe)


def _head(title: str, result: Mapping, cfg: Mapping) -> list[str]:
    return [f"# {title}", "",
            f"> 评估时间 {result['evaluated_at']}（UTC）；周期：{_tf_label(cfg, result['timeframe'])}。"
            "全部结论来自 GitHub API 读到的静态内容，没有安装或运行任何被评估的项目。"
            "打分和复核由程序和 AI 完成，未经人工确认。", ""]


def project_markdown(rec: Mapping, f: Mapping, g: Mapping, cfg: Mapping, timeframe: str) -> str:
    u = usability(rec, f, g)
    routes = g["routes"]
    out = [f"# {rec['full_name']} 五段评估", "",
           "> 依据静态内容生成（固定到提交 " + (rec.get("commit_sha") or "?")[:12] + "），AI 评估，未经人工确认；"
           "没有安装或运行该项目。", "",
           "## 1. 基本信息", "",
           f"- 地址：{rec.get('html_url')}",
           f"- 最后更新：{rec.get('pushed_at')}（距评估 {f['activity']['days_since_push']} 天）",
           f"- 星标：{rec.get('stars')}；主要语言：{rec.get('language') or '未知'}；许可证：{rec.get('license_spdx') or '无'}",
           f"- 维护状态：近 90 天提交 {rec.get('commits_90d', 0)} 次，贡献者 {rec.get('contributors', 0)} 人，"
           f"近 90 天合并 PR {rec.get('prs_merged_90d', 0)} 个",
           f"- 阶段 F 总分 {f['total']}（{f['grade']} 档）；阶段 G 匹配分 {g['match']['match_score']}，"
           f"必须项覆盖率 {g['match']['must_coverage']}%，综合分 {g['composite']['total']}", ""]
    out += ["## 2. 适合的策略路线", ""]
    if g["category"] == "data":
        out.append("- 数据获取类项目，不属于策略路线 A/B/C。")
    elif routes["routes"]:
        for r in routes["routes"]:
            out.append(f"- 路线 {r}（得分 {routes['scores'][r]}）：依据 {'、'.join(routes['basis'][r])}")
    else:
        out.append(f"- 没有归入任何路线（各路线得分：{routes['scores']}）。")
    tf = g["timeframe"]
    out += [f"- 与 crypto {_tf_label(cfg, timeframe)}市场的关联度 {tf['value']}："
            f"{LEVEL_NAMES[tf['timeframe']['level']]} {tf['timeframe']['link']}", ""]
    out += ["## 3. 功能", "", "| 需求 | 必须 | 证据强度 | 证据 |", "|---|---|---|---|"]
    for r in g["match"]["rows"]:
        out.append(f"| {r['req_id']} {r['description']} | {'是' if r['must_have'] else '否'} | "
                   f"{r['s']}（{LEVEL_NAMES[r['level']]}） | {r['link'] or '—'} |")
    out += ["", "## 4. 开箱可用程度", "",
            f"- 代码完整性：{u['code_completeness']}/5（必须项覆盖率 {g['match']['must_coverage']}%）",
            f"- 依赖复杂度：{u['dependency_complexity']}/5（读到 {u['n_dependencies']} 个直接依赖；分数越高越简单）",
            f"- 配置难度：{u['config_difficulty']}/5（{'有' if rec.get('config_templates') else '没有'}配置模板；分数越高越容易）",
            f"- 文档完善度：{u['docs']}/5（README {len(rec.get('readme') or '')} 字符）", ""]
    out += ["## 5. 部署建议", ""]
    lang = rec.get("language") or "未知"
    manifests = "、".join((rec.get("manifests") or {}).keys()) or "没有读到依赖清单"
    out += [f"- 运行环境：{lang}；依赖清单：{manifests}",
            "- 只能在隔离环境（一次性容器或虚拟机，不挂载主目录和 SSH 密钥）里安装；安装前先逐条核对下面的恶意代码迹象。",
            "- 用专用的小额钱包；先用它的模拟或只读模式验证，再考虑真实下单。"]
    for x in g["malware"]["findings"]:
        out.append(f"- 注意（{x['level']}）{x['indicator']}：{x['detail']} {x['link']}")
    if g["malware"].get("review_note"):
        out.append(f"- AI 复核结论：{g['malware']['verdict']}。{g['malware']['review_note']}")
    for r in g["rules"]:
        if r["result"] != "pass":
            out.append(f"- 规则 {r['rule']} {r['name']}：{r['result']}。{r['detail']}")
    out += ["", f"复核结论：{g['review']['decision']}。集成成本估计 {g['review']['integration_person_days']} 人日/模块。", ""]
    return "\n".join(out)


def _load_baseline(path: str | Path | None) -> dict[str, dict]:
    if not path:
        return {}
    rows = {}
    for row in csv.DictReader(Path(path).read_text(encoding="utf-8-sig").splitlines()):
        name = repo_name(row.get("repo_name") or row.get("full_name") or row.get("github_url") or "")
        if name:
            rows[name.lower()] = row
    return rows


def write_reports(out_dir: str | Path, records: list[dict], result: Mapping, cfg: Mapping, *,
                  baseline: str | Path | None = None, baseline_label: str = "", audit_notes: str | None = None
                  ) -> dict[str, Path]:
    d = Path(out_dir) / "github"
    by_req = {r["requested"]: r for r in records}
    tf = result["timeframe"]
    label = _tf_label(cfg, tf)
    key_s, key_d = result["key"]["strategy"], result["key"]["data"]
    g, f = result["g"], result["f"]
    paths: dict[str, Path] = {}

    # ---- 候选概况（写进 G-03 开头）----
    counts: dict[str, int] = {}
    for r in records:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    scored = [n for n, x in f.items() if x["complete"]]
    renamed = [r for r in records if r.get("renamed_from")]
    repl = {k.lower(): v for k, v in ((cfg.get("github") or {}).get("replacements") or {}).items()}

    # ---- F-02 技术栈组合 ----
    out = _head("F-02 技术栈组合建议（只供 Strategy 项目参考）", result, cfg)
    by_lang: dict[str, list[str]] = {}
    for n in key_s:
        by_lang.setdefault(by_req[n].get("language") or "未知", []).append(n)
    combos = [("Python", "Polymarket/py-sdk", "与本仓库和 Data 项目同一语言，数据处理和回测库齐全，上手最快",
               "单进程延迟较高，不适合抢毫秒级的机会；并发要靠 asyncio 或多进程"),
              ("TypeScript", "Polymarket/ts-sdk", "官方客户端更新最快，WebSocket 生态成熟，社区示例最多",
               "与 Python 数据栈之间要跨进程传数据；npm 依赖多，供应链风险要逐个包核对"),
              ("Rust", "Polymarket/rs-clob-client-v2", "延迟最低，适合挂单做市（路线 C）这类对速度敏感的策略",
               "开发和维护成本最高，团队需要 Rust 经验；回测和数据分析仍要配合 Python")]
    for i, (lang, sdk, pro, con) in enumerate(combos, 1):
        refs = by_lang.get(lang) or []
        out += [f"## 组合 {i}：{lang} + {sdk}", "",
                f"- 官方客户端：{sdk}（旧的已归档客户端不要再用，见 F-01 的 replacement 列）",
                "- 可参考的重点项目：" + ("、".join(f"{by_req[n]['full_name']}（F {f[n]['total']} 分）" for n in refs)
                                    if refs else "本次重点项目里没有这种语言的"),
                f"- 优点：{pro}", f"- 缺点：{con}", ""]
    out += ["## 怎么选", "",
            "- 路线 A（配对成本到期套利）交易次数少，优先用组合 1。",
            "- 路线 B（提前退出）要盯盘口变化，组合 1 或组合 2 都可以，先用组合 1 做模拟盘。",
            "- 路线 C（做市返佣）对延迟敏感，验证阶段用组合 1 或 2，确认有利可图后再考虑组合 3。", ""]
    paths["F-02"] = d / "F-02_tech_stack.md"
    write_atomic(paths["F-02"], "\n".join(out))

    # ---- G-03 复核 ----
    out = _head("G-03 复核记录", result, cfg)
    out += ["## 候选概况", "",
            f"- 候选仓库 {len(records)} 个：" + "，".join(f"{STATUS_NAMES.get(k, k)} {v} 个" for k, v in sorted(counts.items())),
            f"- 有阶段 F 完整评分的 {len(scored)} 个；其中未被硬性门槛淘汰的 {len(result['ranked'])} 个",
            f"- 重点项目：策略类 {len(key_s)} 个，数据获取类 {len(key_d)} 个。策略类按阶段 F 总分取前列，前提是与 {label}涨跌市场的"
            f"关联度不低于 {result.get('key_min_relevance', 0.5)}（满足前提的共 {result.get('on_topic_strategy', len(key_s))} 个）"
            + (f"；有关联的不足，另按总分补入 {len(result['key_filler'])} 个：{'、'.join(result['key_filler'])}"
               if result.get("key_filler") else "")
            + (f"。另按用户点名加入 {len(result['focus_added'])} 个（不论排名和门槛）：{'、'.join(result['focus_added'])}"
               if result.get("focus_added") else ""), ""]
    missing_focus = [n for n in result.get("focus") or []
                     if n.lower() not in {x.lower() for x in key_s + key_d}
                     and n.lower() not in {(by_req[x].get("renamed_from") or "").lower() for x in key_s + key_d}
                     and n.lower() not in {by_req[x]["full_name"].lower() for x in key_s + key_d}]
    if missing_focus:
        out += ["### 点名但无法深评的仓库", ""]
        status_of = {}
        for rec in records:
            for nm in (rec["requested"], rec["full_name"], rec.get("renamed_from") or ""):
                status_of[nm.lower()] = rec
        for n in missing_focus:
            rec = status_of.get(n.lower())
            if rec is None:
                out.append(f"- {n}：不在候选清单里")
            elif rec["status"] in ("not_found", "blocked", "error"):
                out.append(f"- {n}：{STATUS_NAMES.get(rec['status'], rec['status'])}，无法评估")
            else:
                gates = "；".join((f.get(rec["requested"]) or {}).get("gates") or []) or "没有完整记录"
                out.append(f"- {n}：{STATUS_NAMES.get(rec['status'], rec['status'])}（{gates}）")
        out.append("")
    if renamed:
        out += ["### 已改名或迁移", ""] + [f"- {r['renamed_from']} → {r['full_name']}" for r in renamed] + [""]
    gone = [r for r in records if r["status"] == "not_found"]
    if gone:
        out += ["### 已返回 404（不可用）", ""] + [f"- {r['requested']}" for r in gone] + [""]
    arch = [r for r in records if r["status"] == "archived"]
    if arch:
        out += ["### 已归档", ""]
        for r in arch:
            alt = repl.get(r["requested"].lower())
            out.append(f"- {r['full_name']}" + (f"：官方指定的替代仓库是 {alt}" if alt else ""))
        out.append("")
    out += ["## 逐项复核（AI 复核，未经人工确认）", ""]
    for n in key_s + key_d:
        rv, rec = g[n]["review"], by_req[n]
        out += [f"### {rec['full_name']}", "",
                f"- project_id：{rec['full_name']}@{(rec.get('commit_sha') or '')[:12]}",
                f"- decision：{rv['decision']}",
                "- key_findings：" + "；".join(rv["key_findings"]),
                "- open_issues：" + ("；".join(rv["open_issues"]) or "无"),
                f"- owner：{rv['owner']}", f"- due_date：{rv['due_date']}",
                f"- 清单打分：架构可行性 {rv['architecture']}（要求 ≥4）、策略适配 {rv['strategy_fit']}（≥4）、"
                f"执行可控性 {rv['controllability']}（≥4）、可维护性 {rv['maintainability']}（≥3）、合规 {rv['compliance']}、"
                f"集成成本 {rv['integration_person_days']} 人日/模块（要求 ≤10）", ""]
    if result["low_distinction"]:
        out += ["## 低区分度（匹配分相差不到 3 分，重点复核）", ""]
        out += [f"- {a} 与 {b}：相差 {diff} 分" for a, b, diff in result["low_distinction"]] + [""]
    base = _load_baseline(baseline)
    if base:
        now_status = {r["requested"].lower(): r for r in records}
        out += [f"## 与 {baseline_label or '上一次'} 评分的对照", ""]
        gone_b = [n for n in base if n in now_status and now_status[n]["status"] == "not_found"]
        arch_b = [n for n in base if n in now_status and now_status[n]["status"] == "archived"]
        ren_b = [n for n in base if n in now_status and now_status[n].get("renamed_from")]
        missing = [n for n in base if n not in now_status]
        out += [f"- 上一次的 {len(base)} 个仓库里：已消失（404）{len(gone_b)} 个，已归档 {len(arch_b)} 个，"
                f"已改名 {len(ren_b)} 个，本次没有采集 {len(missing)} 个。", ""]
        if gone_b:
            out += ["已消失：", ""] + [f"- {base[n].get('repo_name') or n}（上次总分 {base[n].get('total_score', '?')}）"
                                    for n in sorted(gone_b)] + [""]
        if arch_b:
            out += ["已归档：", ""] + [f"- {base[n].get('repo_name') or n}" for n in sorted(arch_b)] + [""]
        if ren_b:
            out += ["已改名：", ""] + [f"- {base[n].get('repo_name') or n} → {now_status[n]['full_name']}"
                                    for n in sorted(ren_b)] + [""]
        both = [(n, base[n], f[now_status[n]["requested"]]) for n in base
                if n in now_status and now_status[n]["requested"] in f and f[now_status[n]["requested"]]["complete"]]
        if both:
            out += ["两次都有评分的（两次的评分模型不同，分数只作方向性对照）：", "",
                    "| 仓库 | 上次总分 | 本次阶段 F 总分 | 本次是否被门槛淘汰 |", "|---|---|---|---|"]
            for n, b, cur in sorted(both, key=lambda x: -x[2]["total"])[:40]:
                out.append(f"| {b.get('repo_name') or n} | {b.get('total_score', '?')} | {cur['total']} | "
                           f"{'是：' + '；'.join(cur['gates']) if cur['eliminated'] else '否'} |")
            out.append("")
    if audit_notes:
        out += ["## 证据链接抽查（AI 核对）", "", audit_notes.strip(), ""]
    paths["G-03"] = d / "G-03_review.md"
    write_atomic(paths["G-03"], "\n".join(out))

    # ---- G-04 推荐 ----
    out = _head("G-04 推荐方案", result, cfg)
    ok = [n for n in key_s if g[n]["review"]["decision"] in ("推荐", "有条件推荐")]
    ok.sort(key=lambda n: -g[n]["composite"]["total"])
    out += ["## 策略类：主方案与备选", ""]
    if not ok:
        out += ["本次没有任何策略类项目同时达到“必须项覆盖率 ≥ 90% 且匹配分 ≥ 78”并通过全部硬规则，"
                "所以**不给出主方案**。综合分靠前的项目只适合作为参考实现阅读，见下表。", ""]
    else:
        primary = ok[0]
        used = {x["name"].lower() for x in g[primary]["dependencies"]}
        out += [f"- 主方案：{by_req[primary]['full_name']}（综合分 {g[primary]['composite']['total']}，"
                f"{g[primary]['review']['decision']}）。集成成本估计 {g[primary]['review']['integration_person_days']} 人日/模块。"]
        alts = []
        for n in ok[1:]:
            deps = {x["name"].lower() for x in g[n]["dependencies"]}
            if deps != used or not deps:
                alts.append(n)
        for i, n in enumerate(alts[:3], 1):
            only = sorted({x["name"] for x in g[n]["dependencies"]} - {x["name"] for x in g[primary]["dependencies"]})[:5]
            out.append(f"- 备选 {i}：{by_req[n]['full_name']}（综合分 {g[n]['composite']['total']}，{g[n]['review']['decision']}）。"
                       f"与主方案不重叠的关键依赖：{'、'.join(only) or '无'}。"
                       f"切换条件：主方案停止维护超过 180 天、出现未修复的高危漏洞，或许可证变更。"
                       f"预计切换成本 {g[n]['review']['integration_person_days']} 人日/模块。")
        if len(alts) < 2:
            out.append(f"- 合格的备选只有 {len(alts)} 个，不足两个：其余重点项目没有达到推荐标准，如实列在下表。")
        out.append("")
    out += ["| 项目 | 语言 | 许可证 | F 总分 | 匹配分 | 必须项覆盖率 | 综合分 | 周期关联度 | 路线 | 恶意代码检查 | 结论 |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for n in sorted(key_s, key=lambda n: -g[n]["composite"]["total"]):
        x, rec = g[n], by_req[n]
        out.append(f"| {rec['full_name']} | {rec.get('language') or ''} | {rec.get('license_spdx') or '无'} | {f[n]['total']} | "
                   f"{x['match']['match_score']} | {x['match']['must_coverage']}% | {x['composite']['total']} | "
                   f"{x['timeframe']['value']} | {'、'.join(x['routes']['routes']) or '—'} | {x['malware']['verdict']} | "
                   f"{x['review']['decision']} |")
    out.append("")
    out += [f"## 策略类：按路线分别推荐（按与 crypto {label}市场的关联度排序）", ""]
    for route, title in (("A", "配对成本到期套利"), ("B", "配对成本加提前退出"), ("C", "挂单做市、返佣和机会性锁定")):
        members = [n for n in key_s if route in g[n]["routes"]["routes"]]
        members.sort(key=lambda n: (-g[n]["timeframe"]["value"], -g[n]["composite"]["total"]))
        out += [f"### 路线 {route}：{title}", ""]
        good = [n for n in members if g[n]["review"]["decision"] in ("推荐", "有条件推荐")]
        if not members:
            out += ["重点项目里没有归入这条路线的。", ""]
            continue
        if not good:
            out.append("这条路线没有达到推荐标准的项目；下面的只能作为参考实现：")
        for n in members:
            x = g[n]
            out.append(f"- {by_req[n]['full_name']}：周期关联度 {x['timeframe']['value']}，综合分 {x['composite']['total']}，"
                       f"{x['review']['decision']}。依据：{'、'.join(x['routes']['basis'][route])}")
        out.append("")
    out += ["## 数据获取类：推荐与对比", ""]
    if not key_d:
        out += ["本次没有通过硬性门槛的数据获取类项目。", ""]
    else:
        good_d = [n for n in key_d if g[n]["review"]["decision"] in ("推荐", "有条件推荐", "仅作参考")]
        out += [f"做了深评的数据获取类项目 {len(key_d)} 个（含点名加入的），其中可以推荐或作参考的 {len(good_d)} 个"
                + ("（不足 3 个，如实列出）。" if len(good_d) < 3 else "。"), "",
                "| 项目 | 覆盖范围（成交 / 元数据 / 链上） | 更新频率 | 订单簿或价格历史 | 存储 | 清洗与增量 | 许可证 | 结论 |",
                "|---|---|---|---|---|---|---|---|"]
        for n in key_d:
            x, rec = g[n], by_req[n]
            s = {r["req_id"]: r for r in x["match"]["rows"]}
            lv = lambda rid: LEVEL_NAMES[s[rid]["level"]] if rid in s else "—"    # noqa: E731
            out.append(f"| {rec['full_name']} | {lv('D-01')} / {lv('D-02')} / {lv('D-06')} | "
                       f"近 90 天提交 {rec.get('commits_90d', 0)} 次，距最近推送 {f[n]['activity']['days_since_push']} 天 | "
                       f"{lv('D-04')} | {lv('D-03')} | {lv('D-05')} | {rec.get('license_spdx') or '无'} | "
                       f"{x['review']['decision']} |")
        out.append("")
    refs = cfg.get("data_reference") or []
    if refs:
        out += ["### 与官方接口、第三方数据商和自建方案的对比", "",
                "| 方案 | 类型 | 覆盖 | 价格 | 延迟 | 限额 | 来源与核对日期 |", "|---|---|---|---|---|---|---|"]
        kinds = {"official": "官方接口", "vendor": "第三方数据商", "self_built": "自建"}
        for r in refs:
            out.append(f"| {r.get('name')} | {kinds.get(r.get('kind'), r.get('kind'))} | {r.get('coverage', '未核实')} | "
                       f"{r.get('price', '未核实')} | {r.get('latency', '未核实')} | {r.get('limits', '未核实')} | "
                       f"{r.get('source', '')}（{r.get('as_of', '未注明')}） |")
        out.append("")
    paths["G-04"] = d / "G-04_recommendation.md"
    write_atomic(paths["G-04"], "\n".join(out))

    # ---- G-05 风险 ----
    out = _head("G-05 风险矩阵", result, cfg)
    out += ["风险分 = 可能性 × 影响（各 1–5）：1–6 低，8–12 中，15–25 高。", ""]
    for n in key_s + key_d:
        x, rec = g[n], by_req[n]
        out += [f"## {rec['full_name']}", "", "| 风险 | 可能性 | 影响 | 风险分 | 等级 | 说明 |", "|---|---|---|---|---|---|"]
        out += [f"| {r['risk']} | {r['likelihood']} | {r['impact']} | {r['score']} | {r['level']} | {r['note']} |"
                for r in x["risks"]]
        out += ["", f"恶意代码检查：{x['malware']['verdict']}"
                + (f"（自动判定为 {x['malware']['auto_verdict']}，AI 复核后改判；理由：{x['malware'].get('review_note', '')}）"
                   if x["malware"].get("auto_verdict") else "")]
        out += [f"- （{m['level']}）{m['indicator']}：{m['detail']} {m['link']}" for m in x["malware"]["findings"]]
        out.append("")
    paths["G-05"] = d / "G-05_risks.md"
    write_atomic(paths["G-05"], "\n".join(out))

    # ---- 重点项目五段评估 ----
    for n in key_s + key_d:
        rec = by_req[n]
        p = d / "projects" / (rec["full_name"].replace("/", "__") + ".md")
        write_atomic(p, project_markdown(rec, f[n], g[n], cfg, tf))
        paths[f"project:{rec['full_name']}"] = p
    return paths


def summary(records: list[dict], result: Mapping) -> dict:
    """给命令行和验证脚本用的小结（不含任何仓库正文）。"""
    f, g = result["f"], result["g"]
    counts: dict[str, int] = {}
    for r in records:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"generated_at": now_iso(), "timeframe": result["timeframe"], "candidates": len(records),
            "by_status": counts, "renamed": sum(1 for r in records if r.get("renamed_from")),
            "full_records": sum(1 for r in records if r.get("level") in ("basic", "deep")),
            "f_complete": sum(1 for x in f.values() if x["complete"]),
            "f_not_eliminated": len(result["ranked"]),
            "grades": {k: sum(1 for x in f.values() if x["complete"] and not x["eliminated"] and x["grade"] == k)
                       for k in "ABCD"},
            "key_strategy": [g[n]["full_name"] for n in result["key"]["strategy"]],
            "key_data": [g[n]["full_name"] for n in result["key"]["data"]],
            "recommended": [g[n]["full_name"] for n in g if g[n]["review"]["decision"] in ("推荐", "有条件推荐")],
            "malware": {v: sum(1 for x in g.values() if x["malware"]["verdict"] == v)
                        for v in ("clean", "review", "fail")}}
