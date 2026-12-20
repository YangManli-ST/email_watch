"""客户跟进（商机识别）智能体测试：输出校验、脱敏、LangGraph 重试、编排、
存储、批处理服务、同步自动触发、日报/看板展示与 CLI。"""

from __future__ import annotations

import io
import json
import re
import urllib.error
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from mailwatch import cli, html_report, report, store
from mailwatch.agents import AGENT_SPEC_BY_KEY, service as agents_service
from mailwatch.agents.customer_followup import (
    CustomerFollowupAgent,
    FollowupFormatError,
    build_messages,
    normalize_payload,
)
from mailwatch.agents.llm import AgentLLM, AgentLLMError
from mailwatch.agents.orchestrator import run_agent
from mailwatch.config import ConfigSnapshot
from mailwatch.models import (
    Account,
    FetchResult,
    Mail,
    Opportunity,
    OpportunityTimelineItem,
    RawMessage,
    RunRecord,
    Verdict,
    Watermark,
)
from tests.fixtures import make_mail

ACCOUNT = Account(name="163", host="imap.163.com", port=993, username="me@163.com")
DATE = "2026-12-15"

RULES = {
    "spam_keywords": ["代开发票"],
    "important_patterns": ["账单"],
    "whitelist_domains": ["example-bank.com"],
    "blacklist_domains": ["spam-sender.example"],
    "promo_markers": ["退订"],
    "confidence_threshold": 0.7,
}

TASK = {
    "email_id": 13,
    "label": "important",
    "account": "163",
    "sender": "hr@example.com",
    "subject": "面试邀约：全栈开发工程师",
    "received_at": "2026-10-27T10:00:00+08:00",
    "body": "恭喜简历通过，请于周五前回复是否参加视频面试。联系人电话 13812345678。",
}


def _opp_payload(**overrides) -> dict:
    data = {
        "is_opportunity": True,
        "reason": "对方发来面试邀约并给出面试时间",
        "category": "job",
        "opportunity_type": "面试邀约",
        "counterparty": "杭州赢云贸易有限公司",
        "contact_name": "张老师",
        "contact_info": "hr@example.com",
        "summary": "全栈开发工程师面试邀约，需在周五前确认参加",
        "key_points": ["岗位：全栈开发工程师", "首轮视频问答"],
        "timeline": [{"when": "2026-12-20 15:30", "what": "视频面试"}],
        "amount": "20k-25k/月",
        "priority": "high",
        "risk_level": "low",
        "risk_notes": [],
        "next_action": "回复邮件确认参加并准备作品集",
        "follow_up_date": "2026-12-18",
    }
    data.update(overrides)
    return data


def _no_payload(**overrides) -> dict:
    data = {
        "is_opportunity": False,
        "reason": "系统安全提醒，不含可跟进商机",
        "category": "",
        "opportunity_type": "",
        "counterparty": "",
        "summary": "",
        "key_points": [],
        "timeline": [],
        "priority": "medium",
        "risk_level": "low",
        "risk_notes": [],
        "next_action": "",
        "follow_up_date": "",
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


def _snapshot(tmp_path, *, agents=None, llm_key: str = "sk-test-llm") -> ConfigSnapshot:
    config = {
        "accounts": [
            {
                "name": "163",
                "host": "imap.163.com",
                "port": 993,
                "username": "me@163.com",
                "token_env": "MAIL_163_TOKEN",
            }
        ],
        "sync": {"batch_size": 50, "retry_times": 0, "backoff_base": 0},
        "classify": {"body_max_chars": 1500, "batch_size": 5, "timeout_seconds": 5},
        "llm": {
            "provider": "qwen",
            "base_url": "https://example.invalid/v1",
            "model": "qwen4-max",
            "api_key_env": "LLM_API_KEY",
            "enable_thinking": False,
        },
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    if agents is not None:
        config["agents"] = agents
    return ConfigSnapshot(
        config=config,
        rules=RULES,
        rule_version="followuptest",
        accounts=(ACCOUNT,),
        base_dir=str(tmp_path),
        secrets={"llm_api_key": llm_key, "163": "token"},
    )


def _agents_cfg(**overrides) -> dict:
    data = {"enabled": True, "max_attempts": 2, "timeout_seconds": 30, "retry_times": 0}
    data.update(overrides)
    return data


def _seed(
    conn,
    uid: int,
    *,
    day: str = DATE,
    label: str = "important",
    subject: str | None = None,
    sender: str = "hr@example.com",
    body: str = "正文内容",
    account: str = "163",
) -> int:
    mail = Mail(
        account=account,
        uid=uid,
        message_id=f"<m{uid}.{day}@{account}>",
        sender=sender,
        sender_domain=sender.split("@")[-1],
        subject=subject or f"邮件{uid}",
        received_at=datetime.fromisoformat(f"{day}T10:00:00+08:00"),
        body_snippet=body,
    )
    verdict = Verdict(
        label=label,
        confidence=0.95,
        source="rule",
        reason=f"测试-{label}",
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
    row = conn.execute(
        "SELECT id FROM emails WHERE account=? AND uid=?", (account, uid)
    ).fetchone()
    return int(row["id"])


def _subject_from_payload(payload: dict) -> str:
    content = payload["messages"][-1]["content"]
    match = re.search(r"【标题】(.*)", content)
    return match.group(1).strip() if match else ""


def _is_followup_prompt(payload: dict) -> bool:
    return "商机" in payload["messages"][0]["content"]


def _is_risk_prompt(payload: dict) -> bool:
    return "风险评估助手" in payload["messages"][0]["content"]


def _make_llm(answer_fn=None, *, retry_times: int = 0, tokens: int = 30):
    seen: list[dict] = []

    def transport(url, payload, api_key, timeout):
        seen.append(payload)
        subject = _subject_from_payload(payload)
        obj = answer_fn(subject, payload) if answer_fn is not None else _no_payload()
        if isinstance(obj, Exception):
            raise obj
        content = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": tokens},
        }

    llm = AgentLLM(
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        model="qwen4-max",
        retry_times=retry_times,
        backoff_base=0,
        transport=transport,
    )
    return llm, seen


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "data" / "mailwatch.db")
    yield c
    c.close()


# ---------------------------------------------------------------------------
# 输出校验、提示词与脱敏
# ---------------------------------------------------------------------------


def test_normalize_payload_opportunity_and_variants():
    result = normalize_payload(_opp_payload())
    assert result["is_opportunity"] is True
    assert result["category"] == "job" and result["opportunity_type"] == "面试邀约"
    assert result["counterparty"] == "杭州赢云贸易有限公司"
    assert result["summary"].startswith("全栈开发工程师面试邀约")
    assert result["timeline"] == [{"when": "2026-12-20 15:30", "what": "视频面试"}]
    assert result["priority"] == "high" and result["risk_level"] == "low"
    assert result["follow_up_date"] == "2026-12-18"
    assert result["next_action"] == "回复邮件确认参加并准备作品集"

    # 兼容：单元素数组、中文别名、字符串时间节点、日期格式归一化、字符串布尔
    variant = normalize_payload(
        [
            _opp_payload(
                is_opportunity="是",
                category="商务",
                priority="高",
                risk_level="中",
                timeline=["2026-12-20 前回复报价", {"when": "下周一", "what": "电话沟通"}],
                follow_up_date="2026/12/18（周五）",
                key_points=["要点A", "要点A", "要点B"],
            )
        ]
    )
    assert variant["category"] == "business"
    assert variant["priority"] == "high" and variant["risk_level"] == "medium"
    assert variant["timeline"][0] == {"when": "", "what": "2026-12-20 前回复报价"}
    assert variant["timeline"][1] == {"when": "下周一", "what": "电话沟通"}
    assert variant["follow_up_date"] == "2026-12-18"
    assert variant["key_points"] == ["要点A", "要点B"]

    # 无法解析的跟进日期退化为空字符串（不因此失败）
    assert normalize_payload(_opp_payload(follow_up_date="尽快"))["follow_up_date"] == ""
    assert normalize_payload(_opp_payload(follow_up_date=""))["follow_up_date"] == ""

    # 非商机：只保留判断依据与风险信息，其余字段清空
    plain = normalize_payload(
        {
            "is_opportunity": False,
            "reason": "疑似招聘诈骗：要求下载不明 App 并线上试岗",
            "risk_level": "高",
            "risk_notes": ["要求下载不明 App", "承诺试岗日结"],
            "summary": "模型多写的摘要应被清空",
            "priority": "high",
        }
    )
    assert plain["is_opportunity"] is False
    assert plain["reason"].startswith("疑似招聘诈骗")
    assert plain["risk_level"] == "high"
    assert plain["risk_notes"] == ["要求下载不明 App", "承诺试岗日结"]
    assert plain["summary"] == "" and plain["category"] == "" and plain["key_points"] == []
    assert plain["priority"] == "medium" and plain["follow_up_date"] == ""

    assert normalize_payload({"is_opportunity": "false", "reason": "推广广告"})["risk_level"] == "low"
    assert normalize_payload([{"is_opportunity": "否", "reason": "广告"}])["is_opportunity"] is False

    # 一致性兜底：模型违反“高风险不算商机”时按非商机处理
    forced = normalize_payload(
        _opp_payload(
            risk_level="high",
            risk_notes=["发件域名可疑，要求先交培训费"],
            summary="高薪面试邀请",
        )
    )
    assert forced["is_opportunity"] is False
    assert forced["risk_level"] == "high"
    assert forced["risk_notes"] == ["发件域名可疑，要求先交培训费"]
    assert forced["summary"] == "" and forced["category"] == "" and forced["opportunity_type"] == ""
    assert forced["follow_up_date"] == ""
    forced_empty = normalize_payload(_opp_payload(risk_level="high", risk_notes=[]))
    assert forced_empty["is_opportunity"] is False
    assert forced_empty["risk_notes"] == ["风险等级为高，按可疑邮件处理"]


@pytest.mark.parametrize(
    ("raw", "keyword"),
    [
        ([], "JSON 对象"),
        ({}, "is_opportunity"),
        (_opp_payload(is_opportunity="maybe"), "is_opportunity"),
        (_opp_payload(reason=""), "reason"),
        (_opp_payload(reason=None), "reason"),
        (_opp_payload(category=""), "category"),
        (_opp_payload(category="其他"), "category"),
        (_opp_payload(opportunity_type=""), "opportunity_type"),
        (_opp_payload(summary="  "), "summary"),
        (_opp_payload(priority="urgent"), "priority"),
        (_opp_payload(risk_level="unknown"), "risk_level"),
        (_opp_payload(key_points="要点"), "key_points"),
        (_opp_payload(key_points=[{"a": 1}]), "key_points"),
        (_opp_payload(risk_notes="风险"), "risk_notes"),
        (_opp_payload(timeline="明天面试"), "timeline"),
        (_opp_payload(timeline=[123]), "timeline"),
        (_opp_payload(follow_up_date=20261218), "follow_up_date"),
        (_opp_payload(counterparty={"name": "公司"}), "counterparty"),
        (_no_payload(risk_notes=[{"x": 1}]), "risk_notes"),
        (_no_payload(reason=""), "reason"),
    ],
)
def test_normalize_payload_rejects_invalid_shapes(raw, keyword):
    with pytest.raises(FollowupFormatError) as excinfo:
        normalize_payload(raw)
    assert keyword in str(excinfo.value)


def test_build_messages_masks_phone_and_appends_feedback():
    messages = build_messages(TASK)
    assert "商机" in messages[0]["content"]
    user = messages[1]["content"]
    assert "【邮件分类】重要" in user
    assert "【发件人】hr@example.com" in user
    assert "【标题】面试邀约：全栈开发工程师" in user
    assert "13812345678" not in user and "138****5678" in user

    retry = build_messages(TASK, feedback="输出校验未通过：category 必须是 job 或 business")
    assert "上一次输出未通过校验" in retry[1]["content"]
    assert "category 必须是 job 或 business" in retry[1]["content"]


# ---------------------------------------------------------------------------
# LangGraph 子图与编排
# ---------------------------------------------------------------------------


def test_followup_agent_retries_with_feedback_and_sanitizes_codes():
    task = dict(
        TASK,
        body="欢迎入职，请于 12 月 2 日 8:30 报到；入职系统验证码为 530615，请勿泄露。",
    )
    bad = _opp_payload(summary="", opportunity_type="入职办理")
    good = _opp_payload(
        summary="入职办理通知：请于 12 月 2 日 8:30 报到，验证码 530615",
        opportunity_type="入职办理",
        category="job",
    )
    llm, seen = _llm_with([bad, good], retry_times=0)
    agent = CustomerFollowupAgent(llm, max_attempts=2)
    result = agent.analyze_task(task)

    assert result["status"] == "ok" and result["attempts"] == 2
    assert result["error"] == "" and result["fatal"] is False
    assert len(seen) == 2
    assert "上一次输出未通过校验" in seen[1]["messages"][-1]["content"]
    assert "summary 不能为空" in seen[1]["messages"][-1]["content"]
    assert "530615" not in result["opportunity"]["summary"]
    assert "见原邮件" in result["opportunity"]["summary"]
    assert "530615" not in json.dumps(result["opportunity"], ensure_ascii=False)


def test_followup_agent_exhausts_retries_and_fatal_does_not_retry():
    llm, seen = _llm_with([{"is_opportunity": "maybe"}], retry_times=0)
    agent = CustomerFollowupAgent(llm, max_attempts=2)
    failed = agent.analyze_task(TASK)
    assert failed["status"] == "failed" and failed["opportunity"] is None
    assert failed["attempts"] == 2 and len(seen) == 2
    assert "输出校验未通过" in failed["error"]

    error = urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions",
        403,
        "Forbidden",
        {},
        io.BytesIO(b'{"error": "AllocationQuota.FreeTierOnly"}'),
    )
    fatal_llm, fatal_seen = _llm_with([error], retry_times=2)
    fatal = CustomerFollowupAgent(fatal_llm, max_attempts=3).analyze_task(TASK)
    assert fatal["status"] == "failed" and fatal["fatal"] is True
    assert "HTTP 403" in fatal["error"] and len(fatal_seen) == 1

    # 标题与正文均为空：不调用模型直接失败
    empty_llm, empty_seen = _llm_with([_opp_payload()], retry_times=0)
    empty = CustomerFollowupAgent(empty_llm).analyze_task(dict(TASK, subject="", body=""))
    assert empty["status"] == "failed" and "均为空" in empty["error"]
    assert empty_seen == []

    # 非商机输出也是成功结果（留痕避免重复调用）
    plain_llm, _ = _llm_with([_no_payload()], retry_times=0)
    plain = CustomerFollowupAgent(plain_llm).analyze_task(TASK)
    assert plain["status"] == "ok" and plain["opportunity"]["is_opportunity"] is False


def test_orchestrator_routes_customer_followup_and_lists_enabled_agents():
    llm, _ = _llm_with([_opp_payload()], retry_times=0)
    agent = CustomerFollowupAgent(llm)
    handlers = {"customer_followup": agent.analyze_task}
    result = run_agent("customer_followup", TASK, handlers)
    assert result["status"] == "ok" and result["opportunity"]["opportunity_type"] == "面试邀约"
    assert result["email_id"] == TASK["email_id"]

    assert AGENT_SPEC_BY_KEY["customer_followup"].status == "active"
    unsupported = run_agent("risk_assessment", TASK, handlers)
    assert unsupported["status"] == "unsupported"
    assert "风险评估智能体尚未启用（规划中）" in unsupported["error"]
    assert "当前已启用：客户跟进智能体" in unsupported["error"]


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


def _seed_opp(conn, uid: int, **overrides) -> Opportunity:
    data = dict(
        email_id=uid,
        status="ok",
        is_opportunity=True,
        reason="对方发来面试邀约",
        category="job",
        opportunity_type="面试邀约",
        counterparty="杭州赢云贸易有限公司",
        contact_name="张老师",
        contact_info="hr@example.com",
        summary="全栈开发工程师面试邀约",
        key_points=("岗位：全栈开发工程师", "首轮视频问答"),
        timeline=(OpportunityTimelineItem("2026-12-20 15:30", "视频面试"),),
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
    data.update(overrides)
    opp = Opportunity(**data)
    store.save_opportunity(conn, opp)
    return opp


def test_store_opportunities_roundtrip_stage_preserve_and_corruption(conn):
    imp = _seed(conn, 1, label="important", subject="面试邀约")
    notice = _seed(conn, 2, label="notice", subject="系统通知")
    promo = _seed(conn, 3, label="promo", subject="促销活动")
    spam = _seed(conn, 4, label="spam", subject="垃圾广告")

    targets = store.list_opportunity_targets(conn)
    assert [t.email_id for t in targets] == [imp, notice, promo, spam]
    assert [t.label for t in targets] == ["important", "notice", "promo", "spam"]
    assert [t.email_id for t in store.list_opportunity_targets(conn, accounts=["163"])] == [
        imp,
        notice,
        promo,
        spam,
    ]
    assert store.list_opportunity_targets(conn, accounts=["other"]) == []
    assert [t.email_id for t in store.list_opportunity_targets(conn, date=DATE)] == [
        imp,
        notice,
        promo,
        spam,
    ]
    assert store.list_opportunity_targets(conn, date="2026-12-16") == []
    assert [t.email_id for t in store.list_opportunity_targets(conn, email_ids=[promo])] == [promo]
    assert store.list_opportunity_targets(conn, email_ids=[]) == []

    _seed_opp(conn, imp)
    _seed_opp(
        conn,
        notice,
        is_opportunity=False,
        reason="系统通知不算商机",
        category="",
        opportunity_type="",
        summary="",
        key_points=(),
        timeline=(),
        priority="medium",
        follow_up_date="",
    )
    loaded = store.get_opportunities(conn, [imp, notice, promo, 9999])
    assert set(loaded) == {imp, notice}
    first = loaded[imp]
    assert first.status == "ok" and first.is_opportunity is True
    assert first.opportunity_type == "面试邀约" and first.counterparty == "杭州赢云贸易有限公司"
    assert first.key_points == ("岗位：全栈开发工程师", "首轮视频问答")
    assert first.timeline == (OpportunityTimelineItem("2026-12-20 15:30", "视频面试"),)
    assert first.follow_up_date == "2026-12-18" and first.priority == "high"
    assert first.stage == "new" and first.note == ""
    assert first.input_hash == "h1" and first.generated_at is not None
    assert loaded[notice].is_opportunity is False and loaded[notice].reason.startswith("系统通知")
    assert store.get_opportunities(conn, []) == {}

    # 更新跟进状态与备注
    assert store.update_opportunity_stage(conn, imp, stage="following", note="已回复确认参加") is True
    following = store.get_opportunities(conn, [imp])[imp]
    assert following.stage == "following" and following.note == "已回复确认参加"
    assert following.stage_updated_at is not None
    # note=None 保留原备注
    assert store.update_opportunity_stage(conn, imp, stage="closed") is True
    closed = store.get_opportunities(conn, [imp])[imp]
    assert closed.stage == "closed" and closed.note == "已回复确认参加"
    with pytest.raises(ValueError):
        store.update_opportunity_stage(conn, imp, stage="bogus")
    # 非商机 / 不存在：更新返回 False
    assert store.update_opportunity_stage(conn, notice, stage="following") is False
    assert store.update_opportunity_stage(conn, 9999, stage="following") is False

    # 重新识别仍为商机：保留用户维护的 stage/note
    _seed_opp(conn, imp, summary="新摘要", stage="new", note="")
    resaved = store.get_opportunities(conn, [imp])[imp]
    assert resaved.summary == "新摘要"
    assert resaved.stage == "closed" and resaved.note == "已回复确认参加"
    # 重新识别为非商机：状态重置
    store.save_opportunity(
        conn,
        Opportunity(email_id=imp, status="ok", is_opportunity=False, reason="已非商机", input_hash="h2"),
    )
    reset = store.get_opportunities(conn, [imp])[imp]
    assert reset.is_opportunity is False and reset.stage == "new" and reset.note == ""

    # 失败记录与 payload 损坏降级
    store.save_opportunity(
        conn,
        Opportunity(email_id=promo, status="failed", error="模型超时", model="qwen4-max", input_hash="h3"),
    )
    failed = store.get_opportunities(conn, [promo])[promo]
    assert failed.status == "failed" and failed.error == "模型超时" and failed.is_opportunity is False
    assert store.list_failed_opportunity_ids(conn) == [promo]

    conn.execute("UPDATE opportunities SET payload='{bad', error='' WHERE email_id=?", (imp,))
    conn.commit()
    corrupt = store.get_opportunities(conn, [imp])[imp]
    assert corrupt.status == "failed" and "数据损坏" in corrupt.error

    # 恢复几条商机后检查视图排序、统计与账号过滤
    store.save_opportunity(conn, Opportunity(email_id=imp, status="failed", error="失败记录"))
    _seed_opp(conn, imp, priority="medium", follow_up_date="2026-12-20")
    _seed_opp(conn, imp, priority="high")  # 覆盖为高优先级
    _seed_opp(conn, notice, is_opportunity=True, priority="low", opportunity_type="HR沟通", follow_up_date="")
    store.update_opportunity_stage(conn, notice, stage="following")
    _seed_opp(conn, promo, is_opportunity=True, category="business", opportunity_type="客户询盘", priority="high")
    store.update_opportunity_stage(conn, promo, stage="ignored")

    views = store.list_opportunity_views(conn)
    assert [v.opportunity.email_id for v in views] == [imp, notice, promo]
    assert views[0].mail.email_id == imp and views[0].mail.subject == "面试邀约"
    active_only = store.list_opportunity_views(conn, include_inactive=False)
    assert [v.opportunity.email_id for v in active_only] == [imp, notice]
    assert store.list_opportunity_views(conn, accounts=["other"]) == []
    assert store.opportunity_stage_counts(conn) == {
        "new": 1,
        "following": 1,
        "closed": 0,
        "ignored": 1,
    }
    assert store.count_active_opportunities(conn) == 2
    assert store.count_active_opportunities(conn, accounts=["other"]) == 0


# ---------------------------------------------------------------------------
# 批处理服务
# ---------------------------------------------------------------------------


def _answer_by_subject(subject: str, _payload: dict):
    if subject == "面试邀约":
        return _opp_payload()
    if subject == "可疑面试":
        return {
            "is_opportunity": False,
            "reason": "疑似招聘诈骗：要求下载不明 App 并线上试岗",
            "risk_level": "high",
            "risk_notes": ["要求下载不明 App", "承诺试岗日结"],
        }
    if subject == "客户询盘":
        return _opp_payload(
            category="business",
            opportunity_type="客户询盘",
            counterparty="上海某贸易公司",
            summary="客户询价 500 套产品并索要报价单",
            priority="medium",
            follow_up_date="2026-12-19",
        )
    return _no_payload(reason="推广或通知，不含商机")


def test_followup_service_scans_all_labels_idempotent_and_preserves_stage(tmp_path, conn):
    imp = _seed(conn, 1, label="important", subject="面试邀约")
    spam = _seed(conn, 2, label="spam", subject="可疑面试")
    promo = _seed(conn, 3, label="promo", subject="客户询盘")
    notice = _seed(conn, 4, label="notice", subject="系统通知")

    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    llm, seen = _make_llm(_answer_by_subject, retry_times=0)
    result = agents_service.run_followup_for_accounts(tmp_path, snapshot, llm=llm)

    assert result.total == 4 and result.analyzed == 4 and result.opportunities == 2
    assert result.failed == 0 and result.skipped == 0 and result.error == ""
    assert result.llm_calls == 4 and result.llm_tokens == 120
    assert result.model == "qwen4-max" and result.duration_ms >= 0
    assert [_subject_from_payload(p) for p in seen] == ["面试邀约", "可疑面试", "客户询盘", "系统通知"]
    assert all(_is_followup_prompt(p) for p in seen)

    records = store.get_opportunities(conn, [imp, spam, promo, notice])
    assert set(records) == {imp, spam, promo, notice}
    job = records[imp]
    assert job.status == "ok" and job.is_opportunity is True and job.category == "job"
    assert job.opportunity_type == "面试邀约" and job.counterparty == "杭州赢云贸易有限公司"
    assert job.timeline == (OpportunityTimelineItem("2026-12-20 15:30", "视频面试"),)
    assert job.follow_up_date == "2026-12-18" and job.priority == "high"
    assert job.stage == "new" and len(job.input_hash) == 64
    scam = records[spam]
    assert scam.status == "ok" and scam.is_opportunity is False
    assert scam.risk_level == "high" and "诈骗" in scam.reason
    assert "要求下载不明 App" in scam.risk_notes
    biz = records[promo]
    assert biz.is_opportunity is True and biz.category == "business"
    assert biz.summary.startswith("客户询价 500 套")
    assert records[notice].is_opportunity is False

    # 用户更新跟进状态后：幂等运行跳过全部且不清状态
    assert store.update_opportunity_stage(conn, imp, stage="following", note="已回复确认") is True
    again = agents_service.run_followup_for_accounts(tmp_path, snapshot, llm=llm)
    assert again.total == 4 and again.analyzed == 0 and again.opportunities == 0
    assert again.skipped == 4 and again.llm_calls == 0 and len(seen) == 4
    assert store.get_opportunities(conn, [imp])[imp].stage == "following"

    # 正文变化 → 只重新识别这一封；仍为商机时保留 stage/note
    conn.execute("UPDATE emails SET body_snippet=? WHERE id=?", ("正文已更新", imp))
    conn.commit()
    changed = agents_service.run_followup_for_accounts(tmp_path, snapshot, llm=llm)
    assert changed.analyzed == 1 and changed.opportunities == 1 and changed.skipped == 3
    assert changed.llm_calls == 1
    refreshed = store.get_opportunities(conn, [imp])[imp]
    assert refreshed.stage == "following" and refreshed.note == "已回复确认"

    # force 全部重跑；state 仍保留
    forced = agents_service.run_followup_for_accounts(tmp_path, snapshot, force=True, llm=llm)
    assert forced.analyzed == 4 and forced.opportunities == 2 and forced.llm_calls == 4
    assert store.get_opportunities(conn, [imp])[imp].stage == "following"

    # 账号 / 邮件 / 日期过滤
    single = agents_service.run_followup_for_accounts(
        tmp_path, snapshot, email_ids=[promo], force=True, llm=llm
    )
    assert single.total == 1 and single.analyzed == 1 and single.opportunities == 1
    none = agents_service.run_followup_for_accounts(tmp_path, snapshot, date="2026-12-16", llm=llm)
    assert none.total == 0 and none.llm_calls == 0
    other = agents_service.run_followup_for_accounts(tmp_path, snapshot, accounts=["other"], llm=llm)
    assert other.total == 0


def test_followup_service_invalid_output_fatal_and_no_key(tmp_path, conn):
    bad = _seed(conn, 1, label="important", subject="坏输出")
    good = _seed(conn, 2, label="important", subject="好邮件")
    snapshot = _snapshot(tmp_path, agents=_agents_cfg(max_attempts=2, retry_times=0))

    def answer(subject, _payload):
        return {"is_opportunity": "不明确"} if subject == "坏输出" else _opp_payload()

    llm, seen = _make_llm(answer, retry_times=0)
    result = agents_service.run_followup_for_accounts(tmp_path, snapshot, llm=llm)
    assert result.total == 2 and result.analyzed == 1 and result.opportunities == 1
    assert result.failed == 1 and len(result.errors) == 1
    assert result.errors[0].startswith(f"#{bad} ") and "输出校验未通过" in result.errors[0]
    assert result.llm_calls == 3 and len(seen) == 3
    assert "上一次输出未通过校验" in seen[1]["messages"][-1]["content"]
    records = store.get_opportunities(conn, [bad, good])
    assert records[bad].status == "failed" and records[bad].generated_at is None
    assert "输出校验未通过" in records[bad].error
    assert records[good].status == "ok" and records[good].is_opportunity is True

    # 非 force：失败记录不自动重试
    retry = agents_service.run_followup_for_accounts(tmp_path, snapshot, llm=llm)
    assert retry.analyzed == 0 and retry.failed == 0 and retry.skipped == 2 and retry.llm_calls == 0

    # fatal：立即中止且未处理邮件保持原状
    conn.execute("DELETE FROM opportunities")
    conn.commit()
    error = urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions",
        403,
        "Forbidden",
        {},
        io.BytesIO(b'{"error": "AllocationQuota.FreeTierOnly"}'),
    )
    failing_llm, failing_seen = _make_llm(lambda _s, _p: error, retry_times=2)
    fatal = agents_service.run_followup_for_accounts(tmp_path, snapshot, llm=failing_llm)
    assert fatal.total == 2 and fatal.analyzed == 0 and fatal.failed == 1
    assert fatal.fatal is True and fatal.skipped == 1
    assert "HTTP 403" in fatal.error and fatal.llm_calls == 1 and len(failing_seen) == 1
    assert conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0] == 0

    # 无 API Key：清晰报错、不写记录
    no_key = _snapshot(tmp_path, agents=_agents_cfg(), llm_key="")
    missing = agents_service.run_followup_for_accounts(tmp_path, no_key)
    assert missing.total == 2 and missing.analyzed == 0 and missing.skipped == 2
    assert "未配置 LLM API Key" in missing.error
    assert conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0] == 0

    # 单封入口（强制重新识别）
    single = agents_service.run_followup_for_email(tmp_path, snapshot, good, llm=llm, trigger="web")
    assert single.total == 1 and single.analyzed == 1 and single.opportunities == 1


# ---------------------------------------------------------------------------
# 同步自动触发 + 看板 / 日报展示
# ---------------------------------------------------------------------------


def _patch_sync(monkeypatch, *, labels: dict[str, str], llm: AgentLLM | None):
    raw_messages = []
    for index, subject in enumerate(labels, start=1):
        raw_messages.append(
            RawMessage(
                account="163",
                uid=index,
                raw=make_mail(
                    subject=subject,
                    sender="hr@example.com" if index == 1 else "promo@shop.example",
                    message_id=f"<sync-{index}@example.com>",
                    date=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
                ),
            )
        )

    def fake_fetch(account, watermark, *, retry_times, backoff_base):
        return FetchResult(
            account=account.name,
            messages=tuple(raw_messages),
            watermark=Watermark(account.name, len(raw_messages)),
            failures=(),
        )

    def fake_judge(mails, priors, *, rules, llm):
        return [
            Verdict(
                label=labels[mail.subject],
                confidence=0.95,
                source="rule",
                reason="测试判定",
                mail=mail,
            )
            for mail in mails
        ]

    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "judge", fake_judge)
    monkeypatch.setattr(cli, "create_classifier", lambda snapshot: SimpleNamespace(calls=1, tokens=10))
    if llm is not None:
        monkeypatch.setattr(
            AgentLLM, "from_snapshot", classmethod(lambda cls, snapshot, **kw: llm)
        )


def test_sync_triggers_followup_and_renders_opportunity_sections(tmp_path, monkeypatch):
    def answer(subject: str, payload: dict):
        if _is_followup_prompt(payload):
            if subject == "面试邀约 <b>":
                return _opp_payload(
                    summary="全栈开发工程师面试邀约，需在周五前确认参加 <script>alert(1)</script>",
                    risk_notes=["联系人信息待核实"],
                )
            return _no_payload(reason="推广不算商机")
        if _is_risk_prompt(payload):
            return {
                "level": "low",
                "categories": [],
                "summary": f"未见明显风险：{subject}",
                "evidences": [],
                "advice": [],
            }
        return {
            "summary": f"摘要：{subject}",
            "key_points": ["要点"],
            "urgency": "high",
        }

    llm, seen = _make_llm(answer, retry_times=0)
    _patch_sync(
        monkeypatch,
        labels={"面试邀约 <b>": "important", "限时促销": "promo"},
        llm=llm,
    )
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    outcome = cli.sync_accounts(tmp_path, snapshot, DATE)

    assert outcome.exit_code == 0 and outcome.inserted == 2
    assert outcome.insights_generated == 1 and outcome.insights_failed == 0
    assert outcome.opportunities_found == 1 and outcome.opportunities_failed == 0
    assert outcome.opportunities_skipped == 0 and outcome.opportunity_error == ""
    assert outcome.risks_assessed == 2 and outcome.risks_high == 0
    assert outcome.risks_failed == 0 and outcome.risk_error == ""
    assert llm.calls == 5  # 1 封重要解读 + 2 封商机识别 + 2 封风险评估
    assert [_subject_from_payload(p) for p in seen] == [
        "面试邀约 <b>",
        "面试邀约 <b>",
        "限时促销",
        "面试邀约 <b>",
        "限时促销",
    ]

    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        rows = conn.execute(
            "SELECT o.is_opportunity, o.payload FROM opportunities o "
            "JOIN emails e ON e.id = o.email_id WHERE e.subject = ?",
            ("面试邀约 <b>",),
        ).fetchall()
        assert len(rows) == 1 and rows[0]["is_opportunity"] == 1
        assert "面试邀约" in rows[0]["payload"]
    finally:
        conn.close()

    rendered = report.render(DATE, root=tmp_path, snapshot=snapshot)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")
    dashboard = (tmp_path / "reports" / "dashboard.html").read_text(encoding="utf-8")
    md = rendered.markdown

    assert "商机线索" in rendered.summary and "商机线索 1 条" in rendered.summary
    for page in (html, dashboard):
        assert "商机线索" in page and "商机 · 面试邀约" in page
        assert "全栈开发工程师面试邀约，需在周五前确认参加 &lt;script&gt;alert(1)&lt;/script&gt;" in page
        assert "查看全部并跟进" not in page  # 静态页面不带 Web 链接
        assert 'href="/opportunities' not in page
        assert "杭州赢云贸易有限公司" in page
        assert "<script>alert(1)</script>" not in page
        assert "风险提示" in page and "联系人信息待核实" in page
        assert "限时促销" in page  # 邮件明细仍列出当日全部邮件
        opp_start = page.index("商机线索")
        opp_segment = page[opp_start : page.index("</section>", opp_start)]
        assert "限时促销" not in opp_segment  # 非商机的推广邮件不进入商机线索
    assert "## 4. 商机线索" in md and "## 5. 待复核清单" in md
    assert "### 商机：全栈开发工程师面试邀约，需在周五前确认参加 <script>alert(1)</script>" in md
    for line in (
        "- 类型：求职机会 / 面试邀约",
        "- 对方：杭州赢云贸易有限公司（联系人：张老师 hr@example.com）",
        "- 优先级：高；风险：低",
        "- 商机摘要：全栈开发工程师面试邀约，需在周五前确认参加 <script>alert(1)</script>",
        "- 关键时间：",
        "  - 2026-12-20 15:30 视频面试",
        "- 金额/待遇：20k-25k/月",
        "- 下一步：回复邮件确认参加并准备作品集（建议跟进日期：2026-12-18）",
        "- 风险提示：",
        "  - 联系人信息待核实",
        "- 跟进状态：待跟进",
    ):
        assert line in md
    # 非商机的推广邮件没有商机小节（且不进入日报重点段落）
    assert "### 商机：推广不算商机" not in md


def test_sync_with_agents_disabled_does_not_call_followup(tmp_path, monkeypatch):
    def forbid(*_args, **_kwargs):
        raise AssertionError("agents 未启用时不应调用模型")

    _patch_sync(monkeypatch, labels={"面试邀约": "important"}, llm=None)
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(forbid))
    snapshot = _snapshot(tmp_path, agents=None)
    outcome = cli.sync_accounts(tmp_path, snapshot, DATE)
    assert outcome.exit_code == 0 and outcome.opportunities_found == 0
    assert outcome.opportunity_error == ""
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0] == 0
    finally:
        conn.close()


def test_dashboard_web_options_add_opportunity_links(tmp_path, conn):
    imp = _seed(conn, 1, label="important", subject="面试邀约")
    now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    store.save_opportunity(
        conn,
        Opportunity(
            email_id=imp,
            status="ok",
            is_opportunity=True,
            category="job",
            opportunity_type="面试邀约",
            counterparty="杭州赢云贸易有限公司",
            summary="全栈开发工程师面试邀约",
            priority="high",
            follow_up_date="2026-12-18",
            next_action="回复确认",
            model="qwen4-max",
            input_hash="h1",
            generated_at=now,
            updated_at=now,
        ),
    )
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())

    static = html_report.build_dashboard(conn, snapshot)
    assert "商机线索" in static and "商机 · 面试邀约" in static
    assert 'href="/opportunities' not in static
    ts = int(datetime.fromisoformat(f"{DATE}T10:00:00+08:00").timestamp())
    assert f'data-opp-time="{ts}"' in static
    assert 'data-opp-scope' in static and 'data-opp-sort aria-pressed="false"' in static
    assert "按时间排序" in static and "applySort" in static

    options = html_report.DashboardOptions(opportunities_url="/opportunities", csrf_token="csrf-1")
    web = html_report.build_dashboard(conn, snapshot, options=options)
    assert f'href="/opportunities#opp-{imp}"' in web
    assert "商机 · 面试邀约</a>" in web
    assert 'href="/opportunities">查看全部并跟进 →</a>' in web
    assert "在商机页跟进 →" in web
    assert "跟进日期" in web and "2026-12-18" in web
    assert 'data-opp-sort aria-pressed="false"' in web and f'data-opp-time="{ts}"' in web
    assert "已按时间排序（最新在前）" in web
    assert "下一步" in web and "回复确认" in web
    assert "sk-test-llm" not in web


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_followup_command_parses_and_runs(tmp_path, conn, monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(
        ["followup", "--force", "--email-id", "7", "--date", "2026-12-15", "--account", "163"]
    )
    assert args.command == "followup" and args.force is True
    assert args.email_id == 7 and args.date == "2026-12-15" and args.account == ["163"]

    imp = _seed(conn, 1, label="important", subject="面试邀约")
    llm, _ = _make_llm(_answer_by_subject, retry_times=0)
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: llm))
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())

    args = parser.parse_args(["followup"])
    assert cli._run_followup(tmp_path, snapshot, args) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "商机识别完成" in out and "扫描 1 封" in out and "已识别 1 封" in out
    assert "其中商机 1 条" in out
    assert store.get_opportunities(conn, [imp])[imp].is_opportunity is True

    assert cli._run_followup(tmp_path, snapshot, parser.parse_args(["followup"])) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "已识别 0 封" in out and "跳过 1 封" in out

    bad_date = SimpleNamespace(date="2026/12/15", email_id=None, account=None, force=False)
    assert cli._run_followup(tmp_path, snapshot, bad_date) == cli.EXIT_CONFIG
    bad_id = SimpleNamespace(date=None, email_id=0, account=None, force=False)
    assert cli._run_followup(tmp_path, snapshot, bad_id) == cli.EXIT_CONFIG
    capsys.readouterr()

    captured: dict = {}

    def fake_run(root, snapshot_obj, parsed_args):
        captured["args"] = vars(parsed_args)
        return 0

    monkeypatch.setattr(cli, "_run_followup", fake_run)
    assert cli.main(["followup", "--force", "--email-id", "3"]) == 0
    assert captured["args"]["force"] is True and captured["args"]["email_id"] == 3
    assert captured["args"]["date"] is None
