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


def test_this_repository_passes_its_own_check():
    res = subprocess.run([sys.executable, "-B", SCRIPT], cwd=ROOT, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout
