"""依赖解析、OSV 查询、恶意代码迹象和风险矩阵。全部基于静态内容，不安装、不运行被评估的项目。"""

from __future__ import annotations

import json
import re
import tomllib
from typing import Mapping

from ..http import Http, NetworkError

_EXACT = re.compile(r"^\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.-]+)?$")
_VERSION = re.compile(r"\d+(?:\.\d+){0,3}(?:[-+][0-9A-Za-z.-]+)?")
KEY_PATTERN = r"PRIVATE[_ ]?KEY|privateKey|MNEMONIC|seed[_ ]?phrase|SECRET[_ ]?KEY"
NET_SEND = r"requests\.post|httpx\.post|axios\.post|fetch\(|\.post\(|http\.request|https\.request|urlopen|socket\.|XMLHttpRequest|webhook"
OBFUSCATION = r"eval\(\s*atob|eval\(\s*Buffer\.from|new Function\(\s*atob|fromCharCode\([^)]{80,}|exec\(\s*base64|child_process[^\n]{0,80}(?:curl|wget|powershell)"


# ---------------------------------------------------------------- 依赖

def _spec(spec: str) -> tuple[str | None, bool]:
    spec = (spec or "").strip()
    if not spec or spec in ("*", "latest") or spec.startswith(("git", "http", "file:", "link:", "workspace:", "npm:")):
        return None, False
    if _EXACT.match(spec.lstrip("=v")):
        return spec.lstrip("=v"), True
    m = _VERSION.search(spec)
    return (m.group(0), False) if m else (None, False)


def _table_version(spec) -> str:
    """依赖的版本写法：字符串；带 version 的表；Poetry 的“多个约束”列表（取第一个带 version 的）。"""
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        return str(spec.get("version", ""))
    if isinstance(spec, list):
        return next((str(s["version"]) for s in spec if isinstance(s, dict) and s.get("version")), "")
    return ""


def parse_dependencies(manifests: Mapping[str, str]) -> list[dict]:
    deps: list[dict] = []

    def add(eco: str, name: str, spec: str, manifest: str) -> None:
        version, pinned = _spec(spec)
        deps.append({"ecosystem": eco, "name": name.strip(), "version": version, "pinned": pinned,
                     "manifest": manifest})

    for path, text in manifests.items():
        base = path.rsplit("/", 1)[-1]
        if not text:
            continue
        try:
            if base == "package.json":
                data = json.loads(text)
                if not isinstance(data, dict):
                    continue
                for section in ("dependencies", "devDependencies", "optionalDependencies"):
                    block = data.get(section)
                    for name, spec in (block.items() if isinstance(block, dict) else ()):
                        spec = str(spec)
                        if spec.startswith("npm:"):         # 别名：真正安装的是 npm:<包名>@<版本>
                            real, _, version = spec[4:].rpartition("@")
                            name, spec = (real, version) if real else (spec[4:], "")
                        add("npm", name, spec, path)
            elif base.startswith("requirements") and base.endswith(".txt"):
                for line in text.splitlines():
                    line = line.split("#")[0].strip()
                    m = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(?:(==|>=|~=|<=|>|<)\s*([^\s;,]+))?", line)
                    if line and m and not line.startswith(("-", "git+", "http")):
                        spec = (m.group(3) or "") if m.group(2) == "==" else (m.group(2) or "") + (m.group(3) or "")
                        add("PyPI", m.group(1), spec, path)
            elif base == "pyproject.toml":
                data = tomllib.loads(text)
                project = data.get("project") if isinstance(data.get("project"), dict) else {}
                listed = project.get("dependencies")
                for item in (listed if isinstance(listed, list) else ()):
                    if not isinstance(item, str):
                        continue
                    m = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(.*)$", item)
                    if m:
                        spec = m.group(2).split(";")[0].strip()
                        add("PyPI", m.group(1), spec[2:] if spec.startswith("==") else spec, path)
                tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
                poetry = (tool.get("poetry") or {}).get("dependencies") if isinstance(tool.get("poetry"), dict) else {}
                for name, spec in (poetry.items() if isinstance(poetry, dict) else ()):
                    if name.lower() != "python":
                        add("PyPI", name, _table_version(spec), path)
            elif base == "Cargo.toml":
                data = tomllib.loads(text)
                cargo = data.get("dependencies")
                for name, spec in (cargo.items() if isinstance(cargo, dict) else ()):
                    spec = _table_version(spec)
                    add("crates.io", name, spec, path)
                    if not spec.strip().startswith("="):    # Cargo 里不带 “=” 的版本号是 ^ 范围，不算锁定
                        deps[-1]["pinned"] = False
            elif base == "go.mod":
                for m in re.finditer(r"^\s*(?:require\s+)?([\w./-]+\.[\w./-]+)\s+v(\d[^\s]*)", text, re.M):
                    add("Go", m.group(1), m.group(2), path)
        except (ValueError, TypeError, AttributeError, tomllib.TOMLDecodeError):
            continue                                       # 形状意外的清单：跳过它，不影响别的清单和别的仓库
    seen, out = set(), []
    for d in deps:
        key = (d["ecosystem"], d["name"].lower())
        if d["name"] and key not in seen:
            seen.add(key)
            out.append(d)
    return out


# ---------------------------------------------------------------- OSV

def _vtuple(version: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", version.split("-")[0].split("+")[0])[:4])


def _in_range(version: str, rng: tuple[str, str | None, bool]) -> bool:
    lo, hi, inclusive = rng
    v = _vtuple(version)
    if not v or v < _vtuple(lo):
        return False
    if hi is None:
        return True
    return v <= _vtuple(hi) if inclusive else v < _vtuple(hi)


def _may_resolve_to(dep: dict, bad_versions: list[str], bad_ranges: list[tuple] | None = None) -> list[str]:
    """声明的版本（或版本范围）可能装到哪些被植入恶意代码的版本。

    锁定版本：只有它本身在受影响的版本或区间里才算。没有锁定：按 ^ 范围近似——同一主版本、且不低于下限的受影响版本
    都可能被装到。"""
    bad_ranges = bad_ranges or []
    label = lambda r: f"{r[0]}–{r[1] or '最新'}"              # noqa: E731
    if dep["pinned"]:
        hits = [v for v in bad_versions if v == dep["version"]]
        return hits + [label(r) for r in bad_ranges if _in_range(dep["version"], r)]
    if not dep["version"]:
        return list(bad_versions) + [label(r) for r in bad_ranges]
    base = _vtuple(dep["version"])
    out = []
    for v in bad_versions:
        t = _vtuple(v)
        if t and base and t[0] == base[0] and t >= base:
            out.append(v)
    for r in bad_ranges:
        hi = _vtuple(r[1]) if r[1] else None
        same_major = (hi or _vtuple(r[0]))[0] == base[0] if base else True
        if same_major and (hi is None or base < hi or (r[2] and base == hi)):
            out.append(label(r))
    return out


def _mal_detail(http: Http, vuln_id: str, name: str, endpoint: str) -> tuple[bool, list[str], list[tuple]] | None:
    """恶意包记录的范围：(是否整个包都是恶意的, 受影响的具体版本, 受影响的版本区间)。查不到详情返回 None。"""
    try:
        resp = http.get(endpoint.rstrip("/") + f"/vulns/{vuln_id}")
    except NetworkError:
        return None
    if resp.status_code != 200:
        return None                                       # 查询失败不等于“整个包是恶意包”：交给调用方标成待复核
    whole, versions, ranges = False, [], []
    for a in resp.json().get("affected") or []:
        if ((a.get("package") or {}).get("name") or "").lower() != name.lower():
            continue
        versions += a.get("versions") or []
        for r in a.get("ranges") or []:
            lo = None
            for e in r.get("events") or []:
                if "introduced" in e:
                    lo = e["introduced"]
                elif lo is not None and ("fixed" in e or "last_affected" in e):
                    if lo != "0" or True:
                        ranges.append((lo, e.get("fixed") or e.get("last_affected"), "last_affected" in e))
                    lo = None
            if lo == "0":
                whole = True                               # 从 0 开始、没有修复版本：整个包都是恶意的
            elif lo is not None:
                ranges.append((lo, None, False))
    if not versions and not ranges and not whole:
        whole = True
    return whole, sorted(set(versions)), ranges


def osv_query(http: Http, deps: list[dict], endpoint: str, max_packages: int = 60) -> dict:
    """查询 OSV。返回：
    malicious   确凿：整个包是恶意包，或声明的版本正是被植入恶意代码的版本
    compromised 正常的包有个别版本被植入过恶意代码：may_resolve 不为空表示版本范围可能装到它（疑似），为空只作提示
    vulns       带版本号查到的已知漏洞
    每个依赖查两次：只按包名查（找 MAL- 开头的记录）；带版本号再查一次。
    """
    deps = deps[:max_packages]
    out = {"malicious": [], "compromised": [], "vulns": [], "checked": len(deps), "error": None}
    if not deps:
        return out
    queries = [{"package": {"name": d["name"], "ecosystem": d["ecosystem"]}} for d in deps]
    versioned = [d for d in deps if d["version"]]
    queries += [{"package": {"name": d["name"], "ecosystem": d["ecosystem"]}, "version": d["version"]}
                for d in versioned]
    resp = http.post(endpoint.rstrip("/") + "/querybatch", json={"queries": queries})
    if resp.status_code != 200:
        out["error"] = f"OSV 返回 HTTP {resp.status_code}"
        return out
    results = resp.json().get("results") or []
    at_version: dict[tuple, set] = {}
    for d, res in zip(versioned, results[len(deps):]):
        all_ids = {v["id"] for v in (res or {}).get("vulns") or [] if v.get("id")}
        at_version[(d["ecosystem"], d["name"])] = {i for i in all_ids if i.startswith("MAL-")}
        ids = sorted(i for i in all_ids if not i.startswith("MAL-"))
        if ids:
            out["vulns"].append({"name": d["name"], "ecosystem": d["ecosystem"], "version": d["version"],
                                 "pinned": d["pinned"], "ids": ids})
    for d, res in zip(deps, results[:len(deps)]):
        mal = sorted({v["id"] for v in (res or {}).get("vulns") or [] if v.get("id", "").startswith("MAL-")})
        if not mal:
            continue
        hit = {"name": d["name"], "ecosystem": d["ecosystem"], "ids": mal, "version": d["version"],
               "pinned": d["pinned"]}
        if at_version.get((d["ecosystem"], d["name"])) and d["pinned"]:
            out["malicious"].append(hit)                   # 锁定的版本本身就在恶意记录里
            continue
        whole, bad_versions, bad_ranges, lookup_failed = False, [], [], False
        for vid in mal[:3]:
            detail = _mal_detail(http, vid, d["name"], endpoint)
            if detail is None:
                lookup_failed = True
                continue
            w, versions, ranges = detail
            whole = whole or w
            bad_versions += versions
            bad_ranges += ranges
        bad_versions = sorted(set(bad_versions))
        may = _may_resolve_to(d, bad_versions, bad_ranges)
        if whole or (d["pinned"] and may):
            out["malicious"].append(hit)                   # 整个包是恶意的，或锁定的版本正好受影响
        elif lookup_failed and not bad_versions and not bad_ranges:
            # 有恶意记录，但查不到它影响哪些版本：既不能说是恶意包，也不能放过，标成疑似、等人工复核
            out["compromised"].append({**hit, "bad_versions": [], "lookup_failed": True,
                                       "may_resolve": ["查不到恶意记录的详情，无法确认受影响的版本"]})
        else:
            shown = bad_versions[:10] + [f"{lo}–{hi or '最新'}" for lo, hi, _ in bad_ranges[:5]]
            out["compromised"].append({**hit, "bad_versions": shown, "may_resolve": may[:5]})
    return out


def osv_package(http: Http, name: str, ecosystem: str, endpoint: str) -> list[str]:
    """单个包名的全部 OSV 记录编号（doctor 和验收用）。"""
    resp = http.post(endpoint.rstrip("/") + "/query", json={"package": {"name": name, "ecosystem": ecosystem}})
    if resp.status_code != 200:
        raise RuntimeError(f"OSV 返回 HTTP {resp.status_code}")
    return sorted(v["id"] for v in resp.json().get("vulns") or [])


def osv_severity(http: Http, vuln_id: str, endpoint: str) -> str:
    """严重程度：CRITICAL / HIGH / MODERATE / LOW；查不到或记录里没有等级时是 UNKNOWN（不能当成不严重）。"""
    try:
        resp = http.get(endpoint.rstrip("/") + f"/vulns/{vuln_id}")
    except NetworkError:
        return "UNKNOWN"
    if resp.status_code != 200:
        return "UNKNOWN"
    data = resp.json()
    sev = ((data.get("database_specific") or {}).get("severity") or "").upper()
    if sev:
        return sev
    for s in data.get("severity") or []:
        m = re.search(r"(\d+\.\d+)$", s.get("score", ""))
        if m:
            score = float(m.group(1))
            return "CRITICAL" if score >= 9 else "HIGH" if score >= 7 else "MODERATE" if score >= 4 else "LOW"
    return "UNKNOWN"


def assess_vulns(http: Http, osv: Mapping, endpoint: str, limit: int = 200) -> tuple[list[dict], list[str]]:
    """对带版本号查到的漏洞逐个取严重程度。返回 (高危和严重的, 没能评估的编号)。

    没能评估的：超过查询上限的、详情查不到的、记录里没有等级的。有这样的编号时不能说“没有高危漏洞”。"""
    high, unassessed, budget, cache = [], [], limit, {}
    for hit in osv.get("vulns") or []:
        for vid in hit["ids"]:
            if vid not in cache:
                if budget <= 0:
                    unassessed.append(vid)
                    continue
                budget -= 1
                cache[vid] = osv_severity(http, vid, endpoint)
            sev = cache[vid]
            if sev == "UNKNOWN":
                unassessed.append(vid)
            elif sev in ("HIGH", "CRITICAL"):
                high.append({"id": vid, "severity": sev, "name": hit["name"], "version": hit["version"],
                             "pinned": hit["pinned"]})
    return high, sorted(set(unassessed))


def high_vulns(http: Http, osv: Mapping, endpoint: str, limit: int = 200) -> list[dict]:
    """只要高危和严重的那部分（见 assess_vulns）。"""
    return assess_vulns(http, osv, endpoint, limit)[0]


# ---------------------------------------------------------------- 恶意代码迹象

def _distance(a: str, b: str, cap: int = 3) -> int:
    if abs(len(a) - len(b)) >= cap:
        return cap
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return min(prev[-1], cap)


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def malware_scan(rec: Mapping, deps: list[dict], osv: Mapping, cfg: Mapping, link) -> dict:
    """返回 {"verdict": clean|review|fail, "findings": [{indicator, level, detail, link}]}。

    level：confirmed（确凿，直接判 fail）、suspected（疑似，待复核）、info（需要知道，但常见于正常项目）。
    """
    m = (cfg.get("github") or {}).get("malware") or {}
    findings: list[dict] = []

    def add(indicator: str, level: str, detail: str, where: str | None = None, line: int | None = None) -> None:
        findings.append({"indicator": indicator, "level": level, "detail": detail,
                         "link": link(rec, where, line) if where else link(rec)})

    for hit in osv.get("malicious") or []:
        add("恶意依赖包", "confirmed", f"{hit['ecosystem']} 包 {hit['name']} 在 OSV 有恶意包记录：{', '.join(hit['ids'][:3])}")
    for hit in osv.get("compromised") or []:
        bad = "、".join(hit["bad_versions"][:5])
        if hit["may_resolve"]:
            add("依赖的个别版本被植入过恶意代码", "suspected",
                f"{hit['name']} 的版本 {bad} 有恶意记录（{hit['ids'][0]}）；这里声明的是 {hit['version'] or '任意版本'}"
                f"（没有锁定），可能装到 {'、'.join(hit['may_resolve'])}")
        else:
            add("依赖的个别版本被植入过恶意代码", "info",
                f"{hit['name']} 的版本 {bad} 有恶意记录（{hit['ids'][0]}）；这里声明的 {hit['version']} 不在其中，安装时要锁定版本")
    benign = [re.compile(p, re.I) for p in m.get("benign_hook_patterns") or []]
    dangerous = [re.compile(p, re.I) for p in m.get("dangerous_hook_patterns") or []]
    inline = [re.compile(p, re.I) for p in m.get("inline_hook_patterns") or []]
    for path, text in (rec.get("manifests") or {}).items():
        if not path.endswith("package.json") or not text:
            continue
        try:
            data = json.loads(text)
            scripts = data.get("scripts") if isinstance(data, dict) else None
        except ValueError:
            continue
        if not isinstance(scripts, dict):                  # scripts 写成字符串或别的形状：没有可检查的钩子
            continue
        for hook in list(m.get("install_hooks") or []) + ["prepare"]:
            cmd = str(scripts.get(hook) or "").strip()
            if not cmd:
                continue
            line = _line_of(text, max(text.find(f'"{hook}"'), 0))
            if any(rx.search(cmd) for rx in benign):
                add("安装钩子", "info", f"{hook}: {cmd[:80]}（常见的构建步骤）", path, line)
            elif any(rx.search(cmd) for rx in dangerous):
                add("安装钩子", "confirmed", f"{hook} 在安装时下载并执行外部内容：{cmd[:160]}", path, line)
            elif any(rx.search(cmd) for rx in inline):
                add("安装钩子", "suspected", f"{hook} 在安装时执行内联代码，需要读一遍：{cmd[:160]}", path, line)
            else:
                add("安装钩子", "info" if hook == "prepare" else "suspected", f"{hook}: {cmd[:160]}", path, line)
    table = m.get("popular_packages") or {}
    for d in deps:
        popular = [p.lower() for p in table.get(d["ecosystem"]) or []]   # 只和同一生态的常用包比
        name = d["name"].lower()
        if name in popular or len(name) < 4:
            continue
        for p in popular:
            dist = _distance(name, p)
            if dist == 1 or (dist == 2 and len(p) >= 9):
                add("依赖名与常用包高度相似", "suspected", f"{d['name']} 与 {p} 只差 {dist} 个字符", d["manifest"], 1)
                break
    sens = [re.compile(p) for p in m.get("sensitive_path_patterns") or []]
    exfil = [re.compile(p, re.I) for p in m.get("exfil_patterns") or []]
    hard = re.compile(r"\.ssh\b|id_rsa|authorized_keys|wallet\.dat\b|\bkeystore\b|Local Storage/leveldb|\.aws/credentials|"
                      r"\.bash_history")
    for path, text in (rec.get("source_files") or {}).items():
        sens_hit = next((mm for rx in sens for mm in [rx.search(text)] if mm), None)
        net = re.search(NET_SEND, text)
        ex_hit = next((mm for rx in exfil for mm in [rx.search(text)] if mm), None)
        key_hit = re.search(KEY_PATTERN, text)
        if sens_hit:
            line = _line_of(text, sens_hit.start())
            if hard.search(sens_hit.group(0)) and (net or ex_hit):
                add("读取密钥文件并联网发送", "confirmed",
                    f"同一个文件里读取 {sens_hit.group(0)} 并向外发送数据", path, line)
            else:
                add("读取主目录或密钥文件", "suspected", f"出现 {sens_hit.group(0)}", path, line)
        if ex_hit:
            line = _line_of(text, ex_hit.start())
            if key_hit:
                add("向外部通知地址发送且同文件处理私钥", "suspected",
                    f"{ex_hit.group(0)} 与私钥变量出现在同一个文件", path, line)
            else:
                add("外部通知地址", "info", f"{ex_hit.group(0)}（常见于告警通知）", path, line)
        ob = re.search(OBFUSCATION, text)
        if ob:
            add("混淆或动态执行", "suspected", ob.group(0)[:60], path, _line_of(text, ob.start()))
    for path, text in {**(rec.get("config_templates") or {}), rec.get("readme_path") or "README": rec.get("readme") or ""}.items():
        k = re.search(KEY_PATTERN, text or "")
        if k:
            add("要求填写私钥", "info", "需要在配置里填写钱包私钥：只能用专用的小额钱包，在隔离环境里运行",
                path, _line_of(text, k.start()))
            break
    created = rec.get("created_at") or ""
    days = None
    if created:
        from datetime import datetime, timezone
        try:
            days = (datetime.now(timezone.utc) - datetime.fromisoformat(created.replace("Z", "+00:00"))).days
        except ValueError:
            days = None
    if days is not None and days < int(m.get("star_spike_days", 90)) and \
            rec.get("stars", 0) >= int(m.get("star_spike_stars", 300)) and rec.get("contributors", 0) <= 1:
        add("仓库很新但星标异常集中", "suspected",
            f"创建 {days} 天，星标 {rec.get('stars')}，贡献者 {rec.get('contributors')} 人")
    levels = {f["level"] for f in findings}
    verdict = "fail" if "confirmed" in levels else "review" if "suspected" in levels else "clean"
    return {"verdict": verdict, "findings": findings}


# ---------------------------------------------------------------- 风险矩阵

def risk_level(score: int) -> str:
    return "低" if score <= 6 else "中" if score <= 12 else "高"


def risk_matrix(rec: Mapping, license_class: str, malware: Mapping, vulns: Mapping, tests: Mapping,
                days_since_push: int | None, deps: list[dict]) -> list[dict]:
    rows: list[dict] = []

    def add(name: str, likelihood: int, impact: int, note: str) -> None:
        score = likelihood * impact
        rows.append({"risk": name, "likelihood": likelihood, "impact": impact, "score": score,
                     "level": risk_level(score), "note": note})

    lic = {"none": (5, 5, "没有许可证，默认保留所有权利，不能商用或修改"),
           "conflict": (5, 5, "许可证与商业使用冲突"),
           "copyleft": (3, 4, "GPL/AGPL：修改后分发或提供网络服务时要开源，影响闭源集成"),
           "weak_copyleft": (2, 3, "LGPL/MPL：修改该库本身的部分要开源"),
           "other": (3, 4, "自定义许可证，需人工确认条款"),
           "permissive": (1, 2, "宽松许可证")}[license_class]
    add("许可证", *lic)
    d = days_since_push if days_since_push is not None else 999
    solo = rec.get("contributors", 0) <= 1
    like = 4 if d > 180 else 3 if d > 90 else 2
    add("维护中断", min(like + (1 if solo else 0), 5), 4,
        f"距最近推送 {d} 天；贡献者 {rec.get('contributors', 0)} 人")
    mv = malware.get("verdict")
    add("恶意代码与供应链", {"fail": 5, "review": 3}.get(mv, 1), 5,
        {"fail": "有确凿的恶意迹象", "review": "有待复核的迹象"}.get(mv, "未发现迹象（静态检查，不能证明安全）"))
    if vulns.get("high_pinned"):
        add("依赖漏洞", 4, 4, f"锁定版本存在高危漏洞 {len(vulns['high_pinned'])} 个")
    elif vulns.get("high_range"):
        add("依赖漏洞", 3, 3, "版本范围的下限存在高危漏洞，实际安装的版本可能已修复")
    elif not deps:
        add("依赖漏洞", 2, 3, "没有读到依赖清单，无法检查")
    else:
        add("依赖漏洞", 1, 3, f"检查了 {len(deps)} 个依赖，没有发现高危漏洞")
    needs_key = any(f["indicator"] == "要求填写私钥" for f in malware.get("findings") or [])
    add("密钥处理", 3 if needs_key else 1, 5,
        "需要填写钱包私钥" if needs_key else "没有发现要求填写私钥的配置")
    archived_clients = {"py-clob-client", "py_clob_client", "@polymarket/clob-client", "clob-client"}
    uses = sorted({x["name"] for x in deps if x["name"].lower() in archived_clients})
    add("官方接口变更", 4 if uses else 2, 4,
        f"依赖已归档的官方客户端 {', '.join(uses)}，需要迁移到官方指定的替代库" if uses else "未发现依赖已归档的官方客户端")
    has_tests, has_ci = tests.get("tests_dir", 0) > 0, tests.get("ci", 0) > 0
    add("测试不足", 1 if (has_tests and has_ci) else 3 if (has_tests or has_ci) else 4, 3,
        f"测试目录：{'有' if has_tests else '无'}；CI：{'有' if has_ci else '无'}")
    return rows
