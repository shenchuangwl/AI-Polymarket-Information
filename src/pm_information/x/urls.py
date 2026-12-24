"""X 帖子地址规范化：x.com / twitter.com、带参数的地址统一成 https://x.com/<用户>/status/<编号>。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.x.com", "mobile.twitter.com",
         "m.twitter.com"}
# 长文的地址是 /<用户>/article/<编号>，编号与帖子编号相同
_POST = re.compile(r"^/(?P<user>[A-Za-z0-9_]{1,15})/(?:status(?:es)?|article)/(?P<id>\d{5,25})(?:/.*)?$")
_ANON = re.compile(r"^/i/(?:web/)?status/(?P<id>\d{5,25})(?:/.*)?$")
_ARTICLE = re.compile(r"^/[A-Za-z0-9_]{1,15}/article/\d{5,25}(?:/.*)?$")


@dataclass(frozen=True)
class XUrl:
    kind: str                 # post | not_a_post | invalid
    original: str
    canonical: str | None = None
    user: str | None = None
    post_id: str | None = None
    reason: str = ""


def parse_x_url(url: str) -> XUrl:
    raw = (url or "").strip()
    if not raw:
        return XUrl("invalid", raw, reason="空地址")
    candidate = raw if re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I) else "https://" + raw
    parts = urlsplit(candidate)
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or host not in HOSTS:
        return XUrl("invalid", raw, reason="不是 x.com 或 twitter.com 的地址")
    path = parts.path.rstrip("/") or "/"
    m = _ANON.match(path)
    if m:
        pid = m.group("id")
        return XUrl("post", raw, f"https://x.com/i/status/{pid}", "i", pid)
    m = _POST.match(path)
    if m and m.group("user").lower() != "i":
        pid, user = m.group("id"), m.group("user")
        return XUrl("post", raw, f"https://x.com/{user}/status/{pid}", user, pid)
    return XUrl("not_a_post", raw, reason="这个地址不是单条帖子（例如话题、搜索或个人主页）")


def is_article_url(url: object) -> bool:
    """是不是 X 自己的长文地址：主机是 x.com / twitter.com，路径是 /<用户或 i>/article/<编号>。
    别的网站路径里碰巧有 /article/ 的、地址参数里带着这几个字的都不算。"""
    if not isinstance(url, str) or not url.strip():
        return False
    raw = url.strip()
    try:
        parts = urlsplit(raw if re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I) else "https://" + raw)
    except ValueError:
        return False
    return (parts.scheme.lower() in ("http", "https") and (parts.hostname or "").lower() in HOSTS
            and bool(_ARTICLE.match(parts.path.rstrip("/") or "/")))


def post_url(user: str | None, post_id: str) -> str:
    return f"https://x.com/{user or 'i'}/status/{post_id}"
