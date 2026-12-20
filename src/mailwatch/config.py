"""M12 配置与规则管理：加载三类配置、schema 校验、规则版本标识。

凭证只从 .env / 环境变量读取，不写入 config.yaml，也不出现在日志或报告中。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

from .models import Account, ConfigSnapshot


class ConfigError(ValueError):
    """配置缺项或取值非法；消息中带出具体字段名。"""


def project_root() -> Path:
    """返回项目根目录（src/mailwatch/config.py 的上两级）。"""
    return Path(__file__).resolve().parents[2]


def _require(mapping: dict[str, Any], key: str, path: str) -> Any:
    if key not in mapping or mapping[key] is None:
        raise ConfigError(f"缺少字段：{path}.{key}")
    return mapping[key]


def _require_str(mapping: dict[str, Any], key: str, path: str) -> str:
    value = _require(mapping, key, path)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"字段取值非法：{path}.{key} 必须是非空字符串")
    return value


def _require_int(mapping: dict[str, Any], key: str, path: str, minimum: int = 1) -> int:
    value = _require(mapping, key, path)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"字段取值非法：{path}.{key} 必须是 >= {minimum} 的整数")
    return value


def _require_number(mapping: dict[str, Any], key: str, path: str, low: float, high: float) -> float:
    value = _require(mapping, key, path)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ConfigError(f"字段取值非法：{path}.{key} 必须在 {low} 到 {high} 之间")
    return float(value)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"配置文件不存在：{path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置文件解析失败：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{path}")
    return data


def _validate_config(raw: dict[str, Any]) -> None:
    accounts = _require(raw, "accounts", "config.yaml")
    if not isinstance(accounts, list) or not accounts:
        raise ConfigError("字段取值非法：config.yaml.accounts 必须是非空列表")
    seen: set[str] = set()
    for index, item in enumerate(accounts):
        path = f"config.yaml.accounts[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"字段取值非法：{path} 必须是映射")
        name = _require_str(item, "name", path)
        if name in seen:
            raise ConfigError(f"字段取值非法：{path}.name 重复：{name}")
        seen.add(name)
        _require_str(item, "host", path)
        _require_int(item, "port", path, minimum=1)
        if item["port"] > 65535:
            raise ConfigError(f"字段取值非法：{path}.port 必须在 1 到 65535 之间")
        _require_str(item, "username", path)
        _require_str(item, "token_env", path)

    sync = _require(raw, "sync", "config.yaml")
    if not isinstance(sync, dict):
        raise ConfigError("字段取值非法：config.yaml.sync 必须是映射")
    _require_int(sync, "batch_size", "config.yaml.sync")
    _require_int(sync, "retry_times", "config.yaml.sync")

    classify = _require(raw, "classify", "config.yaml")
    if not isinstance(classify, dict):
        raise ConfigError("字段取值非法：config.yaml.classify 必须是映射")
    _require_int(classify, "body_max_chars", "config.yaml.classify")
    _require_int(classify, "batch_size", "config.yaml.classify")
    _require_int(classify, "timeout_seconds", "config.yaml.classify")

    llm = _require(raw, "llm", "config.yaml")
    if not isinstance(llm, dict):
        raise ConfigError("字段取值非法：config.yaml.llm 必须是映射")
    _require_str(llm, "base_url", "config.yaml.llm")
    _require_str(llm, "model", "config.yaml.llm")
    _require_str(llm, "api_key_env", "config.yaml.llm")
    if "provider" in llm and llm["provider"] is not None:
        if not isinstance(llm["provider"], str) or not llm["provider"].strip():
            raise ConfigError("字段取值非法：config.yaml.llm.provider 必须是非空字符串")
    if "enable_thinking" in llm and llm["enable_thinking"] is not None:
        if not isinstance(llm["enable_thinking"], bool):
            raise ConfigError("字段取值非法：config.yaml.llm.enable_thinking 必须是布尔值")

    agents = raw.get("agents")
    if agents is not None:
        if not isinstance(agents, dict):
            raise ConfigError("字段取值非法：config.yaml.agents 必须是映射")
        if "enabled" in agents and not isinstance(agents["enabled"], bool):
            raise ConfigError("字段取值非法：config.yaml.agents.enabled 必须是布尔值")
        if "max_attempts" in agents:
            value = _require_int(agents, "max_attempts", "config.yaml.agents")
            if value > 5:
                raise ConfigError("字段取值非法：config.yaml.agents.max_attempts 必须在 1 到 5 之间")
        if "timeout_seconds" in agents:
            value = _require_int(agents, "timeout_seconds", "config.yaml.agents")
            if value > 300:
                raise ConfigError("字段取值非法：config.yaml.agents.timeout_seconds 必须在 1 到 300 之间")

    report = _require(raw, "report", "config.yaml")
    if not isinstance(report, dict):
        raise ConfigError("字段取值非法：config.yaml.report 必须是映射")
    _require_str(report, "output_dir", "config.yaml.report")
    _require_int(report, "top_senders", "config.yaml.report")

    database = _require(raw, "database", "config.yaml")
    if not isinstance(database, dict):
        raise ConfigError("字段取值非法：config.yaml.database 必须是映射")
    _require_str(database, "path", "config.yaml.database")


def _validate_rules(raw: dict[str, Any]) -> None:
    for key in (
        "spam_keywords",
        "important_patterns",
        "whitelist_domains",
        "blacklist_domains",
        "promo_markers",
    ):
        value = _require(raw, key, "rules.yaml")
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ConfigError(f"字段取值非法：rules.yaml.{key} 必须是字符串列表")
    _require_number(raw, "confidence_threshold", "rules.yaml", 0.0, 1.0)
    if "dangerous_attachment_extensions" in raw:
        extensions = raw["dangerous_attachment_extensions"]
        if not isinstance(extensions, list) or not all(isinstance(x, str) for x in extensions):
            raise ConfigError(
                "字段取值非法：rules.yaml.dangerous_attachment_extensions 必须是字符串列表"
            )


def load(
    base_dir: str | Path | None = None,
    *,
    require_tokens: bool = False,
) -> ConfigSnapshot:
    """加载并校验配置，返回本次运行的配置快照。

    require_tokens=True 时，账号授权码与 LLM Key 缺失会报错并指出字段名；
    默认 False，便于 doctor 子命令在不具备凭证时也能检查配置结构。
    """
    root = Path(base_dir).resolve() if base_dir is not None else project_root()
    raw_config = _load_yaml(root / "config" / "config.yaml")
    raw_rules = _load_yaml(root / "config" / "rules.yaml")
    _validate_config(raw_config)
    _validate_rules(raw_rules)

    env_values = dotenv_values(root / ".env") if (root / ".env").is_file() else {}

    def secret(name: str) -> str:
        return os.environ.get(name) or str(env_values.get(name) or "")

    accounts: list[Account] = []
    for index, item in enumerate(raw_config["accounts"]):
        token = secret(item["token_env"])
        if require_tokens and not token:
            raise ConfigError(f"缺少字段：环境变量 {item['token_env']}（账号 {item['name']} 的授权码）")
        accounts.append(
            Account(
                name=item["name"],
                host=item["host"],
                port=item["port"],
                username=item["username"],
                folder=item.get("folder", "INBOX"),
                token=token,
            )
        )

    llm_key_env = raw_config["llm"]["api_key_env"]
    llm_key = secret(llm_key_env)
    if require_tokens and not llm_key:
        raise ConfigError(f"缺少字段：环境变量 {llm_key_env}（LLM API Key）")

    rule_version = hashlib.sha256(
        yaml.safe_dump(raw_rules, sort_keys=True, allow_unicode=True).encode("utf-8")
    ).hexdigest()[:12]

    return ConfigSnapshot(
        config=raw_config,
        rules=raw_rules,
        rule_version=rule_version,
        accounts=tuple(accounts),
        base_dir=str(root),
        secrets={"llm_api_key": llm_key, **{a.name: a.token for a in accounts}},
    )
