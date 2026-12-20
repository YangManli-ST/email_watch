"""邮件生成（回复草稿）智能体测试：输出校验、脱敏、LangGraph 重试、编排、
存储、批处理服务、草稿页/看板/商机按钮渲染与 CLI。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from mailwatch import cli, drafts_page, html_report, store
from mailwatch.agents import AGENT_SPEC_BY_KEY, service as agents_service
from mailwatch.agents.email_generation import (
    EmailDraftFormatError,
    EmailGenerationAgent,
    build_messages,
    normalize_payload,
)
from mailwatch.agents.llm import AgentLLM, AgentLLMError
from mailwatch.agents.orchestrator import run_agent
from mailwatch.config import ConfigSnapshot
from mailwatch.models import (
    DRAFT_TONES,
    Account,
    DraftView,
    EmailDraft,
    Mail,
    Opportunity,
    RunRecord,
    Verdict,
    Watermark,
)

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


def _draft_payload(**overrides) -> dict:
    data = {
        "subject": "Re: 面试邀约：全栈开发工程师",
        "body": "张老师，您好：\n\n感谢邀请，我确认参加本次视频面试。\n\n此致\n敬礼\n[你的姓名]",
        "key_points": ["确认参加视频面试", "感谢对方邀请"],
        "cautions": ["请填写真实姓名", "如需改期请提前说明"],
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


def _subject_from_payload(payload: dict) -> str:
    content = payload["messages"][-1]["content"]
    match = re.search(r"【原邮件主题】(.*)", content)
    return match.group(1).strip() if match else ""


def _make_llm(answer_fn=None, *, retry_times: int = 0):
    seen: list[dict] = []

    def transport(url, payload, api_key, timeout):
        seen.append(payload)
        subject = _subject_from_payload(payload)
        if answer_fn is not None:
            obj = answer_fn(subject, payload)
        else:
            obj = _draft_payload(subject=f"Re: {subject}")
        if isinstance(obj, Exception):
            raise obj
        content = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": 30},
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
        rule_version="drafttest",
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
    body: str = "请于周五前回复是否参加面试。",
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


def _save_opp(conn, email_id: int, **kwargs) -> None:
    data = dict(
        email_id=email_id,
        status="ok",
        is_opportunity=True,
        reason="对方发来面试邀约",
        category="job",
        opportunity_type="面试邀约",
        counterparty="杭州赢云贸易有限公司",
        summary="全栈开发工程师面试邀约，需在周五前确认",
        next_action="回复邮件确认参加",
        follow_up_date="2026-12-18",
        priority="high",
        risk_level="low",
    )
    data.update(kwargs)
    store.save_opportunity(conn, Opportunity(**data))


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "data" / "mailwatch.db")
    yield c
    c.close()


# ---------------------------------------------------------------------------
# 输出校验与提示词
# ---------------------------------------------------------------------------


def test_normalize_payload_full_and_variants():
    result = normalize_payload(_draft_payload())
    assert result["subject"] == "Re: 面试邀约：全栈开发工程师"
    assert result["body"].startswith("张老师，您好：\n\n感谢邀请")
    assert result["key_points"] == ["确认参加视频面试", "感谢对方邀请"]
    assert result["cautions"] == ["请填写真实姓名", "如需改期请提前说明"]

    # 单元素数组、缺失的可选字段、CRLF 换行与多余空行归一化
    variant = normalize_payload(
        [
            _draft_payload(
                subject="  Re:  账单  ",
                body="您好，\r\n\r\n已收到账单。\r\n\r\n\r\n\r\n会按时处理。  ",
                key_points=None,
                cautions=[],
            )
        ]
    )
    assert variant["subject"] == "Re: 账单"
    assert variant["body"] == "您好，\n\n已收到账单。\n\n会按时处理。"
    assert variant["key_points"] == [] and variant["cautions"] == []


@pytest.mark.parametrize(
    ("payload", "keyword"),
    [
        ({}, "subject"),
        (_draft_payload(subject="   "), "subject"),
        (_draft_payload(subject=123), "subject"),
        (_draft_payload(body=""), "body"),
        (_draft_payload(body=" \n "), "body"),
        (_draft_payload(key_points="确认参加"), "key_points"),
        (_draft_payload(key_points=[{"a": 1}]), "key_points"),
        (_draft_payload(cautions={"a": 1}), "cautions"),
        (_draft_payload(cautions=[True]), "cautions"),
        ("不是对象", "JSON 对象"),
        ([], "JSON 对象"),
    ],
)
def test_normalize_payload_rejects_invalid(payload, keyword):
    with pytest.raises(EmailDraftFormatError, match=keyword):
        normalize_payload(payload)


def test_normalize_payload_truncates_long_fields():
    result = normalize_payload(
        _draft_payload(
            subject="主题" * 100,
            body="正文" * 5000,
            key_points=[f"要点{i}" for i in range(10)],
            cautions=[f"注意{i}" for i in range(10)],
        )
    )
    assert len(result["subject"]) <= 120 and result["subject"].endswith("…")
    assert len(result["body"]) <= 6000 and result["body"].endswith("…")
    assert len(result["key_points"]) == 6 and len(result["cautions"]) == 6


def test_build_messages_masks_sensitive_and_includes_tone_intent_context():
    messages = build_messages(
        {
            **TASK,
            "tone": "concise",
            "intent": "确认参加，并询问是否需要作品集",
            "context": "该邮件被识别为求职机会面试邀约；建议下一步：回复邮件确认参加",
        }
    )
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "只输出一个 JSON 对象" in system and "不编造事实" in system
    assert "不要写出验证码" in system
    assert "【原邮件主题】面试邀约：全栈开发工程师" in user
    assert "13812345678" not in user and "138****5678" in user
    assert "【回复语气】concise（简洁直接" in user
    assert "【写信人意图】确认参加，并询问是否需要作品集" in user
    assert "【相关背景】该邮件被识别为求职机会面试邀约" in user
    assert "不发送" not in user  # 提示词关注写作本身

    # 未提供意图与语气非法时回退默认；反馈追加在末尾
    default = build_messages({**TASK, "tone": "bogus"}, feedback="subject 不能为空")
    assert "【回复语气】formal（正式得体" in default[1]["content"]
    assert "【写信人意图】未提供" in default[1]["content"]
    assert "【相关背景】" not in default[1]["content"]
    assert "上一次输出未通过校验：subject 不能为空" in default[1]["content"]

    # 正文过长被截断
    long_task = {**TASK, "body": "很长" * 5000}
    assert len(build_messages(long_task)[1]["content"]) < 5000


# ---------------------------------------------------------------------------
# 子图：重试回环、脱敏、致命错误
# ---------------------------------------------------------------------------


def test_agent_retries_with_feedback_then_succeeds():
    llm, seen = _llm_with([{"subject": "", "body": "没有主题"}, _draft_payload()])
    agent = EmailGenerationAgent(llm, max_attempts=3)
    result = agent.draft_task({**TASK, "tone": "formal", "intent": ""})
    assert result["status"] == "ok" and result["attempts"] == 2
    assert result["draft"]["subject"] == "Re: 面试邀约：全栈开发工程师"
    assert result["draft"]["key_points"] == ["确认参加视频面试", "感谢对方邀请"]
    assert result["error"] == "" and result["fatal"] is False
    assert len(seen) == 2
    assert "未通过校验" not in seen[0]["messages"][-1]["content"]
    assert "上一次输出未通过校验：输出校验未通过：subject" in seen[1]["messages"][-1]["content"]


def test_agent_redacts_verification_code_from_source():
    llm, _ = _llm_with(
        [
            _draft_payload(
                body="您好，已收到您提供的验证码 530615，请查收附件。",
                key_points=["验证码 530615 已确认"],
                cautions=["请补充附件"],
            )
        ]
    )
    agent = EmailGenerationAgent(llm, max_attempts=2)
    result = agent.draft_task(
        {
            **TASK,
            "label": "notice",
            "subject": "登录验证",
            "body": "您的验证码为 530615，5 分钟内有效。",
        }
    )
    assert result["status"] == "ok"
    draft = result["draft"]
    assert "530615" not in json.dumps(draft, ensure_ascii=False)
    assert "见原邮件" in draft["body"]
    assert draft["key_points"] == ["验证码 见原邮件 已确认"]


def test_agent_exhausts_attempts_and_handles_fatal_and_empty_mail():
    llm, seen = _llm_with([{"subject": "x", "body": ""}])
    failed = EmailGenerationAgent(llm, max_attempts=2).draft_task(TASK)
    assert failed["status"] == "failed" and failed["draft"] is None
    assert failed["attempts"] == 2 and len(seen) == 2
    assert "输出校验未通过" in failed["error"] and "body" in failed["error"]

    fatal_llm, fatal_seen = _llm_with([AgentLLMError("HTTP 401 鉴权失败", fatal=True)])
    fatal = EmailGenerationAgent(fatal_llm, max_attempts=3).draft_task(TASK)
    assert fatal["status"] == "failed" and fatal["fatal"] is True and fatal["attempts"] == 1
    assert "HTTP 401" in fatal["error"] and len(fatal_seen) == 1

    # 模型调用非致命异常：按次数重试
    flaky_llm, flaky_seen = _llm_with([RuntimeError("boom"), _draft_payload()], retry_times=0)
    flaky = EmailGenerationAgent(flaky_llm, max_attempts=2).draft_task(TASK)
    assert flaky["status"] == "ok" and flaky["attempts"] == 2 and len(flaky_seen) == 2

    # 标题与正文均为空：guard 直接失败，不调用模型
    empty_llm, empty_seen = _llm_with([_draft_payload()])
    empty = EmailGenerationAgent(empty_llm).draft_task({**TASK, "subject": "", "body": ""})
    assert empty["status"] == "failed" and "均为空" in empty["error"]
    assert empty["attempts"] == 0 and len(empty_seen) == 0


# ---------------------------------------------------------------------------
# 顶层编排
# ---------------------------------------------------------------------------


def test_orchestrator_routes_email_generation():
    llm, _ = _make_llm()
    handlers = {"email_generation": EmailGenerationAgent(llm).draft_task}
    result = run_agent("email_generation", TASK, handlers)
    assert result["status"] == "ok" and result["email_id"] == TASK["email_id"]
    assert result["draft"]["subject"] == "Re: 面试邀约：全栈开发工程师"
    # 规划中的风险智能体会列出已启用的邮件生成智能体
    assert AGENT_SPEC_BY_KEY["email_generation"].status == "active"
    unsupported = run_agent("risk_assessment", TASK, handlers)
    assert unsupported["status"] == "unsupported"
    assert "当前已启用：邮件生成智能体" in unsupported["error"]


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


def test_store_save_get_update_delete_draft(conn):
    eid = _seed(conn, 1, subject="面试邀约")
    now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    store.save_draft(
        conn,
        EmailDraft(
            email_id=eid,
            status="ok",
            subject="Re: 面试邀约",
            body="您好：\n\n确认参加。\n\n[你的姓名]",
            key_points=("确认参加",),
            cautions=("请填写真实姓名",),
            tone="concise",
            intent="确认参加",
            model="qwen4-max",
            input_hash="h1",
            generated_at=now,
            updated_at=now,
        ),
    )
    saved = store.get_drafts(conn, [eid])[eid]
    assert saved.status == "ok" and saved.subject == "Re: 面试邀约"
    assert saved.body == "您好：\n\n确认参加。\n\n[你的姓名]"
    assert saved.key_points == ("确认参加",) and saved.cautions == ("请填写真实姓名",)
    assert saved.tone == "concise" and saved.intent == "确认参加"
    assert saved.model == "qwen4-max" and saved.input_hash == "h1"
    assert saved.generated_at == now and saved.updated_at == now

    # 用户编辑正文：保留语气/意图/要点等其它字段
    assert store.update_draft_content(conn, eid, subject="Re: 面试邀约（改）", body="改后的正文") is True
    edited = store.get_drafts(conn, [eid])[eid]
    assert edited.subject == "Re: 面试邀约（改）" and edited.body == "改后的正文"
    assert edited.tone == "concise" and edited.intent == "确认参加"
    assert edited.key_points == ("确认参加",) and edited.cautions == ("请填写真实姓名",)
    assert store.get_drafts(conn, [999999]) == {}
    assert store.update_draft_content(conn, 999999, subject="x", body="y") is False

    # 失败记录不能当草稿编辑，也不出现在草稿列表
    failed_id = _seed(conn, 2, subject="失败邮件")
    store.save_draft(
        conn,
        EmailDraft(email_id=failed_id, status="failed", error="模型超时", updated_at=now),
    )
    assert store.update_draft_content(conn, failed_id, subject="x", body="y") is False
    assert store.get_drafts(conn, [failed_id])[failed_id].status == "failed"
    assert [v.draft.email_id for v in store.list_draft_views(conn)] == [eid]

    # 删除
    assert store.delete_draft(conn, eid) is True
    assert store.delete_draft(conn, eid) is False
    assert store.get_drafts(conn, [eid]) == {}


def test_store_corrupt_draft_degrades_and_views_filter_and_order(conn):
    first = _seed(conn, 1, subject="第一封")
    second = _seed(conn, 2, subject="第二封")
    other = _seed(conn, 3, subject="别人的", account="other@126.com", sender="a@126.com")
    t0 = datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc)
    for eid, updated in ((first, t0), (second, t0 + timedelta(hours=1)), (other, t0)):
        store.save_draft(
            conn,
            EmailDraft(
                email_id=eid,
                status="ok",
                subject=f"Re: {eid}",
                body="正文内容",
                updated_at=updated,
                generated_at=updated,
            ),
        )
    views = store.list_draft_views(conn, accounts=["163"])
    assert [int(v.draft.email_id) for v in views] == [second, first]
    assert all(v.mail.subject for v in views)
    assert store.get_mail(conn, first).subject == "第一封"
    assert store.get_mail(conn, 999999) is None

    # 要点 JSON 损坏：降级为失败记录并给出原因
    conn.execute("UPDATE email_drafts SET key_points='not-json' WHERE email_id=?", (first,))
    conn.commit()
    corrupted = store.get_drafts(conn, [first])[first]
    assert corrupted.status == "failed" and "草稿数据损坏" in corrupted.error
    assert corrupted.key_points == ()


# ---------------------------------------------------------------------------
# 批处理服务
# ---------------------------------------------------------------------------


def test_batch_service_generates_all_labels_skips_and_regenerates(conn, tmp_path, monkeypatch):
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    imp = _seed(conn, 1, label="important", subject="面试邀约", body="请于周五前确认参加。")
    promo = _seed(conn, 2, label="promo", subject="限时促销", body="全场五折，退订回 T。")
    other = _seed(conn, 3, subject="别人的邮件", account="other@126.com", sender="x@126.com")

    def answer(subject, payload):
        return _draft_payload(
            subject=f"Re: {subject}",
            body=f"您好：\n\n已收到关于「{subject}」的来信，确认参加。\n\n[你的姓名]",
        )

    llm, seen = _make_llm(answer)
    batch = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, accounts=["163"], tone="formal", force=False, trigger="test", llm=llm
    )
    assert (batch.total, batch.generated, batch.failed, batch.skipped) == (2, 2, 0, 0)
    assert batch.llm_calls == 2 and batch.llm_tokens == 60 and batch.model == "qwen4-max"
    assert len(seen) == 2
    assert "13812345678" not in json.dumps(seen, ensure_ascii=False)
    # 不限标签：推广邮件也生成草稿；非指定账号的邮件不处理
    drafts = store.get_drafts(conn, [imp, promo, other])
    assert set(drafts) == {imp, promo}
    assert store.get_drafts(conn, [other]) == {}
    assert drafts[imp].subject == "Re: 面试邀约" and drafts[promo].subject == "Re: 限时促销"
    assert drafts[imp].body == "您好：\n\n已收到关于「面试邀约」的来信，确认参加。\n\n[你的姓名]"
    assert drafts[imp].tone == "formal" and drafts[imp].intent == ""
    assert drafts[imp].key_points == ("确认参加视频面试", "感谢对方邀请")
    assert drafts[imp].cautions == ("请填写真实姓名", "如需改期请提前说明")

    # 再次运行：内容/语气/意图未变，全部跳过，不再调用模型
    again = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, accounts=["163"], force=False, trigger="test", llm=llm
    )
    assert (again.total, again.generated, again.skipped) == (2, 0, 2)
    assert again.llm_calls == 0 and len(seen) == 2

    # 换语气：指纹变化，重新生成并写入新语气
    concise = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, accounts=["163"], tone="concise", force=False, trigger="test", llm=llm
    )
    assert concise.generated == 2 and len(seen) == 4
    assert "【回复语气】concise（简洁直接" in seen[-1]["messages"][-1]["content"]
    assert store.get_drafts(conn, [imp])[imp].tone == "concise"

    # 带写信意图：包含用户意图并落库；超长空白会被规整
    intent = "  婉拒报价 \n 保留合作可能  "
    with_intent = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, accounts=["163"], tone="friendly", intent=intent, force=False, trigger="test", llm=llm
    )
    assert with_intent.generated == 2
    prompt = seen[-1]["messages"][-1]["content"]
    assert "【写信人意图】婉拒报价 保留合作可能" in prompt
    assert "【回复语气】friendly（友好亲切" in prompt
    saved = store.get_drafts(conn, [imp])[imp]
    assert saved.intent == "婉拒报价 保留合作可能" and saved.tone == "friendly"
    assert agents_service.clean_intent("字" * 300) == "字" * 200

    # force 强制重跑，即使参数完全相同
    forced = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, accounts=["163"], tone="friendly", intent=intent, force=True, trigger="test", llm=llm
    )
    assert forced.generated == 2 and len(seen) == 8

    # 按邮件编号 / 日期筛选
    single = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, email_ids=[imp], force=True, trigger="test", llm=llm
    )
    assert single.total == 1 and single.generated == 1
    dated = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, date="2026-01-01", force=True, trigger="test", llm=llm
    )
    assert dated.total == 0

    # 单封入口默认强制重新生成
    one = agents_service.run_draft_for_email(tmp_path, snapshot, promo, llm=llm)
    assert one.total == 1 and one.generated == 1


def test_batch_service_passes_opportunity_context(conn, tmp_path):
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    with_opp = _seed(conn, 1, subject="面试邀约")
    plain = _seed(conn, 2, label="notice", subject="系统通知", body="您的账号已在新设备登录。")
    _save_opp(conn, with_opp)
    llm, seen = _make_llm()
    batch = agents_service.run_draft_for_accounts(tmp_path, snapshot, llm=llm)
    assert batch.generated == 2
    by_subject = {
        _subject_from_payload(payload): payload["messages"][-1]["content"] for payload in seen
    }
    opp_prompt = by_subject["面试邀约"]
    assert "【相关背景】该邮件被识别为求职机会面试邀约" in opp_prompt
    assert "建议下一步：回复邮件确认参加" in opp_prompt
    assert "建议跟进日期：2026-12-18" in opp_prompt
    assert "【相关背景】" not in by_subject["系统通知"]
    assert plain != with_opp


def test_batch_service_handles_failures_fatal_and_missing_key(conn, tmp_path):
    snapshot = _snapshot(tmp_path, agents=_agents_cfg(max_attempts=2))
    bad = _seed(conn, 1, subject="解析失败邮件")

    # 非致命失败（两次输出都不合格）：记录失败行并返回错误摘要
    llm, seen = _make_llm(lambda subject, payload: {"subject": "Re: x", "body": ""})
    batch = agents_service.run_draft_for_accounts(tmp_path, snapshot, llm=llm)
    assert (batch.total, batch.generated, batch.failed) == (1, 0, 1)
    assert batch.fatal is False and "body" in batch.error
    assert batch.errors and batch.errors[0].startswith(f"#{bad} ")
    assert len(seen) == 2
    failed = store.get_drafts(conn, [bad])[bad]
    assert failed.status == "failed" and "输出校验未通过" in failed.error
    assert store.list_draft_views(conn) == []

    # 失败记录默认跳过；force 可重试成功
    llm2, _ = _make_llm()
    retry = agents_service.run_draft_for_accounts(tmp_path, snapshot, llm=llm2)
    assert retry.skipped == 1 and retry.generated == 0 and retry.llm_calls == 0
    ok = agents_service.run_draft_for_accounts(tmp_path, snapshot, force=True, llm=llm2)
    assert ok.generated == 1 and store.get_drafts(conn, [bad])[bad].status == "ok"

    # 致命错误立即中止，剩余邮件保持原状
    second = _seed(conn, 2, subject="未处理邮件")
    fatal_llm, fatal_seen = _make_llm(
        lambda subject, payload: AgentLLMError("HTTP 403 额度不足", fatal=True)
    )
    fatal = agents_service.run_draft_for_accounts(
        tmp_path, snapshot, email_ids=[second], force=True, llm=fatal_llm
    )
    assert fatal.fatal is True and fatal.failed == 1 and fatal.generated == 0
    assert "HTTP 403" in fatal.error and len(fatal_seen) == 1
    assert second not in store.get_drafts(conn, [second])

    # 未配置 LLM Key：不调用模型，给出明确原因
    no_key = _snapshot(tmp_path, llm_key="")
    third = _seed(conn, 3, subject="无 Key 邮件")
    missing = agents_service.run_draft_for_accounts(tmp_path, no_key, email_ids=[third])
    assert missing.total == 1 and missing.skipped == 1 and missing.generated == 0
    assert "未配置 LLM API Key" in missing.error and "邮件草稿" in missing.error
    assert third not in store.get_drafts(conn, [third])


# ---------------------------------------------------------------------------
# 看板 / 商机卡片 / 草稿页渲染
# ---------------------------------------------------------------------------


def test_dashboard_and_opportunity_buttons_reflect_draft_state(conn, tmp_path):
    snapshot = _snapshot(tmp_path)
    first = _seed(conn, 1, subject="已有草稿的邮件")
    second = _seed(conn, 2, subject="暂无草稿的商机")
    _save_opp(conn, second, summary="全栈开发工程师面试邀约")
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    store.save_draft(
        conn,
        EmailDraft(
            email_id=first,
            status="ok",
            subject="Re: 已有草稿的邮件",
            body="您好，确认参加。",
            updated_at=now,
            generated_at=now,
        ),
    )

    static = html_report.build_dashboard(conn, snapshot, days=5, accounts=["163"])
    assert "生成回复" not in static and "查看草稿" not in static

    options = html_report.DashboardOptions(
        draft_action="/drafts/generate",
        drafts_url="/drafts",
        csrf_token="csrf-1",
    )
    web = html_report.build_dashboard(
        conn, snapshot, days=5, accounts=["163"], options=options
    )
    # 已有草稿的邮件明细行：查看草稿链接
    assert f'href="/drafts#draft-{first}"' in web and "查看草稿</a>" in web
    assert f'id="draft-{first}"' not in web
    # 无草稿的邮件明细行与商机卡片：生成回复表单（带 CSRF 与编号）
    assert 'action="/drafts/generate"' in web and "生成回复</button>" in web
    assert '<th>操作</th>' in web and 'class="mail-action"' in web
    form_pattern = re.compile(
        r'<form class="draft-gen" method="post" action="/drafts/generate">'
        r'<input type="hidden" name="csrf" value="csrf-1">'
        rf'<input type="hidden" name="email_id" value="{second}">'
    )
    assert form_pattern.search(web)
    assert "sk-test-llm" not in web


def test_opportunities_page_shows_generate_or_view_draft(conn, tmp_path):
    from mailwatch import opportunities_page

    first = _seed(conn, 1, subject="面试邀约一")
    second = _seed(conn, 2, subject="面试邀约二")
    _save_opp(conn, first, summary="第一条商机")
    _save_opp(conn, second, summary="第二条商机")
    views = store.list_opportunity_views(conn, accounts=["163"])
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    draft = EmailDraft(
        email_id=first, status="ok", subject="Re: 面试邀约一", body="确认参加。",
        updated_at=now, generated_at=now,
    )

    def render(drafts):
        return opportunities_page.render_opportunities_page(
            email="me@163.com",
            csrf="csrf-opp",
            topbar_html="",
            flash_html="",
            views=views,
            stage_counts={"new": 2, "following": 0, "closed": 0, "ignored": 0},
            failed_count=0,
            today="2026-12-20",
            drafts=drafts,
        )

    empty = render({})
    assert empty.count("生成回复</button>") == 2 and "查看回复草稿" not in empty
    assert f'name="csrf" value="csrf-opp"' in empty

    mixed = render({first: draft})
    assert f'href="/drafts#draft-{first}"' in mixed and "查看回复草稿 →" in mixed
    assert mixed.count("生成回复</button>") == 1
    assert f'name="email_id" value="{second}"' in mixed


def test_drafts_page_renders_escaped_editable_cards_and_empty_state():
    now = datetime(2026, 12, 15, 12, 30, tzinfo=timezone.utc)
    mail = Mail(
        account="163",
        uid=9,
        message_id="<draft@example.com>",
        sender="hr@example.com",
        sender_domain="example.com",
        subject="面试 <script>alert(1)</script>",
        received_at=now,
        body_snippet="原邮件正文 <b>摘录</b> 以及需要确认的事项" + "长" * 500,
    )
    draft = EmailDraft(
        email_id=12,
        status="ok",
        subject="Re: 面试 <script>alert(1)</script>",
        body="张老师：\n\n<b>确认参加</b> & \"谢谢\"\n<script>alert(2)</script>",
        key_points=("<script>要点</script>", "确认参加"),
        cautions=("请填写 <真实姓名>",),
        tone="friendly",
        intent="确认参加 <b>面试</b>",
        model="qwen4-max",
        updated_at=now,
        generated_at=now,
    )
    page = drafts_page.render_drafts_page(
        email="me@163.com",
        csrf="csrf-draft",
        topbar_html="<nav>topbar</nav>",
        flash_html="<div>flash</div>",
        views=[DraftView(draft=draft, mail=mail)],
    )
    assert "回复草稿" in page and "邮件生成智能体" in page
    assert "不会自动发送任何邮件" in page
    assert "共 1 份草稿" in page
    assert "<nav>topbar</nav>" in page and "<div>flash</div>" in page
    # 所有动态文本转义
    assert "<script>alert(1)</script>" not in page
    assert "<script>alert(2)</script>" not in page
    assert "Re: 面试 &lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "&lt;b&gt;确认参加&lt;/b&gt; &amp; &quot;谢谢&quot;" in page
    assert "&lt;script&gt;要点&lt;/script&gt;" in page
    assert "请填写 &lt;真实姓名&gt;" in page
    assert "确认参加 &lt;b&gt;面试&lt;/b&gt;" in page
    # 表单与操作入口
    assert 'id="draft-form-12"' in page and 'action="/drafts/update"' in page
    assert 'form="draft-form-12"' in page and "保存修改" in page
    assert 'data-draft-copy="subject"' in page and 'data-draft-copy="body"' in page
    assert 'href="/drafts/eml?email_id=12"' in page and "下载 .eml" in page
    assert 'action="/drafts/delete"' in page and "data-confirm=" in page and "删除草稿" in page
    assert 'action="/drafts/generate"' in page and "data-busy=" in page and "重新生成" in page
    for key, name in DRAFT_TONES.items():
        assert f'<option value="{key}"' in page and name in page
    assert '<option value="friendly" selected>' in page
    assert "查看原邮件正文摘录" in page and "原邮件正文 &lt;b&gt;摘录&lt;/b&gt;" in page
    assert "查看当天日报" in page and 'href="/#2026-12-15"' in page
    assert "sk-test-llm" not in page and "csrf-draft" in page

    empty = drafts_page.render_drafts_page(
        email="me@163.com",
        csrf="csrf-empty",
        topbar_html="",
        flash_html="",
        views=[],
    )
    assert "暂无回复草稿" in empty and "mailwatch draft --email-id" in empty
    assert "共 0 份草稿" in empty


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_draft_command_parses_and_runs(conn, tmp_path, monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(
        [
            "draft",
            "--force",
            "--email-id",
            "7",
            "--date",
            "2026-12-15",
            "--account",
            "163",
            "--tone",
            "concise",
            "--intent",
            "确认参加面试",
        ]
    )
    assert args.command == "draft" and args.force is True and args.tone == "concise"
    assert args.email_id == 7 and args.date == "2026-12-15" and args.account == ["163"]
    assert args.intent == "确认参加面试"
    defaults = parser.parse_args(["draft"])
    assert defaults.tone == "formal" and defaults.intent == "" and defaults.force is False
    with pytest.raises(SystemExit):
        parser.parse_args(["draft", "--tone", "bogus"])

    imp = _seed(conn, 1, label="important", subject="面试邀约")
    llm, seen = _make_llm()
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: llm))
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())

    assert cli._run_draft(tmp_path, snapshot, parser.parse_args(["draft"])) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "邮件草稿完成" in out and "候选 1 封" in out and "新生成 1 封" in out
    assert "不会自动发送" in out
    saved = store.get_drafts(conn, [imp])[imp]
    assert saved.status == "ok" and saved.subject.startswith("Re: ")

    assert cli._run_draft(tmp_path, snapshot, parser.parse_args(["draft"])) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "新生成 0 封" in out and "跳过 1 封" in out and len(seen) == 1

    bad_date = SimpleNamespace(
        date="2026/12/15", email_id=None, account=None, force=False, tone="formal", intent=""
    )
    assert cli._run_draft(tmp_path, snapshot, bad_date) == cli.EXIT_CONFIG
    bad_id = SimpleNamespace(
        date=None, email_id=0, account=None, force=False, tone="formal", intent=""
    )
    assert cli._run_draft(tmp_path, snapshot, bad_id) == cli.EXIT_CONFIG
    long_intent = SimpleNamespace(
        date=None, email_id=None, account=None, force=False, tone="formal", intent="字" * 201
    )
    assert cli._run_draft(tmp_path, snapshot, long_intent) == cli.EXIT_CONFIG
    capsys.readouterr()

    # 未配置 Key：明确原因并返回配置错误
    no_key = _snapshot(tmp_path, llm_key="")
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: None))
    _seed(conn, 2, subject="无 Key 邮件")
    assert cli._run_draft(tmp_path, no_key, parser.parse_args(["draft"])) == cli.EXIT_CONFIG
    out = capsys.readouterr().out
    assert "未配置 LLM API Key" in out

    # main 分发：仅验证参数解析与调用入口
    captured: dict = {}

    def fake_run(root, snapshot_obj, parsed_args):
        captured["args"] = vars(parsed_args)
        return 0

    monkeypatch.setattr(cli, "_run_draft", fake_run)
    assert cli.main(["draft", "--tone", "friendly", "--intent", "确认", "--email-id", "3"]) == 0
    assert captured["args"]["tone"] == "friendly" and captured["args"]["intent"] == "确认"
    assert captured["args"]["email_id"] == 3 and captured["args"]["force"] is False
