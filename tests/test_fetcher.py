"""M2 采集测试：UID 水位线、163 ID 命令、只读 SELECT、失败退避、单封失败隔离。"""

from __future__ import annotations

import imaplib
from collections import Counter

import pytest

from mailwatch.fetcher import _needs_id, check_login, fetch
from mailwatch.models import Account, Watermark

MAIL_163 = Account(name="163", host="imap.163.com", port=993, username="me@163.com", token="token")
MAIL_QQ = Account(name="qq", host="imap.qq.com", port=993, username="me@qq.com", token="token")


class FakeClient:
    """模拟 imaplib.IMAP4_SSL 的最小接口，记录所有调用。"""

    def __init__(self, uids: list[int], *, fail_logins: int = 0, fail_fetch: set[int] | None = None):
        self.uids = uids
        self.fail_logins = fail_logins
        self.fail_fetch = fail_fetch or set()
        self.calls: list[tuple] = []

    def login(self, user, token):
        self.calls.append(("login", user, token))
        if self.fail_logins > 0:
            self.fail_logins -= 1
            raise imaplib.IMAP4.error("LOGIN failed")
        return "OK", [b"logged in"]

    def xatom(self, name, *args):
        self.calls.append((name, *args))
        return "OK", [b"ID completed"]

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def uid(self, command, uid, *args):
        self.calls.append(("uid", command, uid, *args))
        if command == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in self.uids)]
        if command == "FETCH":
            if int(uid) in self.fail_fetch:
                return "NO", [None]
            return "OK", [(None, f"raw-{uid}".encode())]
        return "OK", [b""]

    def close(self):
        self.calls.append(("close",))

    def logout(self):
        self.calls.append(("logout",))


def _factory(client, box):
    def make():
        box.append(client)
        return client

    return make


def test_needs_id_for_netease_and_qq_only():
    assert _needs_id("imap.163.com")
    assert _needs_id("imap.126.com")
    assert _needs_id("imap.yeah.net")
    assert _needs_id("imap.qq.com")
    assert _needs_id("imap.vip.qq.com")
    assert not _needs_id("imap.gmail.com")
    assert not _needs_id("outlook.office365.com")


def test_fetch_with_watermark_incremental_and_readonly():
    client = FakeClient([3, 4, 5])
    box: list[FakeClient] = []
    result = fetch(MAIL_163, Watermark("163", 2), client_factory=_factory(client, box), backoff_base=0.001)

    assert len(result.messages) == 3
    assert [m.uid for m in result.messages] == [3, 4, 5]
    assert result.watermark.uid == 5
    from mailwatch import __version__

    assert ("ID", f'("name" "mailwatch" "version" "{__version__}" "vendor" "mailwatch")') in client.calls
    select_call = [c for c in client.calls if c[0] == "select"][0]
    assert select_call[2] is True  # readonly
    search_call = [c for c in client.calls if c[0] == "uid" and c[1] == "SEARCH"][0]
    assert "UID 3:*" in search_call


def test_fetch_qq_sends_id_like_netease():
    client = FakeClient([1])
    result = fetch(MAIL_QQ, Watermark("qq", 0), client_factory=_factory(client, []), backoff_base=0.001)
    assert len(result.messages) == 1
    id_calls = [c for c in client.calls if c[0] == "ID"]
    assert len(id_calls) == 1
    # ID 必须在 select 之前发送，否则 QQ / 163 会返回 Unsafe Login
    assert client.calls.index(id_calls[0]) < [c[0] for c in client.calls].index("select")


def test_fetch_retries_login_with_backoff():
    client = FakeClient([1], fail_logins=2)
    result = fetch(MAIL_QQ, Watermark("qq", 0), retry_times=3, client_factory=_factory(client, []), backoff_base=0.001)
    assert len(result.messages) == 1
    assert sum(1 for c in client.calls if c[0] == "login") == 3


def test_fetch_single_message_failure_does_not_abort_batch():
    client = FakeClient([1, 2, 3], fail_fetch={2})
    result = fetch(MAIL_QQ, Watermark("qq", 0), client_factory=_factory(client, []), backoff_base=0.001)
    assert [m.uid for m in result.messages] == [1, 3]
    assert len(result.failures) == 1
    assert "uid=2" in result.failures[0]


def test_fetch_all_failures_reported_not_raised():
    client = FakeClient([], fail_logins=99)
    result = fetch(MAIL_QQ, Watermark("qq", 0), retry_times=1, client_factory=_factory(client, []), backoff_base=0.001)
    assert result.messages == ()
    assert any("采集连续失败" in f for f in result.failures)


def test_check_login_logs_in_selects_readonly_and_skips_fetch():
    client = FakeClient([1, 2])
    check_login(MAIL_163, client_factory=_factory(client, []))
    names = [call[0] for call in client.calls]
    assert ("login", "me@163.com", "token") in client.calls
    assert "ID" in names  # 163 登录后、SELECT 前必须发送 ID
    assert ("select", "INBOX", True) in client.calls
    assert "uid" not in names  # 只校验登录，不拉取任何邮件
    assert names[-2:] == ["close", "logout"]


def test_check_login_qq_sends_id_and_gmail_skips_id():
    qq = FakeClient([1])
    check_login(MAIL_QQ, client_factory=_factory(qq, []))
    assert any(call[0] == "ID" for call in qq.calls)

    gmail = Account(name="gmail", host="imap.gmail.com", port=993, username="me@gmail.com", token="t")
    gclient = FakeClient([1])
    check_login(gmail, client_factory=_factory(gclient, []))
    assert not any(call[0] == "ID" for call in gclient.calls)
    assert ("select", "INBOX", True) in gclient.calls


def test_check_login_failure_raises_but_still_closes():
    client = FakeClient([], fail_logins=1)
    with pytest.raises(imaplib.IMAP4.error):
        check_login(MAIL_163, client_factory=_factory(client, []))
    names = [call[0] for call in client.calls]
    assert "select" not in names and "uid" not in names
    assert names[-2:] == ["close", "logout"]
