"""数据库建表与版本升级脚本。

版本号记录在库内 meta 表，升级时按版本依次执行；每个脚本用 IF NOT EXISTS，
因此升级幂等，不手工改表。
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 9

#: 每个元素为 (版本号, 该版本的建表语句元组)。按版本依次执行。
MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            """CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS emails (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                account       TEXT    NOT NULL,
                uid           INTEGER NOT NULL,
                message_id    TEXT    NOT NULL,
                sender        TEXT,
                sender_domain TEXT,
                subject       TEXT,
                received_at   TEXT,
                body_snippet  TEXT,
                has_attachment INTEGER NOT NULL DEFAULT 0,
                raw_size      INTEGER NOT NULL DEFAULT 0,
                label         TEXT,
                confidence    REAL,
                source        TEXT,
                reason        TEXT,
                needs_review  INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT    NOT NULL,
                UNIQUE(account, message_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_emails_received
                ON emails(received_at)""",
            """CREATE INDEX IF NOT EXISTS idx_emails_domain
                ON emails(sender_domain)""",
            """CREATE TABLE IF NOT EXISTS daily_stats (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL,
                account    TEXT NOT NULL,
                total      INTEGER NOT NULL DEFAULT 0,
                spam       INTEGER NOT NULL DEFAULT 0,
                promo      INTEGER NOT NULL DEFAULT 0,
                notice     INTEGER NOT NULL DEFAULT 0,
                important  INTEGER NOT NULL DEFAULT 0,
                by_domain  TEXT NOT NULL DEFAULT '{}',
                by_hour    TEXT NOT NULL DEFAULT '{}',
                UNIQUE(date, account)
            )""",
            """CREATE TABLE IF NOT EXISTS sync_state (
                account    TEXT PRIMARY KEY,
                uid        INTEGER NOT NULL DEFAULT 0,
                synced_at  TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS run_records (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at   TEXT NOT NULL,
                finished_at  TEXT,
                fetched      INTEGER NOT NULL DEFAULT 0,
                inserted     INTEGER NOT NULL DEFAULT 0,
                failed       INTEGER NOT NULL DEFAULT 0,
                rule_hits    INTEGER NOT NULL DEFAULT 0,
                llm_calls    INTEGER NOT NULL DEFAULT 0,
                llm_tokens   INTEGER NOT NULL DEFAULT 0,
                duration_ms  INTEGER NOT NULL DEFAULT 0,
                exit_code    INTEGER NOT NULL DEFAULT 0,
                errors       TEXT NOT NULL DEFAULT '[]'
            )""",
            """CREATE TABLE IF NOT EXISTS reviews (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                email_id     INTEGER NOT NULL,
                human_label  TEXT,
                note         TEXT,
                reviewed_at  TEXT,
                UNIQUE(email_id)
            )""",
        ),
    ),
    (
        2,
        (
            # Web 登录账号：一个邮箱对应一个本站账号；密码只存 PBKDF2 哈希，
            # 邮箱授权码只存密文（密钥在 data/web_secret.key，不入库、不写日志）。
            """CREATE TABLE IF NOT EXISTS web_users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                email         TEXT    NOT NULL UNIQUE,
                password_hash TEXT    NOT NULL,
                account_name  TEXT    NOT NULL,
                imap_host     TEXT    NOT NULL,
                imap_port     INTEGER NOT NULL,
                imap_folder   TEXT    NOT NULL DEFAULT 'INBOX',
                email_token   TEXT    NOT NULL,
                created_at    TEXT    NOT NULL,
                last_login_at TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS web_sessions (
                token_hash TEXT    PRIMARY KEY,
                user_id    INTEGER NOT NULL REFERENCES web_users(id) ON DELETE CASCADE,
                created_at TEXT    NOT NULL,
                expires_at TEXT    NOT NULL,
                flash      TEXT
            )""",
            """CREATE INDEX IF NOT EXISTS idx_web_sessions_user
                ON web_sessions(user_id)""",
        ),
    ),
    (
        3,
        (
            # 智能解读：邮件解析智能体的结构化产出，每封邮件一条（失败也留痕便于重试）。
            # payload 为 JSON：summary/key_points/actions/deadlines/facts/urgency/suggested_action。
            """CREATE TABLE IF NOT EXISTS mail_insights (
                email_id     INTEGER PRIMARY KEY REFERENCES emails(id) ON DELETE CASCADE,
                status       TEXT    NOT NULL DEFAULT 'ok',
                payload      TEXT    NOT NULL DEFAULT '{}',
                model        TEXT    NOT NULL DEFAULT '',
                input_hash   TEXT    NOT NULL DEFAULT '',
                error        TEXT    NOT NULL DEFAULT '',
                generated_at TEXT,
                updated_at   TEXT    NOT NULL
            )""",
        ),
    ),
    (
        4,
        (
            # 商机识别（客户跟进智能体）：每封已同步邮件一条（非商机也留痕避免重复调用）。
            # payload 为 JSON：is_opportunity/reason/category/opportunity_type/counterparty/
            # contact_name/contact_info/summary/key_points/timeline/amount/priority/
            # risk_level/risk_notes/next_action/follow_up_date；stage/note 为用户维护的跟进状态。
            """CREATE TABLE IF NOT EXISTS opportunities (
                email_id         INTEGER PRIMARY KEY REFERENCES emails(id) ON DELETE CASCADE,
                status           TEXT    NOT NULL DEFAULT 'ok',
                is_opportunity   INTEGER NOT NULL DEFAULT 0,
                payload          TEXT    NOT NULL DEFAULT '{}',
                stage            TEXT    NOT NULL DEFAULT 'new',
                note             TEXT    NOT NULL DEFAULT '',
                stage_updated_at TEXT,
                model            TEXT    NOT NULL DEFAULT '',
                input_hash       TEXT    NOT NULL DEFAULT '',
                error            TEXT    NOT NULL DEFAULT '',
                generated_at     TEXT,
                updated_at       TEXT    NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_opportunities_flag
                ON opportunities(is_opportunity, status)""",
        ),
    ),
    (
        5,
        (
            # 登录增强：设备端「保存授权码 7 天」令牌（Cookie 带随机令牌，库里只存 SHA-256 摘要）
            # 与「30 天内免输入密码」无关的会话时长由 web_sessions.expires_at 决定。
            """CREATE TABLE IF NOT EXISTS web_auth_remembers (
                token_hash TEXT PRIMARY KEY,
                user_id    INTEGER NOT NULL REFERENCES web_users(id) ON DELETE CASCADE,
                created_at TEXT    NOT NULL,
                expires_at TEXT    NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_web_auth_remembers_user
                ON web_auth_remembers(user_id)""",
        ),
    ),
    (
        6,
        (
            # 登录增强：「30 天内免输入密码」设备令牌（Cookie 带随机令牌，库里只存 SHA-256 摘要）。
            # 与 web_auth_remembers 同构，但用于跳过密码输入，有效期 30 天。
            """CREATE TABLE IF NOT EXISTS web_password_remembers (
                token_hash TEXT PRIMARY KEY,
                user_id    INTEGER NOT NULL REFERENCES web_users(id) ON DELETE CASCADE,
                created_at TEXT    NOT NULL,
                expires_at TEXT    NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_web_password_remembers_user
                ON web_password_remembers(user_id)""",
        ),
    ),
    (
        7,
        (
            # 分类特征：附件名、邮件头认证结果（SPF/DKIM/DMARC）、加密压缩包标记
            "ALTER TABLE emails ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE emails ADD COLUMN auth_result TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE emails ADD COLUMN encrypted_archive INTEGER NOT NULL DEFAULT 0",
        ),
    ),
    (
        8,
        (
            # 回复草稿（邮件生成智能体）：每封邮件一份草稿（按需生成，不随同步自动触发）。
            # 主题 / 正文可由用户在草稿页编辑；key_points / cautions 存 JSON 字符串数组。
            """CREATE TABLE IF NOT EXISTS email_drafts (
                email_id     INTEGER PRIMARY KEY REFERENCES emails(id) ON DELETE CASCADE,
                status       TEXT    NOT NULL DEFAULT 'ok',
                subject      TEXT    NOT NULL DEFAULT '',
                body         TEXT    NOT NULL DEFAULT '',
                key_points   TEXT    NOT NULL DEFAULT '[]',
                cautions     TEXT    NOT NULL DEFAULT '[]',
                tone         TEXT    NOT NULL DEFAULT 'formal',
                intent       TEXT    NOT NULL DEFAULT '',
                model        TEXT    NOT NULL DEFAULT '',
                input_hash   TEXT    NOT NULL DEFAULT '',
                error        TEXT    NOT NULL DEFAULT '',
                generated_at TEXT,
                updated_at   TEXT    NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_email_drafts_status
                ON email_drafts(status, updated_at)""",
        ),
    ),
    (
        9,
        (
            # 风险评估（风险评估智能体）：每封已同步邮件一条（失败也留痕便于重试）。
            # payload 为 JSON：categories/summary/evidences/advice；level 为 high/medium/low。
            """CREATE TABLE IF NOT EXISTS email_risks (
                email_id     INTEGER PRIMARY KEY REFERENCES emails(id) ON DELETE CASCADE,
                status       TEXT    NOT NULL DEFAULT 'ok',
                level        TEXT    NOT NULL DEFAULT 'low',
                payload      TEXT    NOT NULL DEFAULT '{}',
                model        TEXT    NOT NULL DEFAULT '',
                input_hash   TEXT    NOT NULL DEFAULT '',
                error        TEXT    NOT NULL DEFAULT '',
                generated_at TEXT,
                updated_at   TEXT    NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_email_risks_level
                ON email_risks(level, status)""",
        ),
    ),
)


def current_version(conn: sqlite3.Connection) -> int:
    """读取库内版本号；未初始化的库返回 0。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    return int(row[0]) if row else 0


def migrate(conn: sqlite3.Connection) -> int:
    """按版本依次执行迁移，返回升级后的版本号。

    调用方应包裹在事务中。已执行过的版本会跳过，重复调用无副作用。
    """
    version = current_version(conn)
    for target, statements in MIGRATIONS:
        if target <= version:
            continue
        for sql in statements:
            conn.execute(sql)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(target),),
        )
        version = target
    return version
