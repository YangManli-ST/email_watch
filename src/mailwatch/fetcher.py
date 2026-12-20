"""M1 账号与凭证 + M2 邮件采集。

M1 只从配置快照取连接参数，不建立连接；M2 负责 IMAP over SSL 只读采集。
163/126 必须在 SELECT 前显式发送 ID 命令，否则返回 Unsafe Login。
"""

from __future__ import annotations

import imaplib
import logging
import time
from collections.abc import Callable
from email import policy
from email.parser import BytesParser

from . import __version__
from .config import ConfigSnapshot
from .models import Account, FetchResult, ProbeHeader, RawMessage, Watermark

_LOG = logging.getLogger("mailwatch.fetcher")

#: 可注入的客户端工厂，便于离线测试。签名：factory() -> 支持 imaplib.IMAP4_SSL 接口的对象。
ClientFactory = Callable[[], imaplib.IMAP4_SSL]

_NEEDS_ID = ("163.com", "126.com", "yeah.net", "qq.com")
_ID_COMMAND_ARGS = (
    f'("name" "mailwatch" "version" "{__version__}" "vendor" "mailwatch")'
)


def list_accounts(snapshot: ConfigSnapshot) -> tuple[Account, ...]:
    """M1：返回账号列表，按配置顺序去重后的稳定顺序。"""
    return snapshot.accounts


def _needs_id(host: str) -> bool:
    host = host.lower()
    return any(host == domain or host.endswith("." + domain) for domain in _NEEDS_ID)


def _send_id(client: imaplib.IMAP4_SSL) -> None:
    """163/126 专用：登录后、SELECT 前发送 IMAP ID 命令。

    imaplib 未内置 ID 命令，用扩展命令 xatom 发送（会自动登记命令状态），
    对不支持 ID 的服务器忽略错误。
    """
    try:
        typ, _data = client.xatom("ID", _ID_COMMAND_ARGS)
        if typ != "OK":
            _LOG.warning("ID 命令返回非 OK：%s", typ)
    except Exception as exc:  # noqa: BLE001 - 不支持 ID 的服务器继续尝试 SELECT
        _LOG.warning("ID 命令发送失败：%s: %s", type(exc).__name__, exc)


def _retry(func: Callable[[], object], *, retries: int, backoff_base: float) -> object:
    """指数退避重试；连续失败后抛最后一次异常。"""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - 网络异常统一按退避重试
            last_exc = exc
            if attempt < retries:
                delay = backoff_base * (2**attempt)
                _LOG.warning(
                    "网络操作失败，%s 秒后重试（%d/%d）：%s",
                    delay,
                    attempt + 1,
                    retries,
                    exc,
                )
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _open_client(
    account: Account,
    *,
    client_factory: ClientFactory,
) -> imaplib.IMAP4_SSL:
    """建立连接、登录、按需发送 ID 命令。"""
    client = client_factory()
    typ, _ = client.login(account.username, account.token)
    if typ != "OK":
        raise imaplib.IMAP4.error(f"登录失败：{typ}")
    if _needs_id(account.host):
        _send_id(client)
    return client


def fetch(
    account: Account,
    watermark: Watermark,
    *,
    retry_times: int = 3,
    backoff_base: float = 2.0,
    client_factory: ClientFactory | None = None,
) -> FetchResult:
    """M2：按 UID 水位线增量拉取原始邮件，只读，不修改邮箱。

    连接、登录与抓取阶段都按指数退避重试；单封 FETCH 失败记入 failures，
    不中断整批。水位线只在成功抓取后推进到本批最大 UID。
    """
    factory = client_factory or (lambda: imaplib.IMAP4_SSL(account.host, account.port))
    failures: list[str] = []
    messages: list[RawMessage] = []
    max_uid = watermark.uid

    def do_fetch() -> tuple[list[RawMessage], int, list[str]]:
        client = _open_client(account, client_factory=factory)
        batch_messages: list[RawMessage] = []
        batch_failures: list[str] = []
        batch_max = watermark.uid
        try:
            typ, _ = client.select(account.folder, readonly=True)
            if typ != "OK":
                raise imaplib.IMAP4.error(f"SELECT {account.folder} 失败：{typ}")

            searchcrit = f"UID {watermark.uid + 1}:*"
            typ, data = client.uid("SEARCH", None, searchcrit)
            if typ != "OK":
                raise imaplib.IMAP4.error(f"SEARCH 失败：{typ}")
            uids = [int(uid) for uid in data[0].split()] if data and data[0] else []

            for uid in uids:
                try:
                    typ, msg_data = client.uid("FETCH", str(uid), "(RFC822)")
                    if typ != "OK" or not msg_data or msg_data[0] is None:
                        raise imaplib.IMAP4.error("FETCH 返回空数据")
                    raw = msg_data[0][1]
                    if not isinstance(raw, bytes):
                        raise imaplib.IMAP4.error("FETCH 数据不是字节")
                    batch_messages.append(RawMessage(account=account.name, uid=uid, raw=raw))
                    batch_max = max(batch_max, uid)
                except Exception as exc:  # noqa: BLE001 - 单封失败不中断整批
                    batch_failures.append(f"uid={uid}: {type(exc).__name__}: {exc}")
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响已抓取结果
                pass
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass
        return batch_messages, batch_max, batch_failures

    try:
        messages, max_uid, failures = _retry(
            do_fetch, retries=retry_times, backoff_base=backoff_base
        )  # type: ignore[assignment]
    except Exception as exc:  # noqa: BLE001 - 连续失败写入 failures 并由上层记入运行记录
        failures.append(f"采集连续失败：{type(exc).__name__}: {exc}")

    return FetchResult(
        account=account.name,
        messages=tuple(messages),
        watermark=Watermark(account=account.name, uid=max_uid),
        failures=tuple(failures),
    )


def check_login(
    account: Account,
    *,
    timeout: int = 20,
    client_factory: ClientFactory | None = None,
) -> None:
    """登录校验：只登录并按需发送 ID、只读选中收件箱，不下邮件、不写库。

    供 Web 登录时校验授权码；登录或选中失败抛异常，由调用方转成页面提示。
    """
    factory = client_factory or (
        lambda: imaplib.IMAP4_SSL(account.host, account.port, timeout=timeout)
    )
    client = factory()
    try:
        typ, _data = client.login(account.username, account.token)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"登录失败：{typ}")
        if _needs_id(account.host):
            _send_id(client)
        typ, _data = client.select(account.folder, readonly=True)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"SELECT {account.folder} 失败：{typ}")
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响校验结论
            pass
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass


def probe(
    account: Account,
    *,
    limit: int = 10,
    timeout: int = 20,
    client_factory: ClientFactory | None = None,
) -> tuple[ProbeHeader, ...]:
    """只读连通性检查：登录、按需发 ID、以只读方式列出最近 limit 封邮件头。

    不写库、不推进水位线、不下载正文；登录或 SELECT 失败直接抛异常由调用方报告。
    """
    factory = client_factory or (
        lambda: imaplib.IMAP4_SSL(account.host, account.port, timeout=timeout)
    )
    client = factory()
    headers: list[ProbeHeader] = []
    try:
        typ, _data = client.login(account.username, account.token)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"登录失败：{typ}")
        if _needs_id(account.host):
            _send_id(client)
        typ, _data = client.select(account.folder, readonly=True)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"SELECT {account.folder} 失败：{typ}")
        typ, data = client.search(None, "ALL")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"SEARCH 失败：{typ}")
        uids = data[0].split() if data and data[0] else []
        for uid in reversed(uids[-max(0, limit) :]):
            typ, msg_data = client.uid(
                "FETCH",
                uid.decode(),
                "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
            )
            if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = BytesParser(policy=policy.default).parsebytes(msg_data[0][1])
            headers.append(
                ProbeHeader(
                    uid=int(uid),
                    sender=str(msg.get("From", "")),
                    subject=str(msg.get("Subject", "")),
                    date=str(msg.get("Date", "")),
                    message_id=str(msg.get("Message-ID", "")),
                )
            )
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响检查结果
            pass
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass
    return tuple(headers)
