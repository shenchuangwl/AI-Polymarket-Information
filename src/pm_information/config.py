"""配置：包内默认值（importlib.resources）+ 用户 TOML 覆盖 + .env / 环境变量里的密钥。"""

from __future__ import annotations

import os
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any, Mapping, MutableMapping

from .log import register_secret

SECRET_VARS = ("X_BEARER_TOKEN", "NOTION_TOKEN", "GITHUB_TOKEN", "TWITTER_AUTH_TOKEN", "TWITTER_CT0")


class ConfigError(Exception):
    pass


def resource_text(name: str) -> str:
    return resources.files("pm_information").joinpath("defaults", name).read_text(encoding="utf-8")


def _merge(base: dict, extra: Mapping) -> dict:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_toml_resource(name: str) -> dict:
    return tomllib.loads(resource_text(name))


def load_config(path: str | os.PathLike | None = None) -> dict:
    cfg = load_toml_resource("config.toml")
    if path:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"找不到配置文件：{p}")
        try:
            cfg = _merge(cfg, tomllib.loads(p.read_text(encoding="utf-8")))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"配置文件不是合法的 TOML：{exc}") from exc
    return cfg


def load_named(cfg: Mapping, key: str, default_resource: str) -> dict:
    """routes / requirements 这类规则文件：配置里给了路径就用它，否则用包内默认值。"""
    path = (cfg.get("files") or {}).get(key)
    if path:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"找不到 {key} 文件：{p}")
        return tomllib.loads(p.read_text(encoding="utf-8"))
    return load_toml_resource(default_resource)


def load_env_file(path: str | os.PathLike = ".env", environ: MutableMapping[str, str] | None = None) -> list[str]:
    """只支持 KEY=VALUE；已有的环境变量优先。返回本次从文件里设置的变量名（不含值）。"""
    env = os.environ if environ is None else environ
    p = Path(path)
    loaded: list[str] = []
    if not p.is_file():
        return loaded
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value and not env.get(key):
            env[key] = value
            loaded.append(key)
    return loaded


def secret(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    value = (os.environ if environ is None else environ).get(name) or None
    register_secret(value)
    return value


def register_known_secrets(environ: Mapping[str, str] | None = None) -> None:
    """启动时把已知的密钥变量都登记给脱敏函数，不等到第一次使用。"""
    env = os.environ if environ is None else environ
    for name in SECRET_VARS:
        register_secret(env.get(name) or None)


def out_dir(cfg: Mapping, override: str | None = None) -> Path:
    return Path(override or (cfg.get("general") or {}).get("out_dir") or "out")


def get(cfg: Mapping, dotted: str, default: Any = None) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return default
        cur = cur[part]
    return cur
