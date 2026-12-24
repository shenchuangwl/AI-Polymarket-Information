"""配置：包内默认值（importlib.resources）+ 用户 TOML 覆盖 + .env / 环境变量里的密钥。"""

from __future__ import annotations

import copy
import os
import re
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


# ---- 使用者写的配置和规则文件：类型和正则在读入时就检查，写错了报参数错误（退出码 2），不等到用的时候才崩 ----

REGEX_KEYS = {"pattern", "noise_pattern", "evidence_terms", "benign_hook_patterns", "dangerous_hook_patterns",
              "inline_hook_patterns", "sensitive_path_patterns", "exfil_patterns"}
REGEX_TABLES = {"term_variants"}                           # 这些表里的每个值都是正则
# 键由使用者自己起名的表：默认值里没有的键，按同一张表里其他键的类型检查。别的表里多出来的键不管
OPEN_TABLES = {"timeframes", "files", "x.keywords", "x.term_variants", "x.cli.remote_queries", "github.replacements",
               "github.queries.tf_terms", "github.malware.popular_packages"}
_KINDS = ((bool, "布尔值（true / false）"), ((int, float), "数字"), (str, "字符串"), (list, "列表"), (Mapping, "表"))


def _kind(value: Any) -> str:
    return next((name for types, name in _KINDS if isinstance(value, types)), type(value).__name__)


def _same_kind(sample: Any, value: Any) -> bool:
    if isinstance(sample, bool) or isinstance(value, bool):
        return isinstance(sample, bool) and isinstance(value, bool)
    return any(isinstance(sample, t) and isinstance(value, t) for t in ((int, float), str, list, Mapping))


def check_types(sample: Any, value: Any, path: str, where: str) -> None:
    """拿默认值当样子，检查使用者写的值是不是同一种类型。默认值里没有的键只在 OPEN_TABLES 里的表中检查。"""
    if not _same_kind(sample, value):
        raise ConfigError(f"{where}的 {path} 应该是{_kind(sample)}，实际是{_kind(value)}")
    if isinstance(sample, Mapping):
        sibling = next(iter(sample.values()), None) if path in OPEN_TABLES else None
        for key, item in value.items():
            if key in sample:
                check_types(sample[key], item, f"{path}.{key}" if path else str(key), where)
            elif sibling is not None:
                check_types(sibling, item, f"{path}.{key}" if path else str(key), where)
    elif isinstance(sample, list) and sample:
        for item in value:
            check_types(sample[0], item, path, where)


def check_patterns(data: Any, path: str, where: str, is_regex: bool = False) -> None:
    """把会被当成正则用的字符串都编译一遍，写错的指出位置。"""
    if isinstance(data, Mapping):
        for key, item in data.items():
            check_patterns(item, f"{path}.{key}" if path else str(key), where,
                           key in REGEX_KEYS or path.rsplit(".", 1)[-1] in REGEX_TABLES)
    elif isinstance(data, list):
        for item in data:
            check_patterns(item, path, where, is_regex)
    elif is_regex and isinstance(data, str):
        try:
            re.compile(data)
        except re.error as exc:
            raise ConfigError(f"{where}的 {path} 里有写错的正则：{exc}") from exc


def _config_shape() -> dict:
    """默认配置，外加几处默认值是空的、看不出类型的地方的样子。"""
    shape = copy.deepcopy(load_toml_resource("config.toml"))
    shape["files"] = {"routes": "", "requirements": ""}
    shape["x"]["cli"]["remote_queries"] = {"5m": [""]}
    shape["x"]["collect"].update(queries=[""], accounts=[""], noise_handles=[""])
    return shape


def _parse_toml(p: Path, what: str) -> dict:
    try:
        return tomllib.loads(p.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{what} {p} 不是合法的 TOML：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{what} {p} 不是 UTF-8 编码") from exc


def load_config(path: str | os.PathLike | None = None) -> dict:
    cfg = load_toml_resource("config.toml")
    if path:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"找不到配置文件：{p}")
        user = _parse_toml(p, "配置文件")
        check_types(_config_shape(), user, "", f"配置文件 {p.name} ")
        check_patterns(user, "", f"配置文件 {p.name} ")
        cfg = _merge(cfg, user)
    return cfg


def load_named(cfg: Mapping, key: str, default_resource: str) -> dict:
    """routes / requirements 这类规则文件：配置里给了路径就用它，否则用包内默认值。"""
    path = (cfg.get("files") or {}).get(key)
    if path:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"找不到 {key} 文件：{p}")
        rules = _parse_toml(p, "规则文件")
        check_types(load_toml_resource(default_resource), rules, "", f"规则文件 {p.name} ")
        check_patterns(rules, "", f"规则文件 {p.name} ")
        return rules
    return load_toml_resource(default_resource)


_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def load_env_file(path: str | os.PathLike = ".env", environ: MutableMapping[str, str] | None = None) -> list[str]:
    """每行 KEY=VALUE，前面可以有 export；已有的环境变量优先。返回本次从文件里设置的变量名（不含值）。

    开头的 UTF-8 BOM 忽略。值可以带引号；不带引号时，“空格加 #”后面的是注释（引号里的 # 不动）。"""
    env = os.environ if environ is None else environ
    p = Path(path)
    loaded: list[str] = []
    if not p.is_file():
        return loaded
    try:
        text = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{p.name} 不是 UTF-8 编码") from exc
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = re.sub(r"^export\s+", "", key.strip()), value.strip()
        if value[:1] in ("\"", "'") and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]       # 引号里的内容原样保留；引号后面的（注释）不要
        else:
            value = re.split(r"\s+#", " " + value, maxsplit=1)[0].strip()
        if _ENV_KEY.fullmatch(key) and value and not env.get(key):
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
