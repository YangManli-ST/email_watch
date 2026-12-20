"""M4 报告测试：日报七段结构、转义、空数据、终端摘要与 run 流水线。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mailwatch import cli, report, store
from mailwatch.config import ConfigError, ConfigSnapshot
from mailwatch.models import (
    Account,
    FetchResult,
    Mail,
    RawMessage,
    RunRecord,
    Verdict,
    Watermark,
)
from tests.fixtures import make_mail

ACCOUNT = Account(name="163", host="imap.163.com", port=993, username="me@163.com")
DATE = "2026-12-15"


def _snapshot() -> ConfigSnapshot:
    config = {
        "accounts": [
            {
                "name": "163",
                "host": "imap.163.com",
                "port": 993,
                "username": "me@163.com",
                "token_env": "MAIL_163_TOKEN",
            }
        ],
        "sync": {"batch_size": 50, "retry_times": 1, "backoff_base": 0},
        "classify": {"body_max_chars": 1500, "batch_size": 5, "timeout_seconds": 30},
        "llm": {
            "base_url": "https://example.invalid/v1",
            "model": "qwen-plus",
            "api_key_env": "LLM_API_KEY",
        },
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    rules = {
        "spam_keywords": ["代开发票"],
        "important_patterns": ["账单"],
        "whitelist_domains": ["example-bank.com"],
        "blacklist_domains": ["spam-sender.example"],
        "promo_markers": ["退订"],
        "confidence_threshold": 0.7,
    }
    return ConfigSnapshot(
        config=config,
        rules=rules,
        rule_version="testver12345",
        accounts=(ACCOUNT,),
        base_dir=".",
        secrets={"llm_api_key": "sk-secret-llm", "163": "secret-token-163"},
    )


def _mail(uid: int, *, subject="邮件", sender="a@example.com", label="notice") -> Mail:
    return Mail(
        account="163",
        uid=uid,
        message_id=f"<m{uid}@example.com>",
        sender=sender,
        sender_domain=sender.split("@", 1)[-1],
        subject=subject,
        received_at=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
        body_snippet="正文",
    )


def _verdict(mail: Mail, label: str, confidence: float = 0.95, needs_review: bool = False, reason="理由") -> Verdict:
    return Verdict(
        label=label,
        confidence=confidence,
        source="rule",
        reason=reason,
        needs_review=needs_review,
        mail=mail,
    )


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "data" / "mailwatch.db")
    yield c
    c.close()


def _seed(conn) -> None:
    m1 = _mail(1, subject="银行账单 | 急", sender="noreply@example-bank.com", label="important")
    m2 = _mail(2, subject="系统通知", sender="noreply@example.com", label="notice")
    m3 = _mail(3, subject="大促", sender="promo@shop.example", label="promo")
    m4 = _mail(4, subject="代开发票", sender="x@spam-sender.example", label="spam")
    m5 = _mail(5, subject="拿不准", sender="u@unknown.example", label="unknown")
    verdicts = [
        _verdict(m1, "important", reason="匹配白名单"),
        _verdict(m2, "notice"),
        _verdict(m3, "promo"),
        _verdict(m4, "spam"),
        _verdict(m5, "unknown", confidence=0.4, needs_review=True, reason="LLM 分类失败"),
    ]
    record = RunRecord(
        started_at=datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc),
        fetched=5,
        inserted=5,
        rule_hits=4,
        llm_calls=2,
        llm_tokens=300,
        duration_ms=150,
        exit_code=0,
    )
    store.save_batch(conn, [m1, m2, m3, m4, m5], verdicts, Watermark("163", 5), record)
    store.compute(conn, DATE)


def test_report_has_seven_sections_and_content(tmp_path, conn):
    _seed(conn)
    rendered = report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)

    assert rendered.path == str(tmp_path / "reports" / f"{DATE}.md")
    assert (tmp_path / "reports" / f"{DATE}.md").is_file()
    for heading in (
        "## 1. 日期范围与账号",
        "## 2. 总量与分类分布",
        "## 3. 重要邮件置顶",
        "## 4. 商机线索",
        "## 5. 待复核清单",
        "## 6. Top 发件人域名",
        "## 7. 通知类邮件",
        "## 8. 运行状态",
    ):
        assert heading in rendered.markdown

    md = rendered.markdown
    assert "银行账单 \\| 急" in md  # 竖线已转义
    assert "待复核" in md and "u@unknown.example" in md
    assert "LLM 分类失败" in md
    assert "<details><summary>通知类 1 封" in md
    assert "今日未识别到商机" in md
    assert "## 8. 运行状态" in md and "拉取 5 封 / 新增 5 封 / 失败 0 封" in md
    assert "规则命中 4 封；LLM 调用 2 次、300 token" in md
    assert "testver12345" in md

    # 摘要含关键数字与落盘路径
    assert f"日报 {DATE}" in rendered.summary
    assert "总量 5：重要 1 / 通知 1 / 推广 1 / 垃圾 1；待复核 1" in rendered.summary
    assert rendered.path in rendered.summary
    assert "银行账单" in rendered.summary


def test_top_domains_sorted_and_limited(tmp_path, conn):
    _seed(conn)
    snap = _snapshot()
    snap.config["report"]["top_senders"] = 2
    rendered = report.build(conn, snap, DATE)
    section = rendered.markdown.split("## 6. Top 发件人域名")[1].split("## 7.")[0]
    rows = [line for line in section.splitlines() if line.startswith("| ") and "---" not in line]
    # 表头 + 2 行数据
    assert len(rows) == 3
    assert "example-bank.com" in rows[1]


def test_report_with_empty_day(tmp_path, conn):
    rendered = report.render("2026-01-01", root=tmp_path, snapshot=_snapshot(), conn=conn)
    assert "该日暂无统计数据" in rendered.markdown
    assert "今日无重要邮件" in rendered.markdown
    assert "今日无待复核邮件" in rendered.markdown
    assert "暂无运行记录" in rendered.markdown
    assert rendered.summary.startswith("日报 2026-01-01")


def test_report_escapes_newlines_and_secrets(tmp_path, conn):
    mail = Mail(
        account="163",
        uid=9,
        message_id="<x@x>",
        sender="a@example.com",
        sender_domain="example.com",
        subject="第一行\n第二行",
        received_at=datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc),
        body_snippet="正文",
    )
    verdict = _verdict(mail, "important", reason="多行\n理由")
    store.save_batch(conn, [mail], [verdict], Watermark("163", 9), RunRecord(started_at=datetime.now(timezone.utc), exit_code=0))
    rendered = report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)
    assert "第一行 第二行" in rendered.markdown
    assert "多行 理由" in rendered.markdown
    for secret in ("sk-secret-llm", "secret-token-163"):
        assert secret not in rendered.markdown
        assert secret not in rendered.summary


def _fake_fetch(account, watermark, *, retry_times, backoff_base):
    date = datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc)
    raw1 = make_mail(
        subject="账户账单",
        sender="noreply@example-bank.com",
        message_id="<run-1@example-bank.com>",
        date=date,
    )
    raw2 = make_mail(
        subject="双十一大促",
        sender="promo@shop.example",
        body="回复TD退订",
        message_id="<run-2@shop.example>",
        date=date,
    )
    return FetchResult(
        account=account.name,
        messages=(
            RawMessage(account=account.name, uid=10, raw=raw1),
            RawMessage(account=account.name, uid=11, raw=raw2),
        ),
        watermark=Watermark(account=account.name, uid=11),
        failures=(),
    )


def test_run_pipeline_end_to_end_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.fetcher, "fetch", _fake_fetch)
    snapshot = _snapshot()
    code, rendered = cli.run_pipeline(tmp_path, snapshot, DATE)

    assert code == 0
    assert "总量 2" in rendered.summary
    assert (tmp_path / "reports" / f"{DATE}.md").is_file()
    assert "账户账单" in rendered.markdown
    assert "[whitelist] 发件人匹配白名单：example-bank.com" in rendered.markdown

    # 重跑：同一批邮件不重复入库，日报仍正常
    code2, rendered2 = cli.run_pipeline(tmp_path, snapshot, DATE)
    assert code2 == 0
    assert "总量 2" in rendered2.summary
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0] == 2
        assert store.get_watermark(conn, ACCOUNT).uid == 11
    finally:
        conn.close()


def test_run_pipeline_account_filter_and_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.fetcher, "fetch", _fake_fetch)
    snapshot = _snapshot()
    from mailwatch.config import ConfigError

    with pytest.raises(ConfigError, match="不存在的账号"):
        cli.run_pipeline(tmp_path, snapshot, DATE, ["nope"])

    code, rendered = cli.run_pipeline(tmp_path, snapshot, DATE, ["163"])
    assert code == 0 and rendered.accounts == ("163",)
