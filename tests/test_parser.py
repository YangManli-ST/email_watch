"""M3 解析与清洗的离线测试：编码、字段、正文清洗、附件、截断、失败隔离。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mailwatch.models import RawMessage
from mailwatch.parser import ParseError, clean_body, parse
from tests.fixtures import make_mail


def _raw(data: bytes, uid: int = 1) -> RawMessage:
    return RawMessage(account="163", uid=uid, raw=data)


def test_parse_basic_fields():
    mail = parse(
        _raw(
            make_mail(
                subject="账单提醒",
                sender="Billing <bill@bank.example>",
                body="您的账单已出，请查看。",
                message_id="<bill-1@bank.example>",
                date=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
            )
        )
    )
    assert mail.subject == "账单提醒"
    assert mail.sender == "bill@bank.example"
    assert mail.sender_domain == "bank.example"
    assert mail.message_id == "<bill-1@bank.example>"
    assert "账单" in mail.body_snippet
    assert mail.has_attachment is False
    assert mail.raw_size > 0
    assert mail.received_at is not None


def test_parse_chinese_subject_and_addresses():
    mail = parse(_raw(make_mail(subject="面试通知：明天十点", sender="hr@company.example")))
    assert mail.subject == "面试通知：明天十点"
    assert mail.recipients == ("me@163.com",)


def test_parse_utf8_body_with_quote_and_signature():
    body = "正文第一行。\n> 这是引用的历史内容\n> 第二行引用\n继续正文。\n-- \n签名档内容\n签名第二行"
    mail = parse(_raw(make_mail(body=body)))
    assert "正文第一行" in mail.body_snippet
    assert "引用的历史" not in mail.body_snippet
    assert "签名档" not in mail.body_snippet


def test_parse_html_body_to_text():
    mail = parse(_raw(make_mail(body="", html="<html><body><p>HTML 正文</p><br><p>第二行</p></body></html>")))
    assert "HTML 正文" in mail.body_snippet
    assert "<p>" not in mail.body_snippet


def test_parse_detects_attachment():
    mail = parse(_raw(make_mail(body="正文", attachment=True)))
    assert mail.has_attachment is True


def test_parse_truncates_body():
    long_body = "字" * 5000
    mail = parse(_raw(make_mail(body=long_body)), body_max_chars=1500)
    assert len(mail.body_snippet) == 1500


def test_clean_body_collapses_blank_lines():
    assert clean_body("A\n\n\n\nB") == "A\n\nB"


def test_parse_empty_raises_parse_error():
    with pytest.raises(ParseError):
        parse(_raw(b""))


def test_parse_malformed_bytes_raises_parse_error():
    with pytest.raises(ParseError):
        parse(_raw(b"\xff\xfe\x00\x80not an email"))


def test_parse_extracts_attachment_names_and_auth_result():
    mail = parse(
        _raw(
            make_mail(
                body="附件请查收",
                attachments=[("合同.pdf", b"%PDF-1.4"), ("发票.exe", b"MZ\x90\x00")],
                auth_results="mx.example; spf=fail; dkim=none; dmarc=fail",
            )
        )
    )
    assert mail.has_attachment is True
    assert mail.attachments == ("合同.pdf", "发票.exe")
    assert mail.auth_result == "spf=fail; dkim=none; dmarc=fail"
    assert mail.encrypted_archive is False


def test_parse_detects_encrypted_zip_but_not_plain_zip():
    encrypted = b"PK\x03\x04\x14\x00\x01\x00" + b"\x00" * 20
    plain = b"PK\x03\x04\x14\x00\x00\x00" + b"\x00" * 20
    enc_mail = parse(_raw(make_mail(body="资料", attachments=[("资料.zip", encrypted)])))
    assert enc_mail.encrypted_archive is True
    assert enc_mail.attachments == ("资料.zip",)
    plain_mail = parse(_raw(make_mail(body="资料", attachments=[("资料.zip", plain)])))
    assert plain_mail.encrypted_archive is False


def test_parse_received_spf_fallback():
    raw = make_mail(body="正文").replace(
        b"Date:", b"Received-SPF: fail (domain of sender does not designate)\r\nDate:", 1
    )
    mail = parse(_raw(raw))
    assert mail.auth_result == "spf=fail"
