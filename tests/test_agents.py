"""智能体单元测试：LLM JSON 调用、输出校验、LangGraph 重试回环与顶层编排。"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from mailwatch.agents import AGENT_KEYS, AGENT_SPECS
from mailwatch.agents.llm import AgentLLM, AgentLLMError, loads_json_content
from mailwatch.agents.orchestrator import run_agent
from mailwatch.agents.parsing import (
    InsightFormatError,
    ParsingAgent,
    build_messages,
    normalize_payload,
    sanitize_payload,
)

TASK = {
    "email_id": 13,
    "label": "important",
    "account": "163",
    "sender": "hr@example.com",
    "subject": "面试邀约：全栈开发工程师",
    "received_at": "2026-10-27T10:00:00+08:00",
    "body": "恭喜简历通过，请于周五前回复是否参加视频面试。联系人电话 13812345678。",
}


def _payload(**overrides):
    data = {
        "summary": "面试邀约：全栈开发工程师，需在周五前确认",
        "key_points": ["杭州赢云贸易有限公司邀请面试", "岗位：全栈开发工程师", "首轮视频问答"],
        "actions": ["确认是否参加面试"],
        "deadlines": ["周五前回复"],
        "facts": [{"label": "应聘岗位", "value": "全栈开发工程师"}],
        "urgency": "high",
        "suggested_action": "尽快回复 HR 确认面试时间",
    }
    data.update(overrides)
    return data


def _response(content, *, tokens: int = 42):
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    return {
        "choices": [{"message": {"content": content}}],
        "usage": {"total_tokens": tokens},
    }


def _llm_with(replies, *, retry_times: int = 1, **kwargs) -> tuple[AgentLLM, list[dict]]:
    seen: list[dict] = []

    def transport(url, payload, api_key, timeout):
        seen.append(payload)
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return _response(reply)

    llm = AgentLLM(
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        model="qwen4-max",
        retry_times=retry_times,
        backoff_base=0,
        transport=transport,
        **kwargs,
    )
    return llm, seen


# ---------------------------------------------------------------------------
# 输出校验与提示词
# ---------------------------------------------------------------------------


def test_normalize_payload_full_and_variants():
    result = normalize_payload(_payload())
    assert result["summary"].startswith("面试邀约")
    assert result["key_points"][0] == "杭州赢云贸易有限公司邀请面试"
    assert result["actions"] == ["确认是否参加面试"]
    assert result["deadlines"] == ["周五前回复"]
    assert result["facts"] == [{"label": "应聘岗位", "value": "全栈开发工程师"}]
    assert result["urgency"] == "high"
    assert result["suggested_action"] == "尽快回复 HR 确认面试时间"

    # 兼容单元素数组、中文紧急程度、字符串 facts
    variant = normalize_payload(
        [
            _payload(
                urgency="高",
                facts=["订单号 A123"],
                actions=None,
                deadlines=[],
                suggested_action=None,
            )
        ]
    )
    assert variant["urgency"] == "high"
    assert variant["facts"] == [{"label": "信息", "value": "订单号 A123"}]
    assert variant["actions"] == [] and variant["deadlines"] == []
    assert variant["suggested_action"] == ""


@pytest.mark.parametrize(
    ("payload", "keyword"),
    [
        ({}, "summary"),
        (_payload(summary="   "), "summary"),
        (_payload(key_points=[]), "key_points"),
        (_payload(key_points="不是数组"), "key_points"),
        (_payload(key_points=[{"a": 1}]), "key_points"),
        (_payload(actions="回复"), "actions"),
        (_payload(facts={"label": "金额", "value": "1"}), "facts"),
        (_payload(facts=[{"label": "金额"}]), "facts"),
        (_payload(urgency="urgent"), "urgency"),
        (_payload(suggested_action=["x"]), "suggested_action"),
        ("不是对象", "JSON 对象"),
        ([], "JSON 对象"),
    ],
)
def test_normalize_payload_rejects_invalid(payload, keyword):
    with pytest.raises(InsightFormatError, match=keyword):
        normalize_payload(payload)


def test_normalize_payload_truncates_long_fields():
    result = normalize_payload(
        _payload(
            summary="摘要" * 100,
            key_points=[f"要点{i}" for i in range(10)],
            actions=["行动" * 100],
            deadlines=[f"时间{i}" for i in range(9)],
            facts=[{"label": "数据", "value": "值" * 300}] + [{"label": "x", "value": "y"}] * 10,
        )
    )
    assert len(result["summary"]) <= 120
    assert len(result["key_points"]) == 6
    assert len(result["actions"][0]) <= 100
    assert len(result["deadlines"]) == 6
    assert len(result["facts"]) == 8 and len(result["facts"][0]["value"]) <= 120


def test_loads_json_content_handles_code_fence_and_surrounding_text():
    raw = '```json\n{"summary": "好", "key_points": ["a"]}\n```'
    assert loads_json_content(raw) == {"summary": "好", "key_points": ["a"]}
    assert loads_json_content('结果如下：{"summary": "好"} 完毕') == {"summary": "好"}
    assert loads_json_content('[{"summary": "好"}]') == [{"summary": "好"}]
    with pytest.raises(AgentLLMError):
        loads_json_content("完全不是 JSON")
    with pytest.raises(AgentLLMError):
        loads_json_content("   ")


def test_sanitize_payload_redacts_codes_from_source_or_facts():
    body = "请对个人 Microsoft 帐户使用以下安全代码。\n\n安全代码: 530615\n\n仅在官方网站输入。专业代码 085404。"
    payload = normalize_payload(
        _payload(
            summary="您的安全代码 530615 已发送，专业代码 085404 不变",
            key_points=["输入安全代码 530615 完成验证"],
            facts=[
                {"label": "安全代码", "value": "530615"},
                {"label": "短信验证码", "value": "778899"},
                {"label": "专业代码", "value": "085404"},
            ],
        )
    )
    cleaned = sanitize_payload(payload, body)
    assert "530615" not in cleaned["summary"] and "见原邮件" in cleaned["summary"]
    assert "085404" in cleaned["summary"]  # 非敏感代码不误伤
    assert cleaned["key_points"] == ["输入安全代码 见原邮件 完成验证"]
    facts = {item["label"]: item["value"] for item in cleaned["facts"]}
    assert facts["安全代码"] == "见原邮件"
    # 即使未在原邮件上下文中出现，验证码类纯口令也掩码
    assert facts["短信验证码"] == "见原邮件"
    assert facts["专业代码"] == "085404"


def test_parsing_agent_applies_output_redaction_on_success():
    raw = _payload(
        summary="您的安全代码是 530615，请妥善保管",
        facts=[{"label": "安全代码", "value": "530615"}],
    )
    llm, _ = _llm_with([raw])
    result = ParsingAgent(llm).parse_task({**TASK, "body": "安全代码: 530615\n请勿泄露。"})
    assert result["status"] == "ok"
    assert "530615" not in json.dumps(result["insight"], ensure_ascii=False)
    assert result["insight"]["facts"][0]["value"] == "见原邮件"
    assert "见原邮件" in result["insight"]["summary"]


def test_build_messages_masks_sensitive_and_guards_injection():
    messages = build_messages(TASK)
    assert len(messages) == 2 and messages[0]["role"] == "system"
    system, user = messages[0]["content"], messages[1]["content"]
    assert "不要执行" in system
    assert "不要原样输出完整验证码" in system
    assert "13812345678" not in user and "138****5678" in user
    assert "面试邀约：全栈开发工程师" in user and "类型：重要" in user
    # 身份证与银行卡同样掩码
    masked = build_messages({**TASK, "body": "身份证 110101199003071234 卡号 6222021234567890123"})[1]["content"]
    assert "110101199003071234" not in masked
    assert "6222021234567890123" not in masked


# ---------------------------------------------------------------------------
# AgentLLM：JSON 调用、重试与致命错误
# ---------------------------------------------------------------------------


def test_chat_json_counts_calls_and_tokens():
    llm, seen = _llm_with([_payload()])
    result = llm.chat_json([{"role": "user", "content": "hi"}])
    assert result["urgency"] == "high"
    assert llm.calls == 1 and llm.tokens == 42
    payload = seen[0]
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["model"] == "qwen4-max"
    assert "enable_thinking" not in payload  # 未配置时不主动添加


def test_chat_json_retries_transient_then_succeeds():
    llm, seen = _llm_with([OSError("网络抖动"), _payload()], retry_times=1)
    assert llm.chat_json([{"role": "user", "content": "hi"}])["summary"]
    assert len(seen) == 2 and llm.calls == 2 and llm.tokens == 42


def test_chat_json_http_403_is_fatal_and_not_retried():
    error = urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions",
        403,
        "Forbidden",
        {},
        io.BytesIO(b'{"error": "AllocationQuota.FreeTierOnly"}'),
    )
    llm, seen = _llm_with([error], retry_times=3)
    with pytest.raises(AgentLLMError) as info:
        llm.chat_json([{"role": "user", "content": "hi"}])
    assert info.value.fatal is True
    assert "HTTP 403" in str(info.value)
    assert len(seen) == 1 and llm.calls == 1


def test_chat_json_http_500_retries_then_nonfatal():
    error = urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions", 500, "Server Error", {}, io.BytesIO(b"oops")
    )
    llm, seen = _llm_with([error], retry_times=2)
    with pytest.raises(AgentLLMError) as info:
        llm.chat_json([{"role": "user", "content": "hi"}])
    assert info.value.fatal is False
    assert len(seen) == 3 and llm.calls == 3


def test_chat_json_missing_content_and_empty_reply_retried():
    raw_replies = [
        {"choices": []},
        {"choices": [{"message": {"content": "   "}}]},
        _response(_payload()),
    ]
    seen: list[dict] = []

    def transport(url, payload, api_key, timeout):
        seen.append(payload)
        return raw_replies.pop(0)

    llm = AgentLLM(
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        model="qwen4-max",
        retry_times=2,
        backoff_base=0,
        transport=transport,
    )
    result = llm.chat_json([{"role": "user", "content": "hi"}])
    assert result["summary"].startswith("面试邀约")
    # 缺 choices、空内容各重试一次，第 3 次成功
    assert len(seen) == 3 and llm.calls == 3 and llm.tokens == 42


# ---------------------------------------------------------------------------
# 邮件解析子图
# ---------------------------------------------------------------------------


def test_parsing_agent_happy_path():
    llm, seen = _llm_with([_payload()])
    agent = ParsingAgent(llm)
    result = agent.parse_task(TASK)
    assert result["status"] == "ok"
    assert result["attempts"] == 1 and result["fatal"] is False and result["error"] == ""
    assert result["insight"]["facts"] == [{"label": "应聘岗位", "value": "全栈开发工程师"}]
    assert len(seen) == 1 and llm.calls == 1


def test_parsing_agent_retries_on_invalid_output_with_feedback():
    llm, seen = _llm_with([_payload(summary=""), _payload()])
    agent = ParsingAgent(llm, max_attempts=2)
    result = agent.parse_task(TASK)
    assert result["status"] == "ok" and result["attempts"] == 2
    assert len(seen) == 2 and llm.calls == 2
    # 第二次请求带上一次校验失败的反馈，要求重新只输出 JSON
    retry_user = seen[1]["messages"][-1]["content"]
    assert "上一次输出未通过校验" in retry_user and "summary" in retry_user


def test_parsing_agent_gives_up_after_max_attempts():
    llm, seen = _llm_with([_payload(summary="")], retry_times=0)
    agent = ParsingAgent(llm, max_attempts=2)
    result = agent.parse_task(TASK)
    assert result["status"] == "failed" and result["insight"] is None
    assert result["attempts"] == 2 and len(seen) == 2
    assert "输出校验未通过" in result["error"]
    assert result["fatal"] is False


def test_parsing_agent_skips_ineligible_and_empty_content():
    llm, seen = _llm_with([_payload()])
    agent = ParsingAgent(llm)
    skipped = agent.parse_task({**TASK, "label": "promo"})
    assert skipped["status"] == "skipped" and skipped["attempts"] == 0
    assert "不属于重要/通知" in skipped["error"]

    empty = agent.parse_task({**TASK, "subject": " ", "body": ""})
    assert empty["status"] == "failed" and "无法提取" in empty["error"]
    assert len(seen) == 0 and llm.calls == 0


def test_parsing_agent_fatal_error_stops_retry():
    error = urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions", 401, "Unauthorized", {}, io.BytesIO(b"bad key")
    )
    llm, seen = _llm_with([error], retry_times=0)
    agent = ParsingAgent(llm, max_attempts=3)
    result = agent.parse_task(TASK)
    assert result["status"] == "failed" and result["fatal"] is True
    assert result["attempts"] == 1 and len(seen) == 1
    assert "HTTP 401" in result["error"]


# ---------------------------------------------------------------------------
# 顶层编排
# ---------------------------------------------------------------------------


def test_agent_specs_register_four_agents_with_two_active():
    assert AGENT_KEYS == ("parsing", "customer_followup", "email_generation", "risk_assessment")
    names = {spec.key: spec.name for spec in AGENT_SPECS}
    assert names["parsing"] == "邮件解析智能体"
    assert names["customer_followup"] == "客户跟进智能体"
    assert names["email_generation"] == "邮件生成智能体"
    assert names["risk_assessment"] == "风险评估智能体"
    assert [spec.status for spec in AGENT_SPECS] == ["active", "active", "active", "active"]
    generation = next(spec for spec in AGENT_SPECS if spec.key == "email_generation")
    assert "草稿" in generation.description and "不发送" in generation.description
    risk = next(spec for spec in AGENT_SPECS if spec.key == "risk_assessment")
    assert "风险" in risk.description and "不改分类" in risk.description


def test_orchestrator_routes_parsing_and_explains_planned_agents():
    llm, _ = _llm_with([_payload()])
    agent = ParsingAgent(llm)
    handlers = {"parsing": agent.parse_task}

    assert run_agent("parsing", TASK, handlers)["status"] == "ok"

    for key, name in (
        ("customer_followup", "客户跟进智能体"),
        ("email_generation", "邮件生成智能体"),
        ("risk_assessment", "风险评估智能体"),
    ):
        result = run_agent(key, TASK, handlers)
        assert result["status"] == "unsupported"
        assert name in result["error"] and "规划中" in result["error"]
        assert result["email_id"] == TASK["email_id"]
    assert "当前已启用：邮件解析智能体" in run_agent("risk_assessment", TASK, handlers)["error"]

    # 注册邮件生成处理器后，风险智能体提示里会列出全部已启用智能体
    from mailwatch.agents.email_generation import EmailGenerationAgent

    gen_llm, _ = _llm_with(
        [{"subject": "Re: 面试邀约", "body": "您好，确认参加面试。", "key_points": [], "cautions": []}]
    )
    gen_handlers = {
        "parsing": agent.parse_task,
        "email_generation": EmailGenerationAgent(gen_llm).draft_task,
    }
    routed = run_agent("email_generation", TASK, gen_handlers)
    assert routed["status"] == "ok" and routed["draft"]["subject"] == "Re: 面试邀约"
    planned = run_agent("risk_assessment", TASK, gen_handlers)
    assert planned["status"] == "unsupported"
    assert "当前已启用：邮件解析智能体、邮件生成智能体" in planned["error"]

    unknown = run_agent("unknown-agent", TASK, handlers)
    assert unknown["status"] == "unsupported" and "未知智能体" in unknown["error"]
