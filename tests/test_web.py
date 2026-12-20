"""Web 网站测试：登录页、注册/登录、个人看板、隔离、同步、复核、退出与会话。

全部离线：IMAP 校验用注入的桩函数，邮件采集用 monkeypatch 的 fetcher.fetch，
分类器用桩件，HTTP 通过真实回环服务器 + 手工 Cookie 客户端验证。
"""

from __future__ import annotations

import http.client
import re
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from mailwatch import cli, store, web, webauth
from mailwatch.config import ConfigSnapshot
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
RULES = {
    "spam_keywords": ["代开发票"],
    "important_patterns": ["账单"],
    "whitelist_domains": ["example-bank.com"],
    "blacklist_domains": ["spam-sender.example"],
    "promo_markers": ["退订"],
    "confidence_threshold": 0.7,
}
PASSWORD = "MailPass@123"
AUTH_CODE = "good-code"

_CSRF_RE = re.compile(r'name="csrf" value="([^"]+)"')


class FakeImap:
    """注入的 IMAP 登录校验桩：拒绝 fail_tokens 中的授权码，记录每次调用。"""

    def __init__(self, fail_tokens: tuple[str, ...] = ("bad-code",)):
        self.calls: list[Account] = []
        self.fail_tokens = set(fail_tokens)

    def __call__(self, account: Account) -> None:
        self.calls.append(account)
        if account.token in self.fail_tokens:
            raise RuntimeError("IMAP 登录被拒绝")


class Browser:
    """最小 Cookie 客户端：不自动跟随跳转，便于断言 303 与 Cookie 属性。"""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.cookies: dict[str, str] = {}
        self.last_headers: dict[str, str] = {}
        self.set_cookie_headers: list[str] = []

    def request(
        self,
        method: str,
        path: str,
        form: dict[str, str] | None = None,
        *,
        binary: bool = False,
    ):
        headers: dict[str, str] = {}
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        body: bytes | None = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            self.last_headers = {k.lower(): v for k, v in response.getheaders()}
            self.set_cookie_headers = []
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    self.set_cookie_headers.append(value)
                    pair = value.split(";", 1)[0]
                    if "=" not in pair:
                        continue
                    cookie_name, cookie_value = pair.split("=", 1)
                    if cookie_value == "" or "max-age=0" in value.lower():
                        self.cookies.pop(cookie_name, None)
                    else:
                        self.cookies[cookie_name] = cookie_value
            if binary:
                return response.status, self.last_headers, data
            return response.status, self.last_headers, data.decode("utf-8", "replace")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 测试桩件与数据
# ---------------------------------------------------------------------------


def _snapshot(tmp_path, *, llm_key: str = "sk-test-llm") -> ConfigSnapshot:
    config = {
        "accounts": [
            {
                "name": ACCOUNT.name,
                "host": ACCOUNT.host,
                "port": ACCOUNT.port,
                "username": ACCOUNT.username,
                "token_env": "MAIL_163_TOKEN",
            }
        ],
        "sync": {"batch_size": 50, "retry_times": 0, "backoff_base": 0},
        "classify": {"body_max_chars": 1500, "batch_size": 5, "timeout_seconds": 5},
        "llm": {
            "provider": "qwen",
            "base_url": "http://example.invalid/v1",
            "model": "qwen4-max",
            "api_key_env": "LLM_API_KEY",
            "enable_thinking": False,
        },
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    return ConfigSnapshot(
        config=config,
        rules=RULES,
        rule_version="webtest",
        accounts=(ACCOUNT,),
        base_dir=str(tmp_path),
        secrets={"llm_api_key": llm_key, ACCOUNT.name: "env-token"},
    )


def _db(tmp_path):
    return tmp_path / "data" / "mailwatch.db"


def _seed(
    conn,
    *,
    account: str = "163",
    day: str = "2026-12-15",
    uid: int = 1,
    subject: str = "账单提醒",
    sender: str = "bank@example-bank.com",
    label: str = "important",
    confidence: float = 0.95,
    needs_review: bool = False,
    reason: str = "测试判定",
) -> tuple[Mail, int]:
    y, m, d = (int(part) for part in day.split("-"))
    mail = Mail(
        account=account,
        uid=uid,
        message_id=f"<{account}-{uid}-{day}@example.com>",
        sender=sender,
        sender_domain=sender.split("@", 1)[-1],
        subject=subject,
        received_at=datetime(y, m, d, 9, 30, tzinfo=timezone.utc),
        body_snippet="正文",
    )
    verdict = Verdict(
        label=label,
        confidence=confidence,
        source="rule",
        reason=reason,
        needs_review=needs_review,
        mail=mail,
    )
    store.save_run(
        conn,
        [mail],
        [verdict],
        [Watermark(account, uid)],
        RunRecord(started_at=datetime.now(timezone.utc), fetched=1, inserted=1),
    )
    store.compute(conn, day, [account])
    email_id = int(conn.execute("SELECT MAX(id) AS id FROM emails").fetchone()["id"])
    return mail, email_id


class StubClassifier:
    """桩分类器：全部判为通知，不访问网络。"""

    def __init__(self) -> None:
        self.calls = 0
        self.tokens = 0

    def classify(self, mails: list[Mail]) -> list[Verdict]:
        self.calls += 1
        return [
            Verdict(label="notice", confidence=0.95, source="llm", reason="桩件分类", mail=mail)
            for mail in mails
        ]


@pytest.fixture
def serve(tmp_path):
    started: list[tuple] = []

    def _start(snapshot, *, verify=None, days: int = 5, clock=None):
        verify = verify if verify is not None else FakeImap()
        server = web.create_server(
            tmp_path,
            "127.0.0.1",
            0,
            days=days,
            snapshot_loader=lambda: snapshot,
            verify_login=verify,
            clock=clock,
        )
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        started.append((server, thread))
        return {"host": "127.0.0.1", "port": server.server_address[1], "verify": verify}

    yield _start
    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _login(
    browser: Browser,
    *,
    email: str = "me@163.com",
    password: str = PASSWORD,
    code: str = AUTH_CODE,
):
    return browser.request(
        "POST", "/login", {"email": email, "password": password, "auth_code": code}
    )


def _csrf(page: str) -> str:
    match = _CSRF_RE.search(page)
    assert match is not None, "页面缺少 CSRF 隐藏字段"
    return match.group(1)


# ---------------------------------------------------------------------------
# 登录页与基础路由
# ---------------------------------------------------------------------------


def test_index_requires_login_and_login_page_has_three_fields(serve, tmp_path):
    server = serve(_snapshot(tmp_path))
    browser = Browser(server["host"], server["port"])

    status, headers, _ = browser.request("GET", "/")
    assert status == 303
    assert headers["location"] == "/login"

    status, headers, body = browser.request("GET", "/login")
    assert status == 200
    assert "进入我的邮箱看板" in body
    for field in ('name="email"', 'name="password"', 'name="auth_code"'):
        assert field in body
    assert "邮箱账号" in body and "密码" in body and "授权码" in body
    assert 'type="password"' in body and 'action="/login"' in body and 'method="post"' in body
    assert "首次登录将自动创建你的专属看板" in body
    # 安全响应头
    assert "default-src 'none'" in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"

    # 未登录的写操作一律回到登录页
    for path in ("/sync", "/review", "/logout"):
        status, headers, _ = browser.request("POST", path, {})
        assert status == 303 and headers["location"] == "/login"

    status, _, body = browser.request("GET", "/nope")
    assert status == 404 and "页面不存在" in body
    status, _, _ = browser.request("POST", "/nope", {})
    assert status == 404
    status, _, _ = browser.request("GET", "/favicon.ico")
    assert status == 204


def test_login_validation_and_unsupported_mailbox(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    server = serve(snapshot, verify=FakeImap(fail_tokens=("bad-code",)))
    browser = Browser(server["host"], server["port"])

    status, _, body = _login(browser, email="not-an-email")
    assert status == 400 and "请输入正确的邮箱账号" in body
    assert 'value="not-an-email"' in body

    status, _, body = _login(browser, password="12345")
    assert status == 400 and "密码至少 6 位" in body
    assert 'value="me@163.com"' in body and "12345" not in body

    status, _, body = _login(browser, password="")
    assert status == 400 and "请输入密码" in body

    status, _, body = _login(browser, code="")
    assert status == 400 and "请输入 IMAP 授权码" in body

    status, _, body = _login(browser, email="me@unsupported.example")
    assert status == 401 and "暂不支持该邮箱域名" in body
    assert server["verify"].calls == []

    # 首次登录授权码失败：不注册、不建会话、错误信息不回显授权码
    status, _, body = _login(browser, code="bad-code")
    assert status == 401 and "授权码校验失败" in body
    assert "bad-code" not in body and PASSWORD not in body
    assert "mw_session" not in browser.cookies
    conn = store.connect(_db(tmp_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM web_users").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 首次登录注册 / 再次登录 / 授权码与密码更新
# ---------------------------------------------------------------------------


def test_first_login_registers_and_shows_personal_dashboard(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        for index, day in enumerate(
            ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16"]
        ):
            _seed(conn, day=day, uid=index + 1, subject=f"{day} 银行账单")
        _seed(
            conn,
            day="2026-12-16",
            uid=99,
            subject="待确认的合作邀请",
            sender="vip@partner.example",
            label="unknown",
            confidence=0.4,
            needs_review=True,
        )
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    status, headers, _ = _login(browser)
    assert status == 303 and headers["location"] == "/"
    set_cookie = headers["set-cookie"]
    assert "mw_session=" in set_cookie
    assert "HttpOnly" in set_cookie and "SameSite=Lax" in set_cookie

    # 首次登录用输入的授权码做过一次 IMAP 校验，且配置账号映射复用 "163" 的数据
    assert len(server["verify"].calls) == 1
    checked = server["verify"].calls[0]
    assert (checked.name, checked.host, checked.port, checked.username) == (
        "163",
        "imap.163.com",
        993,
        "me@163.com",
    )
    assert checked.token == AUTH_CODE

    status, headers, page = browser.request("GET", "/")
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    assert "我的邮箱看板" in page and "me@163.com" in page
    assert "同步邮件" in page and "退出登录" in page
    assert "近 5 天日报" in page
    assert page.count('class="day-card"') == 5
    assert 'data-date="2026-12-11"' not in page  # 只展示最近 5 个有记录日期
    for day in ("2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16"):
        assert f'data-date="{day}"' in page
    assert "2026-12-16 银行账单" in page
    assert "待确认的合作邀请" in page
    assert 'action="/review"' in page and 'name="label" value="important"' in page
    assert "首次登录成功" in page

    # 一次性提示只出现一次；页面不含密码 / 授权码原值
    status, _, page2 = browser.request("GET", "/")
    assert status == 200 and "首次登录成功" not in page2
    for secret in (PASSWORD, AUTH_CODE):
        assert secret not in page and secret not in page2

    # 库内：密码为 PBKDF2 哈希，授权码加密，会话只存摘要
    conn = store.connect(_db(tmp_path))
    try:
        user = store.get_web_user_by_email(conn, "me@163.com")
        assert user is not None and user.account_name == "163" and user.last_login_at is not None
        assert user.password_hash.startswith("pbkdf2_sha256$")
        assert PASSWORD not in user.password_hash
        assert webauth.verify_password(PASSWORD, user.password_hash)
        key = webauth.load_or_create_key(tmp_path)
        assert user.token_blob != AUTH_CODE
        assert webauth.decrypt_secret(user.token_blob, key) == AUTH_CODE
        row = conn.execute("SELECT token_hash FROM web_sessions").fetchone()
        assert row is not None
        cookie_token = browser.cookies["mw_session"]
        assert row["token_hash"] == webauth.session_token_hash(cookie_token)
        assert row["token_hash"] != cookie_token
    finally:
        conn.close()


def test_returning_login_auth_code_rotation_and_password_reset(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    verify = FakeImap(fail_tokens=("bad-code", "old-code"))
    server = serve(snapshot, verify=verify)
    browser = Browser(server["host"], server["port"])

    def count_verify() -> int:
        return len(verify.calls)

    # 首次登录：校验授权码一次
    assert _login(browser)[0] == 303 and count_verify() == 1

    # 密码正确 + 授权码与本机一致：免 IMAP 校验直接进入
    assert _login(Browser(server["host"], server["port"]))[0] == 303
    assert count_verify() == 1

    # 密码正确但授权码错误：拒绝，且错误信息不回显
    other = Browser(server["host"], server["port"])
    status, _, body = _login(other, code="bad-code")
    assert status == 401 and "授权码不正确" in body
    assert "bad-code" not in body and AUTH_CODE not in body
    assert "mw_session" not in other.cookies
    assert count_verify() == 2

    # 新的正确授权码：校验通过后更新本机密文
    rotated = Browser(server["host"], server["port"])
    status, headers, _ = _login(rotated, code="new-code")
    assert status == 303 and count_verify() == 3
    conn = store.connect(_db(tmp_path))
    try:
        user = store.get_web_user_by_email(conn, "me@163.com")
        assert user is not None
        assert webauth.decrypt_secret(user.token_blob, webauth.load_or_create_key(tmp_path)) == "new-code"
    finally:
        conn.close()

    # 旧授权码被邮箱服务商作废后失效；新授权码免校验
    verify.fail_tokens.add(AUTH_CODE)
    assert _login(Browser(server["host"], server["port"]), code=AUTH_CODE)[0] == 401
    assert count_verify() == 4
    again = Browser(server["host"], server["port"])
    assert _login(again, code="new-code")[0] == 303 and count_verify() == 4

    # 密码不匹配但授权码正确：允许重置本站登录密码并给出提示
    reset_browser = Browser(server["host"], server["port"])
    status, _, _ = _login(reset_browser, password="AnotherPass@9", code="new-code")
    assert status == 303 and count_verify() == 5
    status, _, page = reset_browser.request("GET", "/")
    assert status == 200 and "本站登录密码更新为本次输入的密码" in page
    conn = store.connect(_db(tmp_path))
    try:
        user = store.get_web_user_by_email(conn, "me@163.com")
        assert user is not None
        assert webauth.verify_password("AnotherPass@9", user.password_hash)
        assert not webauth.verify_password(PASSWORD, user.password_hash)
    finally:
        conn.close()

    # 密码与授权码都不对：通用提示，不泄露账号是否存在
    both_wrong = Browser(server["host"], server["port"])
    status, _, body = _login(both_wrong, password="TotallyWrong@1", code="bad-code")
    assert status == 401 and "邮箱账号、密码或授权码不正确" in body
    assert "mw_session" not in both_wrong.cookies


def test_login_remember_options_and_30_day_session(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    now = [datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)]
    server = serve(snapshot, clock=lambda: now[0])

    status, _, page = Browser(server["host"], server["port"]).request("GET", "/login")
    assert status == 200
    assert 'name="remember_login"' in page and 'name="remember_auth"' in page
    assert "30 天内免输入密码" in page
    assert "保存授权码 7 天" in page and "7 天内免输入授权码" in page

    # 不勾选：默认仍是 7 天会话（保持原行为）
    plain = Browser(server["host"], server["port"])
    assert _login(plain)[0] == 303
    assert "mw_session" in plain.cookies and "mw_auth" not in plain.cookies
    conn = store.connect(_db(tmp_path))
    try:
        session = store.get_web_session(
            conn, webauth.session_token_hash(plain.cookies["mw_session"])
        )
        assert session is not None
        assert session.expires_at == now[0] + timedelta(days=7)
    finally:
        conn.close()

    # 勾选「30 天内免输入密码」+「保存授权码 7 天」
    browser = Browser(server["host"], server["port"])
    status, headers, _ = browser.request(
        "POST",
        "/login",
        {
            "email": "me@163.com",
            "password": PASSWORD,
            "auth_code": AUTH_CODE,
            "remember_login": "1",
            "remember_auth": "1",
        },
    )
    assert status == 303 and headers["location"] == "/"
    assert "mw_session" in browser.cookies and "mw_auth" in browser.cookies
    assert "mw_pw" in browser.cookies
    assert len(browser.set_cookie_headers) == 3
    assert "mw_session=" in browser.set_cookie_headers[0]
    assert f"Max-Age={int(timedelta(days=30).total_seconds())}" in browser.set_cookie_headers[0]
    assert "mw_pw=" in browser.set_cookie_headers[1]
    assert f"Max-Age={int(timedelta(days=30).total_seconds())}" in browser.set_cookie_headers[1]
    assert "mw_auth=" in browser.set_cookie_headers[2]
    assert f"Max-Age={int(timedelta(days=7).total_seconds())}" in browser.set_cookie_headers[2]

    conn = store.connect(_db(tmp_path))
    try:
        session = store.get_web_session(
            conn, webauth.session_token_hash(browser.cookies["mw_session"])
        )
        assert session is not None and session.expires_at == now[0] + timedelta(days=30)
        user = store.get_web_user_by_email(conn, "me@163.com")
        assert user is not None
        record = store.get_auth_remember(
            conn, webauth.session_token_hash(browser.cookies["mw_auth"])
        )
        assert record is not None and record.user_id == user.id
        assert record.expires_at == now[0] + timedelta(days=7)
        pw_record = store.get_password_remember(
            conn, webauth.session_token_hash(browser.cookies["mw_pw"])
        )
        assert pw_record is not None and pw_record.user_id == user.id
        assert pw_record.expires_at == now[0] + timedelta(days=30)
        # 库内只存摘要，不存 Cookie 明文令牌
        assert conn.execute(
            "SELECT COUNT(*) FROM web_auth_remembers WHERE token_hash=?",
            (browser.cookies["mw_auth"],),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM web_password_remembers WHERE token_hash=?",
            (browser.cookies["mw_pw"],),
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # 第 29 天仍免输入密码；第 31 天会话过期需重新登录（此时授权码记住也早已过期）
    now[0] += timedelta(days=29)
    assert browser.request("GET", "/")[0] == 200
    now[0] += timedelta(days=2)
    status, headers, _ = browser.request("GET", "/")
    assert status == 303 and headers["location"] == "/login"


def test_remembered_login_skips_password_for_30_days(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    verify = FakeImap()
    now = [datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)]
    server = serve(snapshot, verify=verify, clock=lambda: now[0])
    browser = Browser(server["host"], server["port"])

    # 首次登录：勾选 30 天免密 + 保存授权码 7 天
    status, _, _ = browser.request(
        "POST",
        "/login",
        {
            "email": "me@163.com",
            "password": PASSWORD,
            "auth_code": AUTH_CODE,
            "remember_login": "1",
            "remember_auth": "1",
        },
    )
    assert status == 303 and len(verify.calls) == 1
    first_pw_cookie = browser.cookies["mw_pw"]

    # 退出登录只清会话，保留密码与授权码的记忆令牌
    csrf = _csrf(browser.request("GET", "/")[2])
    status, _, _ = browser.request("POST", "/logout", {"csrf": csrf})
    assert status == 303 and "mw_session" not in browser.cookies
    assert browser.cookies.get("mw_pw") == first_pw_cookie and "mw_auth" in browser.cookies

    # 登录页：提示已保存登录、邮箱回填、密码框可留空且不再 required、选项默认勾选
    status, _, page = browser.request("GET", "/login")
    assert status == 200
    assert "已为此设备保存登录状态" in page and "可留空密码" in page
    assert 'value="me@163.com"' in page
    assert 'name="remember_login" value="1" checked' in page
    password_input = page.split('name="password"')[1].split(">")[0]
    assert "required" not in password_input and "可留空" in password_input

    # 退出后免密免授权码直接登录：不再输入密码、不再 IMAP 校验
    status, _, _ = browser.request(
        "POST",
        "/login",
        {"email": "me@163.com", "remember_login": "1", "remember_auth": "1"},
    )
    assert status == 303 and "mw_session" in browser.cookies
    assert len(verify.calls) == 1
    assert browser.cookies["mw_pw"] != first_pw_cookie  # 每次勾选都会轮换设备令牌
    current_pw_cookie = browser.cookies["mw_pw"]

    # 其他邮箱不能借用该设备的密码记忆
    other = Browser(server["host"], server["port"])
    other.cookies["mw_pw"] = current_pw_cookie
    status, _, body = other.request("POST", "/login", {"email": "other@163.com"})
    assert status == 400 and "该设备已保存其他邮箱的登录状态" in body
    # 同一邮箱但显式填错密码（授权码也无效）：不能借令牌通过
    status, _, body = other.request(
        "POST",
        "/login",
        {"email": "me@163.com", "password": "WrongPass@9", "auth_code": "bad-code"},
    )
    assert status == 401 and "邮箱账号、密码或授权码不正确" in body
    assert "mw_session" not in other.cookies

    # 只免密码、不再勾选保存授权码：需补填授权码，但密码仍可留空
    csrf = _csrf(browser.request("GET", "/")[2])
    browser.request("POST", "/logout", {"csrf": csrf})
    browser.cookies.pop("mw_auth", None)  # 模拟授权码记忆不在本设备/已失效
    status, _, body = browser.request(
        "POST", "/login", {"email": "me@163.com", "remember_login": "1"}
    )
    assert status == 400 and "请输入 IMAP 授权码" in body
    before_verify = len(verify.calls)
    status, _, _ = browser.request(
        "POST",
        "/login",
        {
            "email": "me@163.com",
            "auth_code": AUTH_CODE,
            "remember_login": "1",
        },
    )
    assert status == 303 and "mw_session" in browser.cookies
    assert "mw_auth" not in browser.cookies  # 不勾选保存授权码时已清除
    assert len(verify.calls) == before_verify
    last_pw_cookie = browser.cookies["mw_pw"]

    # 第 31 天：密码记忆过期，必须重新输入密码；过期记录被清理
    now[0] += timedelta(days=31)
    expired = Browser(server["host"], server["port"])
    expired.cookies["mw_pw"] = last_pw_cookie
    status, _, body = expired.request("POST", "/login", {"email": "me@163.com"})
    assert status == 400 and "请输入密码" in body
    assert "mw_session" not in expired.cookies
    conn = store.connect(_db(tmp_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM web_password_remembers").fetchone()[0] == 0
    finally:
        conn.close()


def test_saved_auth_code_skips_input_for_7_days(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    verify = FakeImap()
    now = [datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)]
    server = serve(snapshot, verify=verify, clock=lambda: now[0])
    browser = Browser(server["host"], server["port"])

    # 首次登录并勾选保存授权码
    status, _, _ = browser.request(
        "POST",
        "/login",
        {
            "email": "me@163.com",
            "password": PASSWORD,
            "auth_code": AUTH_CODE,
            "remember_auth": "1",
        },
    )
    assert status == 303 and "mw_auth" in browser.cookies
    assert len(verify.calls) == 1
    saved_cookie = browser.cookies["mw_auth"]

    # 退出登录只清会话，不清除已保存的授权码
    csrf = _csrf(browser.request("GET", "/")[2])
    status, headers, _ = browser.request("POST", "/logout", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/login?bye=1"
    assert "mw_session" not in browser.cookies and browser.cookies["mw_auth"] == saved_cookie

    # 登录页提示已保存授权码：邮箱自动回填、授权码可留空、选项默认勾选
    status, _, page = browser.request("GET", "/login")
    assert status == 200
    assert "已为此设备保存授权码" in page and "可留空" in page
    assert 'value="me@163.com"' in page
    assert 'name="remember_auth" value="1" checked' in page
    assert 'name="auth_code"' in page and "required" not in page.split('name="auth_code"')[1].split(">")[0]

    # 7 天内免输入授权码：只填邮箱 + 密码即可登录，不再做 IMAP 校验
    status, _, _ = browser.request(
        "POST",
        "/login",
        {"email": "me@163.com", "password": PASSWORD, "remember_auth": "1"},
    )
    assert status == 303 and "mw_session" in browser.cookies
    assert len(verify.calls) == 1
    assert browser.cookies["mw_auth"] != saved_cookie  # 每次勾选保存都会轮换设备令牌
    current_cookie = browser.cookies["mw_auth"]

    # 密码错误时不能借已保存授权码登录，也不会重置密码
    wrong = Browser(server["host"], server["port"])
    wrong.cookies["mw_auth"] = current_cookie
    status, _, body = wrong.request(
        "POST", "/login", {"email": "me@163.com", "password": "WrongPass@9"}
    )
    assert status == 401 and "邮箱账号、密码或授权码不正确" in body
    assert "mw_session" not in wrong.cookies
    conn = store.connect(_db(tmp_path))
    try:
        user = store.get_web_user_by_email(conn, "me@163.com")
        assert user is not None and webauth.verify_password(PASSWORD, user.password_hash)
    finally:
        conn.close()

    # 第 8 天保存过期：不填授权码会被要求填写，过期记录被清理
    now[0] += timedelta(days=8)
    expired = Browser(server["host"], server["port"])
    expired.cookies["mw_auth"] = current_cookie
    status, _, body = expired.request(
        "POST", "/login", {"email": "me@163.com", "password": PASSWORD}
    )
    assert status == 400 and "请输入 IMAP 授权码" in body
    assert "mw_session" not in expired.cookies
    conn = store.connect(_db(tmp_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM web_auth_remembers").fetchone()[0] == 0
    finally:
        conn.close()

    # 重新输入授权码登录但不勾选保存：清除旧的记忆令牌与 Cookie
    status, headers, _ = expired.request(
        "POST",
        "/login",
        {"email": "me@163.com", "password": PASSWORD, "auth_code": AUTH_CODE},
    )
    assert status == 303 and "mw_auth" not in expired.cookies
    assert "Max-Age=0" in headers["set-cookie"]


# ---------------------------------------------------------------------------
# 多用户隔离
# ---------------------------------------------------------------------------


def test_each_user_only_sees_own_mailbox(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        for index, day in enumerate(
            ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16"]
        ):
            _seed(conn, day=day, uid=index + 1, subject=f"A 的邮件 {day}")
        _seed(
            conn,
            account="other@gmail.com",
            day="2026-12-10",
            uid=1,
            subject="B 的私密邮件",
            sender="friend@example.com",
        )
    finally:
        conn.close()

    server = serve(snapshot)
    a = Browser(server["host"], server["port"])
    assert _login(a)[0] == 303
    status, _, page_a = a.request("GET", "/")
    assert status == 200
    assert "A 的邮件 2026-12-16" in page_a
    assert "B 的私密邮件" not in page_a
    assert 'data-date="2026-12-10"' not in page_a
    assert page_a.count('class="day-card"') == 5

    b = Browser(server["host"], server["port"])
    status, _, _ = _login(b, email="other@gmail.com", password="OtherPass@1", code="gmail-code")
    assert status == 303
    checked = server["verify"].calls[-1]
    assert (checked.name, checked.host, checked.username) == (
        "other@gmail.com",
        "imap.gmail.com",
        "other@gmail.com",
    )
    status, _, page_b = b.request("GET", "/")
    assert status == 200
    assert "B 的私密邮件" in page_b and "A 的邮件" not in page_b
    assert page_b.count('class="day-card"') == 1 and 'data-date="2026-12-10"' in page_b
    assert "账号 other@gmail.com" in page_b

    # 全新邮箱（还没有任何邮件）：看到空状态与同步指引
    c = Browser(server["host"], server["port"])
    assert _login(c, email="newbie@qq.com", password="NewbiePass@1", code="qq-code")[0] == 303
    checked = server["verify"].calls[-1]
    assert (checked.name, checked.host, checked.port) == ("newbie@qq.com", "imap.qq.com", 993)
    status, _, page_c = c.request("GET", "/")
    assert status == 200
    assert "暂无日报数据" in page_c and "同步邮件" in page_c
    assert 'class="day-card"' not in page_c
    assert "A 的邮件" not in page_c and "B 的私密邮件" not in page_c


# ---------------------------------------------------------------------------
# 页面内同步
# ---------------------------------------------------------------------------


def test_sync_button_fetches_classifies_and_refreshes_dashboard(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    calls: list[tuple[str, int]] = []
    raw_15 = make_mail(
        subject="同步进来的账单邮件",
        sender="bill@example-bank.com",
        message_id="<sync-15@bank>",
        date=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
    )
    raw_16 = make_mail(
        subject="同步进来的通知邮件",
        sender="notice@shop.example",
        message_id="<sync-16@shop>",
        date=datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc),
    )

    def fake_fetch(account, watermark, *, retry_times, backoff_base):
        calls.append((account.name, watermark.uid))
        return FetchResult(
            account=account.name,
            messages=(
                RawMessage(account=account.name, uid=3, raw=raw_15),
                RawMessage(account=account.name, uid=4, raw=raw_16),
            ),
            watermark=Watermark(account.name, 4),
            failures=(),
        )

    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "create_classifier", lambda snap: StubClassifier())

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/")[2]
    assert "暂无日报数据" in page and 'data-sync' in page

    status, headers, _ = browser.request("POST", "/sync", {"csrf": _csrf(page)})
    assert status == 303 and headers["location"] == "/"
    assert calls == [("163", 0)]

    status, _, page = browser.request("GET", "/")
    assert status == 200
    assert "同步完成：拉取 2 封，新增 2 封" in page
    assert "已更新 2026-12-15、2026-12-16 的日报统计" in page
    assert page.count('class="day-card"') == 2
    assert 'data-date="2026-12-15"' in page and 'data-date="2026-12-16"' in page
    assert "同步进来的账单邮件" in page and "同步进来的通知邮件" in page
    assert not (tmp_path / "logs" / "mailwatch.lock").exists()

    conn = store.connect(_db(tmp_path))
    try:
        rows = conn.execute("SELECT account, subject FROM emails ORDER BY uid").fetchall()
        assert [(r["account"], r["subject"]) for r in rows] == [
            ("163", "同步进来的账单邮件"),
            ("163", "同步进来的通知邮件"),
        ]
        # 跨日邮件入库后，每个接收日期的统计都已重算
        assert store.query_stats(conn, "2026-12-15")[0].total == 1
        assert store.query_stats(conn, "2026-12-16")[0].total == 1
        assert store.get_watermark(conn, ACCOUNT).uid == 4
        # 新入库的邮件与运行记录归属正确，未泄露授权码
        stored = conn.execute("SELECT label, reason, source FROM emails WHERE uid=3").fetchone()
        assert (stored["label"], stored["source"]) == ("important", "rule")
        assert AUTH_CODE not in str(conn.execute("SELECT errors FROM run_records").fetchall())
    finally:
        conn.close()


def test_sync_failure_lock_conflict_and_recovery(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    mode = {"fail": True}

    def flaky_fetch(account, watermark, *, retry_times, backoff_base):
        if mode["fail"]:
            raise RuntimeError("模拟网络中断")
        raw = make_mail(
            subject="恢复后的邮件",
            sender="a@example.com",
            message_id="<recover@example.com>",
            date=datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc),
        )
        return FetchResult(
            account=account.name,
            messages=(RawMessage(account=account.name, uid=1, raw=raw),),
            watermark=Watermark(account.name, 1),
            failures=(),
        )

    monkeypatch.setattr(cli.fetcher, "fetch", flaky_fetch)
    monkeypatch.setattr(cli, "create_classifier", lambda snap: StubClassifier())

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    csrf = _csrf(browser.request("GET", "/")[2])

    # 采集异常：页面给出错误提示而不是 500，锁已释放
    status, headers, _ = browser.request("POST", "/sync", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/"
    status, _, page = browser.request("GET", "/")
    assert status == 200
    assert "同步失败" in page and "模拟网络中断" in page and "flash-err" in page
    assert not (tmp_path / "logs" / "mailwatch.lock").exists()

    # 另一个同步（例如定时任务）正持锁：提示稍后再试，不阻塞不报错
    mode["fail"] = False
    with cli.FileLock(tmp_path / "logs" / "mailwatch.lock"):
        status, _, _ = browser.request("POST", "/sync", {"csrf": _csrf(page)})
        assert status == 303
        page = browser.request("GET", "/")[2]
        assert "已有同步任务正在运行" in page and "flash-warn" in page

    # 锁释放后重试成功
    mode["fail"] = False
    status, _, _ = browser.request("POST", "/sync", {"csrf": _csrf(page)})
    assert status == 303
    status, _, page = browser.request("GET", "/")
    assert status == 200
    assert "同步完成：拉取 1 封，新增 1 封" in page and "恢复后的邮件" in page
    assert "flash-ok" in page


def test_untrusted_content_is_escaped_in_pages_and_flashes(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _seed(
            conn,
            day="2026-12-16",
            uid=1,
            subject='<script>alert("mail")</script>',
            sender="evil@<b>x</b>",
            label="important",
        )
    finally:
        conn.close()

    def evil_fetch(account, watermark, *, retry_times, backoff_base):
        raise RuntimeError("<img src=x onerror=alert(1)>")

    monkeypatch.setattr(cli.fetcher, "fetch", evil_fetch)

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    status, headers, page = browser.request("GET", "/")
    assert status == 200
    assert '<script>alert("mail")</script>' not in page
    assert "&lt;script&gt;alert(&quot;mail&quot;)&lt;/script&gt;" in page
    assert "evil@&lt;b&gt;x&lt;/b&gt;" in page
    # 看板页响应头
    assert "default-src 'none'" in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY"

    browser.request("POST", "/sync", {"csrf": _csrf(page)})
    _, _, page = browser.request("GET", "/")
    assert "<img src=x onerror=alert(1)>" not in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page


# ---------------------------------------------------------------------------
# 页面内人工复核
# ---------------------------------------------------------------------------


def test_review_from_dashboard_and_ownership_checks(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, email_a = _seed(
            conn,
            day="2026-12-15",
            uid=1,
            subject="合作邀请待确认",
            sender="vip@partner.example",
            label="unknown",
            confidence=0.4,
            needs_review=True,
        )
        _seed(conn, day="2026-12-15", uid=2, subject="普通重要邮件", sender="bank@example-bank.com")
    finally:
        conn.close()

    server = serve(snapshot)
    a = Browser(server["host"], server["port"])
    assert _login(a)[0] == 303
    page = a.request("GET", "/")[2]
    assert f'name="email_id" value="{email_a}"' in page
    assert 'name="label" value="important"' in page and 'name="label" value="spam"' in page
    assert 'class="card mail-card"' in page and 'data-mail-filter="all"' in page
    assert "applyFilter" in page
    csrf = _csrf(page)

    status, headers, _ = a.request(
        "POST", "/review", {"csrf": csrf, "email_id": str(email_a), "label": "important"}
    )
    assert status == 303 and headers["location"] == "/#2026-12-15"

    status, _, page = a.request("GET", "/")
    assert status == 200
    assert f"已记录人工确认：#{email_a} → 重要" in page
    assert "今日无待复核邮件。" in page  # 复核后移出待复核清单
    assert f'data-label="unknown" data-pending="0"' in page  # 仍保留在邮件明细中
    assert "普通重要邮件" in page

    conn = store.connect(_db(tmp_path))
    try:
        row = conn.execute(
            "SELECT human_label, note FROM reviews WHERE email_id=?", (email_a,)
        ).fetchone()
        assert row["human_label"] == "important" and row["note"] == "网页人工确认"
        assert store.list_pending(conn) == []
        assert store.sender_priors(conn) == {"vip@partner.example": "important"}
    finally:
        conn.close()

    # 其他用户不能复核不属于自己的邮件，参数非法返回 400
    b = Browser(server["host"], server["port"])
    assert _login(b, email="other@gmail.com", password="OtherPass@1", code="gmail-code")[0] == 303
    csrf_b = _csrf(b.request("GET", "/")[2])
    status, _, body = b.request(
        "POST", "/review", {"csrf": csrf_b, "email_id": str(email_a), "label": "spam"}
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    status, _, _ = b.request(
        "POST", "/review", {"csrf": csrf_b, "email_id": str(email_a), "label": "hacked"}
    )
    assert status == 400
    status, _, _ = b.request(
        "POST", "/review", {"csrf": csrf_b, "email_id": "abc", "label": "spam"}
    )
    assert status == 400
    conn = store.connect(_db(tmp_path))
    try:
        row = conn.execute("SELECT human_label FROM reviews WHERE email_id=?", (email_a,)).fetchone()
        assert row["human_label"] == "important"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CSRF、退出与会话过期
# ---------------------------------------------------------------------------


def test_post_actions_require_valid_csrf(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/")[2]
    real = _csrf(page)

    for path in ("/sync", "/review", "/logout"):
        status, _, body = browser.request(
            "POST", path, {"csrf": "forged", "email_id": "1", "label": "important"}
        )
        assert status == 403 and "请求被拒绝" in body
    status, _, body = browser.request(
        "POST", "/review", {"email_id": "1", "label": "important"}  # 缺少 csrf
    )
    assert status == 403

    # 会话与登录状态未被破坏，合法 CSRF 仍可退出
    assert browser.request("GET", "/")[0] == 200
    status, headers, _ = browser.request("POST", "/logout", {"csrf": real})
    assert status == 303 and headers["location"] == "/login?bye=1"


def test_logout_invalidates_session_and_expired_session_requires_relogin(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    now = [datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)]
    server = serve(snapshot, clock=lambda: now[0])
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    token = browser.cookies["mw_session"]

    csrf = _csrf(browser.request("GET", "/")[2])
    status, headers, _ = browser.request("POST", "/logout", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/login?bye=1"
    assert "Max-Age=0" in headers["set-cookie"]
    assert "mw_session" not in browser.cookies

    # 被注销的旧 cookie 不能重放
    replay = Browser(server["host"], server["port"])
    replay.cookies["mw_session"] = token
    status, headers, _ = replay.request("GET", "/")
    assert status == 303 and headers["location"] == "/login"

    # 退出后登录页给出提示
    status, _, body = Browser(server["host"], server["port"]).request("GET", "/login?bye=1")
    assert status == 200 and "已退出登录" in body

    # 已登录访问 /login 直接回看板
    fresh = Browser(server["host"], server["port"])
    assert _login(fresh)[0] == 303
    status, headers, _ = fresh.request("GET", "/login")
    assert status == 303 and headers["location"] == "/"

    # 7 天后会话过期：必须重新登录，过期会话被清理
    now[0] = now[0] + timedelta(days=8)
    status, headers, _ = fresh.request("GET", "/")
    assert status == 303 and headers["location"] == "/login"
    conn = store.connect(_db(tmp_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM web_sessions").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 参数与辅助函数
# ---------------------------------------------------------------------------


def test_days_parameter_limits_dashboard_cards(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        for index, day in enumerate(["2026-12-14", "2026-12-15", "2026-12-16"]):
            _seed(conn, day=day, uid=index + 1, subject=f"{day} 邮件")
    finally:
        conn.close()

    server = serve(snapshot, days=2)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    _, _, page = browser.request("GET", "/")
    assert page.count('class="day-card"') == 2
    assert 'data-date="2026-12-14"' not in page
    assert 'data-date="2026-12-15"' in page and 'data-date="2026-12-16"' in page


def test_resolve_mailbox_maps_providers_and_prefers_config(tmp_path):
    snapshot = _snapshot(tmp_path)
    assert web.resolve_mailbox(" ME@163.com ", snapshot) == ("163", "imap.163.com", 993, "INBOX")
    assert web.resolve_mailbox("a@126.com", snapshot) == ("a@126.com", "imap.126.com", 993, "INBOX")
    assert web.resolve_mailbox("a@yeah.net", snapshot) == ("a@yeah.net", "imap.yeah.net", 993, "INBOX")
    assert web.resolve_mailbox("a@qq.com", snapshot) == ("a@qq.com", "imap.qq.com", 993, "INBOX")
    assert web.resolve_mailbox("a@foxmail.com", snapshot) == ("a@foxmail.com", "imap.qq.com", 993, "INBOX")
    assert web.resolve_mailbox("a@gmail.com", snapshot) == ("a@gmail.com", "imap.gmail.com", 993, "INBOX")
    assert web.resolve_mailbox("a@outlook.com", snapshot) == (
        "a@outlook.com",
        "outlook.office365.com",
        993,
        "INBOX",
    )
    assert web.resolve_mailbox("a@unsupported.example", snapshot) is None
    assert web.resolve_mailbox("no-at-sign", snapshot) is None


def test_create_server_validates_arguments(tmp_path):
    with pytest.raises(ValueError, match="days"):
        web.create_server(tmp_path, days=0)
    with pytest.raises(ValueError, match="port"):
        web.create_server(tmp_path, port=70000)
    with pytest.raises(ValueError, match="host"):
        web.create_server(tmp_path, host="  ")
    server = web.create_server(tmp_path, port=0)
    try:
        assert server.days == 5 and server.server_address[1] > 0
    finally:
        server.server_close()


def test_cli_web_subcommand_parses_and_dispatches(monkeypatch):
    captured: dict = {}

    def fake_serve(root, **kwargs):
        captured["root"] = root
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(web, "serve", fake_serve)
    assert cli.main(["web", "--port", "8123", "--days", "3", "--no-browser"]) == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8123 and captured["days"] == 3
    assert captured["open_browser"] is False
    assert str(captured["root"]).replace("\\", "/").endswith("/mailwatch")

    captured.clear()
    assert cli.main(["web"]) == 0
    assert captured["port"] == 8000 and captured["days"] == 5
    assert captured["open_browser"] is True


# ---------------------------------------------------------------------------
# 智能解读（邮件解析智能体）Web 集成
# ---------------------------------------------------------------------------

from mailwatch.agents import service as agents_service
from mailwatch.agents.llm import AgentLLM
from mailwatch.models import InsightFact, MailInsight, SyncOutcome


def test_insights_button_generates_for_own_mail_and_rejects_csrf_or_foreign(
    serve, tmp_path, monkeypatch
):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, own_id = _seed(conn, day="2026-12-15", uid=1, label="important", subject="账单提醒")
        _, promo_id = _seed(conn, day="2026-12-15", uid=2, label="promo", subject="促销广告")
        _, other_id = _seed(
            conn,
            account="other@126.com",
            day="2026-12-15",
            uid=3,
            label="important",
            subject="别人的邮件",
        )
    finally:
        conn.close()

    calls: list[tuple] = []

    def fake_run(root, snapshot_obj, email_id, *, force=True, trigger="web", llm=None):
        calls.append((str(root), email_id, force, trigger))
        if email_id == promo_id:
            return agents_service.InsightBatchResult(total=0)
        return agents_service.InsightBatchResult(
            total=1, generated=1, model="qwen4-max", duration_ms=12, llm_calls=1, llm_tokens=50
        )

    monkeypatch.setattr(agents_service, "run_parsing_for_email", fake_run)

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    status, headers, _ = browser.request("POST", "/insights", {"email_id": str(own_id)})
    assert status == 303 and headers["location"] == "/login"
    assert _login(browser)[0] == 303

    page = browser.request("GET", "/")[2]
    csrf = _csrf(page)
    assert 'action="/insights"' in page and "生成智能解读" in page

    for form in ({"email_id": str(own_id)}, {"csrf": "forged", "email_id": str(own_id)}):
        status, _, body = browser.request("POST", "/insights", form)
        assert status == 403 and "请求被拒绝" in body
    assert calls == []

    status, _, _ = browser.request("POST", "/insights", {"csrf": csrf, "email_id": "abc"})
    assert status == 400

    # 越权：别人的邮件不生成、不泄露存在性细节
    status, _, body = browser.request(
        "POST", "/insights", {"csrf": csrf, "email_id": str(other_id)}
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    assert calls == []

    # 非重要/通知：服务返回 total=0，给出提示
    status, headers, _ = browser.request(
        "POST", "/insights", {"csrf": csrf, "email_id": str(promo_id)}
    )
    assert status == 303 and headers["location"] == "/#2026-12-15"
    page = browser.request("GET", "/")[2]
    assert "该邮件不是重要/通知类型" in page

    # 正常生成：重定向回当天日期，提示只出现一次
    status, headers, _ = browser.request(
        "POST", "/insights", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == "/#2026-12-15"
    page = browser.request("GET", "/")[2]
    assert "智能解读已生成" in page and f"#{own_id}" in page and "qwen4-max" in page
    assert calls[-1][1:] == (own_id, True, "web")
    assert "sk-test-llm" not in page and PASSWORD not in page
    assert "智能解读已生成" not in browser.request("GET", "/")[2]


def test_insights_card_and_failure_flash_render_in_dashboard(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, ok_id = _seed(conn, day="2026-12-15", uid=1, label="important", subject="账单提醒")
        _, bad_id = _seed(conn, day="2026-12-15", uid=2, label="important", subject="失败邮件")
        now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
        store.save_insight(
            conn,
            MailInsight(
                email_id=ok_id,
                status="ok",
                summary="账单已生成，请在 12 月 20 日前还款",
                key_points=("本期应还 ¥399",),
                actions=("12 月 20 日前还款",),
                deadlines=("2026-12-20",),
                facts=(InsightFact("金额", "¥399"),),
                urgency="high",
                suggested_action="尽快还款",
                model="qwen4-max",
                input_hash="h1",
                generated_at=now,
                updated_at=now,
            ),
        )
        store.save_insight(
            conn,
            MailInsight(
                email_id=bad_id,
                status="failed",
                error="模型超时",
                model="qwen4-max",
                input_hash="h2",
                updated_at=now,
            ),
        )
    finally:
        conn.close()

    monkeypatch.setattr(
        agents_service,
        "run_parsing_for_email",
        lambda *a, **k: agents_service.InsightBatchResult(
            total=1, generated=0, failed=1, errors=(f"#{bad_id} 模型超时",), error=""
        ),
    )
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/")[2]
    csrf = _csrf(page)

    for text in (
        "智能解析",
        "账单已生成，请在 12 月 20 日前还款",
        "本期应还 ¥399",
        "需要我做的事",
        "12 月 20 日前还款",
        "金额",
        "¥399",
        "尽快还款",
        "重新生成",
        "生成失败：模型超时",
    ):
        assert text in page
    assert "sk-test-llm" not in page and PASSWORD not in page

    status, headers, _ = browser.request(
        "POST", "/insights", {"csrf": csrf, "email_id": str(bad_id)}
    )
    assert status == 303 and headers["location"] == "/#2026-12-15"
    page = browser.request("GET", "/")[2]
    assert "智能解读生成失败" in page and "模型超时" in page

    # 未配置 Key 时也给出明确提示（服务层 total>0、error 非空）
    monkeypatch.setattr(
        agents_service,
        "run_parsing_for_email",
        lambda *a, **k: agents_service.InsightBatchResult(
            total=1, skipped=1, error="未配置 LLM API Key（LLM_API_KEY），无法生成智能解读"
        ),
    )
    status, _, _ = browser.request("POST", "/insights", {"csrf": csrf, "email_id": str(ok_id)})
    assert status == 303
    page = browser.request("GET", "/")[2]
    assert "智能解读生成失败" in page and "未配置 LLM API Key" in page


def test_sync_flash_mentions_insight_outcome():
    ok = web._format_sync_outcome(
        SyncOutcome(
            exit_code=0, fetched=2, inserted=1, dates=("2026-12-15",), insights_generated=1
        )
    )
    assert ok[0] == "ok"
    assert ok[1].startswith("同步完成") and "智能解读新生成 1 封" in ok[1]

    failed = web._format_sync_outcome(SyncOutcome(exit_code=0, fetched=0, insights_failed=1))
    assert failed[0] == "ok" and "暂无新邮件" in failed[1] and "智能解读失败 1 封" in failed[1]

    skipped_llm = web._format_sync_outcome(
        SyncOutcome(exit_code=0, fetched=1, inserted=1, insight_error="HTTP 403 额度不足")
    )
    assert skipped_llm[0] == "warn"
    assert "智能解读未完成" in skipped_llm[1] and "HTTP 403" in skipped_llm[1]

    partial = web._format_sync_outcome(
        SyncOutcome(
            exit_code=1,
            fetched=2,
            inserted=1,
            failed=1,
            errors=("连接超时",),
            insights_generated=2,
        )
    )
    assert partial[0] == "warn"
    assert "同步部分完成" in partial[1] and "智能解读新生成 2 封" in partial[1]


def test_web_sync_with_agents_enabled_flashes_insight_and_shows_card(
    serve, tmp_path, monkeypatch
):
    from dataclasses import replace

    base = _snapshot(tmp_path)
    snapshot = replace(
        base,
        config={
            **base.config,
            "agents": {"enabled": True, "max_attempts": 2, "timeout_seconds": 30, "retry_times": 0},
        },
    )

    def fake_fetch(account, watermark, *, retry_times, backoff_base):
        raw = make_mail(
            subject="同步进来的账单",
            sender="bank@example-bank.com",
            message_id="<sync-agents@bank>",
            date=datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc),
        )
        return FetchResult(
            account=account.name,
            messages=(RawMessage(account.name, 1, raw),),
            watermark=Watermark(account.name, 1),
            failures=(),
        )

    payload = {
        "summary": "摘要：同步进来的账单",
        "key_points": ["应还 ¥399"],
        "actions": ["按时还款"],
        "deadlines": ["12 月 20 日前"],
        "facts": [{"label": "金额", "value": "¥399"}],
        "urgency": "high",
        "suggested_action": "尽快处理",
    }

    followed_up: list[dict] = []
    risk_calls: list[dict] = []

    def transport(url, body, api_key, timeout):
        system = body["messages"][0]["content"]
        if "商机" in system:
            followed_up.append(body)
            answer = {
                "is_opportunity": False,
                "reason": "账单提醒不属于商机",
                "risk_level": "low",
                "risk_notes": [],
            }
        elif "风险评估助手" in system:
            risk_calls.append(body)
            answer = {
                "level": "low",
                "categories": [],
                "summary": "账单提醒，未见明显风险",
                "evidences": [],
                "advice": [],
            }
        else:
            answer = payload
        return {
            "choices": [{"message": {"content": __import__("json").dumps(answer, ensure_ascii=False)}}],
            "usage": {"total_tokens": 20},
        }

    llm = AgentLLM(
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        model="qwen4-max",
        retry_times=0,
        transport=transport,
    )
    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "create_classifier", lambda snap: StubClassifier())
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: llm))

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/")[2]
    csrf = _csrf(page)
    status, headers, _ = browser.request("POST", "/sync", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/"

    page = browser.request("GET", "/")[2]
    assert "同步完成" in page and "智能解读新生成 1 封" in page
    assert "智能解析" in page and "摘要：同步进来的账单" in page
    assert "应还 ¥399" in page and "按时还款" in page and "12 月 20 日前" in page
    assert "风险评估 1 封" in page
    assert llm.calls == 3 and len(followed_up) == 1 and len(risk_calls) == 1
    conn = store.connect(_db(tmp_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM mail_insights").fetchone()[0] == 1
        opp = conn.execute("SELECT is_opportunity, status FROM opportunities").fetchall()
        assert [(r["is_opportunity"], r["status"]) for r in opp] == [(0, "ok")]
        risks = conn.execute("SELECT status, level FROM email_risks").fetchall()
        assert [(r["status"], r["level"]) for r in risks] == [("ok", "low")]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 商机跟进（客户跟进智能体页面）
# ---------------------------------------------------------------------------


def _seed_opp_with_conn(conn, email_id: int, **kwargs) -> None:
    from mailwatch.models import Opportunity

    data = dict(
        email_id=email_id,
        status="ok",
        is_opportunity=True,
        reason="对方发来面试邀约",
        category="job",
        opportunity_type="面试邀约",
        counterparty="杭州赢云贸易有限公司",
        contact_name="张老师",
        contact_info="hr@example.com",
        summary="全栈开发工程师面试邀约，需在周五前确认",
        key_points=("岗位：全栈开发工程师", "首轮视频问答"),
        amount="20k-25k/月",
        priority="high",
        risk_level="low",
        risk_notes=(),
        next_action="回复邮件确认参加",
        follow_up_date="2026-12-18",
        model="qwen4-max",
        input_hash="h1",
        generated_at=datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc),
    )
    data.update(kwargs)
    store.save_opportunity(conn, Opportunity(**data))


def test_opportunities_page_shows_only_own_and_links_from_dashboard(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, own_id = _seed(conn, day="2026-12-15", uid=1, label="important", subject="面试邀约")
        _, other_id = _seed(
            conn,
            account="other@126.com",
            day="2026-12-15",
            uid=2,
            label="important",
            subject="别人的商机",
        )
        _seed_opp_with_conn(conn, own_id)
        _seed_opp_with_conn(
            conn, other_id, summary="别人的商机摘要", counterparty="别家公司"
        )
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    status, headers, _ = browser.request("GET", "/opportunities")
    assert status == 303 and headers["location"] == "/login"
    assert _login(browser)[0] == 303

    status, _, page = browser.request("GET", "/opportunities")
    assert status == 200
    assert "商机跟进" in page and "活跃商机" in page
    assert "全栈开发工程师面试邀约，需在周五前确认" in page
    assert "杭州赢云贸易有限公司" in page and "张老师 hr@example.com" in page
    assert "回复邮件确认参加" in page and "2026-12-18" in page
    assert "待跟进 1" in page and "已结束 0" in page
    assert "别人的商机摘要" not in page and "别家公司" not in page
    assert f'id="opp-{own_id}"' in page
    assert 'class="topbar-link active" href="/opportunities"' in page
    # 默认展示；提供按来源邮件时间排序按钮与卡片时间戳，首次点击最新在前
    assert 'data-opp-scope' in page and 'data-opp-sort aria-pressed="false"' in page
    assert "按时间排序" in page and "已按时间排序（最新在前）" in page
    expected_ts = int(datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc).timestamp())
    assert f'data-opp-time="{expected_ts}"' in page

    dashboard = browser.request("GET", "/")[2]
    assert "商机线索" in dashboard
    assert f'href="/opportunities#opp-{own_id}"' in dashboard
    assert "商机 · 面试邀约</a>" in dashboard
    assert 'href="/opportunities">查看全部并跟进 →</a>' in dashboard
    assert 'href="/opportunities">商机<span class="topbar-count">1</span></a>' in dashboard
    assert 'data-opp-sort aria-pressed="false"' in dashboard and "按时间排序" in dashboard
    assert "别人的商机" not in dashboard


def test_opportunity_update_validation_csrf_ownership_and_flash(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, opp_id = _seed(conn, day="2026-12-15", uid=1, label="important", subject="面试邀约")
        _, plain_id = _seed(conn, day="2026-12-15", uid=2, label="promo", subject="促销广告")
        _, other_id = _seed(
            conn, account="other@126.com", day="2026-12-15", uid=3, label="important", subject="别人的"
        )
        _seed_opp_with_conn(conn, opp_id)
        _seed_opp_with_conn(conn, plain_id, is_opportunity=False, summary="")
        _seed_opp_with_conn(conn, other_id)
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/opportunities")[2]
    csrf = _csrf(page)

    # CSRF 无效或缺失 → 403
    for form in (
        {"email_id": str(opp_id), "stage": "following"},
        {"csrf": "forged", "email_id": str(opp_id), "stage": "following"},
    ):
        status, _, body = browser.request("POST", "/opportunities/update", form)
        assert status == 403 and "请求被拒绝" in body
    status, _, _ = browser.request("POST", "/followup/retry", {"csrf": "forged"})
    assert status == 403

    # 参数校验
    status, _, _ = browser.request(
        "POST", "/opportunities/update", {"csrf": csrf, "email_id": "abc", "stage": "following"}
    )
    assert status == 400
    status, _, _ = browser.request(
        "POST", "/opportunities/update", {"csrf": csrf, "email_id": str(opp_id), "stage": "bogus"}
    )
    assert status == 400
    status, _, _ = browser.request(
        "POST",
        "/opportunities/update",
        {"csrf": csrf, "email_id": str(opp_id), "stage": "following", "note": "备" * 501},
    )
    assert status == 400

    # 越权：别人的邮件 404，且不泄露细节
    status, _, body = browser.request(
        "POST",
        "/opportunities/update",
        {"csrf": csrf, "email_id": str(other_id), "stage": "closed"},
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    conn = store.connect(_db(tmp_path))
    try:
        assert store.get_opportunities(conn, [other_id])[other_id].stage == "new"
    finally:
        conn.close()

    # 非商机邮件：提示无法更新
    status, headers, _ = browser.request(
        "POST",
        "/opportunities/update",
        {"csrf": csrf, "email_id": str(plain_id), "stage": "following"},
    )
    assert status == 303 and headers["location"] == "/opportunities"
    page = browser.request("GET", "/opportunities")[2]
    assert "尚未识别为商机，无法更新跟进状态" in page

    # 正常更新：重定向到对应卡片，提示只出现一次，数据库已更新
    status, headers, _ = browser.request(
        "POST",
        "/opportunities/update",
        {
            "csrf": csrf,
            "email_id": str(opp_id),
            "stage": "following",
            "note": "已回复确认参加 <script>alert(1)</script>",
        },
    )
    assert status == 303 and headers["location"] == f"/opportunities#opp-{opp_id}"
    page = browser.request("GET", "/opportunities")[2]
    assert "跟进状态已更新为「跟进中」" in page
    assert f'id="opp-{opp_id}"' in page
    # 跳转到卡片锚点时提示条固定在视口顶部、卡片留出偏移，保证保存反馈可见
    assert ".flash{position:sticky;top:10px" in page
    assert "scroll-margin-top:78px" in page
    assert "已回复确认参加 &lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page
    assert "待跟进 0" in page and "跟进中 1" in page
    assert "跟进状态已更新" not in browser.request("GET", "/opportunities")[2]
    conn = store.connect(_db(tmp_path))
    try:
        updated = store.get_opportunities(conn, [opp_id])[opp_id]
        assert updated.stage == "following"
        assert updated.note == "已回复确认参加 <script>alert(1)</script>"
    finally:
        conn.close()

    # 归入已忽略后出现在折叠区
    status, headers, _ = browser.request(
        "POST",
        "/opportunities/update",
        {"csrf": csrf, "email_id": str(opp_id), "stage": "ignored", "note": ""},
    )
    assert status == 303
    page = browser.request("GET", "/opportunities")[2]
    assert "已结束 / 已忽略（1）" in page and "暂无活跃商机" in page


def test_followup_retry_button_retries_only_failed(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, failed_id = _seed(conn, day="2026-12-15", uid=1, label="important", subject="识别失败邮件")
        _, ok_id = _seed(conn, day="2026-12-15", uid=2, label="promo", subject="已识别邮件")
        _seed_opp_with_conn(
            conn, failed_id, status="failed", is_opportunity=False, summary="",
            error="模型超时", generated_at=None,
        )
        _seed_opp_with_conn(
            conn, ok_id, is_opportunity=False, summary="", reason="推广非商机"
        )
    finally:
        conn.close()

    calls: list[dict] = []

    def fake_run(root, snapshot_obj, *, accounts=None, email_ids=None, date=None, force=False, trigger="cli", llm=None):
        from mailwatch.models import Opportunity

        calls.append(
            {
                "accounts": accounts,
                "email_ids": email_ids,
                "force": force,
                "trigger": trigger,
            }
        )
        conn2 = store.connect(_db(tmp_path))
        try:
            now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
            store.save_opportunity(
                conn2,
                Opportunity(
                    email_id=failed_id,
                    status="ok",
                    is_opportunity=True,
                    reason="重新识别成功",
                    category="job",
                    opportunity_type="面试邀约",
                    counterparty="某某公司",
                    summary="重新识别出的商机",
                    priority="medium",
                    input_hash="h2",
                    generated_at=now,
                    updated_at=now,
                ),
            )
        finally:
            conn2.close()
        return agents_service.FollowupBatchResult(
            total=1, analyzed=1, opportunities=1, model="qwen4-max", duration_ms=15
        )

    monkeypatch.setattr(agents_service, "run_followup_for_accounts", fake_run)

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/opportunities")[2]
    csrf = _csrf(page)
    assert "有 1 封邮件的商机识别失败" in page and "重新识别失败邮件" in page

    status, headers, _ = browser.request("POST", "/followup/retry", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/opportunities"
    assert calls == [
        {"accounts": ["163"], "email_ids": [failed_id], "force": True, "trigger": "web"}
    ]
    page = browser.request("GET", "/opportunities")[2]
    assert "商机重新识别完成：已识别 1 封（其中商机 1 条），失败 0 封" in page
    assert "重新识别出的商机" in page
    assert "商机重新识别完成" not in browser.request("GET", "/opportunities")[2]

    # 没有失败记录时不再调用服务
    status, headers, _ = browser.request("POST", "/followup/retry", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/opportunities"
    assert len(calls) == 1
    page = browser.request("GET", "/opportunities")[2]
    assert "没有需要重新识别的失败邮件" in page


def test_sync_flash_mentions_opportunity_outcome():
    found = web._format_sync_outcome(
        SyncOutcome(exit_code=0, fetched=1, inserted=1, opportunities_found=2)
    )
    assert found[0] == "ok" and "新识别商机 2 条" in found[1]

    both = web._format_sync_outcome(
        SyncOutcome(
            exit_code=0,
            fetched=2,
            inserted=2,
            insights_generated=1,
            opportunities_found=1,
            opportunities_failed=1,
        )
    )
    assert both[0] == "ok"
    assert "智能解读新生成 1 封" in both[1]
    assert "新识别商机 1 条" in both[1] and "商机识别失败 1 封" in both[1]

    failed = web._format_sync_outcome(
        SyncOutcome(exit_code=0, fetched=0, opportunity_error="HTTP 403 额度不足")
    )
    assert failed[0] == "warn"
    assert "暂无新邮件" in failed[1] and "商机识别未完成" in failed[1]


# ---------------------------------------------------------------------------
# 邮件生成智能体（回复草稿）：独立草稿页、生成、编辑、下载 .eml 与删除
# ---------------------------------------------------------------------------


def _save_draft(conn, email_id: int, **kwargs) -> None:
    from mailwatch.models import EmailDraft

    now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    data = dict(
        email_id=email_id,
        status="ok",
        subject="Re: 面试邀约",
        body="您好：\n\n确认参加面试。\n\n[你的姓名]",
        key_points=("确认参加视频面试",),
        cautions=("请填写真实姓名",),
        tone="formal",
        intent="",
        model="qwen4-max",
        input_hash="h1",
        generated_at=now,
        updated_at=now,
    )
    data.update(kwargs)
    store.save_draft(conn, EmailDraft(**data))


def test_drafts_page_requires_login_and_shows_empty_state(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])

    status, headers, _ = browser.request("GET", "/drafts")
    assert status == 303 and headers["location"] == "/login"
    # 未登录的写请求直接跳登录，不进入 CSRF/参数校验
    status, headers, _ = browser.request(
        "POST", "/drafts/generate", {"csrf": "x", "email_id": "1"}
    )
    assert status == 303 and headers["location"] == "/login"
    for path in ("/drafts/update", "/drafts/delete"):
        status, headers, _ = browser.request("POST", path, {"csrf": "x", "email_id": "1"})
        assert status == 303 and headers["location"] == "/login"

    assert _login(browser)[0] == 303
    status, _, page = browser.request("GET", "/drafts")
    assert status == 200
    assert "回复草稿" in page and "共 0 份草稿" in page
    assert "暂无回复草稿" in page and "mailwatch draft --email-id 编号" in page
    assert "不会自动发送任何邮件" in page
    assert 'class="topbar-link active" href="/drafts">草稿</a>' in page
    assert "sk-test-llm" not in page and PASSWORD not in page

    # 看板与商机页顶栏也有「草稿」入口
    dashboard = browser.request("GET", "/")[2]
    assert 'href="/drafts">草稿</a>' in dashboard
    assert 'class="topbar-link active" href="/"' in dashboard
    opportunities = browser.request("GET", "/opportunities")[2]
    assert 'href="/drafts">草稿</a>' in opportunities


def test_draft_generate_csrf_validation_ownership_and_flash(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, own_id = _seed(conn, uid=1, label="promo", subject="促销广告")
        _, other_id = _seed(
            conn, account="other@126.com", uid=2, label="important", subject="别人的邮件"
        )
    finally:
        conn.close()

    calls: list[tuple] = []

    def fake_run(
        root, snapshot_obj, email_id, *, tone="formal", intent="", force=True, trigger="web", llm=None
    ):
        calls.append((email_id, tone, intent, force, trigger))
        if intent == "失败演示":
            return agents_service.DraftBatchResult(
                total=1,
                generated=0,
                failed=1,
                errors=(f"#{email_id} 输出校验未通过：body",),
                model="qwen4-max",
            )
        if tone == "friendly":
            return agents_service.DraftBatchResult(
                total=1,
                skipped=1,
                error="未配置 LLM API Key（LLM_API_KEY），无法生成邮件草稿",
            )
        return agents_service.DraftBatchResult(
            total=1, generated=1, model="qwen4-max", duration_ms=15, llm_calls=1, llm_tokens=40
        )

    monkeypatch.setattr(agents_service, "run_draft_for_email", fake_run)
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/drafts")[2]
    csrf = _csrf(page)

    # CSRF 无效/缺失 → 403，服务不被调用
    for form in ({"email_id": str(own_id)}, {"csrf": "forged", "email_id": str(own_id)}):
        status, _, body = browser.request("POST", "/drafts/generate", form)
        assert status == 403 and "请求被拒绝" in body
    assert calls == []

    # 参数校验
    status, _, _ = browser.request(
        "POST", "/drafts/generate", {"csrf": csrf, "email_id": "abc"}
    )
    assert status == 400
    status, _, _ = browser.request(
        "POST", "/drafts/generate", {"csrf": csrf, "email_id": str(own_id), "tone": "bogus"}
    )
    assert status == 400
    status, _, _ = browser.request(
        "POST",
        "/drafts/generate",
        {"csrf": csrf, "email_id": str(own_id), "intent": "字" * 201},
    )
    assert status == 400
    # 越权：别人的邮件 404，不泄露存在性细节
    status, _, body = browser.request(
        "POST", "/drafts/generate", {"csrf": csrf, "email_id": str(other_id)}
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    assert calls == []

    # 正常生成（任意标签邮件都可起草）：跳回草稿卡片，提示只出现一次
    status, headers, _ = browser.request(
        "POST",
        "/drafts/generate",
        {
            "csrf": csrf,
            "email_id": str(own_id),
            "tone": "concise",
            "intent": "  确认参加 \n 询问流程  ",
        },
    )
    assert status == 303 and headers["location"] == f"/drafts#draft-{own_id}"
    assert calls[-1] == (own_id, "concise", "确认参加 询问流程", True, "web")
    page = browser.request("GET", "/drafts")[2]
    assert f"回复草稿已生成：#{own_id}" in page
    assert "语气：简洁直接" in page and "qwen4-max" in page and "15 ms" in page
    assert "可在下方修改并复制或下载 .eml 后自行发送" in page
    assert "sk-test-llm" not in page and PASSWORD not in page
    assert "回复草稿已生成" not in browser.request("GET", "/drafts")[2]

    # 生成失败：带回失败原因，重定向回草稿页
    status, headers, _ = browser.request(
        "POST",
        "/drafts/generate",
        {"csrf": csrf, "email_id": str(own_id), "tone": "concise", "intent": "失败演示"},
    )
    assert status == 303 and headers["location"] == "/drafts"
    page = browser.request("GET", "/drafts")[2]
    assert "回复草稿生成失败" in page and "输出校验未通过" in page

    # 未配置 Key：给出明确提示
    status, headers, _ = browser.request(
        "POST", "/drafts/generate", {"csrf": csrf, "email_id": str(own_id), "tone": "friendly"}
    )
    assert status == 303 and headers["location"] == "/drafts"
    page = browser.request("GET", "/drafts")[2]
    assert "回复草稿生成失败" in page and "未配置 LLM API Key" in page


def test_draft_update_validation_ownership_and_persists(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, own_id = _seed(conn, uid=1, label="important", subject="面试邀约", sender="hr@example.com")
        _, plain_id = _seed(conn, uid=2, label="promo", subject="促销广告")
        _, other_id = _seed(
            conn, account="other@126.com", uid=3, label="important", subject="别人的邮件"
        )
        _save_draft(conn, own_id)
        _save_draft(conn, other_id, subject="Re: 别人的邮件")
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    status, _, page = browser.request("GET", "/drafts")
    assert status == 200
    csrf = _csrf(page)

    # 只展示当前账号草稿；卡片含要点、发送前确认、编辑表单、复制与下载入口
    assert f'id="draft-{own_id}"' in page and f'id="draft-{other_id}"' not in page
    assert "共 1 份草稿" in page
    assert "确认参加面试" in page and "草稿要点" in page and "发送前请确认" in page
    assert "请填写真实姓名" in page and "语气：正式得体" in page
    assert f'id="draft-form-{own_id}"' in page and 'action="/drafts/update"' in page
    assert 'data-draft-copy="subject"' in page and 'data-draft-copy="body"' in page
    assert f'href="/drafts/eml?email_id={own_id}" download' in page
    assert "保存修改" in page and "重新生成" in page and "删除草稿" in page
    assert "查看原邮件正文摘录" in page

    # CSRF 与参数校验
    for form in (
        {"email_id": str(own_id), "subject": "s", "body": "b"},
        {"csrf": "forged", "email_id": str(own_id), "subject": "s", "body": "b"},
    ):
        status, _, body = browser.request("POST", "/drafts/update", form)
        assert status == 403 and "请求被拒绝" in body
    bad_forms = (
        {"csrf": csrf, "email_id": "abc", "subject": "s", "body": "b"},
        {"csrf": csrf, "email_id": str(own_id), "subject": "   ", "body": "b"},
        {"csrf": csrf, "email_id": str(own_id), "subject": "主" * 201, "body": "b"},
        {"csrf": csrf, "email_id": str(own_id), "subject": "s", "body": "  "},
        {"csrf": csrf, "email_id": str(own_id), "subject": "s", "body": "正" * 8001},
    )
    for form in bad_forms:
        status, _, _ = browser.request("POST", "/drafts/update", form)
        assert status == 400

    # 越权：别人的草稿 404 且未被修改
    status, _, body = browser.request(
        "POST",
        "/drafts/update",
        {"csrf": csrf, "email_id": str(other_id), "subject": "改", "body": "改"},
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body

    # 尚未生成草稿的自己的邮件：提示无法保存
    status, headers, _ = browser.request(
        "POST",
        "/drafts/update",
        {"csrf": csrf, "email_id": str(plain_id), "subject": "s", "body": "b"},
    )
    assert status == 303 and headers["location"] == "/drafts"
    page = browser.request("GET", "/drafts")[2]
    assert f"邮件 #{plain_id} 尚未生成回复草稿，无法保存。" in page

    # 正常保存：主题折叠空白、正文换行归一化并去首尾空白，落库且保留要点/语气
    status, headers, _ = browser.request(
        "POST",
        "/drafts/update",
        {
            "csrf": csrf,
            "email_id": str(own_id),
            "subject": "  Re: 面试邀约\r\n 确认  ",
            "body": "张老师您好：\r\n\r\n已确认参加面试。\r\n[你的姓名]  ",
        },
    )
    assert status == 303 and headers["location"] == f"/drafts#draft-{own_id}"
    page = browser.request("GET", "/drafts")[2]
    assert f"回复草稿已保存：#{own_id}。" in page
    assert 'value="Re: 面试邀约 确认"' in page
    assert "已确认参加面试。" in page
    # 跳转到草稿锚点时提示条固定在视口顶部、卡片留出偏移，保证保存反馈可见
    assert ".flash{position:sticky;top:10px" in page
    assert "scroll-margin-top:78px" in page
    assert "回复草稿已保存" not in browser.request("GET", "/drafts")[2]

    conn = store.connect(_db(tmp_path))
    try:
        drafts = store.get_drafts(conn, [own_id, other_id])
        saved = drafts[own_id]
        assert saved.status == "ok"
        assert saved.subject == "Re: 面试邀约 确认"
        assert saved.body == "张老师您好：\n\n已确认参加面试。\n[你的姓名]"
        assert saved.tone == "formal" and saved.model == "qwen4-max"
        assert saved.key_points == ("确认参加视频面试",)
        assert saved.cautions == ("请填写真实姓名",)
        assert saved.updated_at > saved.generated_at
        assert drafts[other_id].subject == "Re: 别人的邮件"
    finally:
        conn.close()


def test_draft_delete_and_eml_download(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, own_id = _seed(conn, uid=1, label="important", subject="面试邀约", sender="hr@example.com")
        _, no_draft_id = _seed(conn, uid=2, label="promo", subject="促销广告")
        _, other_id = _seed(
            conn, account="other@126.com", uid=3, label="important", subject="别人的邮件"
        )
        _save_draft(
            conn,
            own_id,
            subject="Re: 面试邀约（回复）",
            body="张老师，您好：\n\n确认参加本周五的视频面试。\n\n[你的姓名]",
            intent="确认参加",
        )
        _save_draft(conn, other_id, subject="Re: 别人的邮件")
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])

    status, headers, _ = browser.request("GET", f"/drafts/eml?email_id={own_id}")
    assert status == 303 and headers["location"] == "/login"
    assert _login(browser)[0] == 303

    status, _, _ = browser.request("GET", "/drafts/eml?email_id=abc")
    assert status == 400
    status, _, body = browser.request("GET", f"/drafts/eml?email_id={other_id}")
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    status, _, body = browser.request("GET", f"/drafts/eml?email_id={no_draft_id}")
    assert status == 404 and "尚未生成回复草稿" in body

    # 下载 .eml：标准邮件结构、附件头、CRLF 行尾、UTF-8 正文，不携带敏感凭证
    status, headers, raw = browser.request(
        "GET", f"/drafts/eml?email_id={own_id}", binary=True
    )
    assert status == 200
    assert headers["content-type"] == "message/rfc822"
    assert (
        headers["content-disposition"]
        == f'attachment; filename="mailwatch-reply-{own_id}.eml"'
    )
    assert "sk-test-llm" not in raw.decode("utf-8", "replace")

    import email.policy
    from email.parser import BytesParser

    parsed = BytesParser(policy=email.policy.default).parsebytes(raw)
    assert parsed["From"] == "me@163.com"
    assert parsed["To"] == "hr@example.com"
    assert parsed["Subject"] == "Re: 面试邀约（回复）"
    assert parsed["Date"] and parsed["Message-ID"] is None
    content = parsed.get_content()
    assert "确认参加本周五的视频面试" in content and "[你的姓名]" in content
    assert b"\r\n" in raw

    # .eml 头部防注入：主题/地址中的换行折叠为空格，不产生额外头字段
    from types import SimpleNamespace

    fake_mail = SimpleNamespace(sender="hr@example.com\r\nBcc: evil@example.com")
    fake_draft = SimpleNamespace(subject="Re: 面试\r\nBcc: evil@example.com", body="正文")
    evil_raw = web.build_reply_eml(fake_draft, fake_mail, from_email="me@163.com")
    evil = BytesParser(policy=email.policy.compat32).parsebytes(evil_raw)
    assert "Bcc" not in evil.keys() and b"\r\nBcc:" not in evil_raw
    assert evil["To"] == "hr@example.com Bcc: evil@example.com"
    from email.header import decode_header, make_header

    assert str(make_header(decode_header(evil["Subject"]))) == "Re: 面试 Bcc: evil@example.com"

    # 删除草稿：CSRF / 参数 / 越权 / 无草稿 / 正常删除
    page = browser.request("GET", "/drafts")[2]
    csrf = _csrf(page)
    assert f'id="draft-{own_id}"' in page and f'id="draft-{other_id}"' not in page
    for form in ({"email_id": str(own_id)}, {"csrf": "forged", "email_id": str(own_id)}):
        status, _, body = browser.request("POST", "/drafts/delete", form)
        assert status == 403 and "请求被拒绝" in body
    status, _, _ = browser.request(
        "POST", "/drafts/delete", {"csrf": csrf, "email_id": "abc"}
    )
    assert status == 400
    status, _, body = browser.request(
        "POST", "/drafts/delete", {"csrf": csrf, "email_id": str(other_id)}
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    status, headers, _ = browser.request(
        "POST", "/drafts/delete", {"csrf": csrf, "email_id": str(no_draft_id)}
    )
    assert status == 303 and headers["location"] == "/drafts"
    page = browser.request("GET", "/drafts")[2]
    assert f"邮件 #{no_draft_id} 尚无回复草稿。" in page

    status, headers, _ = browser.request(
        "POST", "/drafts/delete", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == "/drafts"
    page = browser.request("GET", "/drafts")[2]
    assert f"回复草稿已删除：#{own_id}。" in page
    assert f'id="draft-{own_id}"' not in page and "暂无回复草稿" in page

    conn = store.connect(_db(tmp_path))
    try:
        assert own_id not in store.get_drafts(conn, [own_id])
        assert store.get_drafts(conn, [other_id])[other_id].subject == "Re: 别人的邮件"
    finally:
        conn.close()

    status, _, _ = browser.request("GET", f"/drafts/eml?email_id={own_id}")
    assert status == 404
    status, headers, _ = browser.request(
        "POST", "/drafts/delete", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == "/drafts"
    page = browser.request("GET", "/drafts")[2]
    assert f"邮件 #{own_id} 尚无回复草稿。" in page


def test_dashboard_and_opportunities_show_draft_buttons_and_links(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, with_draft = _seed(conn, uid=1, label="important", subject="账单提醒")
        _, no_draft = _seed(conn, uid=2, label="important", subject="面试邀约")
        _, other_id = _seed(
            conn, account="other@126.com", uid=3, label="important", subject="别人的邮件"
        )
        _save_draft(conn, with_draft, subject="Re: 账单提醒")
        _save_draft(conn, other_id, subject="Re: 别人的邮件")
        _seed_opp_with_conn(conn, with_draft, summary="账单分期商机")
        _seed_opp_with_conn(conn, no_draft, summary="面试邀约商机")
        _seed_opp_with_conn(conn, other_id, summary="别人的商机")
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303

    # 看板邮件明细：操作列；有草稿显示「查看草稿」，无草稿显示「生成回复」表单
    dashboard = browser.request("GET", "/")[2]
    assert "<th>操作</th>" in dashboard
    assert f'href="/drafts#draft-{with_draft}">查看草稿</a>' in dashboard
    assert f'class="draft-link" href="/drafts#draft-{with_draft}"' in dashboard
    assert f'name="email_id" value="{no_draft}"' in dashboard
    assert 'class="draft-gen" method="post" action="/drafts/generate"' in dashboard
    assert "生成回复</button>" in dashboard and 'name="tone" value="formal"' in dashboard
    assert f"#draft-{with_draft}" in dashboard and "别人的邮件" not in dashboard
    # 无草稿的邮件在「邮件明细」行与「商机线索」卡片各有一个生成按钮
    assert dashboard.count("生成回复</button>") == 2

    # 商机页卡片：已有草稿显示「查看回复草稿 →」，无草稿显示「生成回复」按钮
    opportunities = browser.request("GET", "/opportunities")[2]
    assert f'href="/drafts#draft-{with_draft}">查看回复草稿 →</a>' in opportunities
    assert 'class="opp-draft-form draft-gen" method="post" action="/drafts/generate"' in opportunities
    assert "生成回复</button>" in opportunities
    assert "别人的商机" not in opportunities and f"#draft-{other_id}" not in opportunities

    # 生成后看板按钮立即切换为查看草稿链接
    conn = store.connect(_db(tmp_path))
    try:
        _save_draft(conn, no_draft, subject="Re: 面试邀约")
    finally:
        conn.close()
    dashboard = browser.request("GET", "/")[2]
    assert f'href="/drafts#draft-{no_draft}">查看草稿</a>' in dashboard
    assert "生成回复</button>" not in dashboard


# ---------------------------------------------------------------------------
# 风险评估智能体：独立风险页、重新评估、失败重试、顶栏与看板徽标
# ---------------------------------------------------------------------------


def _save_risk_web(
    conn,
    email_id: int,
    *,
    level: str = "low",
    status: str = "ok",
    categories: tuple[str, ...] = (),
    summary: str = "风险结论",
    evidences: tuple[str, ...] = (),
    advice: tuple[str, ...] = (),
    error: str = "",
) -> None:
    from mailwatch.models import RiskAssessment

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    store.save_risk(
        conn,
        RiskAssessment(
            email_id=email_id,
            status=status,
            level=level,
            categories=categories,
            summary=summary,
            evidences=evidences,
            advice=advice,
            model="qwen4-max",
            error=error,
            input_hash="h",
            generated_at=now if status == "ok" else None,
            updated_at=now,
        ),
    )


def test_risks_page_requires_login_shows_cards_filters_and_topbar(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, high_id = _seed(conn, uid=1, label="spam", subject="可疑退款邮件", sender="refund@evil.example")
        _, medium_id = _seed(conn, uid=2, label="notice", subject="发票待确认")
        _, low_id = _seed(conn, uid=3, label="promo", subject="会员促销")
        _, other_id = _seed(conn, account="other@126.com", uid=4, label="spam", subject="别人的邮件")
        _save_risk_web(
            conn,
            high_id,
            level="high",
            categories=("phishing",),
            summary="冒充客服索要验证码 <b>x</b>",
            evidences=("邮件头认证失败",),
            advice=("不要点击陌生链接",),
        )
        _save_risk_web(conn, medium_id, level="medium", categories=("business",), summary="条款待核实")
        _save_risk_web(conn, low_id, level="low", summary="常规推广")
        _save_risk_web(conn, other_id, level="high", summary="别人的高风险", categories=("other",))
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    status, headers, _ = browser.request("GET", "/risks")
    assert status == 303 and headers["location"].startswith("/login")

    assert _login(browser)[0] == 303
    status, _, page = browser.request("GET", "/risks")
    assert status == 200 and "<title>风险评估 · MailWatch</title>" in page
    # 顶栏「风险」高亮 + 仅当前账号的高风险数徽标
    assert 'class="topbar-link active" href="/risks">风险<span class="topbar-count topbar-count-risk">1</span></a>' in page
    # 只显示当前账号的评估结果；计数与筛选链接
    assert f'id="risk-{high_id}"' in page and f'id="risk-{medium_id}"' in page and f'id="risk-{low_id}"' in page
    assert "别人的高风险" not in page and f'id="risk-{other_id}"' not in page
    assert "高风险 1" in page and "中风险 1" in page and "低风险 1" in page
    assert 'class="risk-filter-btn active" href="/risks">全部 <b>3</b></a>' in page
    assert 'class="risk-filter-btn" href="/risks?level=high">高风险 <b>1</b></a>' in page
    # 卡片内容与转义
    assert "冒充客服索要验证码 &lt;b&gt;x&lt;/b&gt;" in page
    assert "冒充客服索要验证码 <b>x</b>" not in page
    assert "邮件头认证失败" in page and "不要点击陌生链接" in page
    assert f'href="/risks#risk-{high_id}"' not in page  # 页内是重新评估表单
    assert "重新评估" in page and 'action="/risks/assess"' in page
    assert "有 1 封邮件的风险评估失败" not in page

    # 按等级筛选与非法筛选参数
    filtered = browser.request("GET", "/risks?level=high")[2]
    assert f'id="risk-{high_id}"' in filtered
    assert f'id="risk-{medium_id}"' not in filtered and f'id="risk-{low_id}"' not in filtered
    assert 'class="risk-filter-btn active" href="/risks?level=high"' in filtered
    bogus = browser.request("GET", "/risks?level=bogus")[2]
    assert f'id="risk-{high_id}"' in bogus and f'id="risk-{low_id}"' in bogus
    assert 'class="risk-filter-btn active" href="/risks">全部 <b>3</b></a>' in bogus


def test_risk_assess_csrf_validation_ownership_and_flash(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, own_id = _seed(conn, uid=1, label="spam", subject="可疑邮件", sender="refund@evil.example")
        _, other_id = _seed(conn, account="other@126.com", uid=2, label="spam", subject="别人的邮件")
    finally:
        conn.close()

    calls: list[tuple] = []
    mode = {"value": "ok"}

    def fake_run(root, snapshot_obj, email_id, *, force=True, trigger="web", llm=None):
        calls.append((email_id, force, trigger))
        current = mode["value"]
        if current == "ok":
            return agents_service.RiskBatchResult(
                total=1, assessed=1, high_risk=1, model="qwen4-max", duration_ms=15,
                llm_calls=1, llm_tokens=40,
            )
        if current == "failed":
            return agents_service.RiskBatchResult(
                total=1, failed=1, errors=(f"#{email_id} 输出校验未通过：categories",),
                model="qwen4-max", duration_ms=10,
            )
        if current == "nokey":
            return agents_service.RiskBatchResult(
                total=1, skipped=1,
                error="未配置 LLM API Key（LLM_API_KEY），无法评估邮件风险",
            )
        raise RuntimeError("boom")

    monkeypatch.setattr(agents_service, "run_risk_for_email", fake_run)
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/risks")[2]
    csrf = _csrf(page)

    # CSRF 无效/缺失 → 403，服务不被调用
    for form in ({"email_id": str(own_id)}, {"csrf": "forged", "email_id": str(own_id)}):
        status, _, body = browser.request("POST", "/risks/assess", form)
        assert status == 403 and "请求被拒绝" in body
    assert calls == []

    # 邮件编号非法 → 400
    status, _, _ = browser.request("POST", "/risks/assess", {"csrf": csrf, "email_id": "abc"})
    assert status == 400
    # 越权：别人的邮件 404
    status, _, body = browser.request(
        "POST", "/risks/assess", {"csrf": csrf, "email_id": str(other_id)}
    )
    assert status == 404 and "不属于当前登录的邮箱账号" in body
    assert calls == []

    # 重新评估成功：303 跳回风险页对应卡片，提示只出现一次
    status, headers, _ = browser.request(
        "POST", "/risks/assess", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == f"/risks#risk-{own_id}"
    assert calls[-1] == (own_id, True, "web")
    page = browser.request("GET", "/risks")[2]
    assert (
        f"风险评估已更新：#{own_id}（高风险，模型 qwen4-max，耗时 15 ms）。可在下方查看依据与处置建议。"
        in page
    )
    assert "sk-test-llm" not in page and PASSWORD not in page
    assert "风险评估已更新" not in browser.request("GET", "/risks")[2]

    # 评估失败：带失败原因并跳回风险页
    mode["value"] = "failed"
    status, headers, _ = browser.request(
        "POST", "/risks/assess", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == "/risks"
    page = browser.request("GET", "/risks")[2]
    assert f"风险评估失败：#{own_id} 输出校验未通过：categories" in page

    # 未配置 Key：给出明确提示
    mode["value"] = "nokey"
    status, headers, _ = browser.request(
        "POST", "/risks/assess", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == "/risks"
    page = browser.request("GET", "/risks")[2]
    assert "风险评估失败：未配置 LLM API Key" in page

    # 服务抛异常：页面转提示不崩
    mode["value"] = "boom"
    status, headers, _ = browser.request(
        "POST", "/risks/assess", {"csrf": csrf, "email_id": str(own_id)}
    )
    assert status == 303 and headers["location"] == "/risks"
    page = browser.request("GET", "/risks")[2]
    assert "风险评估失败：RuntimeError: boom" in page


def test_risk_retry_only_failed_and_no_failed_hint(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, failed_id = _seed(conn, uid=1, label="spam", subject="评估失败邮件", sender="refund@evil.example")
        _, ok_id = _seed(conn, uid=2, label="important", subject="已评估邮件")
        _, other_id = _seed(conn, account="other@126.com", uid=3, label="spam", subject="别人的邮件")
        _save_risk_web(conn, failed_id, status="failed", level="medium", error="模型超时")
        _save_risk_web(conn, ok_id, level="low", summary="常规邮件")
        _save_risk_web(conn, other_id, status="failed", level="high", error="模型超时")
    finally:
        conn.close()

    calls: list[dict] = []

    def fake_run(root, snapshot_obj, *, accounts=None, email_ids=None, date=None, force=False, trigger="cli", llm=None):
        calls.append(
            {"accounts": accounts, "email_ids": email_ids, "force": force, "trigger": trigger}
        )
        conn2 = store.connect(_db(tmp_path))
        try:
            now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
            from mailwatch.models import RiskAssessment

            store.save_risk(
                conn2,
                RiskAssessment(
                    email_id=failed_id,
                    status="ok",
                    level="high",
                    categories=("phishing",),
                    summary="重新评估：冒充客服索要验证码",
                    evidences=("认证失败",),
                    advice=("不要提供验证码",),
                    model="qwen4-max",
                    input_hash="h2",
                    generated_at=now,
                    updated_at=now,
                ),
            )
        finally:
            conn2.close()
        return agents_service.RiskBatchResult(
            total=1, assessed=1, high_risk=1, model="qwen4-max", duration_ms=12
        )

    monkeypatch.setattr(agents_service, "run_risk_for_accounts", fake_run)
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303
    page = browser.request("GET", "/risks")[2]
    csrf = _csrf(page)
    assert "有 1 封邮件的风险评估失败" in page and "重新评估失败邮件" in page

    # CSRF 无效 → 403，服务不被调用
    status, _, body = browser.request("POST", "/risks/retry", {"csrf": "forged"})
    assert status == 403 and "请求被拒绝" in body
    assert calls == []

    # 只重试当前账号的失败邮件
    status, headers, _ = browser.request("POST", "/risks/retry", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/risks"
    assert calls == [
        {"accounts": ["163"], "email_ids": [failed_id], "force": True, "trigger": "web"}
    ]
    page = browser.request("GET", "/risks")[2]
    assert "风险重新评估完成：已评估 1 封（高风险 1、中风险 0、低风险 0），失败 0 封。" in page
    assert "重新评估：冒充客服索要验证码" in page
    assert "有 1 封邮件的风险评估失败" not in page
    assert "风险重新评估完成" not in browser.request("GET", "/risks")[2]

    # 没有失败记录时不再调用服务
    status, headers, _ = browser.request("POST", "/risks/retry", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/risks"
    assert len(calls) == 1
    page = browser.request("GET", "/risks")[2]
    assert "没有需要重新评估的失败邮件。" in page


def test_dashboard_and_opportunities_show_risk_badge_and_links(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    try:
        _, high_id = _seed(conn, uid=1, label="spam", subject="紧急：账户异常", sender="security@evil.example")
        _, medium_id = _seed(conn, uid=2, label="important", subject="面试邀约")
        _, other_id = _seed(conn, account="other@126.com", uid=3, label="spam", subject="别人的邮件")
        _save_risk_web(
            conn, high_id, level="high", categories=("phishing",),
            summary="冒充银行索要密码", evidences=("认证失败",), advice=("不要点击链接",),
        )
        _save_risk_web(conn, medium_id, level="medium", categories=("business",), summary="条款待核实")
        _save_risk_web(conn, other_id, level="high", categories=("other",), summary="别人的高风险")
        _seed_opp_with_conn(conn, medium_id, summary="面试邀约商机")
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303

    # 看板：顶栏风险徽标、风险提醒、邮件行徽标跳转风险页
    dashboard = browser.request("GET", "/")[2]
    assert 'href="/risks">风险<span class="topbar-count topbar-count-risk">1</span></a>' in dashboard
    assert f'href="/risks#risk-{high_id}"' in dashboard
    assert f'href="/risks#risk-{medium_id}"' in dashboard
    assert 'class="risk-badge r-high"' in dashboard and 'class="risk-badge r-medium"' in dashboard
    assert '<section class="card risk-alert-card">' in dashboard and "风险提醒" in dashboard
    assert "紧急：账户异常：冒充银行索要密码" in dashboard
    assert "当日有 1 封高风险邮件" in dashboard
    assert "别人的高风险" not in dashboard and f"#risk-{other_id}" not in dashboard
    # 商机卡片：中风险结论提示
    assert "opp-line risk-assess" in dashboard and "条款待核实" in dashboard

    # 商机页：风险徽标与提示、跳到风险页
    opportunities = browser.request("GET", "/opportunities")[2]
    assert 'href="/risks">风险<span class="topbar-count topbar-count-risk">1</span></a>' in opportunities
    assert f'href="/risks#risk-{medium_id}"' in opportunities
    assert 'class="risk-badge r-medium"' in opportunities
    assert 'class="opp-risk-note"><b>中风险</b>条款待核实' in opportunities
    assert "别人的高风险" not in opportunities

    # 草稿页顶栏也带风险徽标
    drafts = browser.request("GET", "/drafts")[2]
    assert 'href="/risks">风险<span class="topbar-count topbar-count-risk">1</span></a>' in drafts


def test_sync_flash_mentions_risk_outcome():
    found = web._format_sync_outcome(
        SyncOutcome(exit_code=0, fetched=1, inserted=1, risks_assessed=2, risks_high=1)
    )
    assert found[0] == "ok"
    assert "风险评估 2 封（高风险 1）" in found[1]

    failed = web._format_sync_outcome(
        SyncOutcome(exit_code=0, fetched=1, inserted=1, risks_assessed=1, risks_failed=1)
    )
    assert "风险评估 1 封" in failed[1] and "风险评估失败 1 封" in failed[1]

    broken = web._format_sync_outcome(
        SyncOutcome(exit_code=0, fetched=0, risk_error="未配置 LLM API Key（LLM_API_KEY）")
    )
    assert broken[0] == "warn"
    assert "风险评估未完成：未配置 LLM API Key" in broken[1]


def test_risks_and_opportunities_pages_limit_to_recent_five_mail_dates(serve, tmp_path):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    days = [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-05",
        "2026-12-06",
    ]
    try:
        ids = {}
        for index, day in enumerate(days, start=1):
            _, ids[day] = _seed(conn, day=day, uid=index, label="spam", subject=f"日期{day}")
        _, other_id = _seed(conn, account="other@126.com", day="2026-12-06", uid=9, label="spam", subject="别人的邮件")
        _save_risk_web(
            conn, ids["2026-12-01"], level="high", categories=("phishing",),
            summary="旧日期高风险", evidences=("认证失败",), advice=("不要点击链接",),
        )
        _save_risk_web(conn, ids["2026-12-06"], level="medium", categories=("business",), summary="近期中风险")
        _save_risk_web(conn, ids["2026-12-03"], level="low", summary="近期低风险")
        _save_risk_web(conn, other_id, level="high", categories=("other",), summary="别人的高风险")
        _seed_opp_with_conn(conn, ids["2026-12-01"], summary="旧日期商机")
        _seed_opp_with_conn(conn, ids["2026-12-06"], summary="近期商机")
    finally:
        conn.close()

    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303

    # 风险页：只展示最近 5 个有邮件日期（12-02 ~ 12-06）的结果，顶栏高危数仍按全部历史
    risks = browser.request("GET", "/risks")[2]
    assert (
        '<div class="risk-scope">当前仅显示最近 5 天（最近 5 个有邮件记录的日期：'
        "2026-12-02 ～ 2026-12-06）；顶栏高危数徽标仍按全部历史统计。</div>"
    ) in risks
    assert 'href="/risks">风险<span class="topbar-count topbar-count-risk">1</span></a>' in risks
    assert f'id="risk-{ids["2026-12-06"]}"' in risks and f'id="risk-{ids["2026-12-03"]}"' in risks
    assert f'id="risk-{ids["2026-12-01"]}"' not in risks and "旧日期高风险" not in risks
    assert "全部 <b>2</b>" in risks and "高风险 <b>0</b>" in risks
    assert "中风险 <b>1</b>" in risks and "低风险 <b>1</b>" in risks
    filtered = browser.request("GET", "/risks?level=high")[2]
    assert "暂无风险评估结果" in filtered and "旧日期高风险" not in filtered

    # 商机页：只展示窗口内商机，顶栏商机徽标仍按全部历史活跃商机
    opps = browser.request("GET", "/opportunities")[2]
    assert (
        '<div class="opp-scope">当前仅显示最近 5 天（最近 5 个有邮件记录的日期：'
        "2026-12-02 ～ 2026-12-06）；顶栏商机数徽标仍按全部历史统计。</div>"
    ) in opps
    assert '<a class="topbar-link active" href="/opportunities">商机<span class="topbar-count">2</span></a>' in opps
    assert "近期商机" in opps and "旧日期商机" not in opps
    assert "待跟进 1" in opps and "共 1 条" in opps


def test_retry_buttons_only_retry_failed_within_recent_window(serve, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path)
    conn = store.connect(_db(tmp_path))
    days = [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-05",
        "2026-12-06",
    ]
    try:
        ids = {}
        for index, day in enumerate(days, start=1):
            _, ids[day] = _seed(conn, day=day, uid=index, label="spam", subject=f"日期{day}")
        _save_risk_web(conn, ids["2026-12-01"], status="failed", level="medium", error="旧失败")
        _save_risk_web(conn, ids["2026-12-06"], status="failed", level="medium", error="近期失败")
        _seed_opp_with_conn(conn, ids["2026-12-01"], status="failed", is_opportunity=False, summary="旧失败商机")
        _seed_opp_with_conn(conn, ids["2026-12-06"], status="failed", is_opportunity=False, summary="近期失败商机")
    finally:
        conn.close()

    risk_calls: list[dict] = []
    opp_calls: list[dict] = []

    def fake_risk(root, snapshot_obj, **kwargs):
        risk_calls.append(kwargs)
        return agents_service.RiskBatchResult(total=1, assessed=1, low_risk=1)

    def fake_followup(root, snapshot_obj, **kwargs):
        opp_calls.append(kwargs)
        return agents_service.FollowupBatchResult(total=1, analyzed=1, opportunities=1)

    monkeypatch.setattr(agents_service, "run_risk_for_accounts", fake_risk)
    monkeypatch.setattr(agents_service, "run_followup_for_accounts", fake_followup)
    server = serve(snapshot)
    browser = Browser(server["host"], server["port"])
    assert _login(browser)[0] == 303

    page = browser.request("GET", "/risks")[2]
    assert "有 1 封邮件的风险评估失败" in page
    csrf = _csrf(page)
    status, headers, _ = browser.request("POST", "/risks/retry", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/risks"
    assert len(risk_calls) == 1
    assert risk_calls[0]["email_ids"] == [ids["2026-12-06"]]
    assert risk_calls[0]["accounts"] == ["163"]
    assert risk_calls[0]["force"] is True and risk_calls[0]["trigger"] == "web"

    page = browser.request("GET", "/opportunities")[2]
    assert "有 1 封邮件的商机识别失败" in page
    status, headers, _ = browser.request("POST", "/followup/retry", {"csrf": csrf})
    assert status == 303 and headers["location"] == "/opportunities"
    assert len(opp_calls) == 1
    assert opp_calls[0]["email_ids"] == [ids["2026-12-06"]]
    assert opp_calls[0]["accounts"] == ["163"]
    assert opp_calls[0]["force"] is True and opp_calls[0]["trigger"] == "web"
