"""连通性检查（probe）测试：只读、最近 N 封、ID 命令、不写库与退出码。"""

from __future__ import annotations

import imaplib

import pytest

from mailwatch import cli, fetcher
from mailwatch.config import ConfigSnapshot
from mailwatch.models import Account, ProbeHeader

ACCOUNT = Account(name="163", host="imap.163.com", port=993, username="me@163.com", token="token")


class FakeProbeClient:
    def __init__(self, uids: list[int]):
        self.uids = uids
        self.calls: list[tuple] = []

    def login(self, user, token):
        self.calls.append(("login", user, token))
        return "OK", [b"ok"]

    def xatom(self, name, *args):
        self.calls.append((name, *args))
        return "OK", [b"ID completed"]

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def search(self, charset, criterion):
        self.calls.append(("search", charset, criterion))
        return "OK", [b" ".join(str(u).encode() for u in self.uids)]

    def uid(self, command, uid, *args):
        self.calls.append(("uid", command, uid, *args))
        header = (
            "From: Bank <bill@bank.example>\r\n"
            "Subject: 测试主题\r\n"
            "Date: Tue, 15 Dec 2026 09:30:00 +0800\r\n"
            "Message-ID: <m%s@bank.example>\r\n\r\n"
        ) % uid
        return "OK", [(None, header.encode("utf-8"))]

    def close(self):
        self.calls.append(("close",))

    def logout(self):
        self.calls.append(("logout",))


def _snapshot(account: Account | None = None, *, token: str = "token") -> ConfigSnapshot:
    acc = account or Account(
        name=ACCOUNT.name,
        host=ACCOUNT.host,
        port=ACCOUNT.port,
        username=ACCOUNT.username,
        token=token,
    )
    if account is not None and token:
        acc = Account(
            name=acc.name,
            host=acc.host,
            port=acc.port,
            username=acc.username,
            token=token,
        )
    config = {
        "accounts": [
            {
                "name": acc.name,
                "host": acc.host,
                "port": acc.port,
                "username": acc.username,
                "token_env": "MAIL_163_TOKEN",
            }
        ],
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    return ConfigSnapshot(
        config=config,
        rules={"confidence_threshold": 0.7},
        rule_version="test",
        accounts=(acc,),
        base_dir=".",
        secrets={acc.name: token} if token else {},
    )


def test_probe_reads_only_recent_limit_and_is_readonly():
    client = FakeProbeClient([1, 2, 3, 4])
    headers = fetcher.probe(
        ACCOUNT, limit=2, client_factory=lambda: client
    )

    assert [h.uid for h in headers] == [4, 3]
    assert headers[0].sender == "Bank <bill@bank.example>"
    assert headers[0].subject == "测试主题"
    assert headers[0].message_id == "<m4@bank.example>"

    id_call = [c for c in client.calls if c[0] == "ID"]
    assert len(id_call) == 1  # 163 登录后发送 ID
    select_call = [c for c in client.calls if c[0] == "select"][0]
    assert select_call[2] is True  # readonly
    fetch_calls = [c for c in client.calls if c[0] == "uid" and c[1] == "FETCH"]
    assert len(fetch_calls) == 2
    assert "BODY.PEEK[HEADER.FIELDS" in fetch_calls[0][3]
    assert ("close",) in client.calls and ("logout",) in client.calls


def test_probe_cli_prints_headers(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        cli.fetcher,
        "probe",
        lambda account, limit=10: (
            ProbeHeader(uid=7, sender="hr@company.example", subject="面试通知", date="Tue, 15 Dec 2026"),
        ),
    )
    code = cli._probe(tmp_path, _snapshot(), None, 10)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "[163] me@163.com@imap.163.com:993 最近 1 封（只读）：" in out
    assert "UID 7" in out and "面试通知" in out


def test_probe_cli_missing_token_returns_config_error(tmp_path):
    assert cli._probe(tmp_path, _snapshot(token=""), None, 10) == cli.EXIT_CONFIG


def test_probe_cli_handles_failure_and_bad_limit(tmp_path, monkeypatch):
    def broken(account, limit=10):
        raise imaplib.IMAP4.error("LOGIN Login error or password error")

    monkeypatch.setattr(cli.fetcher, "probe", broken)
    assert cli._probe(tmp_path, _snapshot(), None, 10) == cli.EXIT_PARTIAL
    assert cli._probe(tmp_path, _snapshot(), None, 0) == cli.EXIT_CONFIG


def test_probe_cli_unknown_account(tmp_path):
    from mailwatch.config import ConfigError

    with pytest.raises(ConfigError, match="不存在的账号"):
        cli._probe(tmp_path, _snapshot(), ["nope"], 10)
