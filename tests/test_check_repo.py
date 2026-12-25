"""上传内容检查脚本 scripts/check_repo.py 的新增规则。假密钥都用拼接构造：这个文件本身也要通过检查。"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = str(ROOT / "scripts" / "check_repo.py")
HEX = "0f1e2d3c4b5a6978"                                   # 16 位；用乘法拼出各种长度的假值


def check(tmp_path: Path, files: dict[str, str | bytes]) -> subprocess.CompletedProcess:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
    subprocess.run(["git", "add", "-f", *files], cwd=tmp_path, check=True, capture_output=True)
    return subprocess.run([sys.executable, "-B", SCRIPT], cwd=tmp_path, capture_output=True, text=True)


def test_x_login_cookies_are_blocked_in_every_spelling(tmp_path):
    auth, ct0 = HEX[:10] * 4, HEX * 10
    res = check(tmp_path, {
        "a.yaml": f"twitter_auth" + f"_token: {auth}\n",
        "b.txt": "TWITTER_" + f"CT0={ct0}\n",
        "c.py": "x = {'TWITTER_AUTH" + f"_TOKEN': '{auth}'" + "}\n",
        "d.cfg": "twitter_" + f'ct0: "{ct0}"\n',
        "e.py": f"blob = '{HEX * 6}'\n",                                 # 不带标签的 96 位十六进制
        "ok.py": f"tx = '0x{HEX * 4}'\naddr = '0x{HEX[:8] * 5}'\n",       # 交易哈希和地址不能误报
    })
    assert res.returncode == 1 and auth not in res.stdout and ct0 not in res.stdout and HEX not in res.stdout
    for expected in ("a.yaml:1: X 登录 Cookie", "b.txt:1: X 登录 Cookie", "c.py:1: X 登录 Cookie",
                     "d.cfg:1: X 登录 Cookie", "e.py:1: 疑似 X ct0"):
        assert expected in res.stdout
    assert "ok.py" not in res.stdout


def test_raw_tool_output_is_blocked_even_under_fixtures(tmp_path):
    key = '"media' + '_posters":'
    res = check(tmp_path, {
        "tests/fixtures/search.json": "[{" + key + " []}]\n",
        "probe/user-posts.out": '{"ok": true}\n',
        "probe/search.err": "warning\n",
        "tests/fixtures/build.py": "ITEM = {" + key + " []}\n",          # 用 Python 现造的样例不拦
    })
    assert res.returncode == 1
    assert "tests/fixtures/search.json:1: X 采集工具的原始输出" in res.stdout
    assert "probe/user-posts.out: 数据或归档文件" in res.stdout and "probe/search.err: 数据或归档文件" in res.stdout
    assert "build.py" not in res.stdout


def test_labelled_secrets_headers_and_service_tokens_are_blocked(tmp_path):
    raw = HEX * 4
    jwt = ".".join(["ey" + "J" + "hbGciOiJIUzI1NiJ9", "ey" + "J" + "zdWIiOiIxMjM0NTY3ODkwIn0", "SflKxwRJSMeKKF2QT4fw"])
    words = " ".join(["apple", "river", "candle", "window", "orange", "silver", "garden", "planet", "ticket", "rocket",
                      "copper", "meadow"])
    res = check(tmp_path, {
        "k1.env": f"WALLET_PRIVATE" + f"_KEY=0x{raw}\n",
        "k2.py": f"DB_PASS" + f"WORD = 'Zx9{HEX[:10]}'\n",
        "k3.yml": "client_sec" + f"ret: q7{HEX[:12]}\n",
        "k4.txt": "Authorization" + f": Bearer {HEX[:8]}Qw{HEX[:14]}Zk\n",
        "k5.txt": "AK" + "IA" + "ABCDEFGHIJKLMNOP\n",
        "k6.txt": "xox" + "b-" + "123456789012-abcdefABCDEF\n",
        "k7.txt": jwt + "\n",
        "k8.md": f"mnemonic: {words}\n",
        "k9.txt": "page " + "-".join([HEX[:8], HEX[:4], "4" + HEX[:3], "a" + HEX[:3], HEX[:12]]) + "\n",
        "README.md": "# ok\n\npassword: 至少 8 位\n\nPRIVATE_KEY=\n\npassword: ${DB_PASSWORD}\n\n"
                     "api_secret = your_api_secret_here\n\nseed phrase is a list of words that you must keep safe\n",
        "ok.py": "password = os.environ['DB_PASSWORD']\nprivate_key: Optional[str] = None\n"
                 "s = 'PRIVATE_KEY=\\nMAX_POSITION=100\\n'\n",
    })
    assert res.returncode == 1 and raw not in res.stdout and "apple river" not in res.stdout
    for expected in ("k1.env:1: ", "k2.py:1: 带标签的密钥或口令", "k3.yml:1: 带标签的密钥或口令",
                     "k4.txt:1: Authorization 请求头", "k5.txt:1: 云服务或第三方令牌", "k6.txt:1: 云服务或第三方令牌",
                     "k7.txt:1: 云服务或第三方令牌", "k8.md:1: 助记词", "k9.txt:1: 疑似 Notion 编号（带连字符）"):
        assert expected in res.stdout
    assert "README.md:" not in res.stdout and "ok.py" not in res.stdout       # 占位符、空值、代码里的表达式不拦


def test_utf16_files_are_scanned(tmp_path):
    secret = "ntn" + "_" + "q7W6" * 6
    res = check(tmp_path, {"a.txt": f"token {secret}\n".encode("utf-16"),
                           "b.txt": f"token {secret}\n".encode("utf-16-le")})          # 有 BOM 和没有 BOM 的都要查
    assert res.returncode == 1 and "a.txt:1: Notion 令牌" in res.stdout and "b.txt:1: Notion 令牌" in res.stdout
    assert secret not in res.stdout


@pytest.mark.parametrize("name", ["credentials.json", "config/secrets.txt", "out/store/notion_state.json",
                                  "deploy/id_rsa", "keys/wallet.pem", "cookies.txt", ".npmrc"])
def test_sensitive_file_names_are_blocked(tmp_path, name):
    res = check(tmp_path, {name: "{}\n", "src/credentials.py": "x = 1\n", "docs_secrets_notes.py": "y = 2\n"})
    assert res.returncode == 1 and f"{name}: 敏感文件名" in res.stdout
    assert "credentials.py" not in res.stdout and "docs_secrets_notes.py" not in res.stdout


@pytest.mark.parametrize("name", ["..env.swp", ".env.swo", "config/.local.toml.swp", ".README.md.swn", ".env~",
                                  "notes/secrets.txt~", "#credentials.json#"])
def test_editor_swap_and_backup_files_are_blocked(tmp_path, name):
    """编辑器开着 .env 时留下的交换文件里有密钥原文，而它的名字既不以 .env 开头、也不在忽略规则里。"""
    res = check(tmp_path, {name: "b0VIM 9.1\n", "src/swp.py": "x = 1\n", "docs/tilde~name.py": "y = 2\n"})
    assert res.returncode == 1 and f"{name}: 编辑器交换或备份文件" in res.stdout
    assert "swp.py" not in res.stdout and "tilde~name.py" not in res.stdout


def test_x_login_cookies_in_browser_exports_cookie_files_and_command_lines_are_blocked(tmp_path):
    """浏览器导出的 JSON、Netscape 格式的 cookie 文件、命令行参数、元组和列表的写法：以前只有紧跟冒号或等号才拦。"""
    auth, ct0 = HEX[:10] * 4, HEX * 5                                    # 40 位和 80 位：不够长度规则的 96 位，只能靠名字认
    res = check(tmp_path, {
        "a.json": f'[{{"domain": ".x.com", "name": "auth_token", "value": "{auth}"}}]\n',
        "b.json": f'[\n {{\n  "domain": ".x.com",\n  "httpOnly": true,\n  "name": "ct0",\n  "path": "/",\n  "value": "{ct0}"\n }}\n]\n',
        "c.json": f'[\n {{\n  "value": "{auth}",\n  "name": "auth_token"\n }}\n]\n',
        "d.txt": f"# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t1790000000\tauth_token\t{auth}\n"
                 f".x.com\tTRUE\t/\tTRUE\t1790000000\tct0\t{ct0}\n",
        "e.sh": f"twitter --auth-token {auth} --ct0 {ct0}\ntwitter --auth-token={auth}\n",
        "f.py": f"COOKIES = ('auth_token', '{auth}')\n",
        "g.yaml": f"- [auth_token, {auth}]\n",
        "ok.json": '[{"name": "auth_token", "value": "<AUTH_TOKEN>"}, {"name": "ct0", "value": "short"}]\n'
                   f'[{{"name": "lang", "value": "en"}}, {{"name": "guest_id", "value": "{auth}"}}]\n',
        "ok.txt": "auth_token 和 ct0 是浏览器里两个 Cookie 的名字；`--auth-token 值` 这样传。\n",
    })
    assert res.returncode == 1 and auth not in res.stdout and ct0 not in res.stdout and HEX not in res.stdout
    for expected in ("a.json:1: X 登录 Cookie", "b.json:7: X 登录 Cookie", "c.json:3: X 登录 Cookie",
                     "d.txt:2: X 登录 Cookie", "d.txt:3: X 登录 Cookie", "e.sh:1: X 登录 Cookie", "e.sh:2: X 登录 Cookie",
                     "f.py:1: X 登录 Cookie", "g.yaml:1: X 登录 Cookie"):
        assert expected in res.stdout, expected                          # 分成几行的 JSON 报在值所在的那一行
    assert "ok.json" not in res.stdout and "ok.txt" not in res.stdout                # 占位符、别的 Cookie、说明文字不拦


def test_x_login_cookies_aligned_with_spaces_or_inside_brackets_are_blocked(tmp_path):
    """名字和值之间用一长串空格对齐的写法：40 位的 auth_token 没有别的规则兜底，漏了就直接放行。"""
    auth, ct0 = HEX[:10] * 4, HEX * 2
    res = check(tmp_path, {
        "aligned.yaml": "".join(f"twitter_auth_token:{' ' * n}{auth}\n" for n in (7, 8, 9, 40)),
        "aligned.toml": f'auth_token{" " * 12}= "{auth}"\nauth_token =   {" " * 9}"{auth}"\n',
        "aligned.conf": f"ct0{' ' * 10}= {ct0}\n",
        "spaced.json": f'{{"auth_token"   :   "{auth}"}}\n',
        "brackets.py": f"auth_token=['{auth}']\nauth_token=('{auth}')\ncookies = {{'auth_token': ('{auth}')}}\n",
        "ok.yaml": f"auth_token:{' ' * 20}<AUTH_TOKEN>\nct0:{' ' * 20}# 从浏览器里复制\nguest_id:{' ' * 12}{auth}\n",
    })
    assert res.returncode == 1 and auth not in res.stdout and ct0 not in res.stdout
    for expected in ("aligned.yaml:1", "aligned.yaml:2", "aligned.yaml:3", "aligned.yaml:4", "aligned.toml:1", "aligned.toml:2",
                     "aligned.conf:1", "spaced.json:1", "brackets.py:1", "brackets.py:2", "brackets.py:3"):
        assert f"{expected}: X 登录 Cookie" in res.stdout, expected
    assert "ok.yaml" not in res.stdout                                    # 占位符、注释、别的 Cookie 不拦


def test_long_hex_with_a_0x_prefix_is_not_reported_as_a_cookie(tmp_path):
    """0x 开头的是链上的东西（65 字节的签名是 130 位十六进制，调用数据更长），不是 ct0。"""
    res = check(tmp_path, {"sig.py": f"SIG = '0x{HEX * 8}1b'\nDATA = '0X{HEX * 20}'\n",
                           "bare.py": f"blob = '{HEX * 8}1b'\n"})
    assert "sig.py" not in res.stdout and "bare.py:1: 疑似 X ct0" in res.stdout    # 不带 0x 的照旧拦


def test_the_script_says_what_it_cannot_recognise():
    text = Path(SCRIPT).read_text(encoding="utf-8")
    for phrase in ("认不出的情况", "author / content / title / url", "token", "api_key", "占位符", "UTF-16"):
        assert phrase in text.split("from __future__")[0], phrase


def own_repository() -> bool:
    """ROOT 是不是这个项目自己的 git 仓库的顶层目录（脚本检查的是 git 索引）。"""
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, capture_output=True, text=True)
    except OSError:
        return False
    return top.returncode == 0 and Path(top.stdout.strip()).resolve() == ROOT


def test_this_repository_passes_its_own_check():
    if not own_repository():
        pytest.skip("这里不是本项目的 git 仓库（例如从源码包解压出来的目录）：脚本查的是 git 索引，没有索引可查")
    res = subprocess.run([sys.executable, "-B", SCRIPT], cwd=ROOT, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout


def test_own_check_is_skipped_outside_a_git_checkout(tmp_path):
    """把这个测试文件和脚本拷到一个不是 git 仓库的目录里再跑：应该跳过，而不是失败。

    临时目录可能就在某个项目目录里（TMPDIR 指到那里时），pytest 会读上层的 pyproject.toml，所以把 addopts 清空。
    """
    for name in ("tests/test_check_repo.py", "scripts/check_repo.py"):
        target = tmp_path / "copy" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes())
    res = subprocess.run([sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", "-q", "-rs",
                          "tests/test_check_repo.py", "-k", "test_this_repository_passes_its_own_check"],
                         cwd=tmp_path / "copy", capture_output=True, text=True)
    assert res.returncode == 0 and "1 skipped" in res.stdout and "failed" not in res.stdout, res.stdout[-600:]
