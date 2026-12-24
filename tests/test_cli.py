"""命令行：退出码、端到端流程、配置、脱敏。网络全部模拟。"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from fixtures import build as B
from pm_information import __version__, cli, config
from pm_information.log import redact, register_secret

ROOT = Path(__file__).resolve().parents[1]
PID = "1900000000000000001"
URL = f"https://x.com/sample_user/status/{PID}"


def world(req: httpx.Request) -> httpx.Response:
    """一个什么都能答的模拟外部世界：X 嵌入接口、GitHub、OSV。"""
    host, path = req.url.host, req.url.path
    if host == "publish.x.com":
        pid = req.url.params["url"].rsplit("/", 1)[-1]
        if pid == "403403403":
            return httpx.Response(403)
        if pid == "404404404":
            return httpx.Response(404)
        html = (f'<blockquote><p lang="en" dir="ltr">Polymarket BTC 5min round notes, wallet 0x{"ab12" * 10}</p>'
                f'&mdash; A (@sample_user) <a href="https://twitter.com/sample_user/status/{pid}">March 1, 2026</a>'
                '</blockquote>')
        return httpx.Response(200, json={"html": html, "author_name": "A",
                                         "author_url": "https://twitter.com/sample_user"})
    if host == "api.github.com" and path == "/rate_limit":
        return httpx.Response(200, json={"resources": {"core": {"remaining": 59}}})
    if host == "api.osv.dev":
        return httpx.Response(200, json={})
    return httpx.Response(404)


def run(args, tmp_path, transport=world, capsys=None):
    code = cli.main(["--out-dir", str(tmp_path / "out"), *args], transport=httpx.MockTransport(transport),
                    sleep=lambda seconds: None)
    out = capsys.readouterr() if capsys else None
    return code, out


def test_version_matches_package(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0 and capsys.readouterr().out.strip() == __version__


def test_argument_errors_exit_2(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["x", "save"])
    assert e.value.code == 2
    assert run(["x", "save", "https://example.com/not-x"], tmp_path, capsys=capsys)[0] == 2
    assert run(["x", "save", URL, "--adapter", "html"], tmp_path, capsys=capsys)[0] == 2
    assert run(["x", "save", URL, "--adapter", "api"], tmp_path, capsys=capsys)[0] == 2        # 没有令牌
    assert run(["x", "save", URL, "--to", "notion"], tmp_path, capsys=capsys)[0] == 2        # 没有 Notion 配置
    assert run(["--config", str(tmp_path / "missing.toml"), "doctor"], tmp_path, capsys=capsys)[0] == 2
    assert run(["evidence", "check", str(tmp_path / "none.md")], tmp_path, capsys=capsys)[0] == 2
    code, out = run(["x", "search", "--timeframe", "5m"], tmp_path, capsys=capsys)
    assert code == 2 and "X_BEARER_TOKEN" in out.err and "--links" in out.err                # 没有令牌时给出清楚的提示


def test_network_failure_exits_3(tmp_path, capsys):
    def down(req):
        raise httpx.ConnectError("no route to host")
    code, out = run(["doctor"], tmp_path, transport=down, capsys=capsys)
    assert code == 3 and "不可用" in out.out and "X 嵌入接口" in out.out
    code, out = run(["x", "save", URL], tmp_path, transport=down, capsys=capsys)
    assert code == 3 and "接口不可用" in out.err


def test_doctor_ok(tmp_path, capsys):
    code, out = run(["doctor"], tmp_path, capsys=capsys)
    assert code == 0 and "必需的接口全部可用" in out.out and "Notion API   未配置" in out.out


def test_save_default_adapter_and_normal_non_failures(tmp_path, capsys):
    code, out = run(["x", "save", URL + "?s=20"], tmp_path, capsys=capsys)
    assert code == 0 and "完整度：partial" in out.out and "保存位置：" in out.out
    saved = tmp_path / "out" / "store" / "docs" / f"{PID}.md"
    assert saved.is_file() and "Polymarket BTC 5min" in saved.read_text(encoding="utf-8")
    assert run(["x", "save", URL], tmp_path, capsys=capsys)[1].out.count("内容没有变化") == 1   # 同一编号只存一份
    for url in ("https://x.com/a/status/403403403", "https://x.com/a/status/404404404",
                "https://x.com/i/trending/2008938467267428773"):
        code, out = run(["x", "save", url], tmp_path, capsys=capsys)
        assert code == 0 and "清单" in out.out                                               # 不可用、不存在、不是帖子：正常结果
    manifest = json.loads((tmp_path / "out" / "store" / "manifest.json").read_text(encoding="utf-8"))
    assert sorted(v["status"] for v in manifest.values()) == ["not_a_post", "not_found", "ok", "unavailable"]


def test_save_html_then_notion_dry_run(tmp_path, capsys):
    page = tmp_path / "saved.mhtml"
    body = B.para(B.span("Opening.")) + B.section(B.image("SampleImageAAA01")) + B.section(B.video("1900000000000000777"))
    page.write_bytes(B.mhtml(B.page(B.article("sample_user", PID, "Title", body, cover=B.image("CoverImageAAAA1")))))
    code, out = run(["x", "save", URL, "--html", str(page)], tmp_path, capsys=capsys)
    assert code == 0 and "完整度：full（适配器 html）" in out.out
    code, out = run(["x", "save", URL, "--html", str(page), "--to", "notion", "--dry-run"], tmp_path, capsys=capsys)
    assert code == 0
    plan = json.loads(out.out)                                      # 标准输出只有 JSON，可以直接交给别的程序
    assert "完整度：full" in out.err
    assert plan["dry_run"] and plan["problems"] == [] and plan["requests"][0]["path"] == "/pages"
    assert plan["summary"]["by_type"]["image"] == 2 and plan["summary"]["by_type"]["embed"] == 2
    shell = tmp_path / "shell.html"
    shell.write_text(B.shell_page(), encoding="utf-8")
    code, out = run(["x", "save", URL, "--html", str(shell)], tmp_path, capsys=capsys)
    assert code == 4 and "仅 HTML" in out.err


def test_batch_verify_search_evidence_routes_wallets_flow(tmp_path, capsys):
    links = tmp_path / "links.txt"
    links.write_text(f"{URL}\nhttps://x.com/a/status/403403403\nhttps://x.com/i/trending/1\n", encoding="utf-8")
    code, out = run(["x", "verify-links", str(links)], tmp_path, capsys=capsys)
    assert code == 0 and "ok 1" in out.out and "unavailable 1" in out.out and "not_a_post 1" in out.out
    table = (tmp_path / "out" / "x" / "verify_links.csv").read_text(encoding="utf-8").splitlines()
    assert len(table) == 4 and table[0].startswith("url,canonical_url,post_id,status")
    code, out = run(["x", "search", "--timeframe", "5m", "--links", str(links)], tmp_path, capsys=capsys)
    assert code == 0 and "能打开 1 条，命中关键词 1 条" in out.out and "polymarket btc 5min：1 条" in out.out
    code, out = run(["x", "search", "--query", "polymarket crypto 15min", "--links", str(links)], tmp_path, capsys=capsys)
    assert code == 0 and "命中关键词 0 条" in out.out
    assert run(["x", "batch", str(links)], tmp_path, capsys=capsys)[0] == 0
    note = tmp_path / "note.md"
    note.write_text("---\nsource: https://example.org/doc\n---\n# 说明\n\n当 YES + NO < 1 时两边都买，配对成本 0.95，持有到结算。\n",
                    encoding="utf-8")
    assert run(["import", "md", str(note)], tmp_path, capsys=capsys)[0] == 0
    code, out = run(["evidence", "build"], tmp_path, capsys=capsys)
    assert code == 0 and "来自 2 份资料" in out.out
    ev = [json.loads(line) for line in (tmp_path / "out" / "evidence" / "evidence.jsonl").read_text(encoding="utf-8").splitlines()]
    cite = next(e["id"] for e in ev if "配对成本" in e["snippet"])
    doc = tmp_path / "integrated.md"
    doc.write_text(f"# 整合\n\n- 配对成本 0.95 时买入 [{cite}]\n", encoding="utf-8")
    assert run(["evidence", "check", str(doc)], tmp_path, capsys=capsys)[0] == 0
    doc.write_text(f"# 整合\n\n- 配对成本 0.90 时买入 [{cite}]\n- 没有出处\n", encoding="utf-8")
    code, out = run(["evidence", "check", str(doc)], tmp_path, capsys=capsys)
    assert code == 4 and "0.9" in out.out and "没有证据编号" in out.out
    code, out = run(["routes"], tmp_path, capsys=capsys)
    assert code == 0 and "A " in out.out
    code, out = run(["wallets", "export"], tmp_path, capsys=capsys)
    assert code == 0 and "钱包 1 个" in out.out
    rows = (tmp_path / "out" / "wallets" / "wallet_mentions.csv").read_text(encoding="utf-8").splitlines()
    assert rows[0] == "wallet,source_url,source_type,author,published_at,context,first_seen_at"
    assert rows[1].startswith("0x" + "ab12" * 10 + "," + URL)


def test_empty_store_fails_checks(tmp_path, capsys):
    assert run(["evidence", "build"], tmp_path, capsys=capsys)[0] == 4
    assert run(["routes"], tmp_path, capsys=capsys)[0] == 4
    assert run(["github", "collect"], tmp_path, capsys=capsys)[0] == 2            # 还没有候选清单


def test_search_cost_guard(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "tok-" + "for-" + "test-12345")
    code, out = run(["x", "search", "--timeframe", "all", "--max-results", "100", "--max-cost-usd", "0.5"], tmp_path,
                    capsys=capsys)
    assert code == 2 and "超过上限" in out.err and "tok-for-test" not in out.err + out.out


def test_legacy_script_forwards_to_x_save(monkeypatch):
    spec = importlib.util.spec_from_file_location("save_url", ROOT / "x_to_notion" / "save_url.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = {}
    monkeypatch.setattr(cli, "main", lambda args: seen.setdefault("args", args) and 0)
    assert mod.main([URL + "?s=20"]) == 0 and seen["args"] == ["x", "save", URL + "?s=20"]
    monkeypatch.setenv("NOTION_TOKEN", "tok-" + "for-" + "test-12345")
    monkeypatch.setenv("NOTION_PARENT_ID", "parent")
    seen.clear()
    mod.main([URL])
    assert seen["args"] == ["x", "save", URL, "--to", "notion"]
    assert mod.main([]) == 2


# ---------------------------------------------------------------- 配置与脱敏

def test_env_file_only_fills_missing_variables(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# 注释\nX_BEARER_TOKEN=from-file\nNOTION_TOKEN='quoted value'\nBROKEN LINE\nEMPTY=\n", encoding="utf-8")
    env = {"X_BEARER_TOKEN": "already-set"}
    assert config.load_env_file(f, env) == ["NOTION_TOKEN"]
    assert env == {"X_BEARER_TOKEN": "already-set", "NOTION_TOKEN": "quoted value"}
    assert config.load_env_file(tmp_path / "none", env) == []


def test_user_config_overrides_packaged_defaults(tmp_path):
    f = tmp_path / "my.toml"
    f.write_text('[x]\ndefault_timeframe = "5m"\n[x.keywords]\n"5m" = ["only this"]\n', encoding="utf-8")
    cfg = config.load_config(f)
    assert cfg["x"]["default_timeframe"] == "5m" and cfg["x"]["keywords"]["5m"] == ["only this"]
    assert cfg["x"]["keywords"]["15m"][0] == "polymarket crypto 15min"          # 没写的键沿用默认值
    assert cfg["timeframes"]["5m"]["seconds"] == 300 and cfg["timeframes"]["15m"]["seconds"] == 900
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [toml", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load_config(bad)
    example = ROOT / "config" / "config.example.toml"
    assert config.load_config(example)["x"]["default_timeframe"] == "5m"


def test_secrets_are_redacted_everywhere():
    fake_bearer = "A" * 20 + "b1C2d3" * 8                                        # 假令牌用拼接构造
    fake_notion = "ntn" + "_" + "x9Y8" * 6
    fake_github = "gh" + "p_" + "Zz11" * 6
    register_secret("my-registered-secret-value")
    text = (f"Authorization: Bearer {fake_bearer} url=https://api.example/x?api_key=k123456&ok=1 {fake_notion} "
            f"{fake_github} my-registered-secret-value")
    out = redact(text)
    for secret in (fake_bearer, fake_notion, fake_github, "k123456", "my-registered-secret-value"):
        assert secret not in out
    assert "ok=1" in out and out.count("***") >= 5


def test_errors_never_print_tokens(tmp_path, capsys, monkeypatch):
    token = "tok-" + "secret-" + "value-98765"
    monkeypatch.setenv("X_BEARER_TOKEN", token)

    def boom(req):
        raise httpx.ConnectError(f"failed with Bearer {token}")
    code, out = run(["x", "save", URL, "--adapter", "api"], tmp_path, transport=boom, capsys=capsys)
    assert code == 3 and token not in out.err and token not in out.out


# ---------------------------------------------------------------- 上传内容检查脚本

def test_check_repo_blocks_secrets_documents_and_data(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "ok.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# ok\n", encoding="utf-8")
    git("add", "ok.py", "README.md")
    script = str(ROOT / "scripts" / "check_repo.py")
    clean = subprocess.run([sys.executable, script], cwd=tmp_path, capture_output=True, text=True)
    assert clean.returncode == 0 and clean.stdout.startswith("ok")
    secret = "ntn" + "_" + "q7W6" * 6
    (tmp_path / "leak.py").write_text(f"TOKEN = '{secret}'\nP = '/ho" + "me/someone/x'\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("内部文档\n", encoding="utf-8")
    (tmp_path / "data.csv").write_text("a,b\n", encoding="utf-8")
    (tmp_path / ".env").write_text("X=1\n", encoding="utf-8")
    git("add", "-f", "leak.py", "notes.md", "data.csv", ".env")
    bad = subprocess.run([sys.executable, script], cwd=tmp_path, capture_output=True, text=True)
    assert bad.returncode == 1 and secret not in bad.stdout                       # 报告位置和类别，不打印命中的值
    for expected in ("leak.py:1: Notion 令牌", "leak.py:2: 本机路径", "notes.md: 文档不在白名单内",
                     "data.csv: 数据或归档文件", ".env: 环境变量文件"):
        assert expected in bad.stdout
