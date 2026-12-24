"""本机会话后端（可选）：只读白名单、参数校验、解析、规范化、登录信息、选工具、间隔。全部用假的执行器，不启动任何真实工具。"""

import os

import pytest


def test_safety_net_blocks_real_tools_and_the_real_cookie_file():
    """本机真的装着这些工具，也真的有 cookie 文件：任何测试都不能碰到它们。"""
    from pm_information.x import cli_backend as cb
    assert "TWITTER_AUTH_TOKEN" not in os.environ and "TWITTER_CT0" not in os.environ
    assert os.environ.get("PM_INFO_NO_AGENT_REACH") == "1" and os.environ.get("PM_INFO_NO_DOTENV") == "1"
    with pytest.raises(AssertionError, match="真实"):
        cb.default_runner(["opencli", "twitter", "search", "x", "--limit", "1", "-f", "json"], {}, 1.0)
    with pytest.raises(AssertionError, match="真实"):
        cb.default_which("opencli")
    assert not cb.AGENT_REACH_CONFIG.exists() and ".agent-reach" not in str(cb.AGENT_REACH_CONFIG)


# ---------------------------------------------------------------- 脱敏

FAKE_AUTH = "a1b2c3d4e5" * 4                               # 假的登录信息：用乘法拼出来，文件里没有完整的值
FAKE_CT0 = "0f1e2d3c4b" * 16


@pytest.mark.parametrize("template", [
    "TWITTER_CT0={v}",
    "twitter_ct0: {v}",
    "ct0={v}",
    "Cookie: auth_token=abc123abc123abc1; ct0={v}",
    "csrf={v}",
    '"ct0": "{v}"',
])
def test_cookie_values_are_redacted_even_when_not_registered(template):
    from pm_information.log import redact
    out = redact(template.format(v=FAKE_CT0))
    assert FAKE_CT0 not in out and FAKE_CT0[:40] not in out and "***" in out


def test_twitter_cookie_variables_are_registered_at_startup(monkeypatch):
    from pm_information import config
    from pm_information.log import redact
    assert {"TWITTER_AUTH_TOKEN", "TWITTER_CT0"} <= set(config.SECRET_VARS)
    monkeypatch.setenv("TWITTER_CT0", "plain ct0 value/without shape 7Q")
    config.register_known_secrets()
    assert redact("x plain ct0 value/without shape 7Q y") == "x *** y"
