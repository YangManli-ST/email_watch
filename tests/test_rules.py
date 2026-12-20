"""M4 规则引擎测试：优先级、六类规则、非法正则、热加载。"""

from __future__ import annotations

from mailwatch.models import Mail
from mailwatch.rules import RuleEngine, match

RULES = {
    "whitelist_domains": ["example-bank.com", "vip@partner.example"],
    "blacklist_domains": ["spam-sender.example"],
    "spam_keywords": ["代开发票", "刷单兼职", "博彩"],
    "important_patterns": ["验证码", "账单", "面试通知"],
    "promo_markers": ["退订", "unsubscribe"],
    "confidence_threshold": 0.7,
}


def _mail(**overrides) -> Mail:
    base = dict(
        account="163",
        uid=1,
        message_id="<m1@x>",
        sender="user@example.com",
        sender_domain="example.com",
        subject="普通标题",
        body_snippet="正常正文",
        sender_name="发信人",
    )
    base.update(overrides)
    return Mail(**base)


def test_whitelist_domain_and_address():
    hit = RuleEngine(RULES).match(_mail(sender="a@mail.example-bank.com", sender_domain="mail.example-bank.com"))
    assert hit is not None and hit.label == "important" and hit.priority == 1
    assert hit.rule_id == "whitelist"

    hit2 = match(_mail(sender="vip@partner.example", sender_domain="partner.example"), RULES)
    assert hit2 is not None and hit2.label == "important"


def test_whitelist_beats_blacklist():
    rules = dict(RULES, blacklist_domains=["example-bank.com"])
    hit = match(_mail(sender="a@example-bank.com", sender_domain="example-bank.com"), rules)
    assert hit is not None and hit.rule_id == "whitelist"


def test_blacklist_domain():
    hit = match(_mail(sender="x@spam-sender.example", sender_domain="spam-sender.example"), RULES)
    assert hit is not None and hit.label == "spam" and hit.priority == 2


def test_spam_keyword_in_subject():
    hit = match(_mail(subject="专业代开发票，价格优惠"), RULES)
    assert hit is not None and hit.label == "spam" and hit.priority == 3
    assert "代开发票" in hit.reason


def test_important_pattern_in_subject():
    hit = match(_mail(subject="【面试通知】请于周五参加面试"), RULES)
    assert hit is not None and hit.label == "important" and hit.priority == 4


def test_spam_keyword_beats_important_pattern():
    hit = match(_mail(subject="代开发票 账单 验证码"), RULES)
    assert hit is not None and hit.label == "spam" and hit.rule_id == "spam_keyword"


def test_feature_no_subject_and_no_sender_name():
    hit = match(_mail(subject="", sender_name=""), RULES)
    assert hit is not None and hit.label == "spam"
    assert hit.rule_id == "feature_no_subject"


def test_feature_image_only_attachment():
    hit = match(_mail(subject="正常标题", body_snippet="", has_attachment=True), RULES)
    assert hit is not None and hit.rule_id == "feature_image_only"


def test_feature_bad_encoding():
    hit = match(_mail(subject="正常标题", body_snippet="内容\ufffd\ufffd\ufffd乱码"), RULES)
    assert hit is not None and hit.rule_id == "feature_bad_encoding"


def test_promo_marker_in_body_or_subject():
    hit = match(_mail(subject="周末大促", body_snippet="点击退订回复TD"), RULES)
    assert hit is not None and hit.label == "promo" and hit.priority == 6
    hit2 = match(_mail(subject="Newsletter unsubscribe"), RULES)
    assert hit2 is not None and hit2.label == "promo"


def test_no_match_returns_none():
    assert match(_mail(subject="项目周报", body_snippet="本周进展正常"), RULES) is None


def test_invalid_regex_is_skipped():
    rules = dict(RULES, important_patterns=["([bad", "账单"])
    hit = match(_mail(subject="您的账单已出"), rules)
    assert hit is not None and hit.rule_id == "important_pattern"


def test_hot_reload_picks_up_new_rule():
    mail = _mail(subject="限时秒杀")
    assert match(mail, RULES) is None
    updated = dict(RULES, spam_keywords=[*RULES["spam_keywords"], "秒杀"])
    hit = match(mail, updated)
    assert hit is not None and hit.label == "spam"


def test_dangerous_attachment_is_spam_before_important_pattern():
    hit = match(_mail(subject="您的账单已出", attachments=("invoice.exe",)), RULES)
    assert hit is not None and hit.label == "spam"
    assert hit.rule_id == "feature_dangerous_attachment"
    assert "invoice.exe" in hit.reason


def test_dangerous_extension_config_overrides_default():
    rules = dict(RULES, dangerous_attachment_extensions=[".docm"])
    hit = match(_mail(subject="正常标题", attachments=("note.docm",)), rules)
    assert hit is not None and hit.rule_id == "feature_dangerous_attachment"
    assert match(_mail(subject="正常标题", attachments=("invoice.exe",)), rules) is None


def test_encrypted_archive_without_password_is_spam():
    hit = match(_mail(subject="资料", body_snippet="请查收附件", encrypted_archive=True), RULES)
    assert hit is not None and hit.rule_id == "feature_encrypted_archive"
    assert hit.label == "spam"


def test_encrypted_archive_with_password_goes_to_llm():
    assert match(_mail(subject="资料", body_snippet="解压密码：abc123", encrypted_archive=True), RULES) is None
