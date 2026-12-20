"""Web 账号 / 会话 / 复核归属的存储层测试（迁移 v2）。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from mailwatch import store
from mailwatch.models import Mail, RunRecord, Verdict, Watermark


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "web.db")
    yield c
    c.close()


def _create_user(conn, email: str = "me@163.com", **overrides) -> int:
    fields = dict(
        email=email,
        password_hash="hash-1",
        account_name="163",
        imap_host="imap.163.com",
        imap_port=993,
        token_blob="blob-1",
    )
    fields.update(overrides)
    return store.create_web_user(conn, **fields)


def test_web_user_create_get_and_duplicate(conn):
    user_id = _create_user(conn)
    user = store.get_web_user(conn, user_id)
    assert user is not None
    assert (user.email, user.account_name, user.imap_host, user.imap_port) == (
        "me@163.com",
        "163",
        "imap.163.com",
        993,
    )
    assert user.imap_folder == "INBOX"
    assert user.token_blob == "blob-1"
    assert isinstance(user.created_at, datetime) and user.last_login_at is None
    assert store.get_web_user_by_email(conn, "me@163.com").id == user_id  # type: ignore[union-attr]
    assert store.get_web_user_by_email(conn, "nobody@163.com") is None
    assert store.get_web_user(conn, 999) is None

    with pytest.raises(sqlite3.IntegrityError):
        _create_user(conn)


def test_web_user_login_touch_and_credentials_update(conn):
    user_id = _create_user(conn)
    store.touch_web_user_login(conn, user_id)
    assert store.get_web_user(conn, user_id).last_login_at is not None  # type: ignore[union-attr]

    store.update_web_user_credentials(conn, user_id, password_hash="hash-2")
    user = store.get_web_user(conn, user_id)
    assert user is not None and user.password_hash == "hash-2" and user.token_blob == "blob-1"

    store.update_web_user_credentials(conn, user_id, token_blob="blob-2")
    user = store.get_web_user(conn, user_id)
    assert user is not None and user.password_hash == "hash-2" and user.token_blob == "blob-2"

    store.update_web_user_credentials(conn, user_id)  # 无字段更新为空操作
    assert store.get_web_user(conn, user_id).password_hash == "hash-2"  # type: ignore[union-attr]


def test_web_session_lifecycle_and_flash(conn):
    user_id = _create_user(conn)
    store.create_web_session(
        conn,
        token_hash="th-1",
        user_id=user_id,
        expires_at="2026-12-23T00:00:00+00:00",
    )
    session = store.get_web_session(conn, "th-1")
    assert session is not None and session.user_id == user_id and session.flash == ""
    assert session.expires_at == datetime(2026, 12, 23, tzinfo=timezone.utc)

    store.set_web_session_flash(conn, "th-1", "ok|同步完成")
    assert store.pop_web_session_flash(conn, "th-1") == "ok|同步完成"
    assert store.pop_web_session_flash(conn, "th-1") == ""  # 一次性
    assert store.pop_web_session_flash(conn, "missing") == ""

    store.delete_web_session(conn, "th-1")
    assert store.get_web_session(conn, "th-1") is None


def test_purge_expired_sessions(conn):
    user_id = _create_user(conn)
    for token_hash, expires in (
        ("old", "2026-12-20T00:00:00+00:00"),
        ("edge", "2026-12-23T00:00:00+00:00"),
        ("fresh", "2026-12-24T00:00:00+00:00"),
    ):
        store.create_web_session(conn, token_hash=token_hash, user_id=user_id, expires_at=expires)

    assert store.purge_expired_web_sessions(conn, now="2026-12-19T00:00:00+00:00") == 0
    assert store.purge_expired_web_sessions(conn, now="2026-12-20T00:00:00+00:00") == 1
    assert store.get_web_session(conn, "old") is None
    assert store.purge_expired_web_sessions(conn, now="2026-12-23T00:00:00+00:00") == 1
    assert store.get_web_session(conn, "fresh") is not None
    assert store.get_web_session(conn, "edge") is None


def test_auth_remember_lifecycle_and_purge(conn):
    user_id = _create_user(conn)
    store.create_auth_remember(
        conn,
        token_hash="ah-1",
        user_id=user_id,
        expires_at="2026-12-24T00:00:00+00:00",
    )
    record = store.get_auth_remember(conn, "ah-1")
    assert record is not None
    assert record.user_id == user_id and record.token_hash == "ah-1"
    assert record.created_at is not None and record.expires_at == datetime(
        2026, 12, 24, tzinfo=timezone.utc
    )

    # 到期清理：边界时刻即失效，未到期的保留
    store.create_auth_remember(
        conn,
        token_hash="ah-fresh",
        user_id=user_id,
        expires_at="2026-12-26T00:00:00+00:00",
    )
    assert store.purge_expired_auth_remembers(conn, now="2026-12-23T00:00:00+00:00") == 0
    assert store.purge_expired_auth_remembers(conn, now="2026-12-24T00:00:00+00:00") == 1
    assert store.get_auth_remember(conn, "ah-1") is None
    assert store.get_auth_remember(conn, "ah-fresh") is not None

    store.delete_auth_remember(conn, "ah-fresh")
    assert store.get_auth_remember(conn, "ah-fresh") is None
    assert store.delete_auth_remember(conn, "missing") is None


def test_password_remember_lifecycle_and_purge(conn):
    user_id = _create_user(conn)
    store.create_password_remember(
        conn,
        token_hash="pw-1",
        user_id=user_id,
        expires_at="2027-01-15T00:00:00+00:00",
    )
    record = store.get_password_remember(conn, "pw-1")
    assert record is not None and record.user_id == user_id
    assert record.created_at is not None and record.expires_at == datetime(
        2027, 1, 15, tzinfo=timezone.utc
    )

    store.create_password_remember(
        conn,
        token_hash="pw-fresh",
        user_id=user_id,
        expires_at="2027-01-16T00:00:00+00:00",
    )
    assert store.purge_expired_password_remembers(conn, now="2027-01-14T00:00:00+00:00") == 0
    assert store.purge_expired_password_remembers(conn, now="2027-01-15T00:00:00+00:00") == 1
    assert store.get_password_remember(conn, "pw-1") is None
    assert store.get_password_remember(conn, "pw-fresh") is not None

    store.delete_password_remember(conn, "pw-fresh")
    assert store.get_password_remember(conn, "pw-fresh") is None

    # 修改密码会清空该用户全部「30 天免输入密码」令牌
    store.create_password_remember(
        conn,
        token_hash="pw-old",
        user_id=user_id,
        expires_at="2027-01-20T00:00:00+00:00",
    )
    store.update_web_user_credentials(conn, user_id, password_hash="hash-2")
    assert store.get_password_remember(conn, "pw-old") is None

    # 只更新授权码密文不影响密码记忆令牌
    store.create_password_remember(
        conn,
        token_hash="pw-keep",
        user_id=user_id,
        expires_at="2027-01-20T00:00:00+00:00",
    )
    store.update_web_user_credentials(conn, user_id, token_blob="blob-2")
    assert store.get_password_remember(conn, "pw-keep") is not None


def test_get_email_owner_for_review_scope(conn):
    mail = Mail(
        account="163",
        uid=1,
        message_id="<owner@example.com>",
        sender="a@example.com",
        sender_domain="example.com",
        subject="测试",
        received_at=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
    )
    verdict = Verdict(label="unknown", confidence=0.3, source="llm", reason="低置信度", mail=mail)
    store.save_run(conn, [mail], [verdict], [Watermark("163", 1)], RunRecord(started_at=datetime.now(timezone.utc)))
    email_id = int(conn.execute("SELECT id FROM emails").fetchone()[0])

    assert store.get_email_owner(conn, email_id) == ("163", "2026-12-15T09:30:00+00:00")
    assert store.get_email_owner(conn, 999) is None
