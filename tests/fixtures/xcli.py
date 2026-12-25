"""本机会话后端的测试样例：照第三方工具输出的结构用代码现造，文字、账号、编号全是编的。

另有一个假的执行器 FakeTools：按（工具，子命令）返回准备好的输出，并记下每次调用的命令行和环境。
"""

from __future__ import annotations

import json
import re
import subprocess
import textwrap
from typing import Any, Callable

from pm_information.x.cli_backend import Completed

UPGRADE_NOTICE = "Update available: v1.0.0 -> v2.0.0\nRun: npm install -g some-cli\n"      # opencli 的标准错误里常有的提示
TW_WARNING = "WARNING client: Failed to init transaction helper\n"                          # twitter-cli 的标准错误
CREATED = "Tue Dec 22 10:28:02 +0000 2026"
CREATED_ISO = "2026-12-22T10:28:02+00:00"
VIDEO = "https://video.twimg.com/amplify_video/1900000000000000777/vid/avc1/720x1280/sampleclip.mp4?tag=29"
POSTER = "https://pbs.twimg.com/amplify_video_thumb/1900000000000000777/img/sampleposter.jpg"
IMAGE = "https://pbs.twimg.com/media/SampleImageAAA01.jpg"
GIF = "https://video.twimg.com/tweet_video/SampleGifAAAA001.mp4"


def _seq(value: Any) -> Any:
    return value if isinstance(value, str) else list(value)      # 字符串原样保留：有的版本把列表写成字符串


def oc_post(pid: str, text: str = "Polymarket BTC 5min round notes", *, author: str = "sample_user",
            created: str = CREATED, likes: int = 12, views: str | None = "3456", media_urls=(), media_posters=(),
            quoted: dict | None = None, card: dict | None = None, **extra: Any) -> dict:
    """opencli 的 search / tweets / thread 条目。"""
    item = {"id": pid, "author": author, "bio": "an invented bio that must never be stored", "text": text,
            "created_at": created, "likes": likes, "url": f"https://x.com/i/status/{pid}",
            "has_media": bool(media_urls), "media_urls": _seq(media_urls), "media_posters": _seq(media_posters),
            "card": card, "quoted_tweet": quoted}
    if views is not None:
        item["views"] = views
    item.update(extra)
    return item


def oc_quote(pid: str, text: str = "quoted words", *, author: str = "quoted_user", name: str = "Quoted Person",
             media_urls=(), media_posters=()) -> dict:
    return {"id": pid, "author": author, "name": name, "text": text, "created_at": CREATED,
            "url": f"https://x.com/{author}/status/{pid}", "has_media": bool(media_urls),
            "media_urls": list(media_urls), "media_posters": list(media_posters)}


def oc_article(pid: str, *, author: str = "sample_user", title: str = "An invented long read",
               content: str = "First paragraph of the long read.\n\nSecond paragraph with 0.99 in it.") -> dict:
    return {"author": author, "content": content, "title": title, "url": f"https://x.com/{author}/status/{pid}"}


def tw_post(pid: str, text: str = "Polymarket BTC 5min round notes", *, screen: str = "sample_user",
            name: str = "Sample Author", likes: int = 12, retweets: int = 3, replies: int = 2, quotes: int = 1,
            views: int = 3456, bookmarks: int = 4, urls=(), media=(), is_retweet: bool = False,
            created_iso: str | None = CREATED_ISO, **extra: Any) -> dict:
    """twitter-cli 的 search / user-posts / tweet 条目。"""
    item = {"id": pid, "text": text,
            "author": {"id": "700000000000000001", "name": name, "screenName": screen,
                       "profileImageUrl": "https://pbs.twimg.com/profile_images/1000/sample_normal.jpg",
                       "verified": True},
            "metrics": {"likes": likes, "retweets": retweets, "replies": replies, "quotes": quotes, "views": views,
                        "bookmarks": bookmarks},
            "createdAt": CREATED, "createdAtLocal": "2026-12-22 18:28", "media": list(media), "urls": list(urls),
            "isRetweet": is_retweet, "retweetedBy": "someone_else" if is_retweet else None, "lang": "en",
            "score": None}
    if created_iso is not None:
        item["createdAtISO"] = created_iso
    item.update(extra)
    return item


def out(items: Any, stderr: str = UPGRADE_NOTICE, code: int = 0) -> Completed:
    """opencli 的输出：标准输出是 JSON 列表。"""
    return Completed(code, json.dumps(items, ensure_ascii=False, indent=2), stderr)


# ---- opencli 出错时的输出：照 OpenCLI 1.8.6 的源码（errors、commanderAdapter、twitter 各适配器）现造 ----
# 标准输出是空的；标准错误里是一段 YAML；退出码按错误类型定；出错时不带升级提示

OC_EXIT = {"ARGUMENT": 2, "EMPTY_RESULT": 66, "BROWSER_CONNECT": 69, "ADAPTER_LOAD": 69, "TIMEOUT": 75, "SESSION_BUSY": 75,
           "AUTH_REQUIRED": 77, "LOGIN_WALL": 77, "CONFIG": 78}                             # 其余（COMMAND_EXEC、UNKNOWN……）是 1
OC_HTTP = {429: "rate-limited by Twitter (session quota); retry after cooldown (typically 15-30 min)",
           401: "auth failed (cookie expired or invalidated); re-login required",
           403: "forbidden (cookie lacks scope, or resource is private)",
           404: "resource not found (deleted, suspended, or private)", 503: "Twitter server error; retry later"}


def _yaml(text: str) -> str:
    """js-yaml 的 dump（lineWidth 120）在缩进 4 格的地方怎样写一个字符串：超过 116 个字符的按词折行（>-），本来就有换行的
    原样分行（|-），其余写在一行里，开头或中间有特殊写法的（@、冒号加空格……）加单引号。"""
    if len(text) > 116 and "\n" not in text:
        return ">-\n" + textwrap.indent(textwrap.fill(text, 116, break_long_words=False, break_on_hyphens=False), "    ")
    if "\n" in text:
        return "|-\n" + textwrap.indent(text, "    ")
    special = re.match(r"[-?:,\[\]{}#&*!|=>'\"%@`\s]", text) or re.search(r": | #|:$", text)
    return "'" + text.replace("'", "''") + "'" if special else text


def oc_err(code: str, message: str, help: str = "", exit_code: int | None = None) -> Completed:
    status = OC_EXIT.get(code, 1) if exit_code is None else exit_code
    text = f"ok: false\nerror:\n  code: {code}\n  message: {_yaml(message)}\n"
    text += f"  help: {_yaml(help)}\n" if help else ""
    text += f"  exitCode: {status}\n"
    if code in ("SELECTOR", "EMPTY_RESULT", "ADAPTER_LOAD", "UNKNOWN"):
        text += ("# AutoFix: re-run with --trace=retain-on-failure for trace artifact\n"
                 "# opencli twitter search --trace retain-on-failure\n")
    return Completed(status, "", text)


def oc_http(status: int, operation: str = "SearchTimeline") -> Completed:
    """接口返回错误状态码时 opencli 的输出（各适配器共用的一句话）。"""
    reason = OC_HTTP.get(status, "possibly queryId expired, schema change, or transient")
    return oc_err("COMMAND_EXEC", f"HTTP {status}: {operation} fetch failed — {reason}")


def oc_not_logged_in() -> Completed:
    return oc_err("AUTH_REQUIRED", "Not logged into x.com (no ct0 cookie)",
                  "Please open Chrome or Chromium and log in to https://x.com")


def oc_no_extension() -> Completed:
    return oc_err("BROWSER_CONNECT", "Browser Bridge extension not connected",
                  "Make sure Chrome/Chromium is open and the OpenCLI extension is enabled.\nIf not installed:\n"
                  "  1. Download: https://github.com/jackwener/opencli/releases\n"
                  "  2. Open chrome://extensions → Developer Mode → Load unpacked")


def oc_no_tweets(user: str = "sample_user") -> Completed:
    return oc_err("EMPTY_RESULT", f"@{user} has no recent tweets returned no data", "Account may be private or suspended")


def tw_ok(data: Any, stderr: str = TW_WARNING) -> Completed:
    return Completed(0, json.dumps({"ok": True, "schema_version": "1", "data": data}, ensure_ascii=False, indent=2),
                     stderr)


def tw_err(code: str = "not_found", message: str = "Twitter API error (HTTP 404): Twitter API error 404: ",
           stderr: str = TW_WARNING) -> Completed:
    return Completed(1, json.dumps({"ok": False, "schema_version": "1", "error": {"code": code, "message": message}},
                                   indent=2), stderr)


def agent_reach(active: str | None = "OpenCLI", status: str = "ok", **extra: Any) -> Completed:
    """agent-reach doctor --json：只有 twitter.status 和 twitter.active_backend 会被读取。"""
    return Completed(0, json.dumps({"twitter": {"status": status, "active_backend": active,
                                                "message": "logged in as my_private_handle", **extra},
                                    "other_channel": {"status": "ok", "account": "my_private_handle"}}), "")


def tw_status(authenticated: bool = True) -> Completed:
    return tw_ok({"authenticated": authenticated,
                  "user": {"id": "700000000000000009", "screenName": "my_private_handle", "name": "My Private Name"}})


class FakeTools:
    """假的执行器。用法：tools.on("opencli", "search", 输出1, 输出2…)；同一个键的输出按顺序用，最后一个重复用。

    输出可以是 Completed、要抛出的异常，或者 (argv, env) -> Completed 的函数。没有准备输出的调用直接判为测试失败。
    """

    def __init__(self, installed=("opencli", "twitter", "agent-reach"), prefix: str = "/opt/private-home-dir/bin/"):
        self.installed = set(installed)
        self.prefix = prefix
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.timeouts: list[float] = []
        self.looked_up: list[str] = []
        self._replies: dict[tuple[str, str], list] = {}

    def on(self, tool: str, sub: str, *replies: Any) -> "FakeTools":
        self._replies[(tool, sub)] = list(replies)
        return self

    def which(self, name: str) -> str | None:
        self.looked_up.append(name)
        return self.prefix + name if name in self.installed else None

    @staticmethod
    def key(argv: list[str]) -> tuple[str, str]:
        exe = argv[0].rsplit("/", 1)[-1]
        return (exe, argv[2] if exe == "opencli" else argv[1])

    def subs(self) -> list[tuple[str, str]]:
        return [self.key(a) for a in self.calls]

    def __call__(self, argv: list[str], env: dict[str, str], timeout: float) -> Completed:
        self.calls.append(list(argv))
        self.envs.append(dict(env))
        self.timeouts.append(timeout)
        key = self.key(argv)
        queue = self._replies.get(key)
        assert queue, f"测试没有为 {key} 准备输出"
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, Completed):
            return reply
        produced: Callable = reply
        return produced(argv, env)


def timeout_error() -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(cmd="tool", timeout=120)


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def stamp(when) -> str:
    """datetime → 工具用的时间写法（Tue Dec 22 10:28:02 +0000 2026）。不依赖系统语言设置。"""
    return f"{_DAYS[when.weekday()]} {_MONTHS[when.month - 1]} {when.day:02d} {when:%H:%M:%S} +0000 {when.year}"


def hours_ago(hours: float) -> str:
    from datetime import datetime, timedelta, timezone
    return stamp(datetime.now(timezone.utc) - timedelta(hours=hours))
