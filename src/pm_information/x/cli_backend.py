"""可选的“本机会话后端”：通过本机已安装的第三方命令行工具（OpenCLI 或 twitter-cli），
用使用者自己已登录的 X 会话读取内容。默认关闭；只有使用者明确选择时才会启动这些工具。

- 只读：能发出的命令只有 COMMANDS 表里的几种，表外的在启动进程之前就被拦下。
- 登录信息只放进 twitter-cli 子进程的环境，不进命令行、不写文件、不写回本进程的环境。
  启动第三方工具时，名字看起来像密钥的环境变量（含 TOKEN、SECRET、PASSWORD 等）一律不传。
- 工具的标准错误和原始输出不转发、不记日志、不落盘；账号自己的资料（twitter status 的 user）读到就丢。
- 不重试、不并发；相邻两次调用之间有间隔；一条命令的调用次数有上限。（twitter-cli 自己遇到限流会重试，管不到它。）

做法参考了 x-hotspots-daily 的采集部分，改掉了四处：后端名的大小写比较、任意子命令透传、
把出错当成没有结果、把工具原始输出和账号信息写进文件。
"""

from __future__ import annotations

import ast
import json
import math
import os
import re
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from .. import config as config_mod
from ..http import NetworkError
from ..log import get_logger, redact, register_secret
from ..model import Block, Document, Span, now_iso
from .oembed import status_doc
from .saved_html import orig_image_url
from .urls import XUrl, is_article_url, post_url

log = get_logger()
AGENT_REACH_CONFIG = Path.home() / ".agent-reach" / "config.yaml"
TOOLS = {"opencli": "opencli", "twitter-cli": "twitter", "agent-reach": "agent-reach"}     # 后端名 → 可执行文件名
BACKENDS = ("opencli", "twitter-cli")
COOKIE_VARS = {"twitter_auth_token": "TWITTER_AUTH_TOKEN", "twitter_ct0": "TWITTER_CT0"}   # 文件里的键 → 环境变量
STRIPPED_VARS = ("X_BEARER_TOKEN", "NOTION_TOKEN", "NOTION_PARENT_ID", "GITHUB_TOKEN", "GH_TOKEN")
# 名字里带这些词的环境变量（不分大小写）也不传给第三方工具：.env 里别的项目的密钥、云服务的凭据等。
# 另外两种：以 _KEY、_PASS、_PK 结尾的，和名字就是 PK 的（交易脚本常这样放私钥）
SENSITIVE_WORDS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "PASSPHRASE", "PASS_PHRASE", "COOKIE", "CREDENTIAL", "API_KEY", "APIKEY",
                   "PRIVATE_KEY", "PRIVATEKEY", "MNEMONIC", "SEED", "WEBHOOK", "DSN", "DATABASE_URL")
SENSITIVE_NAME = re.compile("|".join(SENSITIVE_WORDS) + r"|_(?:KEY|PASS|PK)$|^PK$", re.I)
SHOWN_CHARS = 200                                          # 工具的错误消息最多显示这么多个字符
READ_CHARS = 4000                                          # 脱敏时最多看前面这么多个字符
THREAD_LIMIT = 20                                          # 读单条帖子时让工具带回会话里的多少条：回复帖前面可能排着上级帖，按编号挑
MIN_GAP = 2.0
PROBE_TIMEOUT = 60.0
INSTALL_HINT = ("装其中一个再试：\n"
                "  npm install -g @jackwener/opencli        装好后按它的说明在浏览器里登录 x.com\n"
                "  uv tool install twitter-cli              或 pipx install twitter-cli；再设置 TWITTER_AUTH_TOKEN 和 TWITTER_CT0\n"
                "不想使用登录会话：pm-info x search --links 链接清单.txt")

# 只读白名单（唯一入口）。占位符：{query} 检索词，{count} 条数，{user} 公开账号名，{post_id} 帖子编号。
# 故意不放进来的：首页时间线、个人资料、书签、私信（返回登录账号自己的内容），agent-reach check-update，以及全部写命令。
COMMANDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("opencli", "search"): ("twitter", "search", "{query}", "--limit", "{count}", "-f", "json"),
    ("opencli", "tweets"): ("twitter", "tweets", "{user}", "--limit", "{count}", "-f", "json"),
    ("opencli", "thread"): ("twitter", "thread", "{post_id}", "--limit", str(THREAD_LIMIT), "-f", "json"),
    ("opencli", "article"): ("twitter", "article", "{post_id}", "-f", "json"),
    ("twitter-cli", "search"): ("search", "{query}", "-n", "{count}", "--json"),
    ("twitter-cli", "user-posts"): ("user-posts", "{user}", "-n", "{count}", "--json"),
    ("twitter-cli", "tweet"): ("tweet", "{post_id}", "-n", str(THREAD_LIMIT), "--json"),
    ("twitter-cli", "article"): ("article", "{post_id}", "--json"),
    ("twitter-cli", "status"): ("status", "--json"),                    # 只给 doctor 用
    ("agent-reach", "doctor"): ("doctor", "--json"),
}
SEARCH_SUB = {"opencli": "search", "twitter-cli": "search"}
TIMELINE_SUB = {"opencli": "tweets", "twitter-cli": "user-posts"}
READ_SUB = {"opencli": "thread", "twitter-cli": "tweet"}
PROBE_SUBS = {("twitter-cli", "status"), ("agent-reach", "doctor")}     # 不读帖子的两条，不计入调用上限
_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
_POST_ID = re.compile(r"\d{5,25}")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TCO_ONLY = re.compile(r"\s*https?://t\.co/\w+\s*")
_VIDEO_ID = re.compile(r"/(?:amplify_video|ext_tw_video|tweet_video)/([A-Za-z0-9_-]+)")
METRIC_KEYS = ("likes", "retweets", "replies", "quotes", "views", "bookmarks")
SCORE_WEIGHTS = {"likes": 3, "retweets": 5, "replies": 2, "quotes": 4, "bookmarks": 3, "views": 0.001}


# ---------------------------------------------------------------- 异常

class ReadOnlyViolation(RuntimeError):
    """要执行的命令不在只读白名单里：这是程序缺陷，不启动进程（退出码 1）。"""


class BackendSetupError(Exception):
    """使用者自己能解决的前提问题：没装、没登录、参数不合规、超过调用上限（退出码 2）。"""


class BackendNotInstalled(BackendSetupError):
    brief = "没有安装"                                      # brief：一句话的原因，换工具搜索时写进说明


class BackendNotLoggedIn(BackendSetupError):
    """没有登录，或会话已失效。restricted：登录着，但这个账号自己被封禁、锁定或受限（换个工具也还是它）。"""
    brief = "没有登录或会话已失效"

    def __init__(self, message: str, restricted: bool = False):
        super().__init__(message)
        self.restricted = restricted


class InvalidArgument(BackendSetupError):
    pass


class CallLimitExceeded(BackendSetupError):
    pass


class BackendUnavailable(NetworkError):
    """超时、限流（429）、登录墙、5xx、工具报网络错误（退出码 3）。遇到就停，不重试，也不换工具（是同一个账号）。"""


class BackendNotReady(BackendUnavailable):
    """工具自己还没准备好：opencli 的浏览器扩展没连上（或中途断开）、适配器没加载、配置不对。与账号和对方无关。
    首选工具这样时照样立刻停；检索时换过来的另一个工具这样时，只当作它也搜不了（见 search.gather_cli）。"""
    brief = "浏览器扩展没连上或适配器没加载"


class SearchUnsupported(Exception):
    """这个工具的站内搜索本身不可用（例如 twitter-cli 返回 404）。不直接退出，由调用方换工具或走后备。"""


class PostMissing(Exception):
    """读单条帖子：不存在（not_found）或受保护（unavailable）。这是正常结果，不是出错。"""

    def __init__(self, status: str, note: str):
        super().__init__(note)
        self.status = status


class BackendError(Exception):
    """其他工具错误，或输出看不懂。绝不当成“没有结果”。"""


class BackendNotStarted(BackendError):
    """工具装着，却启动不了：可执行文件或运行它的解释器没了（例如 cron 的 PATH 里没有 node）。首选工具这样时照样算这一次调用失败；
    检索时换过来的另一个工具这样时，只当作它也搜不了（见 search.gather_cli）。"""
    brief = "启动不了"


class EndpointNotFound(BackendError):
    """读内容的接口本身返回 404：多半是工具里写死的查询编号过期了。是工具出错，不能当成“帖子不存在”。"""


# ---------------------------------------------------------------- 执行器

@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], dict[str, str], float], Completed]      # (argv, env, timeout)


def default_runner(argv: list[str], env: dict[str, str], timeout: float) -> Completed:
    """真正启动子进程的唯一位置。不经过 shell；标准输入接空设备，工具想交互式提问时立即失败，不会挂住。"""
    p = subprocess.run(argv, env=env, timeout=timeout, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", stdin=subprocess.DEVNULL, shell=False)
    return Completed(p.returncode, p.stdout or "", p.stderr or "")


def default_which(name: str) -> str | None:
    return shutil.which(name)


# ---------------------------------------------------------------- 参数校验与命令表

def _has_control(text: str) -> bool:
    """有没有控制字符（Unicode 类别 Cc：换行、制表符、ESC、NUL……）或行、段分隔符（U+2028、U+2029）。
    在去掉两头空白之前查：strip() 会把其中一些当成空白悄悄去掉。"""
    return any(unicodedata.category(ch) == "Cc" or ch in "\u2028\u2029" for ch in text)


def clean_handle(user: object) -> str:
    name = str(user or "").strip().lstrip("@")
    if _has_control(str(user or "")) or not _HANDLE.fullmatch(name):
        raise InvalidArgument(f"账号名不合规：{redact(str(user))[:40]!r}（只能是 1–15 位字母、数字或下划线）")
    return name


def clean_post_id(post_id: object) -> str:
    pid = str(post_id or "")
    if not _POST_ID.fullmatch(pid):
        raise InvalidArgument(f"帖子编号不合规：{redact(pid)[:40]!r}（应该是 5–25 位数字）")
    return pid


def clean_query(query: object) -> str:
    q = str(query or "").strip()
    if _has_control(str(query or "")):                     # 先查这个：下面的报错会引用检索词，控制字符不能进终端
        raise InvalidArgument("检索词里不能有控制字符（换行、制表符、ESC、NUL 等）和 Unicode 的行、段分隔符")
    if not q:
        raise InvalidArgument("检索词是空的")
    if q.startswith("-"):
        raise InvalidArgument(f"检索词不能以 - 开头（会被工具当成选项）：{redact(q)[:40]!r}")
    if len(q) > 500:
        raise InvalidArgument(f"检索词太长（{len(q)} 个字符，最多 500）")
    return q


def clamp_count(count: object) -> str:
    try:
        n = int(count)                                    # type: ignore[call-overload]
    except (TypeError, ValueError) as exc:
        raise InvalidArgument(f"条数不是整数：{redact(str(count))[:20]!r}") from exc
    return str(max(1, min(n, 100)))


_CLEAN: dict[str, Callable[[object], str]] = {"{query}": clean_query, "{count}": clamp_count, "{user}": clean_handle,
                                              "{post_id}": clean_post_id}


def build_argv(tool: str, sub: str, **params: object) -> list[str]:
    """从命令表里取模板，填入校验过的参数。表外的（工具，子命令）拼不出来。用不到的参数会被忽略。"""
    template = COMMANDS.get((tool, sub))
    if template is None:
        raise ReadOnlyViolation(f"不允许的命令：{tool} {sub}（不在只读白名单里）")
    argv = [TOOLS[tool]]
    for part in template:
        argv.append(_CLEAN[part](params.get(part[1:-1])) if part in _CLEAN else part)
    return argv


def verify_argv(argv: list[str]) -> tuple[str, str]:
    """启动进程前的第二道检查：从命令行反推（工具，子命令），并逐个位置对照模板。手写的命令行也过不去。"""
    if not argv:
        raise ReadOnlyViolation("空命令")
    tool = next((t for t, exe in TOOLS.items() if exe == argv[0]), None)
    index = 2 if tool == "opencli" else 1
    sub = argv[index] if tool and len(argv) > index else None
    template = COMMANDS.get((tool, sub)) if tool and sub else None           # type: ignore[arg-type]
    if template is None or len(argv) != len(template) + 1:
        raise ReadOnlyViolation(f"不允许的命令：{redact(' '.join(argv[:3]))[:60]}（不在只读白名单里）")
    for part, value in zip(template, argv[1:]):
        try:
            ok = _CLEAN[part](value) == value if part in _CLEAN else part == value
        except InvalidArgument:
            ok = False
        if not ok:
            raise ReadOnlyViolation(f"不允许的命令：{tool} {sub} 的参数不符合白名单模板")
    return tool, sub                                                          # type: ignore[return-value]


def normalize_backend(value: object) -> str:
    """OpenCLI → opencli；twitter-cli / twitter_cli / twitter → twitter-cli；auto。其他取值是配置错误。"""
    key = re.sub(r"[^a-z0-9]", "", str(value or "auto").lower())
    known = {"auto": "auto", "opencli": "opencli", "twittercli": "twitter-cli", "twitter": "twitter-cli"}
    if key not in known:
        raise config_mod.ConfigError(f"x.cli.backend 的取值不认识：{redact(str(value))[:40]!r}（可用：auto、opencli、twitter-cli）")
    return known[key]


# ---------------------------------------------------------------- 登录信息

def _on(environ: Mapping[str, str], name: str) -> bool:
    return str(environ.get(name, "")).strip().lower() in ("1", "true", "yes")


def agent_reach_allowed(environ: Mapping[str, str]) -> bool:
    """PM_INFO_NO_AGENT_REACH=1 或 PM_INFO_NO_DOTENV=1（“只用环境变量”）时，不读 agent-reach 的配置文件。"""
    return not (_on(environ, "PM_INFO_NO_AGENT_REACH") or _on(environ, "PM_INFO_NO_DOTENV"))


def _read_cookie_file(path: Path) -> dict[str, str]:
    """只认两个顶层键，逐行匹配，其他内容一概不解析（不引入 YAML 依赖）。"""
    found: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return found
    for line in text.splitlines():
        m = re.match(r"^(twitter_auth_token|twitter_ct0)\s*:\s*(.+)$", line)
        if not m:
            continue
        value = m.group(2).strip()
        if value[:1] in "\"'":
            end = value.find(value[0], 1)
            value = value[1:end] if end > 0 else value[1:]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        if value:
            found[COOKIE_VARS[m.group(1)]] = value
    return found


def load_cookies(environ: Mapping[str, str], path: str | Path | None, allow_file: bool = True) -> dict[str, str] | None:
    """twitter-cli 要的两个值。环境变量里两个都有就用环境变量，不打开文件；否则在允许时读 agent-reach 的配置文件。
    两个值必须来自同一处，不混用。读到后立刻登记给脱敏函数。都没有时返回 None。"""
    names = tuple(COOKIE_VARS.values())
    got = {n: environ.get(n, "") for n in names}
    if not all(got.values()):
        got = _read_cookie_file(Path(path)) if (allow_file and path is not None) else {}
    if not all(got.get(n) for n in names):
        return None
    for value in got.values():
        register_secret(value)
    return {n: got[n] for n in names}


def child_env(environ: Mapping[str, str], tool: str, cookies: Mapping[str, str] | None = None) -> dict[str, str]:
    """子进程的环境：去掉本项目的其他令牌，以及名字看起来像密钥的变量；X 登录信息只给 twitter-cli。

    不做成“只给需要的”白名单：真实的工具要靠 HOME、PATH、代理、XDG、Node 相关的变量才能运行，漏一个就坏；
    读浏览器登录信息和钥匙串还要 XAUTHORITY、SSH_AUTH_SOCK、DBUS_SESSION_BUS_ADDRESS。两张名单见 test_review_round3.py。"""
    env = {k: v for k, v in environ.items()
           if k not in STRIPPED_VARS and k not in COOKIE_VARS.values() and not SENSITIVE_NAME.search(k)}
    env["NO_COLOR"] = "1"
    if tool == "twitter-cli" and cookies:
        env.update(cookies)
    return env


# ---------------------------------------------------------------- 解析

def _load_json(stdout: str) -> Any:
    text = _ANSI.sub("", stdout or "").strip()
    if not text:
        raise ValueError("empty")
    try:
        return json.loads(text)
    except ValueError:
        pass
    for m in re.finditer(r"^[\[{]", text, re.M):           # 前后多了横幅或日志：从每个行首的 [ 或 { 起各试一次
        try:
            return json.JSONDecoder().raw_decode(text[m.start():])[0]
        except ValueError:
            continue
    raise ValueError("no json")


_STATUS_CODE = re.compile(r"(?:https?|status|error|err|code)?[\s_:#-]*([1-5]\d\d)")
# 登录的账号自己被封禁、锁定或受限（X 的原话里有 “your account …” 或 “denied by access control”）：是登录问题，不是帖子不可见
_OWN_ACCOUNT = re.compile(r"your account\b.{0,80}?(?:suspended|locked|restricted|disabled)|denied by access control")
_POST_GONE = re.compile(r"\b(?:tweet|post|article)s? (?:(?:was|is|has been|could) )?(?:not (?:be )?found|deleted|removed)"
                        r"|\b(?:tweet|post|article) does(?: not|n't) exist")


def _status_of(code: str) -> str:
    """错误代码本身就是状态码（429、HTTP_429、status-503……）时取出那三位数；别的写法返回空。"""
    m = _STATUS_CODE.fullmatch(code.strip().lower())
    return m.group(1) if m else ""


def _has(text: str, *codes: str, status: str = "") -> bool:
    return any(re.fullmatch(c, status) or re.search(rf"(?:http|error|status|code)[\W_]{{0,3}}{c}\b|\({c}\)", text)
               for c in codes)


def _endpoint_404(tool: str, sub: str) -> EndpointNotFound:
    what = {"article": "长文", "tweets": "账号", "user-posts": "账号"}.get(sub, "帖子")
    return EndpointNotFound(f"{tool} {sub} 的接口返回 404：可能是工具的查询编号过期，也可能是{what}不存在")


def _classify(tool: str, sub: str, code: str, message: str) -> Exception:
    """把工具报告的错误分到我们自己的几类里。错误文字只带：我们的说明、错误代码、脱敏之后再截短的消息。

    消息再长也只处理前 READ_CHARS 个字符，脱敏之后再截到 SHOWN_CHARS：先截短的话，被截断的密钥不再等于登记过的值，
    前半截会漏出来。"""
    code, message = str(code or ""), str(message or "")
    low = f"{code} {message}".lower()
    status = _status_of(code)
    shown = redact(" ".join(message.split()), READ_CHARS)[:SHOWN_CHARS]
    detail = f"{tool} {sub} 报告 {redact(code)[:40] or '错误'}" + (f"：{shown}" if shown else "")
    reading = sub in READ_SUB.values() or sub == "article"
    if _has(low, "429", status=status) or re.search(r"rate.?limit|too many requests", low):
        return BackendUnavailable(f"被限流了，已停止（不重试、不换工具）。{detail}")
    if _OWN_ACCOUNT.search(low):
        return BackendNotLoggedIn(f"{tool} 报告登录的账号被封禁、锁定或受限，读不了内容。{detail}", restricted=True)
    if reading and re.search(r"protected|not authorized to view|suspended|withheld", low):
        return PostMissing("unavailable", f"{tool} 报告这条帖子受保护或不可见")
    if _has(low, "401", "403", status=status) or re.search(
            r"not.?logged|log ?in|authenticat|unauthori[sz]ed|forbidden|credential|登录", low):
        return BackendNotLoggedIn(f"{tool} 没有登录或会话已失效。{detail}")
    # 接口本身返回 404，和“没有这条”是两回事：twitter-cli 把任何 404 都报成 not_found，自己也当成“查询编号过期”去重试
    not_found, endpoint = re.sub(r"[\s_-]", "", code.lower()) == "notfound", _has(low, "404", status=status)
    if sub == "search" and (not_found or endpoint):
        return SearchUnsupported(f"{tool} 的站内搜索不可用（返回 404）")
    if reading and endpoint:
        return _endpoint_404(tool, sub)
    # “不存在”只认明确的说法。消息里碰巧有 “not found”（找不到浏览器、找不到命令）不算
    if reading and (not_found or _POST_GONE.search(low)):
        return PostMissing("not_found", f"{tool} 报告帖子不存在或已删除")
    if _has(low, r"5\d\d", status=status) or re.search(
            r"network|timed? ?out|timeout|connection|econn|enotfound|unavailable", low):
        return BackendUnavailable(f"工具报告网络或服务端错误。{detail}")
    return BackendError(detail)


def _classify_text(tool: str, sub: str, done: Completed) -> Exception:
    """输出不是 JSON：只凭几个关键词分类。标准输出用不上时才看标准错误，而且只用来分类，任何内容都不带出来。"""
    text = _ANSI.sub("", done.stdout or "").strip() or (done.stderr if done.returncode != 0 else "")
    low = text.lower()
    size = len((done.stdout or "").encode("utf-8", "replace"))
    if re.search(r"\b429\b|rate.?limit|too many requests", low):
        return BackendUnavailable(f"{tool} {sub} 被限流了，已停止（不重试、不换工具）")
    if re.search(r"not.?logged|log ?in required|please log ?in|login required|unauthori[sz]ed|\b401\b|\b403\b|未登录|请先登录",
                 low):
        return BackendNotLoggedIn(f"{tool} 没有登录或会话已失效（工具报告未登录或被拒绝）")
    if re.search(r"timed? ?out|econnre|enotfound|network error|\b50[0-4]\b", low):
        return BackendUnavailable(f"{tool} {sub} 报告网络或服务端错误")
    return BackendError(f"{tool} {sub} 的输出格式不认识（退出码 {done.returncode}，标准输出 {size} 字节）。"
                        "可能是工具升级后改了输出")


# opencli 出错时（依据是 1.8.6 的源码：errors、commanderAdapter、twitter 的各个适配器）标准输出是空的，标准错误里是一段 YAML，
# 头几行固定是 ok / error / code / message，长的句子会折成好几行；退出码按错误类型定。
OC_CODES = frozenset({"ADAPTER_LOAD", "ARGUMENT", "AUTH_REQUIRED", "BROWSER_CONNECT", "COMMAND_EXEC", "CONFIG", "EMPTY_RESULT",
                      "FETCH_ERROR", "LOGIN_WALL", "SELECTOR", "SESSION_BUSY", "TIMEOUT", "UNKNOWN"})
_OC_CODE = re.compile(r"^error:[ ]*\n[ ]{2}code:[ ]*([A-Z_]{1,40})[ ]*$", re.M)      # 消息里的文字至少缩进 4 格，冒充不了
_OC_MESSAGE = re.compile(r"^[ ]{2}message:(.*?)(?=^[ ]{0,2}\S|\Z)", re.M | re.S)
# 只说明“出错了”、没说明是哪一种的代码（没见过的代码也算）：还要看一眼消息。浏览器、守护进程和网页里抛出来的错误都是 UNKNOWN，
# 预先打开 x.com 失败、读长文出错是 COMMAND_EXEC。下面三组说法取自 1.8.6 的 browser/errors、daemon、浏览器扩展和 twitter 的各个适配器。
OC_UNSORTED = ("", "UNKNOWN", "COMMAND_EXEC", "FETCH_ERROR")
_OC_CUT_OFF = re.compile(                                  # 扩展、守护进程或标签页中途没了（多数是 opencli 自己已经再试过一次的）
    r"extension (?:dis|not )connected|browser connection dropped|connection to the daemon was lost|daemon (?:shut|command failed)"
    r"|extension or browser restarted|browser profile .*connected|max attempts exhausted|cdp connection"
    r"|attach failed|detached while|debugger is not attached|no (?:tab|window) with id|tab \S+ no longer exists")
_OC_WEB_PAGE = re.compile(                                 # 要的是数据，收到的是网页：登录页、限流页或风控页（YAML 里单引号会写成两个）
    r"unexpected token '{0,2}<|<!doctype|you may be logged out or the request was blocked")
_OC_NO_ANSWER = re.compile(r"timed? ?out|deadline exhausted|econnre|enotfound|network error|failed to fetch")


def _opencli_envelope(stderr: str) -> tuple[str, str]:
    """标准错误里那段 YAML 的（错误代码，消息）。代码只认已知的几个；消息把折行还原成一行，只用来判断，绝不带出去。"""
    text = _ANSI.sub("", stderr or "")
    m = _OC_CODE.search(text)
    if not m:
        return "", ""
    body = _OC_MESSAGE.search(text, m.end())
    return m.group(1) if m.group(1) in OC_CODES else "", " ".join(body.group(1).split()).lower() if body else ""


def _opencli_failure(sub: str, done: Completed) -> Exception | None:
    """opencli 以非 0 的退出码结束、标准输出里没有 JSON：按退出码和错误代码分类。None 表示工具明确说了“没有结果”（0 条）。

    带出去的只有我们自己的话、退出码、已知的错误代码和 HTTP 状态码。都不认识时退回到关键词判断。"""
    code, message = _opencli_envelope(done.stderr)
    m = re.search(r"\bhttp (\d{3})\b", message)
    http = m.group(1) if m else ""
    said = re.sub(r"@\w+", "", message) if code in OC_UNSORTED and not http else ""       # 账号名里碰巧有 timeout 不算
    seen = "，".join([f"退出码 {done.returncode}", *filter(None, [code, http and f"HTTP {http}"])])
    if code == "EMPTY_RESULT" and done.returncode == 66 and sub in ("search", "tweets"):
        return None
    if done.returncode in (69, 78) or code in ("BROWSER_CONNECT", "ADAPTER_LOAD", "CONFIG") or _OC_CUT_OFF.search(said):
        return BackendNotReady(f"opencli 现在用不了（{seen}），已停止：{BackendNotReady.brief}，先运行 pm-info doctor")
    if http == "429" or re.search(r"rate.?limit exceeded|too many requests", message):
        return BackendUnavailable(f"opencli {sub} 被限流了，已停止（不重试、不换工具）。{seen}")
    if code == "LOGIN_WALL" or _OC_WEB_PAGE.search(said):
        return BackendUnavailable(f"opencli {sub} 遇到了登录墙、限流或风控页面，已停止（不重试、不换工具）。"
                                  f"在浏览器里打开 x.com 看一眼，或过一段时间再试（{seen}）")
    if code == "AUTH_REQUIRED" or http in ("401", "403"):
        return BackendNotLoggedIn(f"opencli 没有登录或会话已失效（{seen}）：请在浏览器里重新登录 x.com")
    if done.returncode == 75 or code in ("TIMEOUT", "SESSION_BUSY") or http.startswith("5") or _OC_NO_ANSWER.search(said):
        return BackendUnavailable(f"opencli {sub} 超时、连不上、浏览器会话被占用或对方服务端出错，已停止（{seen}）")
    if sub == "article" and re.search(r"has no article content|article not found", message):
        return PostMissing("not_found", "opencli 报告没有这篇长文")
    if http == "404":
        return SearchUnsupported("opencli 的站内搜索不可用（返回 404）") if sub == "search" else _endpoint_404("opencli", sub)
    if code:
        return BackendError(f"opencli {sub} 报告出错（{seen}）")
    return _classify_text("opencli", sub, done)


def _exit_error(tool: str, sub: str, done: Completed) -> Exception:
    """退出码不是 0，标准输出却像一次成功的结果（例如一个空列表）：不采用。
    标准错误只用来分出“未登录”和“限流”（限流必须让整次运行停下），内容不带出来。"""
    exc = _classify_text(tool, sub, Completed(done.returncode, "", done.stderr))
    if type(exc) is not BackendError:
        return exc
    return BackendError(f"{tool} {sub} 以退出码 {done.returncode} 结束，标准输出里却没有错误说明：这次的结果不可信，没有采用")


def parse_output(tool: str, sub: str, done: Completed) -> list[dict]:
    """只解析标准输出。空列表是“0 条”；非 JSON、形状不对、退出码不是 0 一律是错误，绝不当成空结果。
    唯一的例外是 opencli 用专门的退出码和错误代码明确说“没有结果”（见 _opencli_failure）。"""
    try:
        data = _load_json(done.stdout)
    except ValueError:
        failure = (_opencli_failure(sub, done) if tool == "opencli" and done.returncode != 0
                   else _classify_text(tool, sub, done))
        if failure is None:
            return []
        raise failure from None
    if tool == "agent-reach":                              # 只取两个字段，问不到也不算错：这里不看退出码
        tw = data.get("twitter") if isinstance(data, dict) else None
        if not isinstance(tw, dict):
            raise BackendError("agent-reach doctor 的输出格式不认识")
        return [{"status": tw.get("status"), "active_backend": tw.get("active_backend")}]      # 其余内容当场丢弃
    if isinstance(data, dict) and data.get("ok") is False:
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        raise _classify(tool, sub, str(err.get("code") or ""), str(err.get("message") or ""))
    if tool == "opencli" and isinstance(data, dict) and isinstance(data.get("error"), (str, dict)):
        err = data["error"] if isinstance(data["error"], dict) else {"message": data["error"]}
        raise _classify(tool, sub, str(err.get("code") or ""), str(err.get("message") or ""))
    if done.returncode != 0:                               # 没有错误对象可看，但工具自己说失败了
        raise _exit_error(tool, sub, done)
    if tool == "opencli":
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise BackendError(f"opencli {sub} 的输出格式不认识（应该是对象的列表）。可能是工具升级后改了输出")
        return data
    if not isinstance(data, dict) or data.get("ok") is not True or "data" not in data:
        raise BackendError(f"twitter-cli {sub} 的输出格式不认识（缺少 ok 或 data）。可能是工具升级后改了输出")
    payload = data["data"]
    if (tool, sub) == ("twitter-cli", "status"):
        return [{"authenticated": bool(isinstance(payload, dict) and payload.get("authenticated") is True)}]   # user 当场丢弃
    if isinstance(payload, dict):
        return [payload]
    if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
        raise BackendError(f"twitter-cli {sub} 的输出格式不认识（data 应该是列表或对象）")
    return payload


# ---------------------------------------------------------------- 规范化成 Document

@dataclass
class Item:
    """一条取回的帖子：Document 加上不进 Document 的互动数（互动数每次都变，放进去会让内容哈希跟着变）。"""
    doc: Document
    metrics: dict[str, int | None] = field(default_factory=dict)
    source: str = ""                                      # cli:<工具>:<子命令>

    def score(self) -> float:
        """互动加权分（公式来自 x-hotspots-daily）；缺的按 0。"""
        return float(sum((self.metrics.get(k) or 0) * w for k, w in SCORE_WEIGHTS.items()))


_COUNT = re.compile(r"(\d+(?:\.\d+)?)\s*([KkMmBb万亿]?)")
_SCALE = {"k": 1e3, "m": 1e6, "b": 1e9, "万": 1e4, "亿": 1e8}


def _int(value: object) -> int | None:
    """互动数：整数、数字字符串、带千分位的、1.2K / 3M / 12.5万 这类缩写。认不出返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    m = _COUNT.fullmatch(str(value).replace(",", "").strip())
    if not m:
        return None
    return int(round(float(m.group(1)) * _SCALE.get(m.group(2).lower(), 1)))


def _list(value: object) -> list:
    """列表，或者列表的字符串写法（"['a', 'b']"）。"""
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str) and value.strip().startswith("["):
        for load in (json.loads, ast.literal_eval):
            try:
                out = load(value)
            except (ValueError, SyntaxError):
                continue
            if isinstance(out, (list, tuple)):
                return list(out)
    return []


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_TW_TIME = re.compile(r"[A-Za-z]{3},? ([A-Za-z]{3}) (\d{1,2}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2}) (\d{4})")


def to_utc(value: object) -> str | None:
    """各种时间写法 → UTC 的 YYYY-MM-DDTHH:MM:SSZ；解析不了返回 None。没写时区的按 UTC。"""
    text = str(value or "").strip()
    if not text:
        return None
    dt = None
    m = _TW_TIME.fullmatch(text)                           # Tue Dec 22 10:28:02 +0000 2026：自己拆，不依赖系统语言设置
    try:
        if m and m.group(1).lower() in _MONTHS:
            offset = timedelta(hours=int(m.group(7)), minutes=int(m.group(8))) * (-1 if m.group(6) == "-" else 1)
            dt = datetime(int(m.group(9)), _MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3)),
                          int(m.group(4)), int(m.group(5)), tzinfo=timezone(offset))
        elif not m:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        dt = None
    if dt is None and not m:
        try:
            dt = parsedate_to_datetime(text)              # 其他邮件头式的写法
        except (TypeError, ValueError, IndexError):
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _paragraphs(text: str) -> list[Block]:
    return [Block("paragraph", [Span(p)]) for p in (x.strip() for x in str(text or "").split("\n\n")) if p]


def _media_block(url: object, poster: str | None, kind: str | None) -> Block | None:
    """一个媒体地址 → 块。视频的封面只记在 poster 里，不另生成图片块。认不出时返回 None。"""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    vid = _VIDEO_ID.search(url)
    if "video.twimg.com/tweet_video/" in url or kind == "animated_gif":
        return Block("gif", media_id=vid.group(1).split(".")[0] if vid else None, url=url, poster=poster or None)
    if "video.twimg.com/" in url or kind == "video":
        return Block("video", media_id=vid.group(1) if vid else None, url=url, poster=poster or None)
    media_id, orig, _ = orig_image_url(url)
    return Block("image", media_id=media_id, url=orig) if media_id is not None else None


def _add_media(doc: Document, entries: list[tuple[object, str | None, str | None]]) -> None:
    """entries 的每一项是（地址，封面，类型）。同一个媒体只留一份；认不出的只计数并告警。"""
    seen: set[str] = set()
    unknown = 0
    for url, poster, kind in entries:
        block = _media_block(url, poster, kind)
        if block is None:
            unknown += 1
            continue
        key = f"{block.type}:{block.media_id or block.url}"
        if key not in seen:
            seen.add(key)
            doc.blocks.append(block)
    if unknown:
        doc.warnings.append(f"有 {unknown} 个媒体的类型不认识，没有保存（见原帖）")


def _listing_flags(doc: Document, text: str) -> None:
    """列表命令取回的一律 partial：列表不保证长文正文、线程后续和媒体齐全。"""
    doc.completeness = "partial"
    doc.flags.append("cli_listing")
    if _TCO_ONLY.fullmatch(text or "") and not doc.media():       # 有媒体时，那个短链接指的是媒体，不是长文
        doc.flags.append("article_link_only")
    if str(text or "").rstrip().endswith(("…", "...")):
        doc.flags.append("text_may_be_truncated")


def _opencli_doc(raw: Mapping, tool: str, sub: str, child: bool = False) -> Document:
    pid = str(raw.get("id") or "").strip()
    author = str(raw.get("author") or "").strip().lstrip("@")
    handle = author if _HANDLE.fullmatch(author) else None
    doc = Document(doc_id=pid, source_type="x_post", url=post_url(handle, pid) if handle else f"https://x.com/i/status/{pid}",
                   adapter="cli", completeness="partial", author_handle=handle,
                   author_name=(str(raw.get("name")).strip() or None) if raw.get("name") else None,
                   published_at=to_utc(raw.get("created_at")))
    doc.blocks += _paragraphs(str(raw.get("text") or ""))
    if raw.get("created_at") and doc.published_at is None:
        doc.warnings.append("发布时间解析不了，留空")
    urls, posters = _list(raw.get("media_urls")), _list(raw.get("media_posters"))
    _add_media(doc, [(u, posters[i] if i < len(posters) else None, None) for i, u in enumerate(urls)])
    quoted = raw.get("quoted_tweet")
    if isinstance(quoted, Mapping) and str(quoted.get("id") or "").strip() and not child:
        if _POST_ID.fullmatch(str(quoted.get("id")).strip()):
            doc.blocks.append(Block("embedded_post", child=_opencli_doc(quoted, tool, sub, child=True)))
        else:                                              # 编号会变成子文档的编号和地址：不是纯数字的不要
            doc.warnings.append("引用帖的编号不是数字，没有保存这条引用（见原帖）")
    if not child:
        doc.fetched_at = now_iso()
        doc.extra = {"backend": tool, "command": sub}
    return doc


def _twitter_doc(raw: Mapping, tool: str, sub: str) -> Document:
    pid = str(raw.get("id") or "").strip()
    author = raw.get("author") if isinstance(raw.get("author"), Mapping) else {}
    screen = str(author.get("screenName") or "").strip().lstrip("@")
    handle = screen if _HANDLE.fullmatch(screen) else None
    when = raw.get("createdAtISO") or raw.get("createdAt")
    doc = Document(doc_id=pid, source_type="x_post", url=post_url(handle, pid) if handle else f"https://x.com/i/status/{pid}",
                   adapter="cli", completeness="partial", author_handle=handle,
                   author_name=(str(author.get("name")).strip() or None) if author.get("name") else None,
                   published_at=to_utc(when), fetched_at=now_iso(), extra={"backend": tool, "command": sub})
    doc.blocks += _paragraphs(str(raw.get("text") or ""))
    if when and doc.published_at is None:
        doc.warnings.append("发布时间解析不了，留空")
    media = [m for m in _list(raw.get("media")) if isinstance(m, Mapping)]
    _add_media(doc, [(m.get("url"), None, str(m.get("type") or "") or None) for m in media])
    links = [u for u in dict.fromkeys(_list(raw.get("urls"))) if isinstance(u, str) and u.startswith(("http://", "https://"))]
    if links:                                              # 展开后的链接单独成段：正文不改动，钱包清单能从 link 里取到地址
        spans: list[Span] = []
        for i, u in enumerate(links):
            spans += ([Span(" ")] if i else []) + [Span(u, link=u, kind="link")]
        doc.blocks.append(Block("paragraph", spans))
    return doc


def _metrics(raw: Mapping, tool: str) -> dict[str, int | None]:
    src = raw.get("metrics") if (tool == "twitter-cli" and isinstance(raw.get("metrics"), Mapping)) else raw
    return {k: _int(src.get(k)) for k in METRIC_KEYS}


# 字段的形状和预期不一样时会抛出的几种异常（列表里放了对象、数字大得转不了、该是对象的地方是别的东西）
SHAPE_ERRORS = (TypeError, ValueError, OverflowError, LookupError, AttributeError)


def _convert(tool: str, sub: str, raw: Mapping) -> Document:
    """一条原始条目 → Document。字段形状不认识时统一报“格式不认识”，不让别的异常漏出去。"""
    try:
        return _twitter_doc(raw, tool, sub) if tool == "twitter-cli" else _opencli_doc(raw, tool, sub)
    except SHAPE_ERRORS as exc:
        raise BackendError(f"{tool} {sub} 返回的条目格式不认识（{type(exc).__name__}）。可能是工具升级后改了输出") from None


def to_item(tool: str, sub: str, raw: Mapping) -> Item | None:
    """一条列表条目 → Item。缺编号或正文、字段形状不认识的返回 None（由调用方计入 items_invalid）。"""
    try:
        pid, text = str(raw.get("id") or "").strip(), raw.get("text")
        if not _POST_ID.fullmatch(pid) or not isinstance(text, str) or not text.strip():
            return None
        doc = _convert(tool, sub, raw)
        _listing_flags(doc, text)
        return Item(doc, _metrics(raw, tool), f"cli:{tool}:{sub}")
    except (BackendError, *SHAPE_ERRORS):
        return None


def is_retweet(tool: str, raw: Mapping) -> bool:
    text = str(raw.get("text") or "")
    return bool(raw.get("isRetweet") is True or raw.get("retweetedBy") or text.startswith("RT @"))


# ---------------------------------------------------------------- 后端

def _number(xc: Mapping, key: str, default: float, *, at_least: float | None = None, above: float | None = None,
            whole: bool = False) -> float:
    """[x.cli] 里的数值：必须是有限的数，并且在合理范围里。nan 能通过类型检查，但会让间隔和上限完全失效。"""
    value = xc.get(key, default)
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    ok = ok and (not whole or isinstance(value, int))
    ok = ok and (at_least is None or value >= at_least) and (above is None or value > above)
    if not ok:
        want = "正整数" if whole else f"不小于 {at_least:g} 的数" if at_least is not None else f"大于 {above:g} 的数"
        raise config_mod.ConfigError(f"x.cli.{key} 要写成{want}，现在是 {redact(repr(value))[:40]}")
    return value


class CliBackend:
    """选工具、拼命令、执行、解析。全程串行；任何失败都不自动重试。"""

    def __init__(self, cfg: Mapping, *, runner: Runner | None = None, which: Callable[[str], str | None] | None = None,
                 sleep: Callable[[float], None] | None = None, clock: Callable[[], float] | None = None,
                 environ: Mapping[str, str] | None = None, agent_reach_path: str | Path | None = None):
        xc = config_mod.get(cfg, "x.cli", {}) or {}
        self.want = normalize_backend(xc.get("backend", "auto"))
        self.gap = float(_number(xc, "min_interval_seconds", 6, at_least=MIN_GAP))
        self.timeout = float(_number(xc, "timeout_seconds", 120, above=0))
        self.max_calls = int(_number(xc, "max_calls_per_run", 30, above=0, whole=True))
        self._runner = runner
        self._which = which
        self._sleep = sleep if sleep is not None else time.sleep
        self._clock = clock if clock is not None else time.monotonic
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._agent_reach_path = agent_reach_path
        self._last_done: float | None = None
        self._order: list[str] | None = None
        self._cookies: dict[str, str] | None = None
        self.agent_reach: dict | None = None               # agent-reach 报告的 {status, active_backend}（问到了才有）
        self.calls = 0                                     # 读帖子的调用次数（计入上限）
        self.stats = {"retweets_skipped": 0, "items_invalid": 0}

    # ---- 底层 ----
    def _find(self, exe: str) -> str | None:
        return (self._which or default_which)(exe)

    def plan(self, n_calls: int) -> None:
        """开始前先算要调用几次，超过上限就拒绝执行。"""
        if self.calls + n_calls > self.max_calls:
            raise CallLimitExceeded(
                f"这条命令最多要调用本机工具 {self.calls + n_calls} 次，超过上限 {self.max_calls} 次"
                "（x.cli.max_calls_per_run）。请减少检索词或账号，或在自己的配置里调大这个上限")

    def _twitter_cookies(self) -> dict[str, str]:
        if self._cookies is None:
            path = self._agent_reach_path if self._agent_reach_path is not None else AGENT_REACH_CONFIG
            self._cookies = load_cookies(self._environ, path, agent_reach_allowed(self._environ))
        if self._cookies is None:
            raise BackendNotLoggedIn(
                "twitter-cli 需要 TWITTER_AUTH_TOKEN 和 TWITTER_CT0（你自己的 X 登录信息）。放进环境变量或 .env；"
                "装了 Agent Reach 的话，程序会从它的配置文件里读（PM_INFO_NO_AGENT_REACH=1 或 PM_INFO_NO_DOTENV=1 时不读）")
        return self._cookies

    def _spawn(self, argv: list[str], timeout: float) -> Completed:
        tool, sub = verify_argv(argv)                      # 表外的命令到不了下面
        exe = self._find(argv[0])
        if not exe:
            raise BackendNotInstalled(f"没有找到 {argv[0]}（{tool}）。{INSTALL_HINT}")
        env = child_env(self._environ, tool, self._twitter_cookies() if tool == "twitter-cli" else None)
        if self._last_done is not None:
            wait = self._last_done + self.gap - self._clock()
            if wait > 0:
                self._sleep(wait)
        log.debug("本机工具：%s（超时 %.0f 秒）", " ".join(argv), timeout)       # 只有工具名、检索词和公开账号名
        try:
            done = (self._runner or default_runner)([exe, *argv[1:]], env, timeout)
        except subprocess.TimeoutExpired:
            raise BackendUnavailable(f"{tool} {sub} 超过 {timeout:.0f} 秒没有返回，已停止") from None
        except OSError as exc:                             # 错误文字里可能有带主目录的路径：只留类型
            raise BackendNotStarted(f"{tool} 启动失败（{type(exc).__name__}）") from None
        finally:
            self._last_done = self._clock()
        log.debug("本机工具：%s %s 退出码 %s，标准输出 %s 字节", tool, sub, done.returncode,
                  len(done.stdout.encode("utf-8", "replace")))
        if done.returncode in (126, 127) and not done.stdout.strip():      # /usr/bin/env 找不到或执行不了脚本第一行写的解释器
            raise BackendNotStarted(f"{tool} 启动失败（退出码 {done.returncode}）：多半是找不到运行它的解释器，例如 PATH 里没有 node")
        return done

    def call(self, tool: str, sub: str, **params: object) -> list[dict]:
        argv = build_argv(tool, sub, **params)
        probe = (tool, sub) in PROBE_SUBS
        if not probe:
            if self.calls >= self.max_calls:
                raise CallLimitExceeded(f"已经调用本机工具 {self.calls} 次，达到上限（x.cli.max_calls_per_run）")
            self.calls += 1
        done = self._spawn(argv, PROBE_TIMEOUT if probe else self.timeout)
        return parse_output(tool, sub, done)

    # ---- 选工具 ----
    def installed(self) -> list[str]:
        return [b for b in BACKENDS if self._find(TOOLS[b])]

    def order(self) -> list[str]:
        """可用的工具，首选在前。指定了就只用它；auto 时问一次 agent-reach doctor（只取两个字段），问不到不算错。"""
        if self._order is not None:
            return list(self._order)
        installed = self.installed()
        if self.want != "auto":
            if self.want not in installed:
                raise BackendNotInstalled(f"指定的 X 本机工具没有安装：{self.want}（可执行文件 {TOOLS[self.want]}）。{INSTALL_HINT}")
            order = [self.want]
        elif not installed:
            raise BackendNotInstalled(f"没有找到可用的 X 本机工具（opencli 或 twitter）。{INSTALL_HINT}")
        else:
            order = list(installed)
            if self._find(TOOLS["agent-reach"]):
                try:
                    self.agent_reach = self.call("agent-reach", "doctor")[0]
                    active = re.sub(r"[^a-z0-9]", "", str(self.agent_reach.get("active_backend") or "").lower())
                    active = {"opencli": "opencli", "twittercli": "twitter-cli", "twitter": "twitter-cli"}.get(active)
                    if active in order:
                        order.remove(active)
                        order.insert(0, active)
                except (BackendError, BackendSetupError, NetworkError, SearchUnsupported, PostMissing):
                    self.agent_reach = None
        self._order = order
        return list(order)

    # ---- 读取 ----
    def _items(self, tool: str, sub: str, raws: list[dict]) -> list[Item]:
        items: list[Item] = []
        bad = retweets = 0
        for raw in raws:
            if is_retweet(tool, raw):
                retweets += 1
                continue
            item = to_item(tool, sub, raw)
            if item is None:
                bad += 1
            else:
                items.append(item)
        self.stats["retweets_skipped"] += retweets
        self.stats["items_invalid"] += bad
        if bad and bad == len(raws) - retweets:            # 转推不算在内：1 条转推加几条看不懂的，也是“全都看不懂”
            raise BackendError(f"{tool} {sub} 返回的 {bad} 条结果都缺少编号或正文，或者字段的格式不认识：输出格式可能变了")
        return items

    def search(self, tool: str, query: str, limit: int) -> list[Item]:
        sub = SEARCH_SUB[tool]
        return self._items(tool, sub, self.call(tool, sub, query=query, count=limit))

    def timeline(self, tool: str, user: str, limit: int) -> list[Item]:
        sub = TIMELINE_SUB[tool]
        return self._items(tool, sub, self.call(tool, sub, user=user, count=limit))

    def fetch_post(self, xurl: XUrl, thread: bool = False) -> Document:
        """读一条帖子（x save --adapter cli）。只认编号对得上的那一条；是长文时再读一次长文正文。"""
        tool = self.order()[0]
        pid = clean_post_id(xurl.post_id)
        sub = READ_SUB[tool]
        wants_article = is_article_url(xurl.original)      # 给的就是长文地址：不靠正文的样子来猜
        self.plan(2)                                       # 最多两次：帖子本身，加可能的长文
        missing: Document | None = None
        try:
            raws = self.call(tool, sub, post_id=pid)
        except PostMissing as exc:
            raws, missing = [], status_doc(xurl, exc.status, str(exc), adapter="cli")
        except BackendError as exc:
            missing = status_doc(xurl, "error", f"工具出错：{exc}", adapter="cli")
            if not (wants_article and isinstance(exc, EndpointNotFound)):
                return missing
            raws = []                                      # 帖子的接口坏了，长文走的是另一个接口：还可以单独读长文
        raw = next((r for r in raws if str(r.get("id") or "").strip() == pid), None)
        if raw is None:
            alone, failure = self._article_alone(xurl, tool, pid) if wants_article else (None, "")
            if alone is not None:
                return alone
            if missing is None and not raws:
                missing = status_doc(xurl, "not_found", f"{tool} 没有返回这条帖子：可能不存在、已删除或受保护", adapter="cli")
            elif missing is None:
                missing = status_doc(xurl, "error", f"{tool} 返回的不是这条帖子（编号对不上），没有保存", adapter="cli")
            if failure:
                missing.warnings.append(f"读长文正文时工具出错：{failure}")
            return missing
        text = str(raw.get("text") or "")
        try:
            doc = _convert(tool, sub, raw)
        except BackendError as exc:
            return status_doc(xurl, "error", f"工具出错：{exc}", adapter="cli")
        if doc.author_handle is None and xurl.user and xurl.user != "i":
            doc.author_handle, doc.url = xurl.user, xurl.canonical
        if thread:
            doc.warnings.append("--thread 在 cli 适配器下暂不支持：只保存了这一条")
        has_media = bool(doc.media())
        link_only = bool(_TCO_ONLY.fullmatch(text)) and not has_media     # 有媒体时，那个短链接指的是媒体
        is_article = wants_article or bool(raw.get("articleText") or raw.get("articleTitle"))     # 确定是长文
        points_to_article = any(is_article_url(u) for u in _list(raw.get("urls")))                # 可能是，也可能只是提到别人的长文
        unconfirmed = False
        if is_article or points_to_article or link_only:
            title, body, failure = self._article(tool, pid, raw)
            if body:
                media = doc.media()
                doc.source_type, doc.title = "x_article", title
                doc.blocks = _paragraphs(body) + media
                doc.completeness = "full"
                doc.flags.append("order_unverified")       # 工具给的是纯文字：图文的先后顺序不知道，媒体统一放在文字之后
                doc.extra = {**doc.extra, "command": f"{sub}+article"}
                return doc
            if failure:                                    # 被吞掉的工具错误要留下来：它和“这不是长文”是两回事
                doc.warnings.append(f"读长文正文时工具出错：{failure}")
            if link_only or is_article:
                doc.completeness = "partial"
                doc.flags.append("article_link_only")
                doc.warnings.append(("这是长文（Article）或纯链接帖，工具没有取到长文正文：只保存了短链接。" if link_only else
                                     "这是长文（Article），工具没有取到长文正文：只保存了帖子本身的文字。")
                                    + "要完整内容，请在浏览器里打开帖子另存为 .mhtml，再用 --html 交给本工具")
                return doc
            unconfirmed = bool(failure)
            doc.warnings.append("帖子里的链接指向一篇长文，没有读到它的正文：这条帖子是不是长文没有确认，按不完整（partial）保存"
                                if failure else "帖子里的链接指向一篇长文，没有取到它的正文：只保存了帖子本身")
        truncated = text.rstrip().endswith(("…", "..."))
        doc.completeness = "full" if ((text.strip() or has_media) and not truncated and not unconfirmed) else "partial"
        if truncated:
            doc.flags.append("text_may_be_truncated")
        if not text.strip() and not has_media:
            doc.warnings.append("工具没有返回正文")
        return doc

    def _article_alone(self, xurl: XUrl, tool: str, pid: str) -> tuple[Document | None, str]:
        """帖子本身没读到、长文读到了：只凭长文建一份文档。发布时间和媒体都没有，所以标 partial。
        返回（文档，读长文时的工具错误）；长文也没读到时文档是 None。"""
        title, body, failure = self._article(tool, pid, {})
        if not body:
            return None, failure
        doc = Document(doc_id=pid, source_type="x_article", url=xurl.canonical, adapter="cli", completeness="partial",
                       title=title, author_handle=xurl.user if xurl.user and xurl.user != "i" else None,
                       fetched_at=now_iso(), blocks=_paragraphs(body), extra={"backend": tool, "command": "article"})
        doc.flags.append("order_unverified")
        doc.warnings.append("工具没有返回帖子本身：发布时间和媒体缺失，只保存了长文的标题和正文")
        return doc, ""

    def _article(self, tool: str, pid: str, raw: Mapping) -> tuple[str | None, str | None, str]:
        """长文的（标题，正文，工具错误）。条目里已经带着就直接用，否则再调用一次；取不到时正文是 None。

        第三项只在工具出错（输出看不懂、退出码不对、别的错误）时有内容。工具明确说“没有这篇长文”
        或“看不了”不算出错，是空字符串：调用方据此区分“这不是长文”和“没读成”。限流、超时、未登录照常往外抛。"""
        title, body = raw.get("articleTitle"), raw.get("articleText")
        if not (isinstance(body, str) and body.strip()):
            try:
                got = self.call(tool, "article", post_id=pid)
            except (PostMissing, SearchUnsupported) as exc:
                log.debug("没有这篇长文：%s", exc)
                return None, None, ""
            except BackendError as exc:
                log.debug("读长文失败：%s", exc)
                return None, None, redact(str(exc))
            first = got[0] if got else {}
            title = first.get("title") or first.get("articleTitle")
            body = first.get("content") or first.get("articleText")
        if not (isinstance(body, str) and body.strip()):
            return None, None, ""
        return (str(title).strip() or None) if title else None, body, ""

    # ---- doctor ----
    def doctor(self) -> tuple[str, str]:
        """(状态, 说明)。最多执行 agent-reach doctor 和 twitter status 各一次；不读任何帖子，不取账号信息。"""
        try:
            order = self.order()
        except BackendNotInstalled:
            return "未安装", "没有找到 opencli 或 twitter（见 README“用本机已登录的会话检索”）"
        tool = order[0]
        reported = str((self.agent_reach or {}).get("status") or "")
        if reported and not re.fullmatch(r"[A-Za-z_-]{1,20}", reported):       # 只显示像状态词的值，别的一概不显示
            reported = "unknown"
        note = f"agent-reach 报告 {reported}" if reported else ""
        if tool == "twitter-cli":
            try:
                ok = self.call("twitter-cli", "status")[0]["authenticated"]
            except BackendNotLoggedIn:
                return "未登录", "twitter-cli：缺少登录信息，或会话已失效"
            except (BackendError, NetworkError, SearchUnsupported, PostMissing) as exc:
                return "不可用", f"twitter-cli：{exc}"
            return ("可用", "twitter-cli（已登录）；只读") if ok else ("未登录", "twitter-cli：twitter status 报告未登录")
        if reported:
            good = reported.lower() == "ok"
            return ("可用" if good else "不可用"), f"opencli（{note}）；只读"
        return "已安装", "opencli；登录状态要到第一次检索才知道"
