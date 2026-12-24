"""阶段 F 初评和阶段 G 深评。全部依据采集到的静态内容打分，每个得分都带证据链接（提交号和行号）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping

from ..routes import score_text
from . import risk as risk_mod
from .collect import is_code, is_test

STRENGTH = {"none": 0.0, "meta": 0.5, "readme": 0.75, "code": 0.9, "code+test": 1.0}
LEVEL_NAMES = {"none": "没有证据", "meta": "只在描述或标签里", "readme": "README 明确写出", "code": "有对应的代码文件",
               "code+test": "代码和测试都有"}
T_MUST, T_NICE = 0.82, 0.75
COVERAGE_RX = re.compile(r"codecov|coveralls|pytest-cov|--cov\b|\bnyc\b|\bc8\b|tarpaulin|--coverage|coverage (?:run|report)",
                         re.I)
NONCOMMERCIAL_RX = re.compile(r"non-?commercial|CC[ -]BY[ -]NC|Business Source License|all rights reserved|proprietary",
                              re.I)
_TF_NEAR = r"(?:markets?|windows?|rounds?|up|btc|bitcoin|crypto|eth|sol|xrp|polymarket|binary|contracts?|updown|candles?)"
_TF_BEFORE = r"(?:btc|bitcoin|crypto|eth|sol|xrp|polymarket|up/?down|updown|up or down)"


def _tf_patterns(n: str) -> list[str]:
    """周期的写法要和市场有关的词挨在一起才算（例如 “BTC 5m”“5-minute markets”“updown-5m”），
    否则任何带 5 分钟 K 线的通用交易库都会被算成相关。"""
    unit = rf"(?<![0-9]){n}[-_ ]?(?:m|min|minute)s?"
    return [rf"up(?:-or-)?down-{n}m|{n}m-updown", rf"{unit}[-_ ]{_TF_NEAR}", rf"{_TF_BEFORE}[-_ ]?{unit}\b",
            rf"{n}\s*分钟"]


TF_PATTERNS = {"5m": _tf_patterns("5"), "15m": _tf_patterns("15")}
UPDOWN_PATTERNS = [r"up[-_ ]?down|up[-_ ]or[-_ ]down|涨跌"]


def repo_link(rec: Mapping, path: str | None = None, line: int | None = None) -> str:
    base = rec.get("html_url") or f"https://github.com/{rec.get('full_name')}"
    if not path:
        return base
    sha = rec.get("commit_sha") or rec.get("default_branch") or "HEAD"
    return f"{base}/blob/{sha}/{path}" + (f"#L{line}" if line else "")


@dataclass
class Evidence:
    level: str = "none"
    link: str = ""
    where: str = ""
    snippet: str = ""

    @property
    def strength(self) -> float:
        return STRENGTH[self.level]

    def as_dict(self) -> dict:
        return {"level": self.level, "strength": self.strength, "link": self.link, "where": self.where,
                "snippet": self.snippet}


def _first_line(text: str, rxs: list[re.Pattern]) -> tuple[int, str] | None:
    for no, line in enumerate(text.splitlines(), 1):
        if len(line) < 2000 and any(rx.search(line) for rx in rxs):
            return no, line.strip()[:160]
    return None


def find_evidence(rec: Mapping, patterns: list[str]) -> Evidence:
    """按最强证据取值：代码和测试 > 代码 > README > 描述或标签。"""
    rxs = [re.compile(p, re.I) for p in patterns]
    sources = rec.get("source_files") or {}
    code: Evidence | None = None
    test_hit = False
    for path, text in sources.items():
        hit = _first_line(text, rxs)
        if hit is None:
            continue
        if is_test(path):
            test_hit = True
        elif code is None:
            code = Evidence("code", repo_link(rec, path, hit[0]), f"{path}:{hit[0]}", hit[1])
    for group in ("manifests", "config_templates"):
        if code is not None:
            break
        for path, text in (rec.get(group) or {}).items():
            hit = _first_line(text or "", rxs)
            if hit:
                code = Evidence("code", repo_link(rec, path, hit[0]), f"{path}:{hit[0]}", hit[1])
                break
    for entry in rec.get("tree") or []:
        path = entry["path"]
        if not any(rx.search(path) for rx in rxs):
            continue
        if is_test(path):
            test_hit = True
        elif code is None and is_code(path):
            code = Evidence("code", repo_link(rec, path, 1), f"{path}:1", f"文件路径 {path}")
    if code is not None:
        if test_hit:
            code.level = "code+test"
        return code
    readme = rec.get("readme") or ""
    hit = _first_line(readme, rxs)
    if hit:
        path = rec.get("readme_path") or "README.md"
        return Evidence("readme", repo_link(rec, path, hit[0]), f"{path}:{hit[0]}", hit[1])
    meta = " ".join([rec.get("description") or ""] + list(rec.get("topics") or []))
    if any(rx.search(meta) for rx in rxs):
        return Evidence("meta", repo_link(rec), "仓库描述或标签", meta[:160])
    return Evidence()


def _days(ts: str | None, now: datetime) -> int | None:
    if not ts:
        return None
    try:
        return (now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).days
    except ValueError:
        return None


def license_class(rec: Mapping, cfg: Mapping) -> str:
    table = (cfg.get("github") or {}).get("license_points") or {}
    spdx = rec.get("license_spdx") or ""
    text = rec.get("license_text") or ""
    if spdx in (table.get("permissive") or []):
        return "permissive"
    if spdx in (table.get("weak_copyleft") or []):
        return "weak_copyleft"
    if spdx in (table.get("copyleft") or []):
        return "copyleft"
    if not spdx:
        return "none"
    if NONCOMMERCIAL_RX.search(text) or "NC" in spdx.split("-"):
        return "conflict"
    return "other"


LICENSE_POINTS = {"permissive": 15, "weak_copyleft": 9, "copyleft": 3, "other": 3, "conflict": 0, "none": 0}


def _tests(rec: Mapping) -> dict:
    tree = [e["path"] for e in rec.get("tree") or []]
    test_paths = [p for p in tree if is_test(p)]
    blob = " ".join(list((rec.get("ci_files") or {}).values()) + list((rec.get("manifests") or {}).values())
                    + [rec.get("readme") or ""])
    return {"tests_dir": 3 if test_paths else 0,
            "ci": 3 if rec.get("ci_files") else 0,
            "coverage": 2 if COVERAGE_RX.search(blob) or any("codecov" in p.lower() or ".coveragerc" in p for p in tree)
            else 0,
            "integration": 2 if any(re.search(r"integration|e2e", p, re.I) for p in test_paths) else 0}


def stage_f(rec: Mapping, reqs: Mapping, cfg: Mapping, now: datetime | None = None) -> dict:
    """阶段 F：硬性门槛 + 总分 100（功能 35、活跃度 20、维护 15、许可证 15、测试 10、集成难度 5）。"""
    now = now or datetime.now(timezone.utc)
    gcfg = cfg.get("github") or {}
    out: dict = {"full_name": rec.get("full_name"), "complete": rec.get("level") in ("basic", "deep"), "gates": []}
    lic = license_class(rec, cfg)
    days = _days(rec.get("pushed_at"), now)
    if rec.get("archived"):
        out["gates"].append("已归档")
    if lic == "none":
        out["gates"].append("没有许可证")
    elif lic == "conflict":
        out["gates"].append("许可证与商业使用冲突")
    if days is not None and days > int(gcfg.get("stale_days_gate", 365)):
        out["gates"].append(f"主分支超过 {gcfg.get('stale_days_gate', 365)} 天没有更新")
    function: dict = {}
    for feat in reqs.get("feature") or []:
        ev = find_evidence(rec, feat["evidence_terms"])
        function[feat["id"]] = {"name": feat.get("name", feat["id"]), "points": feat["points"],
                                "score": round(feat["points"] * ev.strength, 2), **ev.as_dict()}
    out["function"] = function
    out["function_total"] = round(sum(f["score"] for f in function.values()), 2)
    if out["complete"] and find_evidence(rec, [r"polymarket"]).strength == 0:
        # 描述、README、依赖、路径和代码里都没有出现 Polymarket：这是别的题材的项目
        out["gates"].append("缺少关键模块且难以扩展（仓库里没有出现 Polymarket）")
    push = 0 if days is None else 10 if days <= 30 else 8 if days <= 90 else 5 if days <= 180 else 2 if days <= 365 else 0
    c90 = rec.get("commits_90d", 0)
    contrib = rec.get("contributors", 0)
    out["activity"] = {"days_since_push": days, "last_push": push,
                       "commits_90d": 6 if c90 >= 30 else 4 if c90 >= 10 else 2 if c90 >= 1 else 0,
                       "contributors": 4 if contrib >= 5 else 3 if contrib >= 3 else 2 if contrib == 2
                       else 1 if contrib == 1 else 0}
    out["activity_total"] = push + out["activity"]["commits_90d"] + out["activity"]["contributors"]
    issues = rec.get("issues") or {}
    med = issues.get("median_first_response_hours")
    if med is not None:
        first = 6 if med <= 48 else 4 if med <= 168 else 2 if med <= 720 else 1
    else:
        first = 2 if not issues.get("sampled") else 0      # 没有 Issue 无法判断，给偏低的中间分；有 Issue 却无人回应得 0
    merged = rec.get("prs_merged_90d", 0)
    growth = issues.get("opened_90d", 0) - issues.get("closed_90d", 0)
    out["maintenance"] = {"median_first_response_hours": med, "first_response": first,
                          "merged_prs_90d": 6 if merged >= 10 else 4 if merged >= 3 else 2 if merged >= 1 else 0,
                          "open_issue_growth": 3 if growth <= 0 else 2 if growth <= 5 else 1 if growth <= 15 else 0,
                          "growth": growth}
    out["maintenance_total"] = first + out["maintenance"]["merged_prs_90d"] + out["maintenance"]["open_issue_growth"]
    out["license_class"], out["license_points"] = lic, LICENSE_POINTS[lic]
    out["tests"] = _tests(rec)
    out["tests_total"] = sum(out["tests"].values())
    lang = (rec.get("language") or "").lower()
    readme = rec.get("readme") or ""
    integration = (2 if lang in ("python", "typescript", "javascript") else 1 if lang in ("rust", "go") else 0) \
        + (1 if rec.get("manifests") else 0) + (1 if rec.get("config_templates") else 0) \
        + (1 if len(readme) >= 1500 and re.search(r"install|安装|usage|quick ?start|使用|getting started", readme, re.I)
           else 0)
    out["integration"] = integration
    out["total"] = round(out["function_total"] + out["activity_total"] + out["maintenance_total"]
                         + out["license_points"] + out["tests_total"] + integration, 2)
    t = out["total"]
    out["grade"] = "A" if t >= 80 else "B" if t >= 70 else "C" if t >= 60 else "D"
    out["eliminated"] = bool(out["gates"])
    return out


def confidence(rec: Mapping, cfg: Mapping) -> float:
    c = (cfg.get("github") or {}).get("confidence") or {}
    value = float(c.get("base", 0.9))
    if rec.get("readme"):
        value += float(c.get("readme", 0.05))
    if rec.get("tree") and not rec.get("tree_truncated"):
        value += float(c.get("full_tree", 0.05))
    if rec.get("source_files"):
        value += float(c.get("source_files", 0.05))
    return round(min(max(value, 0.9), 1.05), 2)


def match_scores(rec: Mapping, reqs: Mapping, cfg: Mapping, category: str) -> dict:
    rows, num, den, must_num, must_den = [], 0.0, 0.0, 0.0, 0.0
    must_levels: list[str] = []
    for req in reqs.get("requirement") or []:
        if req.get("category", "strategy") != category:
            continue
        ev = find_evidence(rec, req["evidence_terms"])
        t = T_MUST if req.get("must_have") else T_NICE
        ratio = min(ev.strength / t, 1.0)
        w = float(req.get("weight", 1))
        num += w * ratio
        den += w
        if req.get("must_have"):
            must_num += w * ratio
            must_den += w
            must_levels.append(ev.level)
        rows.append({"req_id": req["req_id"], "description": req["description"], "priority": req.get("priority", ""),
                     "weight": w, "must_have": bool(req.get("must_have")), "t": t, "s": ev.strength,
                     "ratio": round(ratio, 3), **{k: v for k, v in ev.as_dict().items() if k != "strength"}})
    conf = confidence(rec, cfg)
    score = min(100.0 * num / den * conf, 100.0) if den else 0.0
    coverage = 100.0 * must_num / must_den if must_den else 0.0
    return {"rows": rows, "confidence": conf, "match_score": round(score, 1), "must_coverage": round(coverage, 1),
            "must_levels": must_levels}


def _rule(rule: str, name: str, result: str, detail: str) -> dict:
    return {"rule": rule, "name": name, "result": result, "detail": detail}


def hard_rules(rec: Mapping, f: Mapping, match: Mapping, malware: Mapping, vulns: Mapping, cfg: Mapping) -> list[dict]:
    gcfg = cfg.get("github") or {}
    lic = f["license_class"]
    spdx = rec.get("license_spdx") or "无"
    rules = [_rule("R-01", "许可证允许商用和修改",
                   {"permissive": "pass", "weak_copyleft": "pass", "copyleft": "conditional", "other": "conditional"}
                   .get(lic, "fail"),
                   {"permissive": f"{spdx}：允许商用和修改",
                    "weak_copyleft": f"{spdx}：允许商用，修改该库本身的部分要开源",
                    "copyleft": f"{spdx}：允许商用，但修改后分发（AGPL 还包括提供网络服务）时整体要以同一许可证开源，"
                                "不适合闭源集成",
                    "other": f"{spdx}：自定义许可证，需人工确认", "conflict": f"{spdx}：与商业使用冲突",
                    "none": "没有许可证"}[lic])]
    cov = match["must_coverage"]
    readme_only = [lv for lv in match["must_levels"] if lv in ("readme", "meta")]
    if cov >= 90 and not readme_only:
        r2 = ("pass", f"必须项覆盖率 {cov}%，每项都有代码证据")
    elif cov >= 90:
        r2 = ("conditional", f"必须项覆盖率 {cov}%，但有 {len(readme_only)} 项只有 README 或描述说明、找不到对应代码")
    else:
        r2 = ("fail", f"必须项覆盖率 {cov}%，低于 90%")
    rules.append(_rule("R-02", "必须功能齐全", *r2))
    days = f["activity"]["days_since_push"]
    limit = int(gcfg.get("maintained_days", 180))
    rules.append(_rule("R-03", f"{limit} 天内有维护", "pass" if days is not None and days <= limit else "fail",
                       f"距最近推送 {days} 天"))
    tests = f["tests"]
    runs = [r for r in rec.get("ci_runs") or [] if r.get("conclusion")]
    last = runs[0]["conclusion"] if runs else "无记录"
    if tests["tests_dir"] and tests["ci"]:
        r4 = ("pass" if last in ("success", "无记录") else "conditional", f"有测试目录和 CI 配置；最近一次公开的 CI 结论：{last}")
    elif tests["tests_dir"] or tests["ci"]:
        r4 = ("conditional", f"测试目录：{'有' if tests['tests_dir'] else '无'}；CI：{'有' if tests['ci'] else '无'}")
    else:
        r4 = ("fail", "没有测试目录，也没有 CI 配置")
    rules.append(_rule("R-04", "可测试（静态证据）", *r4))
    lang = rec.get("language") or "未知"
    rules.append(_rule("R-05", "技术栈兼容",
                       "pass" if lang in ("Python", "TypeScript", "JavaScript") else
                       "conditional" if lang in ("Rust", "Go") else "fail",
                       f"主要语言 {lang}" + ("" if lang in ("Python", "TypeScript", "JavaScript") else "：与本方案的 Python 栈不同，"
                                             "只能作为独立进程或参考实现")))
    risk_row = next((r for r in match["rows"] if r["req_id"] in ("S-06",)), None)
    if risk_row is None:
        rules.append(_rule("R-06", "有风控扩展点", "pass", "不适用：数据获取类项目不涉及下单风控"))
    else:
        rules.append(_rule("R-06", "有风控扩展点",
                           "pass" if risk_row["s"] >= 0.9 else "conditional" if risk_row["s"] >= 0.5 else "fail",
                           f"{LEVEL_NAMES[risk_row['level']]} {risk_row['link']}".strip()))
    if malware.get("verdict") == "fail" or vulns.get("malicious"):
        r7 = ("fail", "依赖或代码里有确凿的恶意迹象")
    elif vulns.get("error"):
        r7 = ("conditional", f"OSV 查询失败：{vulns['error']}")
    elif vulns.get("high_pinned"):
        r7 = ("fail", "锁定版本存在高危漏洞：" + "、".join(f"{v['name']}@{v['version']} {v['id']}"
                                                  for v in vulns["high_pinned"][:5]))
    elif vulns.get("high_range"):
        r7 = ("conditional", "版本范围的下限存在高危漏洞（实际安装的版本可能已修复）：" + "、".join(
            f"{v['name']}≥{v['version']} {v['id']}" for v in vulns["high_range"][:5]))
    elif vulns.get("unassessed"):
        r7 = ("conditional", f"有 {len(vulns['unassessed'])} 条漏洞记录没能取到严重程度（查询失败或记录里没有等级），"
                             "不能确认没有高危漏洞：" + "、".join(vulns["unassessed"][:5]))
    elif not vulns.get("checked"):
        r7 = ("conditional", "没有读到依赖清单，无法检查")
    else:
        r7 = ("pass", f"用 OSV 检查了 {vulns['checked']} 个依赖，没有发现高危漏洞或恶意包")
    rules.append(_rule("R-07", "没有未修复的高危漏洞", *r7))
    return rules


def timeframe_relevance(rec: Mapping, timeframe: str) -> dict:
    tfs = list(TF_PATTERNS) if timeframe == "all" else [timeframe]
    best = Evidence()
    for tf in tfs:
        ev = find_evidence(rec, TF_PATTERNS[tf])
        if ev.strength > best.strength:
            best = ev
    updown = find_evidence(rec, UPDOWN_PATTERNS)
    value = round(0.7 * best.strength + 0.3 * updown.strength, 3)
    return {"value": value, "timeframe": best.as_dict(), "updown": updown.as_dict()}


def route_fit(rec: Mapping, routes_rules: Mapping) -> dict:
    sources = "\n".join(t for p, t in (rec.get("source_files") or {}).items() if not is_test(p))[:200000]
    text = "\n".join([rec.get("description") or "", " ".join(rec.get("topics") or []), rec.get("readme") or ""]
                     + [p for p in (e["path"] for e in rec.get("tree") or []) if is_code(p)][:400] + [sources])
    hits = [h for h in score_text(text, routes_rules) if h.route in ("A", "B", "C")]
    min_score = float((routes_rules.get("settings") or {}).get("min_score", 2.0))
    matched = [h for h in hits if h.score >= min_score]
    return {"scores": {h.route: h.score for h in hits}, "routes": [h.route for h in matched],
            "primary": matched[0].route if matched else None,
            "basis": {h.route: [b["label"] for b in h.basis] for h in matched},
            "best": max((h.score for h in hits), default=0.0)}


def select_key(records: list[Mapping], f_all: Mapping[str, Mapping], cfg: Mapping, timeframe: str,
               scale: int = 1, focus: list[str] | tuple[str, ...] = ()) -> dict:
    """选重点项目：按阶段 F 总分取前列（策略类前 N 个、数据类前 M 个）。

    策略类另有一个前提：与所选周期的涨跌市场有关联。F 总分里有 65 分与题材无关，不加这个前提会选出通用交易库；
    有关联的不够时，再用其余的按总分补足（filler），并在结果里标出来。scale 用来多取几倍（采集时预留余量）。
    focus 是用户点名要深评的仓库：只要有完整记录就加入，即使排名靠后或被门槛淘汰（报告里会写明门槛）。
    """
    gcfg = cfg.get("github") or {}
    by_name = {r["requested"]: r for r in records}
    ranked = sorted((n for n, f in f_all.items() if f["complete"] and not f["eliminated"]),
                    key=lambda n: (-f_all[n]["total"], n.lower()))
    min_rel = float(gcfg.get("key_min_relevance", 0.5))
    n_s, n_d = int(gcfg.get("key_strategy", 10)) * scale, int(gcfg.get("key_data", 5)) * scale
    strategy = [n for n in ranked if by_name[n].get("category") != "data"]
    relevance = {n: timeframe_relevance(by_name[n], timeframe)["value"] for n in strategy}
    # 有关联 = 周期关联度达标，并且找得到 Polymarket 接口的证据（SDK、接口地址或客户端代码）
    on_topic = [n for n in strategy if relevance[n] >= min_rel
                and f_all[n]["function"].get("polymarket_api", {}).get("strength", 0) > 0]
    filler = [n for n in strategy if n not in on_topic][: max(n_s - len(on_topic), 0)]
    key_s = on_topic[:n_s] + filler
    key_d = [n for n in ranked if by_name[n].get("category") == "data"][:n_d]
    wanted = {f.lower() for f in focus}
    added = []
    for r in records:
        names = {r["requested"].lower(), (r.get("full_name") or "").lower(), (r.get("renamed_from") or "").lower()}
        if wanted & names and f_all.get(r["requested"], {}).get("complete") and r["requested"] not in key_s + key_d:
            (key_d if r.get("category") == "data" else key_s).append(r["requested"])
            added.append(r["requested"])
    return {"ranked": ranked, "strategy": key_s, "filler": filler, "on_topic": len(on_topic), "data": key_d,
            "min_relevance": min_rel, "focus_added": added}


def _score5(x: float) -> int:
    return max(1, min(5, 1 + round(4 * x)))


def stage_g(rec: Mapping, f: Mapping, reqs: Mapping, cfg: Mapping, routes_rules: Mapping, osv: Mapping,
            high: list[dict], timeframe: str = "all", manual: Mapping | None = None,
            now: datetime | None = None) -> dict:
    """阶段 G：匹配度、硬规则、恶意代码迹象、风险矩阵、综合分和复核清单。"""
    now = now or datetime.now(timezone.utc)
    category = rec.get("category", "strategy")
    deps = risk_mod.parse_dependencies(rec.get("manifests") or {})
    match = match_scores(rec, reqs, cfg, category)
    malware = risk_mod.malware_scan(rec, deps, osv, cfg, repo_link)
    manual = manual or {}
    if manual.get("malware_verdict") and malware["verdict"] == "review":
        malware["auto_verdict"] = "review"
        malware["verdict"] = manual["malware_verdict"]
        malware["review_note"] = manual.get("reason", "")
    vulns = {"checked": osv.get("checked", 0), "error": osv.get("error"), "malicious": osv.get("malicious") or [],
             "high_pinned": [v for v in high if v["pinned"]], "high_range": [v for v in high if not v["pinned"]],
             "unassessed": list(osv.get("unassessed") or []), "all": osv.get("vulns") or []}
    rules = hard_rules(rec, f, match, malware, vulns, cfg)
    risks = risk_mod.risk_matrix(rec, f["license_class"], malware, vulns, f["tests"],
                                 f["activity"]["days_since_push"], deps)
    tf = timeframe_relevance(rec, timeframe)
    routes = route_fit(rec, routes_rules)
    by_req = {r["req_id"]: r for r in match["rows"]}
    s = lambda rid: by_req.get(rid, {}).get("s", 0.0)     # noqa: E731
    rule_stability = 100.0 * sum({"pass": 1.0, "conditional": 0.6}.get(r["result"], 0.0) for r in rules) / len(rules)
    engineering = 100.0 * (f["activity_total"] + f["maintenance_total"] + f["tests_total"]) / 45.0
    if category == "strategy":
        strategy_fit = 100.0 * (0.6 * tf["value"] + 0.4 * min(routes["best"] / 6.0, 1.0))
        arch = _score5((s("S-01") + s("S-03") + s("S-05")) / 3)
        control = _score5((s("S-05") + s("S-06") + s("S-07")) / 3)
        observability = 100.0 * s("S-11")
    else:
        strategy_fit = match["must_coverage"]
        arch = _score5((s("D-01") + s("D-02") + s("D-03")) / 3)
        control = _score5((s("D-05") + s("D-08") + s("D-03")) / 3)
        observability = 100.0 * find_evidence(rec, [r"logging|logger|loguru|tqdm|progress"]).strength
    lang = rec.get("language") or ""
    integration = 100.0 * (0.6 * f["integration"] / 5.0
                           + 0.4 * {"Python": 1.0, "TypeScript": 1.0, "JavaScript": 0.75, "Rust": 0.5, "Go": 0.5}
                           .get(lang, 0.25))
    person_days = round(3 + (100.0 - integration) / 100.0 * 12)
    composite = round(0.30 * match["match_score"] + 0.20 * rule_stability + 0.15 * engineering
                      + 0.20 * strategy_fit + 0.10 * integration + 0.05 * observability, 1)
    review = {"architecture": arch, "strategy_fit": _score5(strategy_fit / 100.0), "controllability": control,
              "maintainability": _score5(engineering / 100.0),
              "compliance": "通过" if rules[0]["result"] != "fail" and malware["verdict"] != "fail" else "不通过",
              "integration_person_days": person_days}
    recommend = match["must_coverage"] >= 90 and match["match_score"] >= 78
    no_fail = all(r["result"] != "fail" for r in rules)
    all_pass = all(r["result"] == "pass" for r in rules)      # 有任何一条规则是 conditional，最多只能“有条件推荐”
    checklist_ok = (review["architecture"] >= 4 and review["strategy_fit"] >= 4 and review["controllability"] >= 4
                    and review["maintainability"] >= 3 and review["compliance"] == "通过" and person_days <= 10)
    if f.get("gates"):
        decision = "不推荐（硬性门槛：" + "；".join(f["gates"]) + "）"
        recommend = False
    elif malware["verdict"] == "fail":
        decision = "不推荐（有确凿的恶意迹象）"
    elif recommend and all_pass and checklist_ok and malware["verdict"] == "clean":
        decision = "推荐"
    elif recommend and no_fail:
        decision = "有条件推荐"
    elif match["must_coverage"] >= 70 and review["compliance"] == "通过":
        decision = "仅作参考"
    else:
        decision = "不推荐"
    findings = [f"匹配分 {match['match_score']}，必须项覆盖率 {match['must_coverage']}%，置信系数 {match['confidence']}",
                f"周期关联度 {tf['value']}（{LEVEL_NAMES[tf['timeframe']['level']]}）；路线 {'、'.join(routes['routes']) or '未归入'}"]
    open_issues = [f"{r['rule']} {r['name']}：{r['result']}，{r['detail']}" for r in rules if r["result"] != "pass"]
    open_issues += [f"{x['indicator']}（{x['level']}）：{x['detail']}" for x in malware["findings"]
                    if x["level"] != "info"]
    return {"full_name": rec["full_name"], "category": category, "match": match, "rules": rules, "malware": malware,
            "vulns": vulns, "risks": risks, "timeframe": tf, "routes": routes, "dependencies": deps,
            "composite": {"match": match["match_score"], "rule_stability": round(rule_stability, 1),
                          "engineering": round(engineering, 1), "strategy_fit": round(strategy_fit, 1),
                          "integration": round(integration, 1), "observability": round(observability, 1),
                          "total": composite},
            "review": {**review, "decision": decision, "key_findings": findings, "open_issues": open_issues,
                       "owner": "待指定（AI 复核，未经人工确认）",
                       "due_date": (now + timedelta(days=14)).strftime("%Y-%m-%d")},
            "recommend": recommend}


def low_distinction(results: list[Mapping]) -> list[tuple[str, str, float]]:
    """同一类别里匹配分相差不到 3 分的项目对：区分度低，需要重点复核。"""
    out = []
    for i, a in enumerate(results):
        for b in results[i + 1:]:
            if a["category"] == b["category"]:
                diff = abs(a["match"]["match_score"] - b["match"]["match_score"])
                if diff < 3:
                    out.append((a["full_name"], b["full_name"], round(diff, 1)))
    return out


def usability(rec: Mapping, f: Mapping, g: Mapping) -> dict:
    """开箱可用程度：代码完整性、依赖复杂度、配置难度、文档完善度，各 1–5 分（5 分最好）。"""
    n_deps = len(g["dependencies"])
    readme = rec.get("readme") or ""
    return {"code_completeness": _score5(g["match"]["must_coverage"] / 100.0),
            "dependency_complexity": 5 if n_deps <= 8 else 4 if n_deps <= 20 else 3 if n_deps <= 40 else 2,
            "config_difficulty": 4 if rec.get("config_templates") else 2,
            "docs": 5 if len(readme) >= 6000 else 4 if len(readme) >= 3000 else 3 if len(readme) >= 1500
            else 2 if len(readme) >= 400 else 1,
            "n_dependencies": n_deps}
