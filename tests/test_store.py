"""M7/M8 存储测试：事务写入、按账号+Message-ID 幂等去重、水位线、统计聚合。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mailwatch.models import Account, DailyStat, Mail, RunRecord, Verdict, Watermark
from mailwatch.store import (
    apply_correction,
    compute,
    connect,
    get_watermark,
    list_pending,
    query_stats,
    save_batch,
    update_verdicts,
)

ACCOUNT = Account(name="163", host="imap.163.com", port=993, username="me@163.com")


def _mail(uid: int, message_id: str, label: str = "notice", day: str = "2026-12-15") -> Mail:
    return Mail(
        account="163",
        uid=uid,
        message_id=message_id,
        sender=f"sender{uid}@example.com",
        sender_domain="example.com",
        subject=f"邮件{uid}",
        received_at=datetime.fromisoformat(f"{day}T09:30:00+00:00"),
        body_snippet="正文",
    )


def _verdict(mail: Mail, label: str = "notice", confidence: float = 0.9) -> Verdict:
    return Verdict(label=label, confidence=confidence, source="rule", reason="测试", mail=mail)


def _record() -> RunRecord:
    return RunRecord(started_at=datetime.now(timezone.utc))


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    yield c
    c.close()


def test_migration_idempotent(conn):
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "9"
    from mailwatch import migrations

    assert migrations.migrate(conn) == 9  # 重复调用无副作用
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    # v1 邮件表、v2 Web 账号/会话表、v3 智能解读表、v4 商机表、v5/v6 设备记忆表、
    # v8 草稿表与 v9 风险评估表均已存在
    assert {
        "emails",
        "daily_stats",
        "web_users",
        "web_sessions",
        "mail_insights",
        "opportunities",
        "web_auth_remembers",
        "web_password_remembers",
        "email_drafts",
        "email_risks",
    } <= tables
    columns = {row[1] for row in conn.execute("PRAGMA table_info(emails)").fetchall()}
    assert {"attachments", "auth_result", "encrypted_archive"} <= columns


def test_mail_classification_features_persisted(conn):
    from dataclasses import replace

    mail = replace(
        _mail(9, "<feat@example.com>"),
        attachments=("发票.exe", "资料.zip"),
        auth_result="spf=fail; dkim=none; dmarc=fail",
        encrypted_archive=True,
    )
    assert save_batch(conn, [mail], [_verdict(mail)], Watermark("163", 9), _record()) == 1
    row = conn.execute(
        "SELECT attachments, auth_result, encrypted_archive FROM emails WHERE uid=9"
    ).fetchone()
    import json

    assert json.loads(row["attachments"]) == ["发票.exe", "资料.zip"]
    assert row["auth_result"] == "spf=fail; dkim=none; dmarc=fail"
    assert row["encrypted_archive"] == 1


def test_save_and_dedup_by_message_id(conn):
    mail = _mail(1, "<dup@example.com>")
    assert save_batch(conn, [mail], [_verdict(mail)], Watermark("163", 1), _record()) == 1
    # 同一 Message-ID 再入库一次：不新增
    assert save_batch(conn, [mail], [_verdict(mail)], Watermark("163", 1), _record()) == 0
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1


def test_watermark_only_advances(conn):
    assert get_watermark(conn, ACCOUNT).uid == 0
    mail = _mail(5, "<m5@example.com>")
    save_batch(conn, [mail], [_verdict(mail)], Watermark("163", 5), _record())
    assert get_watermark(conn, ACCOUNT).uid == 5
    # 用更小的水位线重跑，不应回退
    mail2 = _mail(6, "<m6@example.com>")
    save_batch(conn, [mail2], [_verdict(mail2)], Watermark("163", 3), _record())
    assert get_watermark(conn, ACCOUNT).uid == 5


def test_compute_and_query_stats(conn):
    m1 = _mail(1, "<a@example.com>", day="2026-12-15")
    m2 = _mail(2, "<b@example.com>", day="2026-12-15")
    m3 = _mail(3, "<c@example.com>", day="2026-12-16")
    save_batch(
        conn,
        [m1, m2, m3],
        [_verdict(m1, "spam"), _verdict(m2, "important"), _verdict(m3)],
        Watermark("163", 3),
        _record(),
    )
    stats = compute(conn, "2026-12-15")
    assert len(stats) == 1
    assert stats[0].total == 2
    assert stats[0].spam == 1
    assert stats[0].important == 1
    assert stats[0].by_domain == {"example.com": 2}

    cached = query_stats(conn, "2026-12-15")
    assert cached == stats


def test_pending_and_correction(conn):
    mail = _mail(1, "<low@example.com>")
    verdict = _verdict(mail, confidence=0.5)
    verdict = Verdict(**{**verdict.__dict__, "needs_review": True})
    save_batch(conn, [mail], [verdict], Watermark("163", 1), _record())

    pending = list_pending(conn)
    assert len(pending) == 1
    assert pending[0].verdict.needs_review is True

    email_id = conn.execute("SELECT id FROM emails").fetchone()[0]
    apply_correction(conn, email_id, "spam", "人工确认为垃圾")
    assert list_pending(conn) == []  # 已复核的不再出现在待复核队列
    assert conn.execute("SELECT human_label FROM reviews").fetchone()[0] == "spam"


def test_update_verdicts_only_pending_unreviewed(conn):
    mail = _mail(1, "<re@example.com>")
    verdict = Verdict(
        label="unknown", confidence=0.0, source="llm", reason="失败", needs_review=True, mail=mail
    )
    save_batch(conn, [mail], [verdict], Watermark("163", 1), _record())
    email_id = conn.execute("SELECT id FROM emails").fetchone()[0]
    new = Verdict(
        label="important", confidence=0.95, source="llm", reason="重分类", needs_review=False, mail=mail
    )
    assert update_verdicts(conn, [(email_id, new)]) == 1
    row = conn.execute("SELECT label, confidence, needs_review FROM emails WHERE id=?", (email_id,)).fetchone()
    assert (row["label"], row["confidence"], row["needs_review"]) == ("important", 0.95, 0)
    # 已不在待复核状态的行不再被重分类覆盖
    assert update_verdicts(conn, [(email_id, Verdict(label="notice", confidence=0.8, source="rule", reason="x", needs_review=False, mail=mail))]) == 0

    # 人工复核过的行不被覆盖
    mail2 = _mail(2, "<re2@example.com>")
    v2 = Verdict(label="unknown", confidence=0.0, source="llm", reason="失败", needs_review=True, mail=mail2)
    save_batch(conn, [mail2], [v2], Watermark("163", 2), _record())
    id2 = conn.execute("SELECT id FROM emails WHERE uid=2").fetchone()[0]
    apply_correction(conn, id2, "spam")
    assert update_verdicts(conn, [(id2, new)]) == 0
