"""离线测试的公共工具：所有网络请求都走 httpx.MockTransport。"""

from __future__ import annotations

import httpx
import pytest

from pm_information.http import Http


class FakeClock:
    """不真的等待：sleep 只推进虚拟时间，并记下每次等了多久。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_http(clock):
    def factory(handler, **kw) -> Http:
        kw.setdefault("sleep", clock.sleep)
        kw.setdefault("clock", clock.clock)
        return Http(transport=httpx.MockTransport(handler), **kw)
    return factory


@pytest.fixture(autouse=True)
def _no_real_secrets(monkeypatch):
    for name in ("X_BEARER_TOKEN", "NOTION_TOKEN", "NOTION_PARENT_ID", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
