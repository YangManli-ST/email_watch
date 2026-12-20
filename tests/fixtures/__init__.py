"""离线样例邮件构造器：测试不依赖真实邮箱、网络或 LLM Key。"""

from __future__ import annotations

from email.header import Header
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime, timezone


def make_mail(
    *,
    subject: str = "测试邮件",
    sender: str = "sender@example.com",
    to: str = "me@163.com",
    body: str = "这是一封测试邮件正文。",
    html: str | None = None,
    message_id: str = "<test-1@example.com>",
    date: datetime | None = None,
    attachment: bool = False,
    attachments: list[tuple[str, bytes]] | None = None,
    auth_results: str | None = None,
) -> bytes:
    """构造一封 RFC822 原始邮件字节，用于 parser 测试。"""
    msg = EmailMessage()
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = sender
    msg["To"] = to
    msg["Message-ID"] = message_id
    msg["Date"] = format_datetime(date or datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc))
    msg["Received"] = "from mail.example for <me@163.com>; " + format_datetime(
        date or datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc)
    )
    if auth_results:
        msg["Authentication-Results"] = auth_results
    if html and not body:
        msg.set_content(html, subtype="html", charset="utf-8")
    else:
        msg.set_content(body, charset="utf-8")
        if html:
            msg.add_alternative(html, subtype="html", charset="utf-8")
    targets: list[tuple[str, bytes]] = list(attachments or [])
    if attachment:
        targets.append(("a.bin", b"file"))
    for name, data in targets:
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return msg.as_bytes()
