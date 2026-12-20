"""M10 复核队列测试：列出、写入人工结论、校验与历史先验联动。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mailwatch import cli, store
from mailwatch.config import ConfigSnapshot
from mailwatch.models import Account, Mail, RunRecord, Verdict, Watermark

ACCOUNT = Account(name="163", host="imap.163.com", port=993, username="me@163.com")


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
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    rules = {"confidence_threshold": 0.7}
    return ConfigSnapshot(
        config=config,
        rules=rules,
        rule_version="test",
        accounts=(ACCOUNT,),
        base_dir=".",
        secrets={},
    )


def _seed_pending(tmp_path) -> tuple[int, str]:
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        mail = Mail(
            account="163",
            uid=1,
            message_id="<low@example.com>",
            sender="vip@partner.example",
            sender_domain="partner.example",
            subject="合作事项确认",
            received_at=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
            body_snippet="需要尽快回复",
        )
        verdict = Verdict(
            label="unknown",
            confidence=0.3,
            source="llm",
            reason="置信度低于阈值",
            needs_review=True,
            mail=mail,
        )
        store.save_batch(conn, [mail], [verdict], Watermark("163", 1), RunRecord(started_at=datetime.now(timezone.utc)))
        email_id = int(conn.execute("SELECT id FROM emails").fetchone()[0])
        return email_id, mail.sender
    finally:
        conn.close()


def test_print_review_shows_id_and_hint(tmp_path, capsys):
    _seed_pending(tmp_path)
    code = cli._print_review(tmp_path, _snapshot())
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "待复核 1 封" in out
    assert "ID\t时间" in out
    assert "vip@partner.example" in out
    assert "--id <编号>" in out


def test_apply_review_records_and_feeds_prior(tmp_path, capsys):
    email_id, sender = _seed_pending(tmp_path)
    code = cli._apply_review(tmp_path, _snapshot(), email_id, "important", "客户来信")
    assert code == cli.EXIT_OK
    assert f"#{email_id} → important" in capsys.readouterr().out

    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        assert store.list_pending(conn) == []
        row = conn.execute("SELECT human_label, note FROM reviews WHERE email_id=?", (email_id,)).fetchone()
        assert row["human_label"] == "important"
        assert row["note"] == "客户来信"
        assert store.sender_priors(conn) == {sender: "important"}
    finally:
        conn.close()


def test_apply_review_requires_both_params(tmp_path, capsys):
    _seed_pending(tmp_path)
    assert cli._apply_review(tmp_path, _snapshot(), None, "spam") == cli.EXIT_CONFIG
    assert cli._apply_review(tmp_path, _snapshot(), 1, None) == cli.EXIT_CONFIG


def test_apply_review_rejects_unknown_id_and_label(tmp_path):
    _seed_pending(tmp_path)
    snap = _snapshot()
    with pytest.raises(ValueError, match="邮件不存在"):
        cli._apply_review(tmp_path, snap, 999, "important")
    with pytest.raises(ValueError, match="人工标签非法"):
        cli._apply_review(tmp_path, snap, 1, "not-a-label")


def test_prior_skips_tied_human_votes(tmp_path):
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        for uid, label in ((1, "spam"), (2, "important")):
            mail = Mail(
                account="163",
                uid=uid,
                message_id=f"<tie{uid}@example.com>",
                sender="tie@example.com",
                sender_domain="example.com",
                subject=f"邮件{uid}",
                received_at=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
            )
            verdict = Verdict(label=label, confidence=0.9, source="rule", reason="测试", mail=mail)
            store.save_batch(conn, [mail], [verdict], Watermark("163", uid), RunRecord(started_at=datetime.now(timezone.utc)))
        ids = [r[0] for r in conn.execute("SELECT id FROM emails ORDER BY id").fetchall()]
        store.apply_correction(conn, ids[0], "spam")
        store.apply_correction(conn, ids[1], "important")
        # 平票时该发件人不进入先验
        assert store.sender_priors(conn) == {}
    finally:
        conn.close()


def test_reclassify_pending_applies_rules_and_updates_stats(tmp_path, capsys):
    from dataclasses import replace

    _seed_pending(tmp_path)
    snap = replace(
        _snapshot(),
        rules={"confidence_threshold": 0.7, "whitelist_domains": ["partner.example"]},
    )
    code = cli._reclassify_pending(tmp_path, snap)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "规则命中 1" in out and "仍待复核 0" in out
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        row = conn.execute("SELECT label, needs_review FROM emails").fetchone()
        assert (row["label"], row["needs_review"]) == ("important", 0)
        stats = store.query_stats(conn, "2026-12-15")
        assert stats and stats[0].important == 1
        assert store.list_pending(conn) == []
    finally:
        conn.close()
