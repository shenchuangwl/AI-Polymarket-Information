"""HTTP 客户端：按主机限速、按服务端提示退避重试、错误信息脱敏。

- 429、5xx（含 529）按 Retry-After 或指数退避重试；403、404 等不重试，直接交给调用方判断。
- 连接失败、超时重试用尽后抛 NetworkError，命令行把它映射为退出码 3（接口不可用）。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from . import __version__
from .log import get_logger, redact

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 529})
log = get_logger()


class NetworkError(Exception):
    """连不上或一直超时。"""


class Http:
    def __init__(self, *, transport: httpx.BaseTransport | None = None, timeout: float = 20.0,
                 user_agent: str | None = None, max_retries: int = 4, max_wait: float = 60.0,
                 min_interval: dict[str, float] | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self._client = httpx.Client(transport=transport, timeout=timeout, follow_redirects=True,
                                    headers={"User-Agent": user_agent or f"pm-information/{__version__}"})
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.min_interval = dict(min_interval or {})
        self._sleep, self._clock = sleep, clock
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self.requests_made = 0

    def close(self) -> None:
        self._client.close()

    def _throttle(self, host: str) -> None:
        gap = self.min_interval.get(host, self.min_interval.get("*", 0.0))
        if gap <= 0:
            return
        with self._lock:                                  # 多个线程同时来：每人领一个时间槽，相邻两个至少隔 gap
            now = self._clock()
            last = self._last.get(host)
            slot = now if last is None else max(now, last + gap)
            self._last[host] = slot
        if slot > now:
            self._sleep(slot - now)

    def _wait_for(self, resp: httpx.Response | None, attempt: int) -> float:
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra:
                try:
                    return min(max(float(ra), 0.0), self.max_wait)
                except ValueError:
                    pass
            reset = resp.headers.get("X-RateLimit-Reset")
            if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0" and reset:
                try:
                    return min(max(float(reset) - time.time() + 1, 1.0), self.max_wait)
                except ValueError:
                    pass
        return min(2.0 ** attempt, self.max_wait)

    def request(self, method: str, url: str, *, params: Any = None, headers: dict | None = None,
                json: Any = None, retry_statuses: frozenset[int] | set[int] = RETRY_STATUSES,
                retry_network: bool = True) -> httpx.Response:
        host = urlsplit(url).netloc
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._throttle(host)
            try:
                self.requests_made += 1
                resp = self._client.request(method, url, params=params, headers=headers, json=json)
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                log.debug("网络错误 %s %s: %s", method, redact(url), redact(exc))
                if not retry_network:                     # 写入类请求：是否已生效要由调用方先查清楚
                    break
                if attempt < self.max_retries:
                    self._sleep(self._wait_for(None, attempt))
                continue
            if resp.status_code in retry_statuses and attempt < self.max_retries:
                wait = self._wait_for(resp, attempt)
                log.debug("HTTP %s %s，%.1f 秒后重试", resp.status_code, redact(url), wait)
                self._sleep(wait)
                continue
            return resp
        raise NetworkError(redact(f"{method} {url} 无法连接：{last_exc!r}"))

    def get(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("POST", url, **kw)
