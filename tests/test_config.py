"""配置加载与 schema 校验的骨架测试。"""

from __future__ import annotations

import pytest

from mailwatch.config import ConfigError, load
from mailwatch.models import ConfigSnapshot


def _write_config(root, text: str) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "config.yaml").write_text(text, encoding="utf-8")
    (root / "config" / "rules.yaml").write_text(
        """
spam_keywords: []
important_patterns: []
whitelist_domains: []
blacklist_domains: []
promo_markers: []
confidence_threshold: 0.7
""",
        encoding="utf-8",
    )


BASE_CONFIG = """
accounts:
  - name: "163"
    host: "imap.163.com"
    port: 993
    username: "test@163.com"
    token_env: "MAIL_163_TOKEN"
sync:
  batch_size: 50
  retry_times: 3
classify:
  body_max_chars: 1500
  batch_size: 5
  timeout_seconds: 30
llm:
  base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1"
  model: "qwen-plus"
  api_key_env: "LLM_API_KEY"
report:
  output_dir: "reports"
  top_senders: 10
database:
  path: "data/mailwatch.db"
"""


def test_load_valid_config(tmp_path):
    _write_config(tmp_path, BASE_CONFIG)
    snapshot = load(tmp_path)
    assert isinstance(snapshot, ConfigSnapshot)
    assert snapshot.accounts[0].name == "163"
    assert snapshot.accounts[0].port == 993
    assert len(snapshot.rule_version) == 12


def test_missing_field_reports_field_name(tmp_path):
    # 删除账号的 token_env 字段，保留合法的 YAML 结构
    text = BASE_CONFIG.replace('    token_env: "MAIL_163_TOKEN"\n', '')
    _write_config(tmp_path, text)
    with pytest.raises(ConfigError, match=r"config\.yaml\.accounts\[0\]\.token_env"):
        load(tmp_path)


def test_invalid_threshold_reports_field_name(tmp_path):
    _write_config(tmp_path, BASE_CONFIG)
    (tmp_path / "config" / "rules.yaml").write_text(
        (tmp_path / "config" / "rules.yaml").read_text(encoding="utf-8").replace("0.7", "1.7"),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"rules\.yaml\.confidence_threshold"):
        load(tmp_path)


def test_duplicate_account_name_rejected(tmp_path):
    text = BASE_CONFIG.replace(
        'sync:',
        '  - name: "163"\n'
        '    host: "imap.163.com"\n'
        '    port: 993\n'
        '    username: "test2@163.com"\n'
        '    token_env: "MAIL_163_TOKEN"\n'
        'sync:',
    )
    _write_config(tmp_path, text)
    with pytest.raises(ConfigError, match="重复"):
        load(tmp_path)


def test_llm_provider_optional_and_validated(tmp_path):
    # 未写 provider 时默认通过（运行时回退 qwen）
    _write_config(tmp_path, BASE_CONFIG)
    assert load(tmp_path).config["llm"].get("provider") is None

    _write_config(
        tmp_path,
        BASE_CONFIG.replace('llm:\n', 'llm:\n  provider: "stub"\n'),
    )
    assert load(tmp_path).config["llm"]["provider"] == "stub"

    _write_config(
        tmp_path,
        BASE_CONFIG.replace('llm:\n', 'llm:\n  provider: "   "\n'),
    )
    with pytest.raises(ConfigError, match=r"config\.yaml\.llm\.provider"):
        load(tmp_path)
