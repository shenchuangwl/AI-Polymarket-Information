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
def _no_real_secrets(monkeypatch, tmp_path_factory):
    """每个测试都生效的保险：不用真实令牌，不读真实的 .env 和登录信息文件，不启动本机真的装着的第三方工具。"""
    for name in ("X_BEARER_TOKEN", "NOTION_TOKEN", "NOTION_PARENT_ID", "GITHUB_TOKEN", "GH_TOKEN",
                 "TWITTER_AUTH_TOKEN", "TWITTER_CT0"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PM_INFO_NO_DOTENV", "1")
    monkeypatch.setenv("PM_INFO_NO_AGENT_REACH", "1")
    from pm_information.x import cli_backend

    def no_real_process(argv, env, timeout):
        raise AssertionError(f"测试里不能启动真实的工具：{argv[:1]}。请注入假的执行器")

    def no_real_lookup(name):
        raise AssertionError(f"测试里不能查找真实的工具：{name}。请注入假的 which")
    monkeypatch.setattr(cli_backend, "default_runner", no_real_process)
    monkeypatch.setattr(cli_backend, "default_which", no_real_lookup)
    monkeypatch.setattr(cli_backend, "AGENT_REACH_CONFIG",
                        tmp_path_factory.getbasetemp() / "no-such-dir" / "agent_reach_config.yaml")
