"""M5/M6 测试：掩码、结构化输出校验、批次降级、缓存、判定顺序与阈值（离线桩件）。"""

from __future__ import annotations

import json
import re

from mailwatch.classifier import (
    LLMClient,
    classify,
    judge,
    mask_sensitive,
)
from mailwatch.models import Mail, UNKNOWN_LABEL

RULES = {
    "whitelist_domains": ["example-bank.com"],
    "blacklist_domains": [],
    "spam_keywords": ["代开发票"],
    "important_patterns": ["账单"],
    "promo_markers": ["退订"],
    "confidence_threshold": 0.7,
}

LLM_CONFIG = {
    "llm": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "api_key_env": "LLM_API_KEY",
    },
    "classify": {"batch_size": 5, "body_max_chars": 1500, "timeout_seconds": 30},
}


def _mail(uid: int = 1, **overrides) -> Mail:
    base = dict(
        account="163",
        uid=uid,
        message_id=f"<m{uid}@x>",
        sender="user@example.com",
        sender_domain="example.com",
        subject="普通标题",
        body_snippet="正常正文",
        sender_name="发信人",
    )
    base.update(overrides)
    return Mail(**base)


def _response(results: list[dict]) -> dict:
    return {
        "choices": [{"message": {"content": json.dumps({"results": results}, ensure_ascii=False)}}],
        "usage": {"total_tokens": 120},
    }


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(self, url, payload, api_key, timeout):
        self.calls.append({"url": url, "payload": payload, "api_key": api_key, "timeout": timeout})
        return self.handler(payload, len(self.calls))


def _batch_size(payload) -> int:
    text = payload["messages"][1]["content"]
    return len(re.findall(r"^\[\d+\] 发件人:", text, re.M))


def _ok_transport(label: str = "notice", confidence: float = 0.9):
    def handler(payload, _n):
        n = _batch_size(payload)
        return _response(
            [{"id": str(i), "label": label, "confidence": confidence, "reason": "测试理由"} for i in range(1, n + 1)]
        )

    return FakeTransport(handler)


def _client(transport, **kwargs) -> LLMClient:
    return LLMClient(
        base_url=LLM_CONFIG["llm"]["base_url"],
        api_key="test-key",
        model=LLM_CONFIG["llm"]["model"],
        timeout=30,
        batch_size=5,
        body_max_chars=1500,
        transport=transport,
        **kwargs,
    )


def test_mask_sensitive():
    text = "手机13812345678 身份证11010119900307123X 卡号6222021234567890123"
    masked = mask_sensitive(text)
    assert "13812345678" not in masked and "138****5678" in masked
    assert "11010119900307123X" not in masked and "110101********123X" in masked
    assert "6222021234567890123" not in masked and masked.endswith("0123")


def test_prompt_contains_json_keyword_and_sensitive_mask():
    transport = _ok_transport()
    client = _client(transport)
    client.classify([_mail(body_snippet="验证码 13812345678")])
    payload = transport.calls[0]["payload"]
    text = json.dumps(payload["messages"], ensure_ascii=False)
    assert "JSON" in text
    assert "13812345678" not in text
    assert payload["response_format"] == {"type": "json_object"}
    assert transport.calls[0]["url"].endswith("/compatible-mode/v1/chat/completions")
    assert transport.calls[0]["api_key"] == "test-key"


def test_enable_thinking_false_sent_when_configured():
    transport = _ok_transport()
    cfg = {
        "llm": {**LLM_CONFIG["llm"], "enable_thinking": False},
        "classify": LLM_CONFIG["classify"],
    }
    client = LLMClient.from_config(cfg, "test-key", transport=transport)
    client.classify([_mail(1)])
    assert transport.calls[0]["payload"]["enable_thinking"] is False


def test_classify_returns_verdicts_in_order():
    transport = _ok_transport(label="important", confidence=0.95)
    client = _client(transport)
    mails = [_mail(1), _mail(2)]
    verdicts = client.classify(mails)
    assert [v.label for v in verdicts] == ["important", "important"]
    assert verdicts[0].mail.uid == 1 and verdicts[1].mail.uid == 2
    assert verdicts[0].source == "llm"
    assert client.calls == 1
    assert client.tokens == 120


def test_top_level_list_output_accepted():
    def handler(payload, _n):
        n = _batch_size(payload)
        items = [
            {"id": str(i), "label": "notice", "confidence": 0.9, "reason": "数组输出"}
            for i in range(1, n + 1)
        ]
        return {
            "choices": [{"message": {"content": json.dumps(items, ensure_ascii=False)}}],
            "usage": {"total_tokens": 10},
        }

    transport = FakeTransport(handler)
    client = _client(transport, retry_times=0)
    verdicts = client.classify([_mail(1), _mail(2)])
    assert [v.label for v in verdicts] == ["notice", "notice"]
    assert len(transport.calls) == 1


def test_batch_failure_falls_back_to_per_mail():
    def handler(payload, _n):
        n = _batch_size(payload)
        if n > 1:
            raise RuntimeError("batch boom")
        return _response([{"id": "1", "label": "notice", "confidence": 0.9, "reason": "单封重试"}])


    transport = FakeTransport(handler)
    client = _client(transport, retry_times=0)
    verdicts = client.classify([_mail(1), _mail(2)])
    assert [v.label for v in verdicts] == ["notice", "notice"]
    assert all(not v.needs_review for v in verdicts)
    assert len(transport.calls) == 3  # 1 次批次 + 2 次逐封


def test_invalid_label_triggers_fallback_and_review():
    def handler(payload, _n):
        n = _batch_size(payload)
        if n > 1:
            return _response([{"id": "1", "label": "not-a-label", "confidence": 0.9, "reason": "x"}])
        return _response([{"id": "1", "label": "spam", "confidence": 0.9, "reason": "ok"}])

    transport = FakeTransport(handler)
    client = _client(transport, retry_times=0)
    verdicts = client.classify([_mail(1)])
    assert verdicts[0].label == "spam"


def test_total_failure_marks_review_without_wrong_label():
    def handler(payload, _n):
        raise RuntimeError("network down")

    transport = FakeTransport(handler)
    client = _client(transport, retry_times=0)
    verdicts = client.classify([_mail(1)])
    assert verdicts[0].label == UNKNOWN_LABEL
    assert verdicts[0].needs_review is True
    assert "LLM 分类失败" in verdicts[0].reason


def test_cache_prevents_duplicate_calls():
    transport = _ok_transport()
    client = _client(transport)
    mail = _mail(1)
    client.classify([mail])
    client.classify([mail])
    assert client.calls == 1
    assert client.cache_hits == 1


def test_classify_module_function():
    transport = _ok_transport()
    verdicts = classify([_mail(1)], config=LLM_CONFIG, api_key="k", transport=transport)
    assert verdicts[0].label == "notice"


def test_judge_rule_hit_short_circuits_llm():
    transport = _ok_transport()
    llm = _client(transport)
    mail = _mail(subject="您的账单已出")
    verdicts = judge([mail], {}, RULES, llm=llm)
    assert verdicts[0].label == "important"
    assert verdicts[0].source == "rule"
    assert verdicts[0].confidence == 1.0
    assert transport.calls == []


def test_judge_prior_short_circuits_llm():
    transport = _ok_transport()
    llm = _client(transport)
    mail = _mail(sender="boss@corp.example", sender_domain="corp.example")
    verdicts = judge([mail], {"boss@corp.example": "important"}, RULES, llm=llm)
    assert verdicts[0].label == "important"
    assert "[prior]" in verdicts[0].reason
    assert transport.calls == []


def test_judge_low_confidence_goes_to_review():
    transport = _ok_transport(label="promo", confidence=0.5)
    llm = _client(transport)
    mail = _mail(subject="促销活动")
    verdicts = judge([mail], {}, RULES, llm=llm)
    assert verdicts[0].label == "promo"
    assert verdicts[0].confidence == 0.5
    assert verdicts[0].needs_review is True
    assert len(transport.calls) == 1


def test_judge_high_confidence_accepted():
    transport = _ok_transport(label="notice", confidence=0.91)
    llm = _client(transport)
    verdicts = judge([_mail(subject="系统维护通知")], {}, RULES, llm=llm)
    assert verdicts[0].label == "notice"
    assert verdicts[0].needs_review is False


def test_judge_without_llm_marks_review():
    verdicts = judge([_mail(subject="系统维护通知")], {}, RULES, llm=None)
    assert verdicts[0].needs_review is True
    assert verdicts[0].label == UNKNOWN_LABEL


def test_judge_requires_rules():
    import pytest

    with pytest.raises(ValueError):
        judge([_mail()], {}, None)


def test_system_prompt_forbids_important_by_keyword_and_mentions_attachment_auth():
    transport = _ok_transport()
    _client(transport).classify([_mail(subject="系统维护通知")])
    prompt = transport.calls[0]["payload"]["messages"][0]["content"]
    assert "不得仅凭" in prompt and "重要信息" in prompt
    assert ".exe" in prompt and "SPF" in prompt
    assert "带密码压缩包" in prompt


def test_message_contains_attachments_and_auth_result():
    transport = _ok_transport()
    mail = _mail(
        subject="资料",
        body_snippet="请查收",
        attachments=("发票.exe", "资料.zip"),
        encrypted_archive=True,
        auth_result="spf=fail; dkim=none; dmarc=fail",
    )
    _client(transport).classify([mail])
    content = transport.calls[0]["payload"]["messages"][1]["content"]
    assert "附件: 发票.exe、资料.zip" in content
    assert "带密码压缩包" in content
    assert "spf=fail; dkim=none; dmarc=fail" in content
