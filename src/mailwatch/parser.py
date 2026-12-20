"""M3 解析与清洗：MIME 解码、字段抽取、正文清洗截断、时间归一。

单封解析失败时抛 ParseError，由调用方记入失败列表，不中断整批；
不落库、不做分类判断、不修改原始字节。
"""

from __future__ import annotations

import re
from datetime import datetime
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

from .models import Mail, RawMessage

_QUOTE_LINE = re.compile(r"^\s*>")
_SIGNATURE = re.compile(r"^--\s*$", re.MULTILINE)
_BLANK_RUN = re.compile(r"\n{3,}")
#: 从 Authentication-Results 头读取 spf/dkim/dmarc 结果（如 spf=fail、dkim=none）。
_AUTH_RESULT_RE = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*([A-Za-z]+)", re.IGNORECASE)
_SPF_RESULTS = {"pass", "fail", "softfail", "neutral", "none", "temperror", "permerror"}
_AUTH_ORDER = ("spf", "dkim", "dmarc")
_UNSAFE_NAME_CHARS = re.compile(r"[\x00-\x1f\x7f]+")


class ParseError(ValueError):
    """单封邮件解析失败。"""


class _TextExtractor(HTMLParser):
    """把 HTML 正文抽成纯文本，丢弃 script/style 内容。"""

    _SKIP = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def _decode_header(value: str | None) -> str:
    """解码邮件头中的编码字（=?utf-8?...?=）；policy.default 已处理大部分。"""
    if not value:
        return ""
    return str(value).strip()


def _localize(dt: datetime | None) -> datetime | None:
    """把时间归一到本地时区；naive 时间按本地时区解释。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.astimezone()
    return dt.astimezone()


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None


def _payload_text(part: Message) -> str:
    """取某个 MIME 部分的纯文本，按字符集回退解码。"""
    data = part.get_payload(decode=True)
    if data is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    for encoding in (charset, "utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(encoding, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _attachment_name(part: Message, index: int) -> str:
    """附件展示名：清理控制字符并截断；无文件名时给占位名。"""
    name = part.get_filename()
    if not name:
        return f"未命名附件{index}"
    cleaned = _UNSAFE_NAME_CHARS.sub(" ", str(name)).strip()
    return cleaned[:120] or f"未命名附件{index}"


def _is_encrypted_archive(part: Message) -> bool:
    """ZIP 附件是否加密：本地文件头 PK\\x03\\x04 的通用位标志 bit0 表示加密。"""
    filename = (part.get_filename() or "").lower()
    if not (filename.endswith(".zip") or part.get_content_type() in {"application/zip", "application/x-zip-compressed"}):
        return False
    try:
        data = part.get_payload(decode=True)
    except Exception:  # noqa: BLE001 - 畸形附件不阻断整封解析
        return False
    if not isinstance(data, (bytes, bytearray)) or len(data) < 8:
        return False
    if bytes(data[:4]) != b"PK\x03\x04":
        return False
    return bool(int.from_bytes(data[6:8], "little") & 0x1)


def _extract_auth_result(msg: Message) -> str:
    """从邮件头提取 SPF/DKIM/DMARC 认证结果摘要；无相关头返回空串。"""
    found: dict[str, str] = {}
    for raw in msg.get_all("Authentication-Results") or []:
        for mech, result in _AUTH_RESULT_RE.findall(str(raw)):
            key = mech.lower()
            if key not in found:
                found[key] = result.lower()
    if "spf" not in found:
        received_spf = msg.get("Received-SPF")
        if received_spf:
            token = str(received_spf).strip().split(None, 1)[0].lower().strip(";")
            if token in _SPF_RESULTS:
                found["spf"] = token
    if not found:
        return ""
    return "; ".join(f"{key}={found[key]}" for key in _AUTH_ORDER if key in found)


def _extract_body(msg: Message) -> tuple[str, bool, tuple[str, ...], bool]:
    """返回 (正文纯文本, 是否含附件, 附件名列表, 是否含加密压缩包)。

    优先 text/plain，回退 text/html；附件不参与正文，只收集名称与加密标记。
    """
    has_attachment = False
    attachments: list[str] = []
    encrypted_archive = False
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def add_attachment(part: Message) -> None:
        nonlocal has_attachment, encrypted_archive
        has_attachment = True
        attachments.append(_attachment_name(part, len(attachments) + 1))
        if _is_encrypted_archive(part):
            encrypted_archive = True

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = str(part.get_content_disposition() or "")
            filename = part.get_filename()
            if disposition == "attachment" or filename:
                add_attachment(part)
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain":
                plain_parts.append(_payload_text(part))
            elif ctype == "text/html":
                html_parts.append(_payload_text(part))
    else:
        ctype = msg.get_content_type()
        if msg.get_filename() or ctype not in {"text/plain", "text/html"}:
            add_attachment(msg)
        elif ctype == "text/html":
            html_parts.append(_payload_text(msg))
        else:
            plain_parts.append(_payload_text(msg))

    if plain_parts:
        return "\n".join(plain_parts), has_attachment, tuple(attachments), encrypted_archive
    if html_parts:
        extractor = _TextExtractor()
        for html in html_parts:
            try:
                extractor.feed(html)
            except Exception:  # noqa: BLE001 - 畸形 HTML 不中断整封邮件
                continue
        return extractor.text(), has_attachment, tuple(attachments), encrypted_archive
    return "", has_attachment, tuple(attachments), encrypted_archive


def clean_body(text: str, max_chars: int = 1500) -> str:
    """去 HTML 残留、引用历史与签名档，压缩空行后截断。"""
    lines: list[str] = []
    for line in text.splitlines():
        if _QUOTE_LINE.match(line):
            continue
        if _SIGNATURE.match(line):
            break
        lines.append(line.rstrip())
    cleaned = _BLANK_RUN.sub("\n\n", "\n".join(lines)).strip()
    return cleaned[:max_chars]


def parse(raw: RawMessage, *, body_max_chars: int = 1500) -> Mail:
    """把原始邮件解析为 Mail；解析失败抛 ParseError。"""
    if not raw.raw:
        raise ParseError(f"原始邮件为空：account={raw.account} uid={raw.uid}")
    # BytesParser 对任意字节都能构造出 Message，需检查是否含邮件头，避免把垃圾字节当成功解析
    if b":" not in raw.raw.split(b"\n\n", 1)[0][:4096]:
        raise ParseError(f"原始邮件缺少邮件头：account={raw.account} uid={raw.uid}")
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw.raw)
    except Exception as exc:  # noqa: BLE001 - 任何解析异常都转为单封失败
        raise ParseError(f"MIME 解析失败：{exc}") from exc

    sender_name, sender_addr = parseaddr(_decode_header(msg.get("From")))
    sender = sender_addr or sender_name
    sender_domain = sender.split("@")[-1].lower() if "@" in sender else ""

    recipients = tuple(
        addr for _name, addr in getaddresses(msg.get_all("To", []) + msg.get_all("Cc", [])) if addr
    )

    body, has_attachment, attachments, encrypted_archive = _extract_body(msg)
    snippet = clean_body(body, max_chars=body_max_chars)

    sent_at = _localize(_parse_date(msg.get("Date")))
    received_at = _localize(_parse_date(msg.get("Received"))) or sent_at

    return Mail(
        account=raw.account,
        uid=raw.uid,
        message_id=_decode_header(msg.get("Message-ID")),
        sender=sender,
        sender_domain=sender_domain,
        recipients=recipients,
        subject=_decode_header(msg.get("Subject")),
        sent_at=sent_at,
        received_at=received_at,
        body_snippet=snippet,
        has_attachment=has_attachment,
        attachments=attachments,
        auth_result=_extract_auth_result(msg),
        encrypted_archive=encrypted_archive,
        raw_size=len(raw.raw),
        sender_name=sender_name,
    )
