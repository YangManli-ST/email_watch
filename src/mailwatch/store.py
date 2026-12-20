"""M7 存储与迁移 + M8 统计口径。

唯一的写库入口：建表迁移、事务写入、按账号 + Message-ID 幂等去重；
统计口径由 M8 定义，结果落库后报告阶段只读查询。

所有函数都显式接收 sqlite3.Connection，由调用方（M13）在事务边界上编排。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import migrations
from .models import (
    ACTIVE_STAGES,
    DRAFT_TONES,
    LABELS,
    OPPORTUNITY_CATEGORIES,
    OPPORTUNITY_STAGES,
    PRIORITY_LABELS,
    RISK_CATEGORIES,
    RISK_LABELS,
    RISK_LEVEL_RANK,
    UNKNOWN_LABEL,
    Account,
    DailyStat,
    DraftTarget,
    DraftView,
    EmailDraft,
    InsightFact,
    InsightTarget,
    Mail,
    MailInsight,
    Opportunity,
    OpportunityTarget,
    OpportunityTimelineItem,
    OpportunityView,
    ReviewItem,
    RiskAssessment,
    RiskTarget,
    RiskView,
    RunRecord,
    Verdict,
    Watermark,
    WebAuthRemember,
    WebPasswordRemember,
    WebSession,
    WebUser,
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开 SQLite 连接并应用迁移；迁移按版本号依次执行且幂等。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    with conn:
        migrations.migrate(conn)
    return conn


def get_watermark(conn: sqlite3.Connection, account: Account) -> Watermark:
    """读取账号的同步水位线，未同步过返回 uid=0。"""
    row = conn.execute(
        "SELECT uid, synced_at FROM sync_state WHERE account=?", (account.name,)
    ).fetchone()
    if not row:
        return Watermark(account=account.name, uid=0)
    return Watermark(account=account.name, uid=int(row["uid"]), synced_at=row["synced_at"])


def _verdict_index(verdicts: list[Verdict]) -> dict[tuple[str, int], Verdict]:
    index: dict[tuple[str, int], Verdict] = {}
    for verdict in verdicts:
        if verdict.mail is not None:
            index[(verdict.mail.account, verdict.mail.uid)] = verdict
    return index


def _apply_watermark(conn: sqlite3.Connection, watermark: Watermark) -> None:
    current_row = conn.execute(
        "SELECT uid FROM sync_state WHERE account=?", (watermark.account,)
    ).fetchone()
    current = int(current_row["uid"]) if current_row else 0
    if watermark.uid > current:
        conn.execute(
            """INSERT INTO sync_state(account, uid, synced_at) VALUES(?, ?, ?)
               ON CONFLICT(account) DO UPDATE SET
                 uid=excluded.uid, synced_at=excluded.synced_at""",
            (
                watermark.account,
                watermark.uid,
                watermark.synced_at.isoformat() if watermark.synced_at else _utcnow(),
            ),
        )


def _insert_record(conn: sqlite3.Connection, record: RunRecord, inserted: int) -> None:
    conn.execute(
        """INSERT INTO run_records
            (started_at, finished_at, fetched, inserted, failed, rule_hits,
             llm_calls, llm_tokens, duration_ms, exit_code, errors)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            record.started_at.isoformat(),
            record.finished_at.isoformat() if record.finished_at else None,
            record.fetched,
            inserted,
            record.failed,
            record.rule_hits,
            record.llm_calls,
            record.llm_tokens,
            record.duration_ms,
            record.exit_code,
            json.dumps(list(record.errors), ensure_ascii=False),
        ),
    )


def save_batch(
    conn: sqlite3.Connection,
    mails: list[Mail],
    verdicts: list[Verdict],
    watermark: Watermark,
    record: RunRecord,
) -> int:
    """在一个事务内提交邮件、判定、水位线与运行记录，返回新增邮件条数。

    幂等：按 (account, message_id) 去重，重复投递的邮件只保留一条；
    水位线只在大于库内值时更新，避免重跑回退。
    """
    return save_run(conn, mails, verdicts, [watermark], record)


def save_run(
    conn: sqlite3.Connection,
    mails: list[Mail],
    verdicts: list[Verdict],
    watermarks: list[Watermark],
    record: RunRecord,
) -> int:
    """多账号一次运行的单事务提交：邮件、判定、各账号水位线、一条运行记录。"""
    vmap = _verdict_index(verdicts)
    inserted = 0
    created_at = _utcnow()

    with conn:
        for mail in mails:
            message_id = mail.message_id or f"<{mail.account}:{mail.uid}@local>"
            verdict = vmap.get((mail.account, mail.uid))
            cursor = conn.execute(
                """INSERT OR IGNORE INTO emails
                    (account, uid, message_id, sender, sender_domain, subject,
                     received_at, body_snippet, has_attachment, attachments,
                     auth_result, encrypted_archive, raw_size,
                     label, confidence, source, reason, needs_review, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    mail.account,
                    mail.uid,
                    message_id,
                    mail.sender,
                    mail.sender_domain,
                    mail.subject,
                    mail.received_at.isoformat() if mail.received_at else None,
                    mail.body_snippet,
                    int(mail.has_attachment),
                    json.dumps(list(mail.attachments), ensure_ascii=False),
                    mail.auth_result or "",
                    int(mail.encrypted_archive),
                    mail.raw_size,
                    verdict.label if verdict else None,
                    verdict.confidence if verdict else None,
                    verdict.source if verdict else None,
                    verdict.reason if verdict else None,
                    int(verdict.needs_review) if verdict else 0,
                    created_at,
                ),
            )
            if cursor.rowcount > 0:
                inserted += 1

        for watermark in watermarks:
            _apply_watermark(conn, watermark)

        _insert_record(conn, record, inserted)
    return inserted


def _row_to_stat(row: sqlite3.Row) -> DailyStat:
    return DailyStat(
        date=row["date"],
        account=row["account"],
        total=int(row["total"]),
        spam=int(row["spam"]),
        promo=int(row["promo"]),
        notice=int(row["notice"]),
        important=int(row["important"]),
        by_domain=json.loads(row["by_domain"]),
        by_hour={int(k): v for k, v in json.loads(row["by_hour"]).items()},
    )


def _aggregate(conn: sqlite3.Connection, date: str, accounts: list[str] | None) -> list[DailyStat]:
    """按接收时间归日聚合 emails，返回按账号分组的统计。"""
    params: list[object] = [date]
    where = "substr(received_at, 1, 10) = ?"
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)

    rows = conn.execute(
        f"""SELECT account,
                   COUNT(*) AS total,
                   SUM(CASE WHEN label='spam' THEN 1 ELSE 0 END) AS spam,
                   SUM(CASE WHEN label='promo' THEN 1 ELSE 0 END) AS promo,
                   SUM(CASE WHEN label='notice' THEN 1 ELSE 0 END) AS notice,
                   SUM(CASE WHEN label='important' THEN 1 ELSE 0 END) AS important
            FROM emails WHERE {where} GROUP BY account""",
        params,
    ).fetchall()

    stats: list[DailyStat] = []
    for row in rows:
        account = row["account"]
        domain_rows = conn.execute(
            f"""SELECT sender_domain, COUNT(*) AS n FROM emails
                WHERE {where} AND account=? AND sender_domain IS NOT NULL
                GROUP BY sender_domain ORDER BY n DESC LIMIT 10""",
            [*params, account],
        ).fetchall()
        hour_rows = conn.execute(
            f"""SELECT substr(received_at, 12, 2) AS hour, COUNT(*) AS n FROM emails
                WHERE {where} AND account=? AND received_at IS NOT NULL
                GROUP BY hour""",
            [*params, account],
        ).fetchall()
        stats.append(
            DailyStat(
                date=date,
                account=account,
                total=int(row["total"]),
                spam=int(row["spam"] or 0),
                promo=int(row["promo"] or 0),
                notice=int(row["notice"] or 0),
                important=int(row["important"] or 0),
                by_domain={r["sender_domain"]: int(r["n"]) for r in domain_rows},
                by_hour={int(r["hour"]): int(r["n"]) for r in hour_rows},
            )
        )
    return stats


def compute(conn: sqlite3.Connection, date: str, accounts: list[str] | None = None) -> list[DailyStat]:
    """M8：按接收时间归日聚合，统计结果写回 daily_stats。"""
    stats = _aggregate(conn, date, accounts)
    with conn:
        for stat in stats:
            conn.execute(
                """INSERT INTO daily_stats
                    (date, account, total, spam, promo, notice, important, by_domain, by_hour)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(date, account) DO UPDATE SET
                     total=excluded.total, spam=excluded.spam, promo=excluded.promo,
                     notice=excluded.notice, important=excluded.important,
                     by_domain=excluded.by_domain, by_hour=excluded.by_hour""",
                (
                    stat.date,
                    stat.account,
                    stat.total,
                    stat.spam,
                    stat.promo,
                    stat.notice,
                    stat.important,
                    json.dumps(stat.by_domain, ensure_ascii=False),
                    json.dumps(stat.by_hour, ensure_ascii=False),
                ),
            )
    return stats


def query_stats(conn: sqlite3.Connection, date: str, accounts: list[str] | None = None) -> list[DailyStat]:
    """只读查询统计结果，不重新遍历邮件。"""
    where = "date = ?"
    params: list[object] = [date]
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    rows = conn.execute(f"SELECT * FROM daily_stats WHERE {where} ORDER BY account", params).fetchall()
    return [_row_to_stat(row) for row in rows]


def _row_to_mail(row: sqlite3.Row) -> Mail:
    keys = row.keys()
    return Mail(
        account=row["account"],
        uid=int(row["uid"]),
        message_id=row["message_id"],
        sender=row["sender"] or "",
        sender_domain=row["sender_domain"] or "",
        subject=row["subject"] or "",
        sent_at=None,
        received_at=datetime.fromisoformat(row["received_at"]) if row["received_at"] else None,
        body_snippet=row["body_snippet"] or "",
        has_attachment=bool(row["has_attachment"]),
        attachments=tuple(json.loads(row["attachments"] or "[]")) if "attachments" in keys else (),
        auth_result=(row["auth_result"] or "") if "auth_result" in keys else "",
        encrypted_archive=bool(row["encrypted_archive"]) if "encrypted_archive" in keys else False,
        raw_size=int(row["raw_size"] or 0),
        email_id=int(row["id"]) if "id" in keys and row["id"] is not None else 0,
    )


def list_pending(conn: sqlite3.Connection) -> list[ReviewItem]:
    """M10：列出低置信度且未经人工确认的待复核项（needs_review=1）。"""
    rows = conn.execute(
        """SELECT e.* FROM emails e
           LEFT JOIN reviews r ON r.email_id = e.id
           WHERE e.needs_review = 1 AND r.id IS NULL
           ORDER BY e.created_at DESC"""
    ).fetchall()
    items: list[ReviewItem] = []
    for row in rows:
        mail = _row_to_mail(row)
        verdict = Verdict(
            label=row["label"] or "unknown",
            confidence=float(row["confidence"] or 0.0),
            source=row["source"] or "unknown",
            reason=row["reason"] or "",
            needs_review=True,
            mail=mail,
        )
        items.append(ReviewItem(email_id=int(row["id"]), verdict=verdict))
    return items


def apply_correction(conn: sqlite3.Connection, email_id: int, human_label: str, note: str = "") -> None:
    """M10：记录人工纠错结论；不覆盖历史判定，以新版本记录。"""
    if human_label not in LABELS:
        raise ValueError(f"人工标签非法：{human_label!r}（应为 {'/'.join(LABELS)}）")
    exists = conn.execute("SELECT 1 FROM emails WHERE id=?", (email_id,)).fetchone()
    if exists is None:
        raise ValueError(f"邮件不存在：id={email_id}")
    with conn:
        conn.execute(
            """INSERT INTO reviews(email_id, human_label, note, reviewed_at)
               VALUES(?, ?, ?, ?)
               ON CONFLICT(email_id) DO UPDATE SET
                 human_label=excluded.human_label, note=excluded.note,
                 reviewed_at=excluded.reviewed_at""",
            (email_id, human_label, note, _utcnow()),
        )


def update_verdicts(conn: sqlite3.Connection, updates: list[tuple[int, Verdict]]) -> int:
    """把重分类结果写回仍待复核且未人工复核的邮件，返回更新条数。"""
    updated = 0
    with conn:
        for email_id, verdict in updates:
            cursor = conn.execute(
                """UPDATE emails
                   SET label=?, confidence=?, source=?, reason=?, needs_review=?
                   WHERE id=? AND needs_review=1
                     AND NOT EXISTS (SELECT 1 FROM reviews WHERE email_id=emails.id)""",
                (
                    verdict.label,
                    verdict.confidence,
                    verdict.source,
                    verdict.reason,
                    int(verdict.needs_review),
                    email_id,
                ),
            )
            updated += cursor.rowcount
    return updated


def query_stats_range(
    conn: sqlite3.Connection,
    start: str,
    end: str,
    accounts: list[str] | None = None,
) -> list[DailyStat]:
    """按日期区间只读查询统计结果（含首尾），供周/月趋势使用。"""
    params: list[object] = [start, end]
    where = "date BETWEEN ? AND ?"
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    rows = conn.execute(
        f"SELECT * FROM daily_stats WHERE {where} ORDER BY date, account", params
    ).fetchall()
    return [_row_to_stat(row) for row in rows]


def list_verdicts(
    conn: sqlite3.Connection,
    date: str,
    accounts: list[str] | None = None,
) -> list[Verdict]:
    """只读查询某接收日期的邮件与判定明细（按接收时间升序）。"""
    params: list[object] = [date]
    where = "substr(received_at, 1, 10) = ?"
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    rows = conn.execute(
        f"SELECT * FROM emails WHERE {where} ORDER BY received_at ASC, id ASC", params
    ).fetchall()
    verdicts: list[Verdict] = []
    for row in rows:
        verdicts.append(
            Verdict(
                label=row["label"] or UNKNOWN_LABEL,
                confidence=float(row["confidence"] or 0.0),
                source=row["source"] or "",
                reason=row["reason"] or "",
                needs_review=bool(row["needs_review"]),
                mail=_row_to_mail(row),
            )
        )
    return verdicts


def latest_run_record(conn: sqlite3.Connection) -> RunRecord | None:
    """最近一次运行记录。"""
    row = conn.execute("SELECT * FROM run_records ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    return _row_to_record(row)


def last_success_at(conn: sqlite3.Connection) -> str | None:
    """最近一次成功运行（退出码 0）的完成时间。"""
    row = conn.execute(
        "SELECT finished_at FROM run_records WHERE exit_code = 0 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["finished_at"] if row and row["finished_at"] else None


def _row_to_record(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        started_at=datetime.fromisoformat(row["started_at"]),
        finished_at=datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else None,
        fetched=int(row["fetched"] or 0),
        inserted=int(row["inserted"] or 0),
        failed=int(row["failed"] or 0),
        rule_hits=int(row["rule_hits"] or 0),
        llm_calls=int(row["llm_calls"] or 0),
        llm_tokens=int(row["llm_tokens"] or 0),
        duration_ms=int(row["duration_ms"] or 0),
        exit_code=int(row["exit_code"] or 0),
        errors=tuple(json.loads(row["errors"] or "[]")),
    )


def sender_priors(conn: sqlite3.Connection) -> dict[str, str]:
    """M6 历史先验：同发件人的人工复核结论（取多数，平票不入）。

    只采信人工纠错（reviews.human_label），不采信模型自己的历史输出。
    """
    rows = conn.execute(
        """SELECT e.sender AS sender, r.human_label AS label, COUNT(*) AS n
           FROM reviews r JOIN emails e ON e.id = r.email_id
           WHERE r.human_label IS NOT NULL AND r.human_label <> ''
           GROUP BY e.sender, r.human_label"""
    ).fetchall()
    tally: dict[str, dict[str, int]] = {}
    for row in rows:
        sender = str(row["sender"] or "").lower()
        if not sender:
            continue
        label = str(row["label"])
        tally.setdefault(sender, {})[label] = int(row["n"])
    priors: dict[str, str] = {}
    for sender, counts in tally.items():
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
            continue
        priors[sender] = ranked[0][0]
    return priors


# ---------------------------------------------------------------------------
# Web 账号与会话（登录页、个人看板）
# ---------------------------------------------------------------------------


def _parse_dt(value: object) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def _row_to_web_user(row: sqlite3.Row) -> WebUser:
    return WebUser(
        id=int(row["id"]),
        email=row["email"],
        password_hash=row["password_hash"],
        account_name=row["account_name"],
        imap_host=row["imap_host"],
        imap_port=int(row["imap_port"]),
        imap_folder=row["imap_folder"] or "INBOX",
        token_blob=row["email_token"],
        created_at=_parse_dt(row["created_at"]),
        last_login_at=_parse_dt(row["last_login_at"]),
    )


def _row_to_web_session(row: sqlite3.Row) -> WebSession:
    return WebSession(
        token_hash=row["token_hash"],
        user_id=int(row["user_id"]),
        created_at=_parse_dt(row["created_at"]),
        expires_at=_parse_dt(row["expires_at"]),
        flash=row["flash"] or "",
    )


def create_web_user(
    conn: sqlite3.Connection,
    *,
    email: str,
    password_hash: str,
    account_name: str,
    imap_host: str,
    imap_port: int,
    imap_folder: str = "INBOX",
    token_blob: str,
    created_at: str | None = None,
) -> int:
    """注册本站 Web 账号；password_hash 与 token_blob 均已是安全形态。"""
    with conn:
        cursor = conn.execute(
            """INSERT INTO web_users
                (email, password_hash, account_name, imap_host, imap_port,
                 imap_folder, email_token, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                email,
                password_hash,
                account_name,
                imap_host,
                imap_port,
                imap_folder,
                token_blob,
                created_at or _utcnow(),
            ),
        )
    return int(cursor.lastrowid)


def get_web_user_by_email(conn: sqlite3.Connection, email: str) -> WebUser | None:
    row = conn.execute("SELECT * FROM web_users WHERE email=?", (email,)).fetchone()
    return _row_to_web_user(row) if row else None


def get_web_user(conn: sqlite3.Connection, user_id: int) -> WebUser | None:
    row = conn.execute("SELECT * FROM web_users WHERE id=?", (user_id,)).fetchone()
    return _row_to_web_user(row) if row else None


def touch_web_user_login(conn: sqlite3.Connection, user_id: int) -> None:
    with conn:
        conn.execute(
            "UPDATE web_users SET last_login_at=? WHERE id=?", (_utcnow(), user_id)
        )


def update_web_user_credentials(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    password_hash: str | None = None,
    token_blob: str | None = None,
) -> None:
    """只在授权码验证通过后更新密码哈希与/或授权码密文。"""
    if password_hash is None and token_blob is None:
        return
    with conn:
        conn.execute(
            """UPDATE web_users
                  SET password_hash = COALESCE(?, password_hash),
                      email_token   = COALESCE(?, email_token)
                WHERE id=?""",
            (password_hash, token_blob, user_id),
        )
        if password_hash is not None:
            # 修改密码后，旧的「30 天免输入密码」设备令牌全部失效
            conn.execute("DELETE FROM web_password_remembers WHERE user_id=?", (user_id,))


def create_web_session(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    user_id: int,
    expires_at: str,
    created_at: str | None = None,
    flash: str | None = None,
) -> None:
    with conn:
        conn.execute(
            """INSERT INTO web_sessions(token_hash, user_id, created_at, expires_at, flash)
               VALUES (?, ?, ?, ?, ?)""",
            (token_hash, user_id, created_at or _utcnow(), expires_at, flash),
        )


def get_web_session(conn: sqlite3.Connection, token_hash: str) -> WebSession | None:
    row = conn.execute(
        "SELECT * FROM web_sessions WHERE token_hash=?", (token_hash,)
    ).fetchone()
    return _row_to_web_session(row) if row else None


def delete_web_session(conn: sqlite3.Connection, token_hash: str) -> None:
    with conn:
        conn.execute("DELETE FROM web_sessions WHERE token_hash=?", (token_hash,))


def purge_expired_web_sessions(conn: sqlite3.Connection, now: str | None = None) -> int:
    with conn:
        cursor = conn.execute(
            "DELETE FROM web_sessions WHERE expires_at <= ?", (now or _utcnow(),)
        )
    return int(cursor.rowcount)


def set_web_session_flash(conn: sqlite3.Connection, token_hash: str, message: str) -> None:
    with conn:
        conn.execute(
            "UPDATE web_sessions SET flash=? WHERE token_hash=?", (message, token_hash)
        )


def _row_to_auth_remember(row: sqlite3.Row) -> WebAuthRemember:
    return WebAuthRemember(
        token_hash=row["token_hash"],
        user_id=int(row["user_id"]),
        created_at=_parse_dt(row["created_at"]),
        expires_at=_parse_dt(row["expires_at"]),
    )


def create_auth_remember(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    user_id: int,
    expires_at: str,
    created_at: str | None = None,
) -> None:
    """保存「7 天内免输入授权码」的设备令牌（只存摘要）。"""
    with conn:
        conn.execute(
            """INSERT INTO web_auth_remembers(token_hash, user_id, created_at, expires_at)
               VALUES (?, ?, ?, ?)""",
            (token_hash, user_id, created_at or _utcnow(), expires_at),
        )


def get_auth_remember(conn: sqlite3.Connection, token_hash: str) -> WebAuthRemember | None:
    row = conn.execute(
        "SELECT * FROM web_auth_remembers WHERE token_hash=?", (token_hash,)
    ).fetchone()
    return _row_to_auth_remember(row) if row else None


def delete_auth_remember(conn: sqlite3.Connection, token_hash: str) -> None:
    with conn:
        conn.execute("DELETE FROM web_auth_remembers WHERE token_hash=?", (token_hash,))


def purge_expired_auth_remembers(conn: sqlite3.Connection, now: str | None = None) -> int:
    with conn:
        cursor = conn.execute(
            "DELETE FROM web_auth_remembers WHERE expires_at <= ?", (now or _utcnow(),)
        )
    return int(cursor.rowcount)


def _row_to_password_remember(row: sqlite3.Row) -> WebPasswordRemember:
    return WebPasswordRemember(
        token_hash=row["token_hash"],
        user_id=int(row["user_id"]),
        created_at=_parse_dt(row["created_at"]),
        expires_at=_parse_dt(row["expires_at"]),
    )


def create_password_remember(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    user_id: int,
    expires_at: str,
    created_at: str | None = None,
) -> None:
    """保存「30 天内免输入密码」的设备令牌（只存摘要）。"""
    with conn:
        conn.execute(
            """INSERT INTO web_password_remembers(token_hash, user_id, created_at, expires_at)
               VALUES (?, ?, ?, ?)""",
            (token_hash, user_id, created_at or _utcnow(), expires_at),
        )


def get_password_remember(conn: sqlite3.Connection, token_hash: str) -> WebPasswordRemember | None:
    row = conn.execute(
        "SELECT * FROM web_password_remembers WHERE token_hash=?", (token_hash,)
    ).fetchone()
    return _row_to_password_remember(row) if row else None


def delete_password_remember(conn: sqlite3.Connection, token_hash: str) -> None:
    with conn:
        conn.execute("DELETE FROM web_password_remembers WHERE token_hash=?", (token_hash,))


def purge_expired_password_remembers(conn: sqlite3.Connection, now: str | None = None) -> int:
    with conn:
        cursor = conn.execute(
            "DELETE FROM web_password_remembers WHERE expires_at <= ?", (now or _utcnow(),)
        )
    return int(cursor.rowcount)


def pop_web_session_flash(conn: sqlite3.Connection, token_hash: str) -> str:
    """读取并清空一次性提示消息。"""
    with conn:
        row = conn.execute(
            "SELECT flash FROM web_sessions WHERE token_hash=?", (token_hash,)
        ).fetchone()
        if row is None or not row["flash"]:
            return ""
        conn.execute(
            "UPDATE web_sessions SET flash=NULL WHERE token_hash=?", (token_hash,)
        )
        return str(row["flash"])


def get_email_owner(conn: sqlite3.Connection, email_id: int) -> tuple[str, str | None] | None:
    """查询邮件所属账号与接收时间，用于 Web 侧归属校验与定位日期。"""
    row = conn.execute(
        "SELECT account, received_at FROM emails WHERE id=?", (email_id,)
    ).fetchone()
    if row is None:
        return None
    return str(row["account"]), (str(row["received_at"]) if row["received_at"] else None)


def get_mail(conn: sqlite3.Connection, email_id: int) -> Mail | None:
    """按编号读取一封邮件（用于 .eml 导出等单封场景）。"""
    row = conn.execute("SELECT * FROM emails WHERE id=?", (int(email_id),)).fetchone()
    return _row_to_mail(row) if row is not None else None


# ---------------------------------------------------------------------------
# 智能解读（邮件解析智能体产出）
# ---------------------------------------------------------------------------

INSIGHT_COLUMNS = (
    "email_id, status, payload, model, input_hash, error, generated_at, updated_at"
)


def _parse_iso(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_to_insight(row: sqlite3.Row) -> MailInsight:
    """把 mail_insights 行还原为 MailInsight；payload 损坏时降级为失败记录。"""
    payload: dict = {}
    error = row["error"] or ""
    status = str(row["status"] or "ok")
    try:
        loaded = json.loads(row["payload"] or "{}")
        if isinstance(loaded, dict):
            payload = loaded
        else:
            raise ValueError("payload 不是 JSON 对象")
    except (TypeError, ValueError) as exc:
        error = error or f"解读数据损坏：{type(exc).__name__}"
        status = "failed"

    facts: list[InsightFact] = []
    raw_facts = payload.get("facts")
    if isinstance(raw_facts, list):
        for item in raw_facts:
            if isinstance(item, dict) and item.get("value"):
                facts.append(InsightFact(label=str(item.get("label") or "信息"), value=str(item["value"])))
    return MailInsight(
        email_id=int(row["email_id"]),
        status=status,
        summary=str(payload.get("summary") or ""),
        key_points=tuple(str(x) for x in payload.get("key_points") or () if str(x).strip()),
        actions=tuple(str(x) for x in payload.get("actions") or () if str(x).strip()),
        deadlines=tuple(str(x) for x in payload.get("deadlines") or () if str(x).strip()),
        facts=tuple(facts),
        urgency=str(payload.get("urgency") or "medium"),
        suggested_action=str(payload.get("suggested_action") or ""),
        model=row["model"] or "",
        error=error,
        input_hash=row["input_hash"] or "",
        generated_at=_parse_iso(row["generated_at"]),
        updated_at=_parse_iso(row["updated_at"]),
    )


def get_insights(conn: sqlite3.Connection, email_ids: list[int] | tuple[int, ...]) -> dict[int, MailInsight]:
    """批量读取邮件的智能解读，返回 {email_id: MailInsight}。"""
    ids = sorted({int(i) for i in email_ids if int(i) > 0})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT {INSIGHT_COLUMNS} FROM mail_insights WHERE email_id IN ({placeholders})",
        ids,
    ).fetchall()
    return {int(row["email_id"]): _row_to_insight(row) for row in rows}


def save_insight(conn: sqlite3.Connection, insight: MailInsight) -> None:
    """写入或覆盖一封邮件的智能解读（成功/失败都留痕，便于看板提示与重试）。"""
    payload = {
        "summary": insight.summary,
        "key_points": list(insight.key_points),
        "actions": list(insight.actions),
        "deadlines": list(insight.deadlines),
        "facts": [{"label": f.label, "value": f.value} for f in insight.facts],
        "urgency": insight.urgency,
        "suggested_action": insight.suggested_action,
    }
    now = _utcnow()
    with conn:
        conn.execute(
            f"""INSERT INTO mail_insights ({INSIGHT_COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email_id) DO UPDATE SET
                    status=excluded.status, payload=excluded.payload, model=excluded.model,
                    input_hash=excluded.input_hash, error=excluded.error,
                    generated_at=excluded.generated_at, updated_at=excluded.updated_at""",
            (
                insight.email_id,
                insight.status,
                json.dumps(payload, ensure_ascii=False),
                insight.model,
                insight.input_hash,
                insight.error,
                insight.generated_at.isoformat() if insight.generated_at else None,
                insight.updated_at.isoformat() if insight.updated_at else now,
            ),
        )


def list_insight_targets(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
) -> list[InsightTarget]:
    """列出已分类为重要/通知、可生成智能解读的邮件（按接收时间升序）。"""
    where = "label IN ('important', 'notice')"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    if email_ids is not None:
        ids = sorted({int(i) for i in email_ids})
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where += f" AND id IN ({placeholders})"
        params.extend(ids)
    if date:
        where += " AND substr(received_at, 1, 10) = ?"
        params.append(date)
    rows = conn.execute(
        f"SELECT * FROM emails WHERE {where} ORDER BY received_at ASC, id ASC", params
    ).fetchall()
    return [
        InsightTarget(email_id=int(row["id"]), label=str(row["label"]), mail=_row_to_mail(row))
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 商机（客户跟进智能体产出 + 用户跟进状态）
# ---------------------------------------------------------------------------

OPPORTUNITY_COLUMNS = (
    "email_id, status, is_opportunity, payload, stage, note, stage_updated_at, "
    "model, input_hash, error, generated_at, updated_at"
)

_STAGE_PRIORITY = {"high": 0, "medium": 1, "low": 2}


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


def _row_to_opportunity(row: sqlite3.Row) -> Opportunity:
    """把 opportunities 行还原为 Opportunity；payload 损坏时降级为失败记录。"""
    payload: dict = {}
    error = row["error"] or ""
    status = str(row["status"] or "ok")
    try:
        loaded = json.loads(row["payload"] or "{}")
        if isinstance(loaded, dict):
            payload = loaded
        else:
            raise ValueError("payload 不是 JSON 对象")
    except (TypeError, ValueError) as exc:
        error = error or f"商机数据损坏：{type(exc).__name__}"
        status = "failed"

    timeline: list[OpportunityTimelineItem] = []
    raw_timeline = payload.get("timeline")
    if isinstance(raw_timeline, list):
        for item in raw_timeline:
            if isinstance(item, dict) and (item.get("when") or item.get("what")):
                timeline.append(
                    OpportunityTimelineItem(
                        when=str(item.get("when") or ""), what=str(item.get("what") or "")
                    )
                )

    category = str(payload.get("category") or "")
    if category not in OPPORTUNITY_CATEGORIES:
        category = ""
    priority = str(payload.get("priority") or "medium")
    if priority not in PRIORITY_LABELS:
        priority = "medium"
    risk_level = str(payload.get("risk_level") or "low")
    if risk_level not in RISK_LABELS:
        risk_level = "low"
    stage = str(row["stage"] or "new")
    if stage not in OPPORTUNITY_STAGES:
        stage = "new"

    return Opportunity(
        email_id=int(row["email_id"]),
        status=status,
        is_opportunity=bool(row["is_opportunity"]) and status == "ok",
        reason=str(payload.get("reason") or ""),
        category=category,
        opportunity_type=str(payload.get("opportunity_type") or ""),
        counterparty=str(payload.get("counterparty") or ""),
        contact_name=str(payload.get("contact_name") or ""),
        contact_info=str(payload.get("contact_info") or ""),
        summary=str(payload.get("summary") or ""),
        key_points=_string_tuple(payload.get("key_points")),
        timeline=tuple(timeline),
        amount=str(payload.get("amount") or ""),
        priority=priority,
        risk_level=risk_level,
        risk_notes=_string_tuple(payload.get("risk_notes")),
        next_action=str(payload.get("next_action") or ""),
        follow_up_date=str(payload.get("follow_up_date") or ""),
        stage=stage,
        note=str(row["note"] or ""),
        model=row["model"] or "",
        error=error,
        input_hash=row["input_hash"] or "",
        generated_at=_parse_iso(row["generated_at"]),
        updated_at=_parse_iso(row["updated_at"]),
        stage_updated_at=_parse_iso(row["stage_updated_at"]),
    )


def get_opportunities(
    conn: sqlite3.Connection, email_ids: list[int] | tuple[int, ...]
) -> dict[int, Opportunity]:
    """批量读取邮件的商机识别结果（成功、非商机、失败都返回），按 email_id 索引。"""
    ids = sorted({int(i) for i in email_ids if int(i) > 0})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT {OPPORTUNITY_COLUMNS} FROM opportunities WHERE email_id IN ({placeholders})",
        ids,
    ).fetchall()
    return {int(row["email_id"]): _row_to_opportunity(row) for row in rows}


def save_opportunity(conn: sqlite3.Connection, opportunity: Opportunity) -> None:
    """写入或覆盖一封邮件的商机识别结果。

    重新识别时若新旧都是商机，保留用户维护的 stage / note / stage_updated_at；
    否则重置为新记录的默认值。
    """
    payload = {
        "is_opportunity": bool(opportunity.is_opportunity),
        "reason": opportunity.reason,
        "category": opportunity.category,
        "opportunity_type": opportunity.opportunity_type,
        "counterparty": opportunity.counterparty,
        "contact_name": opportunity.contact_name,
        "contact_info": opportunity.contact_info,
        "summary": opportunity.summary,
        "key_points": list(opportunity.key_points),
        "timeline": [{"when": item.when, "what": item.what} for item in opportunity.timeline],
        "amount": opportunity.amount,
        "priority": opportunity.priority,
        "risk_level": opportunity.risk_level,
        "risk_notes": list(opportunity.risk_notes),
        "next_action": opportunity.next_action,
        "follow_up_date": opportunity.follow_up_date,
    }
    now = _utcnow()
    is_opportunity = 1 if opportunity.status == "ok" and opportunity.is_opportunity else 0
    with conn:
        conn.execute(
            f"""INSERT INTO opportunities ({OPPORTUNITY_COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email_id) DO UPDATE SET
                    status=excluded.status,
                    is_opportunity=excluded.is_opportunity,
                    payload=excluded.payload,
                    stage=CASE WHEN opportunities.is_opportunity=1 AND excluded.is_opportunity=1
                               THEN opportunities.stage ELSE excluded.stage END,
                    note=CASE WHEN opportunities.is_opportunity=1 AND excluded.is_opportunity=1
                              THEN opportunities.note ELSE excluded.note END,
                    stage_updated_at=CASE WHEN opportunities.is_opportunity=1 AND excluded.is_opportunity=1
                                          THEN opportunities.stage_updated_at ELSE excluded.stage_updated_at END,
                    model=excluded.model,
                    input_hash=excluded.input_hash,
                    error=excluded.error,
                    generated_at=excluded.generated_at,
                    updated_at=excluded.updated_at""",
            (
                opportunity.email_id,
                opportunity.status,
                is_opportunity,
                json.dumps(payload, ensure_ascii=False),
                opportunity.stage or "new",
                opportunity.note or "",
                opportunity.stage_updated_at.isoformat() if opportunity.stage_updated_at else None,
                opportunity.model,
                opportunity.input_hash,
                opportunity.error,
                opportunity.generated_at.isoformat() if opportunity.generated_at else None,
                opportunity.updated_at.isoformat() if opportunity.updated_at else now,
            ),
        )


def list_opportunity_targets(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
) -> list[OpportunityTarget]:
    """列出可做商机识别的邮件：全部已同步邮件（不限分类标签），按接收时间升序。"""
    where = "1=1"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    if email_ids is not None:
        ids = sorted({int(i) for i in email_ids})
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where += f" AND id IN ({placeholders})"
        params.extend(ids)
    if date:
        where += " AND substr(received_at, 1, 10) = ?"
        params.append(date)
    rows = conn.execute(
        f"SELECT * FROM emails WHERE {where} ORDER BY received_at ASC, id ASC", params
    ).fetchall()
    return [
        OpportunityTarget(
            email_id=int(row["id"]), label=str(row["label"] or ""), mail=_row_to_mail(row)
        )
        for row in rows
    ]


def _opportunity_view_key(view: OpportunityView) -> tuple:
    opp = view.opportunity
    active = opp.stage in ACTIVE_STAGES
    received = view.mail.received_at.timestamp() if view.mail.received_at else 0.0
    if not active:
        return (1, 0, "", -received)
    return (
        0,
        _STAGE_PRIORITY.get(opp.priority, 1),
        opp.follow_up_date or "9999-99-99",
        -received,
    )


def list_opportunity_views(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    include_inactive: bool = True,
    dates: list[str] | None = None,
) -> list[OpportunityView]:
    """列出识别为商机的记录及其来源邮件：活跃在前（按优先级、跟进日期），关闭在后。"""
    sql = (
        "SELECT o.* FROM opportunities o JOIN emails e ON e.id = o.email_id "
        "WHERE o.status = 'ok' AND o.is_opportunity = 1"
    )
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    if dates is not None:
        if not dates:
            return []
        placeholders = ",".join("?" for _ in dates)
        sql += f" AND substr(e.received_at, 1, 10) IN ({placeholders})"
        params.extend(dates)
    if not include_inactive:
        stages = list(ACTIVE_STAGES)
        placeholders = ",".join("?" for _ in stages)
        sql += f" AND o.stage IN ({placeholders})"
        params.extend(stages)
    rows = conn.execute(sql, params).fetchall()
    opportunities = {
        int(row["email_id"]): _row_to_opportunity(row) for row in rows
    }
    if not opportunities:
        return []
    ids = sorted(opportunities)
    placeholders = ",".join("?" for _ in ids)
    mail_rows = conn.execute(
        f"SELECT * FROM emails WHERE id IN ({placeholders})", ids
    ).fetchall()
    views = [
        OpportunityView(opportunity=opportunities[int(row["id"])], mail=_row_to_mail(row))
        for row in mail_rows
        if int(row["id"]) in opportunities
    ]
    views.sort(key=_opportunity_view_key)
    return views


def update_opportunity_stage(
    conn: sqlite3.Connection,
    email_id: int,
    *,
    stage: str,
    note: str | None = None,
) -> bool:
    """更新一条商机的跟进状态与备注；记录不存在或不是商机时返回 False。"""
    if stage not in OPPORTUNITY_STAGES:
        raise ValueError(f"跟进状态非法：{stage}")
    now = _utcnow()
    with conn:
        cursor = conn.execute(
            """UPDATE opportunities
               SET stage = ?, note = COALESCE(?, note), stage_updated_at = ?
               WHERE email_id = ? AND status = 'ok' AND is_opportunity = 1""",
            (stage, note, now, int(email_id)),
        )
        return cursor.rowcount > 0


def opportunity_stage_counts(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    dates: list[str] | None = None,
) -> dict[str, int]:
    """按跟进状态统计商机数量（只含 status=ok 且 is_opportunity=1 的记录）。"""
    counts = {stage: 0 for stage in OPPORTUNITY_STAGES}
    sql = (
        "SELECT o.stage AS stage, COUNT(*) AS n FROM opportunities o "
        "JOIN emails e ON e.id = o.email_id "
        "WHERE o.status = 'ok' AND o.is_opportunity = 1"
    )
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    if dates is not None:
        if not dates:
            return counts
        placeholders = ",".join("?" for _ in dates)
        sql += f" AND substr(e.received_at, 1, 10) IN ({placeholders})"
        params.extend(dates)
    sql += " GROUP BY o.stage"
    for row in conn.execute(sql, params).fetchall():
        stage = str(row["stage"] or "new")
        if stage in counts:
            counts[stage] += int(row["n"])
    return counts


def count_active_opportunities(
    conn: sqlite3.Connection, *, accounts: list[str] | None = None
) -> int:
    """活跃商机数（待跟进 + 跟进中），用于顶栏徽标。"""
    counts = opportunity_stage_counts(conn, accounts=accounts)
    return sum(counts[stage] for stage in ACTIVE_STAGES)


def list_failed_opportunity_ids(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    dates: list[str] | None = None,
) -> list[int]:
    """列出商机识别失败的邮件编号（供商机页「重新识别失败邮件」重试）。"""
    sql = (
        "SELECT o.email_id AS email_id FROM opportunities o "
        "JOIN emails e ON e.id = o.email_id WHERE o.status = 'failed'"
    )
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    if dates is not None:
        if not dates:
            return []
        placeholders = ",".join("?" for _ in dates)
        sql += f" AND substr(e.received_at, 1, 10) IN ({placeholders})"
        params.extend(dates)
    sql += " ORDER BY o.email_id ASC"
    return [int(row["email_id"]) for row in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------------
# 回复草稿（邮件生成智能体产出 + 用户编辑）
# ---------------------------------------------------------------------------

DRAFT_COLUMNS = (
    "email_id, status, subject, body, key_points, cautions, tone, intent, "
    "model, input_hash, error, generated_at, updated_at"
)


def _json_str_tuple(value: object) -> tuple[str, ...]:
    loaded = json.loads(value or "[]")
    if not isinstance(loaded, list):
        raise ValueError("不是字符串数组")
    return tuple(str(item) for item in loaded if str(item).strip())


def _row_to_draft(row: sqlite3.Row) -> EmailDraft:
    """把 email_drafts 行还原为 EmailDraft；要点/注意事项 JSON 损坏时降级为失败记录。"""
    error = row["error"] or ""
    status = str(row["status"] or "ok")
    try:
        key_points = _json_str_tuple(row["key_points"])
        cautions = _json_str_tuple(row["cautions"])
    except (TypeError, ValueError) as exc:
        error = error or f"草稿数据损坏：{type(exc).__name__}"
        status = "failed"
        key_points, cautions = (), ()
    tone = str(row["tone"] or "formal")
    if tone not in DRAFT_TONES:
        tone = "formal"
    return EmailDraft(
        email_id=int(row["email_id"]),
        status=status,
        subject=str(row["subject"] or ""),
        body=str(row["body"] or ""),
        key_points=key_points,
        cautions=cautions,
        tone=tone,
        intent=str(row["intent"] or ""),
        model=row["model"] or "",
        error=error,
        input_hash=row["input_hash"] or "",
        generated_at=_parse_iso(row["generated_at"]),
        updated_at=_parse_iso(row["updated_at"]),
    )


def get_drafts(
    conn: sqlite3.Connection, email_ids: list[int] | tuple[int, ...]
) -> dict[int, EmailDraft]:
    """批量读取邮件的回复草稿（成功与失败都返回），按 email_id 索引。"""
    ids = sorted({int(i) for i in email_ids if int(i) > 0})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT {DRAFT_COLUMNS} FROM email_drafts WHERE email_id IN ({placeholders})",
        ids,
    ).fetchall()
    return {int(row["email_id"]): _row_to_draft(row) for row in rows}


def save_draft(conn: sqlite3.Connection, draft: EmailDraft) -> None:
    """写入或覆盖一封邮件的回复草稿（模型生成结果；用户编辑走 update_draft_content）。"""
    now = _utcnow()
    with conn:
        conn.execute(
            f"""INSERT INTO email_drafts ({DRAFT_COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email_id) DO UPDATE SET
                    status=excluded.status,
                    subject=excluded.subject,
                    body=excluded.body,
                    key_points=excluded.key_points,
                    cautions=excluded.cautions,
                    tone=excluded.tone,
                    intent=excluded.intent,
                    model=excluded.model,
                    input_hash=excluded.input_hash,
                    error=excluded.error,
                    generated_at=excluded.generated_at,
                    updated_at=excluded.updated_at""",
            (
                int(draft.email_id),
                draft.status,
                draft.subject,
                draft.body,
                json.dumps(list(draft.key_points), ensure_ascii=False),
                json.dumps(list(draft.cautions), ensure_ascii=False),
                draft.tone if draft.tone in DRAFT_TONES else "formal",
                draft.intent,
                draft.model,
                draft.input_hash,
                draft.error,
                draft.generated_at.isoformat() if draft.generated_at else None,
                draft.updated_at.isoformat() if draft.updated_at else now,
            ),
        )


def update_draft_content(
    conn: sqlite3.Connection, email_id: int, *, subject: str, body: str
) -> bool:
    """保存用户对草稿主题/正文的编辑；草稿不存在或生成失败时返回 False。"""
    with conn:
        cursor = conn.execute(
            """UPDATE email_drafts SET subject = ?, body = ?, updated_at = ?
               WHERE email_id = ? AND status = 'ok'""",
            (subject, body, _utcnow(), int(email_id)),
        )
        return cursor.rowcount > 0


def delete_draft(conn: sqlite3.Connection, email_id: int) -> bool:
    """删除一封邮件的回复草稿；记录不存在时返回 False。"""
    with conn:
        cursor = conn.execute(
            "DELETE FROM email_drafts WHERE email_id = ?", (int(email_id),)
        )
        return cursor.rowcount > 0


def list_draft_targets(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
) -> list[DraftTarget]:
    """列出可起草回复的邮件：全部已同步邮件（不限分类标签），按接收时间升序。"""
    where = "1=1"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    if email_ids is not None:
        ids = sorted({int(i) for i in email_ids})
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where += f" AND id IN ({placeholders})"
        params.extend(ids)
    if date:
        where += " AND substr(received_at, 1, 10) = ?"
        params.append(date)
    rows = conn.execute(
        f"SELECT * FROM emails WHERE {where} ORDER BY received_at ASC, id ASC", params
    ).fetchall()
    return [
        DraftTarget(
            email_id=int(row["id"]), label=str(row["label"] or ""), mail=_row_to_mail(row)
        )
        for row in rows
    ]


def list_draft_views(
    conn: sqlite3.Connection, *, accounts: list[str] | None = None
) -> list[DraftView]:
    """列出当前账号生成成功的回复草稿及来源邮件，最近更新的在前。"""
    sql = "SELECT d.* FROM email_drafts d JOIN emails e ON e.id = d.email_id WHERE d.status = 'ok'"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    rows = conn.execute(sql, params).fetchall()
    drafts = {int(row["email_id"]): _row_to_draft(row) for row in rows}
    if not drafts:
        return []
    ids = sorted(drafts)
    placeholders = ",".join("?" for _ in ids)
    mail_rows = conn.execute(
        f"SELECT * FROM emails WHERE id IN ({placeholders})", ids
    ).fetchall()
    views = [
        DraftView(draft=drafts[int(row["id"])], mail=_row_to_mail(row))
        for row in mail_rows
        if int(row["id"]) in drafts
    ]
    views.sort(
        key=lambda v: (
            v.draft.updated_at.timestamp() if v.draft.updated_at else 0.0,
            v.draft.email_id,
        ),
        reverse=True,
    )
    return views


# ---------------------------------------------------------------------------
# 风险评估（风险评估智能体产出）
# ---------------------------------------------------------------------------

RISK_COLUMNS = (
    "email_id, status, level, payload, model, input_hash, error, generated_at, updated_at"
)


def _row_to_risk(row: sqlite3.Row) -> RiskAssessment:
    """把 email_risks 行还原为 RiskAssessment；payload 损坏或等级非法时降级。"""
    payload: dict = {}
    error = row["error"] or ""
    status = str(row["status"] or "ok")
    try:
        loaded = json.loads(row["payload"] or "{}")
        if isinstance(loaded, dict):
            payload = loaded
        else:
            raise ValueError("payload 不是 JSON 对象")
    except (TypeError, ValueError) as exc:
        error = error or f"风险数据损坏：{type(exc).__name__}"
        status = "failed"

    level = str(row["level"] or "low")
    if level not in RISK_LABELS:
        level = "low"
    raw_cats = payload.get("categories")
    categories: tuple[str, ...] = ()
    if isinstance(raw_cats, list):
        seen: list[str] = []
        for item in raw_cats:
            key = str(item)
            if key in RISK_CATEGORIES and key not in seen:
                seen.append(key)
            if len(seen) >= 3:
                break
        categories = tuple(seen)
    return RiskAssessment(
        email_id=int(row["email_id"]),
        status=status,
        level=level,
        categories=categories,
        summary=str(payload.get("summary") or ""),
        evidences=_string_tuple(payload.get("evidences")),
        advice=_string_tuple(payload.get("advice")),
        model=row["model"] or "",
        error=error,
        input_hash=row["input_hash"] or "",
        generated_at=_parse_iso(row["generated_at"]),
        updated_at=_parse_iso(row["updated_at"]),
    )


def get_risks(
    conn: sqlite3.Connection, email_ids: list[int] | tuple[int, ...]
) -> dict[int, RiskAssessment]:
    """批量读取邮件的风险评估（成功与失败都返回），按 email_id 索引。"""
    ids = sorted({int(i) for i in email_ids if int(i) > 0})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT {RISK_COLUMNS} FROM email_risks WHERE email_id IN ({placeholders})", ids
    ).fetchall()
    return {int(row["email_id"]): _row_to_risk(row) for row in rows}


def save_risk(conn: sqlite3.Connection, risk: RiskAssessment) -> None:
    """写入或覆盖一封邮件的风险评估（成功/失败都留痕，便于页面提示与重试）。"""
    payload = {
        "categories": list(risk.categories),
        "summary": risk.summary,
        "evidences": list(risk.evidences),
        "advice": list(risk.advice),
    }
    level = risk.level if risk.level in RISK_LABELS else "low"
    now = _utcnow()
    with conn:
        conn.execute(
            f"""INSERT INTO email_risks ({RISK_COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email_id) DO UPDATE SET
                    status=excluded.status,
                    level=excluded.level,
                    payload=excluded.payload,
                    model=excluded.model,
                    input_hash=excluded.input_hash,
                    error=excluded.error,
                    generated_at=excluded.generated_at,
                    updated_at=excluded.updated_at""",
            (
                int(risk.email_id),
                risk.status,
                level,
                json.dumps(payload, ensure_ascii=False),
                risk.model,
                risk.input_hash,
                risk.error,
                risk.generated_at.isoformat() if risk.generated_at else None,
                risk.updated_at.isoformat() if risk.updated_at else now,
            ),
        )


def list_risk_targets(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
) -> list[RiskTarget]:
    """列出可做风险评估的邮件：全部已同步邮件（不限分类标签），按接收时间升序。"""
    where = "1=1"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    if email_ids is not None:
        ids = sorted({int(i) for i in email_ids})
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where += f" AND id IN ({placeholders})"
        params.extend(ids)
    if date:
        where += " AND substr(received_at, 1, 10) = ?"
        params.append(date)
    rows = conn.execute(
        f"SELECT * FROM emails WHERE {where} ORDER BY received_at ASC, id ASC", params
    ).fetchall()
    return [
        RiskTarget(email_id=int(row["id"]), label=str(row["label"] or ""), mail=_row_to_mail(row))
        for row in rows
    ]


def _risk_view_key(view: RiskView) -> tuple:
    received = view.mail.received_at.timestamp() if view.mail.received_at else 0.0
    return (
        RISK_LEVEL_RANK.get(view.risk.level, 2),
        -received,
        -view.risk.email_id,
    )


def list_risk_views(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    level: str | None = None,
    dates: list[str] | None = None,
) -> list[RiskView]:
    """列出评估成功的风险记录及来源邮件：高风险在前，同级按接收时间从新到旧。

    dates 非 None 时只包含来源邮件接收日期在该集合内的记录（用于“最近 N 天”）。
    """
    sql = "SELECT r.* FROM email_risks r JOIN emails e ON e.id = r.email_id WHERE r.status = 'ok'"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    if dates is not None:
        if not dates:
            return []
        placeholders = ",".join("?" for _ in dates)
        sql += f" AND substr(e.received_at, 1, 10) IN ({placeholders})"
        params.extend(dates)
    if level:
        if level not in RISK_LABELS:
            return []
        sql += " AND r.level = ?"
        params.append(level)
    rows = conn.execute(sql, params).fetchall()
    risks = {int(row["email_id"]): _row_to_risk(row) for row in rows}
    if not risks:
        return []
    ids = sorted(risks)
    placeholders = ",".join("?" for _ in ids)
    mail_rows = conn.execute(
        f"SELECT * FROM emails WHERE id IN ({placeholders})", ids
    ).fetchall()
    views = [
        RiskView(risk=risks[int(row["id"])], mail=_row_to_mail(row))
        for row in mail_rows
        if int(row["id"]) in risks
    ]
    views.sort(key=_risk_view_key)
    return views


def list_failed_risk_ids(
    conn: sqlite3.Connection,
    *,
    accounts: list[str] | None = None,
    dates: list[str] | None = None,
) -> list[int]:
    """列出风险评估失败的邮件编号（供风险页「重新评估失败邮件」重试）。"""
    sql = (
        "SELECT r.email_id AS email_id FROM email_risks r "
        "JOIN emails e ON e.id = r.email_id WHERE r.status = 'failed'"
    )
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    if dates is not None:
        if not dates:
            return []
        placeholders = ",".join("?" for _ in dates)
        sql += f" AND substr(e.received_at, 1, 10) IN ({placeholders})"
        params.extend(dates)
    sql += " ORDER BY r.email_id ASC"
    return [int(row["email_id"]) for row in conn.execute(sql, params).fetchall()]


def count_high_risks(
    conn: sqlite3.Connection, *, accounts: list[str] | None = None
) -> int:
    """高风险邮件数（仅评估成功且等级为 high），用于顶栏与提示。"""
    sql = (
        "SELECT COUNT(*) AS n FROM email_risks r JOIN emails e ON e.id = r.email_id "
        "WHERE r.status = 'ok' AND r.level = 'high'"
    )
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        sql += f" AND e.account IN ({placeholders})"
        params.extend(accounts)
    row = conn.execute(sql, params).fetchone()
    return int(row["n"]) if row is not None else 0


def recent_mail_dates(
    conn: sqlite3.Connection,
    days: int = 5,
    *,
    accounts: list[str] | None = None,
) -> list[str]:
    """最近 N 个有邮件记录的接收日期（升序），用于看板、风险页与商机页的“近 N 天”口径。"""
    if days < 1:
        raise ValueError(f"days 必须 >= 1，实际：{days}")
    where = "received_at IS NOT NULL AND received_at <> ''"
    params: list[object] = []
    if accounts:
        placeholders = ",".join("?" for _ in accounts)
        where += f" AND account IN ({placeholders})"
        params.extend(accounts)
    rows = conn.execute(
        f"""SELECT DISTINCT substr(received_at, 1, 10) AS d FROM emails
            WHERE {where}
            ORDER BY d DESC LIMIT ?""",
        [*params, days],
    ).fetchall()
    dates = [str(row[0]) for row in rows if row[0]]
    return list(reversed(dates))
