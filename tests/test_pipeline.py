"""M6 收口测试：分类器注册、失败注入、锁与重跑恢复。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mailwatch import classifier, cli, store
from mailwatch.config import ConfigSnapshot
from mailwatch.models import (
    Account,
    FetchResult,
    Mail,
    RawMessage,
    Verdict,
    Watermark,
)
from tests.fixtures import make_mail

DATE = "2026-12-15"
ACC_163 = Account(name="163", host="imap.163.com", port=993, username="me@163.com")
ACC_QQ = Account(name="qq", host="imap.qq.com", port=993, username="me@qq.com")

RULES = {
    "spam_keywords": ["代开发票"],
    "important_patterns": ["账单"],
    "whitelist_domains": ["example-bank.com"],
    "blacklist_domains": ["spam-sender.example"],
    "promo_markers": ["退订"],
    "confidence_threshold": 0.7,
}


def _snapshot(provider: str = "qwen", accounts=(ACC_163,), llm_key: str = "sk-secret-llm") -> ConfigSnapshot:
    config = {
        "accounts": [
            {
                "name": a.name,
                "host": a.host,
                "port": a.port,
                "username": a.username,
                "token_env": f"MAIL_{a.name.upper()}_TOKEN",
            }
            for a in accounts
        ],
        "sync": {"batch_size": 50, "retry_times": 0, "backoff_base": 0},
        "classify": {"body_max_chars": 1500, "batch_size": 5, "timeout_seconds": 5},
        "llm": {
            "provider": provider,
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen-plus",
            "api_key_env": "LLM_API_KEY",
        },
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    return ConfigSnapshot(
        config=config,
        rules=RULES,
        rule_version="m6test",
        accounts=tuple(accounts),
        base_dir=".",
        secrets={"llm_api_key": llm_key, **{a.name: "token" for a in accounts}},
    )


def _raw(account: str, uid: int, *, subject="随便聊聊", sender="a@example.com", message_id=None) -> RawMessage:
    raw = make_mail(
        subject=subject,
        sender=sender,
        message_id=message_id or f"<m{uid}@example.com>",
        date=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
    )
    return RawMessage(account=account, uid=uid, raw=raw)


class StubClassifier:
    """自定义 provider 桩件：全部判为 important，不调用网络。"""

    def __init__(self) -> None:
        self.calls = 0
        self.tokens = 0

    def classify(self, mails: list[Mail]) -> list[Verdict]:
        self.calls += 1
        return [
            Verdict(label="important", confidence=0.99, source="llm", reason="桩件判定", mail=mail)
            for mail in mails
        ]


def test_register_custom_classifier_used_by_pipeline(tmp_path, monkeypatch):
    stub = StubClassifier()
    monkeypatch.setitem(classifier._REGISTRY, "stub", lambda snapshot: stub)

    def fake_fetch(account, watermark, *, retry_times, backoff_base):
        return FetchResult(
            account=account.name,
            messages=(_raw(account.name, 1),),
            watermark=Watermark(account=account.name, uid=1),
            failures=(),
        )

    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    code, rendered = cli.run_pipeline(tmp_path, _snapshot(provider="stub"), DATE)

    assert code == 0
    assert stub.calls == 1
    assert "总量 1：重要 1 / 通知 0 / 推广 0 / 垃圾 0；待复核 0" in rendered.summary
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        row = conn.execute("SELECT label, source, needs_review FROM emails").fetchone()
        assert row["label"] == "important"
        assert row["source"] == "llm"
        assert row["needs_review"] == 0
    finally:
        conn.close()


def test_unknown_provider_rejected(tmp_path):
    with pytest.raises(ValueError, match="未知的分类器 provider"):
        classifier.create_classifier(_snapshot(provider="not-exist"))
    assert "qwen" in classifier.available_classifiers()
    assert "openai" in classifier.available_classifiers()


def test_llm_failure_marks_review_not_wrong_label(tmp_path, monkeypatch):
    def broken_transport(url, payload, api_key, timeout):
        raise RuntimeError("模拟网络中断")

    monkeypatch.setattr(classifier, "_http_post", broken_transport)
    monkeypatch.setattr(classifier.time, "sleep", lambda _s: None)

    def fake_fetch(account, watermark, *, retry_times, backoff_base):
        return FetchResult(
            account=account.name,
            messages=(_raw(account.name, 1),),
            watermark=Watermark(account=account.name, uid=1),
            failures=(),
        )

    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    code, rendered = cli.run_pipeline(tmp_path, _snapshot(), DATE)

    # LLM 失败不写错误标签，转待复核；流程本身成功完成
    assert code == 0
    assert "待复核 1" in rendered.summary
    assert "LLM 分类失败" in rendered.markdown
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        row = conn.execute("SELECT label, needs_review FROM emails").fetchone()
        assert row["label"] == "unknown"
        assert row["needs_review"] == 1
        rec = conn.execute("SELECT llm_calls, exit_code FROM run_records").fetchone()
        # 批次 1 次请求含 1 次重试 = 2 次，逐封重试同样 2 次
        assert rec["llm_calls"] == 4
        assert rec["exit_code"] == 0
    finally:
        conn.close()


def test_fetch_and_parse_failures_are_isolated(tmp_path, monkeypatch):
    good = _raw("163", 1, subject="账户账单", sender="noreply@example-bank.com", message_id="<good@bank>")
    bad_parse = RawMessage(account="163", uid=2, raw=b"\xff\xfe\x00\x80not an email")

    def fake_fetch(account, watermark, *, retry_times, backoff_base):
        if account.name == "qq":
            return FetchResult(
                account="qq",
                messages=(),
                watermark=Watermark("qq", 0),
                failures=("登录失败：AUTHENTICATE failed",),
            )
        return FetchResult(
            account="163",
            messages=(good, bad_parse),
            watermark=Watermark("163", 2),
            failures=(),
        )

    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    code, rendered = cli.run_pipeline(tmp_path, _snapshot(accounts=(ACC_163, ACC_QQ)), DATE)

    assert code == cli.EXIT_PARTIAL
    assert "[qq] 登录失败" in rendered.markdown
    assert "uid=2 解析失败" in rendered.markdown
    assert "账户账单" in rendered.markdown  # 正常邮件不受影响
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
        rec = conn.execute("SELECT fetched, inserted, failed, exit_code FROM run_records").fetchone()
        assert rec["fetched"] == 2
        assert rec["inserted"] == 1
        assert rec["failed"] == 2
        assert rec["exit_code"] == 1
        assert store.get_watermark(conn, ACC_163).uid == 2
        assert store.get_watermark(conn, ACC_QQ).uid == 0
    finally:
        conn.close()


def test_recovery_rerun_is_idempotent(tmp_path, monkeypatch):
    failing = {"on": True}

    def flaky_fetch(account, watermark, *, retry_times, backoff_base):
        if failing["on"]:
            return FetchResult(
                account=account.name,
                messages=(),
                watermark=Watermark(account.name, 0),
                failures=("连接超时",),
            )
        return FetchResult(
            account=account.name,
            messages=(_raw(account.name, 5, subject="面试通知", sender="hr@example-bank.com", message_id="<ok5@bank>"),),
            watermark=Watermark(account.name, 5),
            failures=(),
        )

    monkeypatch.setattr(cli.fetcher, "fetch", flaky_fetch)
    snapshot = _snapshot()

    code1, rendered1 = cli.run_pipeline(tmp_path, snapshot, DATE)
    assert code1 == cli.EXIT_PARTIAL
    assert "总量 0" in rendered1.summary

    failing["on"] = False
    code2, rendered2 = cli.run_pipeline(tmp_path, snapshot, DATE)
    assert code2 == cli.EXIT_OK
    assert "总量 1" in rendered2.summary
    assert "面试通知" in rendered2.markdown

    # 第三次重跑：水位线已到 5，不重复入库，运行仍成功
    code3, _ = cli.run_pipeline(tmp_path, snapshot, DATE)
    assert code3 == cli.EXIT_OK
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
        assert store.get_watermark(conn, ACC_163).uid == 5
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 3
    finally:
        conn.close()


def test_file_lock_blocks_second_instance(tmp_path):
    lock_path = tmp_path / "logs" / "mailwatch.lock"
    with cli.FileLock(lock_path):
        with pytest.raises(RuntimeError, match="已有实例正在运行"):
            with cli.FileLock(lock_path):
                pass
    assert not lock_path.exists()
    # 释放后可再次获取
    with cli.FileLock(lock_path):
        assert lock_path.exists()
