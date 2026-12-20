"""风险评估智能体测试：输出校验、提示词与脱敏、LangGraph 重试、编排、
存储与视图、批处理服务、看板/商机/风险页渲染与 CLI。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from mailwatch import cli, html_report, opportunities_page, risks_page, store
from mailwatch.agents import AGENT_SPEC_BY_KEY, service as agents_service
from mailwatch.agents.llm import AgentLLM, AgentLLMError
from mailwatch.agents.orchestrator import run_agent
from mailwatch.agents.risk_assessment import (
    RiskAssessmentAgent,
    RiskFormatError,
    build_messages,
    normalize_payload,
)
from mailwatch.config import ConfigSnapshot
from mailwatch.models import (
    RISK_CATEGORIES,
    RISK_LABELS,
    Account,
    Mail,
    Opportunity,
    RiskAssessment,
    RiskView,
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
    "label": "spam",
    "account": "163",
    "sender": "security@bank-secure.example",
    "subject": "账户异常，请立即验证",
    "received_at": "2026-10-27T10:00:00+08:00",
    "body": "您的账户存在异常，请点击链接输入密码和验证码 530615。",
    "attachments": ("login.php.zip",),
    "auth_result": "spf=fail; dkim=none; dmarc=fail",
    "encrypted_archive": True,
    "has_attachment": True,
}


def _risk_payload(**overrides) -> dict:
    data = {
        "level": "low",
        "categories": [],
        "summary": "常规邮件，未见明显可疑要求。",
        "evidences": [],
        "advice": [],
    }
    data.update(overrides)
    return data


def _high_payload(**overrides) -> dict:
    data = {
        "level": "high",
        "categories": ["phishing"],
        "summary": "冒充银行索要密码与验证码",
        "evidences": ["发件域名 bank-secure.example 非官方", "邮件头认证失败"],
        "advice": ["不要点击邮件中的链接", "不要提供验证码或密码"],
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
    match = re.search(r"【标题】(.*)", content)
    return match.group(1).strip() if match else ""


def _make_llm(answer_fn=None, *, retry_times: int = 0):
    seen: list[dict] = []

    def transport(url, payload, api_key, timeout):
        seen.append(payload)
        subject = _subject_from_payload(payload)
        obj = answer_fn(subject, payload) if answer_fn is not None else _risk_payload()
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
        rule_version="risktest",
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
    attachments: tuple[str, ...] = (),
    auth_result: str = "",
    encrypted_archive: bool = False,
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
        attachments=attachments,
        auth_result=auth_result,
        encrypted_archive=encrypted_archive,
        has_attachment=bool(attachments),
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
        summary="全栈开发工程师面试邀约",
        next_action="回复邮件确认参加",
        follow_up_date="2026-12-18",
        priority="high",
        risk_level="low",
    )
    data.update(kwargs)
    store.save_opportunity(conn, Opportunity(**data))


def _save_risk(
    conn,
    email_id: int,
    *,
    level: str = "low",
    status: str = "ok",
    categories: tuple[str, ...] = (),
    summary: str = "结论摘要",
    evidences: tuple[str, ...] = (),
    advice: tuple[str, ...] = (),
    error: str = "",
    updated_at: datetime | None = None,
) -> None:
    now = updated_at or datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    store.save_risk(
        conn,
        RiskAssessment(
            email_id=email_id,
            status=status,
            level=level,
            categories=categories,
            summary=summary,
            evidences=evidences,
            advice=advice,
            model="qwen4-max",
            error=error,
            input_hash="h",
            generated_at=now if status == "ok" else None,
            updated_at=now,
        ),
    )


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "data" / "mailwatch.db")
    yield c
    c.close()


# ---------------------------------------------------------------------------
# 输出校验与提示词
# ---------------------------------------------------------------------------


def test_normalize_payload_full_and_variants():
    result = normalize_payload(_high_payload())
    assert result["level"] == "high"
    assert result["categories"] == ["phishing"]
    assert result["summary"] == "冒充银行索要密码与验证码"
    assert result["evidences"] == ["发件域名 bank-secure.example 非官方", "邮件头认证失败"]
    assert result["advice"] == ["不要点击邮件中的链接", "不要提供验证码或密码"]

    # 单元素数组、中文等级别名、字符串类型与中文类型别名、去重
    variant = normalize_payload(
        [
            {
                "level": " 高 ",
                "categories": "钓鱼",
                "summary": "  冒充  客服  ",
                "evidences": ["认证失败", "认证失败", "缩短链接"],
                "advice": ["不要转账"],
            }
        ]
    )
    assert variant["level"] == "high"
    assert variant["categories"] == ["phishing"]
    assert variant["summary"] == "冒充 客服"
    assert variant["evidences"] == ["认证失败", "缩短链接"]

    aliases = normalize_payload(
        {
            "level": "无风险",
            "categories": ["诈骗", "账号", "商务", "隐私", "其他"],
            "summary": "常规邮件",
            "evidences": None,
            "advice": None,
        }
    )
    assert aliases["level"] == "low"
    assert aliases["categories"] == ["scam", "account", "business"]
    assert aliases["evidences"] == [] and aliases["advice"] == []

    # 缺省 level 默认 low；low 允许 categories/evidences/advice 为空或缺失
    minimal = normalize_payload({"summary": "简单说明"})
    assert minimal == {
        "level": "low",
        "categories": [],
        "summary": "简单说明",
        "evidences": [],
        "advice": [],
    }

    # 类别最多保留 3 个；证据最多 5 条、建议最多 4 条
    capped = normalize_payload(
        _high_payload(
            categories=["phishing", "scam", "account", "business"],
            evidences=[f"依据{i}" for i in range(8)],
            advice=[f"建议{i}" for i in range(6)],
        )
    )
    assert len(capped["categories"]) == 3
    assert len(capped["evidences"]) == 5 and len(capped["advice"]) == 4


@pytest.mark.parametrize(
    ("payload", "keyword"),
    [
        ("不是对象", "JSON 对象"),
        ([], "JSON 对象"),
        ({"level": "bogus", "summary": "x"}, "level 取值非法"),
        ({"level": 123, "summary": "x"}, "level 应为字符串"),
        ({"summary": ""}, "summary 不能为空"),
        ({"summary": "   "}, "summary 不能为空"),
        ({"summary": 123}, "summary 应为字符串"),
        ({"summary": "x", "categories": {"a": 1}}, "categories 应为字符串数组"),
        ({"summary": "x", "categories": ["unknown"]}, "categories 含未知类型"),
        ({"summary": "x", "categories": [True]}, "categories 的元素应为字符串"),
        ({"summary": "x", "evidences": "依据"}, "evidences 应为字符串数组"),
        ({"summary": "x", "evidences": [{"a": 1}]}, "evidences 的元素应为字符串"),
        ({"summary": "x", "advice": [False]}, "advice 的元素应为字符串"),
        ({"level": "high", "summary": "x"}, "categories 不能为空"),
        (
            {"level": "high", "categories": ["phishing"], "summary": "x"},
            "evidences 不能为空",
        ),
        (
            {
                "level": "medium",
                "categories": ["scam"],
                "summary": "x",
                "evidences": ["依据"],
            },
            "advice 不能为空",
        ),
    ],
)
def test_normalize_payload_rejects_invalid(payload, keyword):
    with pytest.raises(RiskFormatError, match=keyword):
        normalize_payload(payload)


def test_normalize_payload_truncates_long_fields():
    result = normalize_payload(
        _high_payload(
            summary="结论" * 100,
            evidences=["依据" * 100 for _ in range(5)],
            advice=["建议" * 100],
        )
    )
    assert len(result["summary"]) <= 120 and result["summary"].endswith("…")
    assert all(len(item) <= 100 and item.endswith("…") for item in result["evidences"])
    assert len(result["advice"][0]) <= 100 and result["advice"][0].endswith("…")


def test_build_messages_masks_sensitive_and_includes_mail_features():
    messages = build_messages({**TASK, "body": "请致电 13812345678 并输入验证码 530615。"})
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "只输出一个 JSON 对象" in system
    assert "不修改邮件分类" in system
    assert "钓鱼" in system and "high" in system and "medium" in system and "low" in system
    assert "【邮件分类】垃圾" in user
    assert "【发件人】security@bank-secure.example" in user
    assert "【标题】账户异常，请立即验证" in user
    assert "【邮件头认证】spf=fail; dkim=none; dmarc=fail" in user
    assert "【附件】login.php.zip" in user
    assert "【加密压缩包】是" in user
    assert "13812345678" not in user and "138****5678" in user
    assert "【正文摘录】" in user and "530615" in user

    # 缺失特征回退默认值
    bare = build_messages(
        {
            "email_id": 1,
            "label": "",
            "sender": "",
            "subject": "",
            "received_at": "",
            "body": "",
            "has_attachment": True,
        }
    )[1]["content"]
    assert "【邮件分类】未定性" in bare
    assert "【发件人】未知" in bare and "【接收时间】未知" in bare
    assert "【标题】（无主题）" in bare
    assert "【邮件头认证】未知" in bare
    assert "【附件】有附件（未列出文件名）" in bare
    assert "【加密压缩包】否" in bare
    assert "（无正文）" in bare

    # 无附件：显示“无”；反馈追加在末尾
    no_attach = build_messages(
        {**TASK, "attachments": (), "has_attachment": False}, feedback="summary 不能为空"
    )[1]["content"]
    assert "【附件】无" in no_attach
    assert "上一次输出未通过校验：summary 不能为空" in no_attach

    # 超长正文截断
    long_user = build_messages({**TASK, "body": "很长的正文" * 2000})[1]["content"]
    assert len(long_user) < 5000


# ---------------------------------------------------------------------------
# 子图：重试回环、脱敏、致命错误
# ---------------------------------------------------------------------------


def test_agent_retries_with_feedback_then_succeeds():
    llm, seen = _llm_with([{"level": "high", "summary": "x"}, _high_payload()])
    agent = RiskAssessmentAgent(llm, max_attempts=3)
    result = agent.assess_task(TASK)
    assert result["status"] == "ok" and result["attempts"] == 2
    assert result["risk"]["level"] == "high"
    assert result["risk"]["categories"] == ["phishing"]
    assert result["error"] == "" and result["fatal"] is False
    assert len(seen) == 2
    assert "未通过校验" not in seen[0]["messages"][-1]["content"]
    assert (
        "上一次输出未通过校验：输出校验未通过：level 为 high 时 categories 不能为空"
        in seen[1]["messages"][-1]["content"]
    )


def test_agent_redacts_verification_code_from_source():
    llm, _ = _llm_with(
        [
            _high_payload(
                summary="索要验证码 530615",
                evidences=["邮件要求提供验证码 530615", "发件域名可疑"],
                advice=["不要提供验证码 530615"],
            )
        ]
    )
    agent = RiskAssessmentAgent(llm, max_attempts=2)
    result = agent.assess_task(TASK)
    assert result["status"] == "ok"
    risk = result["risk"]
    assert "530615" not in json.dumps(risk, ensure_ascii=False)
    assert "见原邮件" in json.dumps(risk, ensure_ascii=False)


def test_agent_exhausts_attempts_and_handles_fatal_and_empty_mail():
    llm, seen = _llm_with([{"level": "high", "summary": "x"}])
    failed = RiskAssessmentAgent(llm, max_attempts=2).assess_task(TASK)
    assert failed["status"] == "failed" and failed["risk"] is None
    assert failed["attempts"] == 2 and len(seen) == 2
    assert "输出校验未通过" in failed["error"] and "categories" in failed["error"]

    fatal_llm, fatal_seen = _llm_with([AgentLLMError("HTTP 401 鉴权失败", fatal=True)])
    fatal = RiskAssessmentAgent(fatal_llm, max_attempts=3).assess_task(TASK)
    assert fatal["status"] == "failed" and fatal["fatal"] is True and fatal["attempts"] == 1
    assert "HTTP 401" in fatal["error"] and len(fatal_seen) == 1

    # 模型调用非致命异常：按次数重试
    flaky_llm, flaky_seen = _llm_with([RuntimeError("boom"), _risk_payload()], retry_times=0)
    flaky = RiskAssessmentAgent(flaky_llm, max_attempts=2).assess_task(TASK)
    assert flaky["status"] == "ok" and flaky["attempts"] == 2 and len(flaky_seen) == 2
    assert flaky["risk"]["level"] == "low"

    # 标题、正文、发件人与特征均为空：guard 直接失败，不调用模型
    empty_llm, empty_seen = _llm_with([_risk_payload()])
    empty = RiskAssessmentAgent(empty_llm).assess_task(
        {
            **TASK,
            "subject": "",
            "body": "",
            "sender": "",
            "auth_result": "",
            "attachments": (),
            "has_attachment": False,
            "encrypted_archive": False,
        }
    )
    assert empty["status"] == "failed" and "缺少可评估内容" in empty["error"]
    assert empty["attempts"] == 0 and len(empty_seen) == 0


# ---------------------------------------------------------------------------
# 顶层编排
# ---------------------------------------------------------------------------


def test_orchestrator_routes_risk_assessment():
    llm, _ = _make_llm()
    handlers = {"risk_assessment": RiskAssessmentAgent(llm).assess_task}
    result = run_agent("risk_assessment", TASK, handlers)
    assert result["status"] == "ok" and result["email_id"] == TASK["email_id"]
    assert result["risk"]["level"] == "low"
    assert AGENT_SPEC_BY_KEY["risk_assessment"].status == "active"
    unsupported = run_agent("email_generation", TASK, handlers)
    assert unsupported["status"] == "unsupported"
    assert "当前已启用：风险评估智能体" in unsupported["error"]
    empty = run_agent("risk_assessment", TASK, {})
    assert empty["status"] == "unsupported"
    assert "风险评估智能体尚未启用" in empty["error"]


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


def test_store_save_get_and_views_order_filter_and_corrupt(conn):
    first = _seed(conn, 1, subject="低风险邮件")
    second = _seed(conn, 2, subject="高风险较新", sender="a@evil.example")
    third = _seed(conn, 3, subject="高风险较早", sender="b@evil.example")
    fourth = _seed(conn, 4, subject="中风险邮件")
    other = _seed(conn, 5, subject="别人的邮件", account="other@126.com", sender="x@126.com")

    # 调整接收时间以检验同级别按时间从新到旧
    base = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    conn.execute("UPDATE emails SET received_at=? WHERE id=?", ((base - timedelta(hours=2)).isoformat(), second))
    conn.execute("UPDATE emails SET received_at=? WHERE id=?", ((base - timedelta(hours=5)).isoformat(), third))
    conn.commit()

    _save_risk(conn, first, level="low", summary="低风险结论")
    _save_risk(conn, second, level="high", categories=("phishing",), summary="高风险新", evidences=("依据1",), advice=("建议1",))
    _save_risk(conn, third, level="high", categories=("account",), summary="高风险旧", evidences=("依据2",), advice=("建议2",))
    _save_risk(conn, fourth, level="medium", categories=("business",), summary="中风险结论", evidences=("依据3",), advice=("建议3",))
    _save_risk(conn, other, level="high", categories=("other",), summary="别人的高风险")

    stored = store.get_risks(conn, [first, second, other])
    assert set(stored) == {first, second, other}
    assert stored[second].status == "ok" and stored[second].level == "high"
    assert stored[second].categories == ("phishing",)
    assert stored[second].evidences == ("依据1",) and stored[second].advice == ("建议1",)
    assert stored[second].model == "qwen4-max"
    assert store.get_risks(conn, []) == {}

    views = store.list_risk_views(conn, accounts=["163"])
    assert [v.risk.email_id for v in views] == [second, third, fourth, first]
    assert all(v.mail is not None and v.mail.email_id == v.risk.email_id for v in views)

    highs = store.list_risk_views(conn, accounts=["163"], level="high")
    assert [v.risk.email_id for v in highs] == [second, third]
    assert store.list_risk_views(conn, accounts=["163"], level="low")[0].risk.email_id == first
    assert store.list_risk_views(conn, level="bogus") == []
    assert store.count_high_risks(conn, accounts=["163"]) == 2
    assert store.count_high_risks(conn) == 3

    # 失败记录单独列出，且不出现在成功视图中
    _save_risk(conn, fourth, level="medium", status="failed", error="模型超时")
    assert store.list_failed_risk_ids(conn, accounts=["163"]) == [fourth]
    assert store.list_failed_risk_ids(conn, accounts=["other@126.com"]) == []
    assert [v.risk.email_id for v in store.list_risk_views(conn, accounts=["163"])] == [
        second,
        third,
        first,
    ]

    # payload 损坏：降级为失败并给出原因；非法等级归一为 low
    conn.execute("UPDATE email_risks SET payload='not-json' WHERE email_id=?", (first,))
    conn.execute("UPDATE email_risks SET level='bogus' WHERE email_id=?", (third,))
    conn.commit()
    broken = store.get_risks(conn, [first])[first]
    assert broken.status == "failed" and "风险数据损坏" in broken.error
    assert broken.categories == () and broken.evidences == ()
    degraded = store.get_risks(conn, [third])[third]
    assert degraded.level == "low" and degraded.status == "ok"
    # 非对象 JSON 同样降级
    conn.execute("UPDATE email_risks SET payload='[]' WHERE email_id=?", (second,))
    conn.commit()
    non_object = store.get_risks(conn, [second])[second]
    assert non_object.status == "failed" and "风险数据损坏" in non_object.error


def test_list_risk_targets_covers_all_labels_and_filters(conn):
    imp = _seed(conn, 1, label="important", day="2026-12-15", subject="重要邮件")
    spam = _seed(conn, 2, label="spam", day="2026-12-16", subject="垃圾邮件", attachments=("a.zip",), auth_result="spf=fail", encrypted_archive=True)
    other = _seed(conn, 3, label="promo", day="2026-12-15", account="other@126.com", sender="x@126.com", subject="别人")

    targets = store.list_risk_targets(conn, accounts=["163"])
    assert [t.email_id for t in targets] == [imp, spam]
    assert [t.label for t in targets] == ["important", "spam"]
    assert targets[1].mail.attachments == ("a.zip",)
    assert targets[1].mail.auth_result == "spf=fail" and targets[1].mail.encrypted_archive

    dated = store.list_risk_targets(conn, accounts=["163"], date="2026-12-16")
    assert [t.email_id for t in dated] == [spam]
    picked = store.list_risk_targets(conn, email_ids=[imp, other])
    assert [t.email_id for t in picked] == [imp, other]
    assert store.list_risk_targets(conn, email_ids=[]) == []
    assert store.list_risk_targets(conn, accounts=["nobody"]) == []


# ---------------------------------------------------------------------------
# 批处理服务
# ---------------------------------------------------------------------------


def test_batch_service_assesses_all_labels_skips_and_reassesses(conn, tmp_path):
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    imp = _seed(conn, 1, label="important", subject="退款通知", body="请联系 13812345678 办理退款。", sender="refund@evil.example", auth_result="spf=fail", attachments=("refund.exe",), encrypted_archive=True)
    promo = _seed(conn, 2, label="promo", subject="限时促销", body="全场五折，退订回 T。")
    _seed(conn, 3, subject="别人的邮件", account="other@126.com", sender="x@126.com")

    def answer(subject, payload):
        if "退款" in subject:
            return _high_payload()
        return _risk_payload(level="medium", categories=["scam"], summary="夸大营销", evidences=["含缩短链接"], advice=["谨慎点击"])

    llm, seen = _make_llm(answer)
    batch = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, accounts=["163"], trigger="test", llm=llm
    )
    assert (batch.total, batch.assessed, batch.failed, batch.skipped) == (2, 2, 0, 0)
    assert (batch.high_risk, batch.medium_risk, batch.low_risk) == (1, 1, 0)
    assert batch.llm_calls == 2 and batch.llm_tokens == 60 and batch.model == "qwen4-max"
    assert batch.error == "" and batch.fatal is False

    prompt = seen[0]["messages"][-1]["content"]
    assert "【邮件头认证】spf=fail" in prompt
    assert "【附件】refund.exe" in prompt and "【加密压缩包】是" in prompt
    assert "13812345678" not in prompt and "138****5678" in prompt

    risks = store.get_risks(conn, [imp, promo])
    assert risks[imp].status == "ok" and risks[imp].level == "high"
    assert risks[imp].categories == ("phishing",)
    assert risks[imp].evidences == ("发件域名 bank-secure.example 非官方", "邮件头认证失败")
    assert risks[promo].status == "ok" and risks[promo].level == "medium"
    assert store.count_high_risks(conn, accounts=["163"]) == 1
    assert [v.risk.email_id for v in store.list_risk_views(conn, accounts=["163"])] == [imp, promo]

    # 再次运行：内容与特征未变，全部跳过，不再调用模型
    again = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, accounts=["163"], trigger="test", llm=llm
    )
    assert (again.total, again.assessed, again.skipped) == (2, 0, 2)
    assert again.llm_calls == 0 and len(seen) == 2

    # 邮件内容变化：仅该封重新评估
    conn.execute("UPDATE emails SET body_snippet=? WHERE id=?", ("新的正文内容", imp))
    conn.commit()
    changed = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, accounts=["163"], trigger="test", llm=llm
    )
    assert (changed.total, changed.assessed, changed.skipped) == (2, 1, 1)
    assert changed.high_risk == 1 and len(seen) == 3

    # force 强制全部重评
    forced = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, accounts=["163"], force=True, trigger="test", llm=llm
    )
    assert forced.assessed == 2 and len(seen) == 5

    # 按邮件编号 / 日期筛选
    single = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, email_ids=[promo], force=True, trigger="test", llm=llm
    )
    assert single.total == 1 and single.assessed == 1
    dated = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, date="2026-01-01", force=True, trigger="test", llm=llm
    )
    assert dated.total == 0 and dated.assessed == 0

    # 单封入口默认强制重评
    one = agents_service.run_risk_for_email(tmp_path, snapshot, promo, llm=llm)
    assert one.total == 1 and one.assessed == 1


def test_batch_service_handles_failures_fatal_and_missing_key(conn, tmp_path):
    snapshot = _snapshot(tmp_path, agents=_agents_cfg(max_attempts=2))
    bad = _seed(conn, 1, subject="校验失败邮件")

    # 非致命失败：记录失败行与错误摘要
    llm, seen = _make_llm(lambda subject, payload: {"level": "high", "summary": "缺少字段"})
    batch = agents_service.run_risk_for_accounts(tmp_path, snapshot, llm=llm)
    assert (batch.total, batch.assessed, batch.failed) == (1, 0, 1)
    assert batch.fatal is False and "categories" in batch.error
    assert batch.errors and batch.errors[0].startswith(f"#{bad} ")
    assert len(seen) == 2
    failed = store.get_risks(conn, [bad])[bad]
    assert failed.status == "failed" and "输出校验未通过" in failed.error
    assert store.list_risk_views(conn) == []
    assert store.list_failed_risk_ids(conn) == [bad]

    # 失败记录默认跳过；force 重试成功
    llm2, _ = _make_llm()
    skipped = agents_service.run_risk_for_accounts(tmp_path, snapshot, llm=llm2)
    assert skipped.skipped == 1 and skipped.assessed == 0 and skipped.llm_calls == 0
    ok = agents_service.run_risk_for_accounts(tmp_path, snapshot, force=True, llm=llm2)
    assert ok.assessed == 1 and ok.low_risk == 1
    assert store.get_risks(conn, [bad])[bad].status == "ok"
    assert store.list_failed_risk_ids(conn) == []

    # 致命错误立即中止，剩余邮件保持原状
    second = _seed(conn, 2, subject="未处理邮件")
    fatal_llm, fatal_seen = _make_llm(
        lambda subject, payload: AgentLLMError("HTTP 403 额度不足", fatal=True)
    )
    fatal = agents_service.run_risk_for_accounts(
        tmp_path, snapshot, email_ids=[bad, second], force=True, llm=fatal_llm
    )
    assert fatal.fatal is True and fatal.failed == 1 and fatal.assessed == 0
    assert "HTTP 403" in fatal.error and len(fatal_seen) == 1
    assert store.get_risks(conn, [bad])[bad].status == "ok"  # 原成功结果保留
    assert second not in store.get_risks(conn, [second])

    # 未配置 LLM Key：不调用模型并给出明确原因
    no_key = _snapshot(tmp_path, llm_key="")
    third = _seed(conn, 3, subject="无 Key 邮件")
    missing = agents_service.run_risk_for_accounts(tmp_path, no_key, email_ids=[third])
    assert missing.total == 1 and missing.skipped == 1 and missing.assessed == 0
    assert "未配置 LLM API Key" in missing.error and "邮件风险" in missing.error
    assert third not in store.get_risks(conn, [third])


# ---------------------------------------------------------------------------
# 看板 / 商机页 / 风险页渲染
# ---------------------------------------------------------------------------


def test_dashboard_risk_badges_alert_and_opportunity_card(conn, tmp_path):
    snapshot = _snapshot(tmp_path)
    high_id = _seed(conn, 1, label="spam", subject="紧急：账户异常 <script>alert(1)</script>", sender="security@evil.example", body="请点击链接输入密码")
    medium_id = _seed(conn, 2, label="notice", subject="发票待确认", sender="billing@vendor.example", body="请核对发票金额")
    low_id = _seed(conn, 3, label="promo", subject="会员促销", body="退订回 T")
    _save_risk(conn, high_id, level="high", categories=("phishing",), summary="冒充银行索要密码 <b>x</b>", evidences=("认证失败",), advice=("不要点击链接",))
    _save_risk(conn, medium_id, level="medium", categories=("business",), summary="合同条款需核实", evidences=("发件域名非官方",), advice=("电话核实",))
    _save_risk(conn, low_id, level="low", summary="常规推广")
    _save_opp(conn, medium_id, summary="发票跟进", risk_level="medium")

    assert html_report._risk_badge(None) == ""
    assert html_report._risk_badge(RiskAssessment(email_id=low_id, status="ok", level="low", summary="x")) == ""
    assert html_report._risk_badge(RiskAssessment(email_id=high_id, status="failed", level="high", summary="x")) == ""
    static_badge = html_report._risk_badge(
        RiskAssessment(email_id=high_id, status="ok", level="high", summary="x")
    )
    assert static_badge.startswith('<span class="risk-badge r-high"') and "高风险" in static_badge
    link_badge = html_report._risk_badge(
        RiskAssessment(email_id=high_id, status="ok", level="high", summary="x"),
        html_report.DashboardOptions(risks_url="/risks"),
    )
    assert 'href="/risks#risk-' + str(high_id) + '"' in link_badge

    # 静态日报：有徽标与风险提醒，但没有跳转链接
    static = html_report.build_dashboard(conn, snapshot, days=5, accounts=["163"])
    assert 'class="risk-badge r-high"' in static
    assert 'class="risk-badge r-medium"' in static
    assert 'class="risk-badge r-low"' not in static
    assert "风险提醒" in static
    assert f"/risks#risk-{high_id}" not in static
    assert "/risks#risk-" not in static
    assert "冒充银行索要密码" in static
    assert "<script>alert(1)</script>" not in static
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in static
    assert "&lt;b&gt;x&lt;/b&gt;" in static
    # 商机卡片：中风险徽标与评估结论
    assert "opp-line risk-assess" in static and "中风险" in static
    assert "认证失败" not in static  # 风险依据只在风险页完整展示

    # Web 看板：徽标与提醒跳转风险页对应卡片
    options = html_report.DashboardOptions(
        risks_url="/risks",
        opportunities_url="/opportunities",
        draft_action="/drafts/generate",
        drafts_url="/drafts",
        csrf_token="csrf-1",
    )
    web = html_report.build_dashboard(
        conn, snapshot, days=5, accounts=["163"], options=options
    )
    assert f'href="/risks#risk-{high_id}"' in web
    assert f'href="/risks#risk-{medium_id}"' in web
    # 高风险邮件提醒列表包含主题与结论，且可点击
    alert = re.search(r'<section class="card risk-alert-card">.*?</section>', web, re.S)
    assert alert is not None
    assert f'href="/risks#risk-{high_id}"' in alert.group(0)
    assert "紧急：账户异常 &lt;script&gt;alert(1)&lt;/script&gt;：冒充银行索要密码 &lt;b&gt;x&lt;/b&gt;" in alert.group(0)
    assert "当日有 1 封高风险邮件" in alert.group(0)


def test_risk_alert_section_omitted_without_high_risks(conn, tmp_path):
    snapshot = _snapshot(tmp_path)
    only_low = _seed(conn, 1, subject="普通邮件")
    _save_risk(conn, only_low, level="low", summary="常规")
    page = html_report.build_dashboard(conn, snapshot, days=5, accounts=["163"])
    assert '<section class="card risk-alert-card">' not in page
    assert 'class="risk-badge' not in page


def test_opportunities_page_shows_risk_badge_and_note(conn):
    first = _seed(conn, 1, subject="面试邀约一")
    second = _seed(conn, 2, subject="面试邀约二")
    third = _seed(conn, 3, subject="面试邀约三")
    _save_opp(conn, first, summary="高风险商机")
    _save_opp(conn, second, summary="中风险商机")
    _save_opp(conn, third, summary="低风险商机")
    _save_risk(conn, first, level="high", categories=("scam",), summary="疑似虚假招聘 <b>收费</b>", evidences=("要求先交费",), advice=("不要缴费",))
    _save_risk(conn, second, level="medium", categories=("business",), summary="条款待核实")
    _save_risk(conn, third, level="low", summary="常规")
    views = store.list_opportunity_views(conn, accounts=["163"])
    risks = store.get_risks(conn, [first, second, third])

    page = opportunities_page.render_opportunities_page(
        email="me@163.com",
        csrf="csrf-opp",
        topbar_html="<nav>topbar</nav>",
        flash_html="",
        views=views,
        stage_counts={"new": 3, "following": 0, "closed": 0, "ignored": 0},
        failed_count=0,
        today="2026-12-20",
        drafts={},
        risks=risks,
    )
    assert "topbar" in page
    assert f'href="/risks#risk-{first}"' in page
    assert f'href="/risks#risk-{second}"' in page
    assert f'href="/risks#risk-{third}"' not in page
    assert 'class="risk-badge r-high"' in page and 'class="risk-badge r-medium"' in page
    assert 'class="opp-risk-note"><b>高风险</b>疑似虚假招聘 &lt;b&gt;收费&lt;/b&gt;' in page
    assert 'class="opp-risk-note"><b>中风险</b>条款待核实' in page
    assert "疑似虚假招聘 <b>收费</b>" not in page
    assert page.count('<div class="opp-risk-note">') == 2

    # 未传 risks 时不显示评估徽标与结论
    plain = opportunities_page.render_opportunities_page(
        email="me@163.com",
        csrf="csrf-opp",
        topbar_html="",
        flash_html="",
        views=views,
        stage_counts={"new": 3, "following": 0, "closed": 0, "ignored": 0},
        failed_count=0,
        today="2026-12-20",
    )
    assert 'class="risk-badge' not in plain and '<div class="opp-risk-note">' not in plain


def test_risks_page_renders_escaped_cards_filters_and_empty_state():
    now = datetime(2026, 12, 15, 12, 30, tzinfo=timezone.utc)
    mails = [
        Mail(
            account="163",
            uid=i,
            message_id=f"<r{i}@example.com>",
            sender=f"s{i}@evil.example",
            sender_domain="evil.example",
            subject=f"可疑邮件 <script>{i}</script>",
            received_at=now,
            body_snippet="正文",
            email_id=i,
        )
        for i in (1, 2)
    ]
    high = RiskAssessment(
        email_id=1,
        status="ok",
        level="high",
        categories=("phishing", "account"),
        summary="索要密码 <b>并</b> 点击链接",
        evidences=("认证失败 <i>x</i>", "发件域名可疑"),
        advice=("不要点击链接", "不要提供验证码"),
        model="qwen4-max",
        updated_at=now,
    )
    low = RiskAssessment(
        email_id=2,
        status="ok",
        level="low",
        summary="常规通知",
        model="qwen4-max",
        updated_at=now,
    )
    views = [RiskView(risk=high, mail=mails[0]), RiskView(risk=low, mail=mails[1])]
    page = risks_page.render_risks_page(
        email="me@163.com",
        csrf="csrf-risk",
        topbar_html="<nav>topbar</nav>",
        flash_html='<div class="flash">flash</div>',
        views=views,
        counts={"high": 1, "medium": 0, "low": 1},
        failed_count=1,
    )
    assert "<title>风险评估 · MailWatch</title>" in page
    assert "<nav>topbar</nav>" in page and "flash</div>" in page
    assert "风险提醒" not in page
    assert "高风险 1" in page and "中风险 0" in page and "低风险 1" in page
    assert "全部 <b>2</b>" in page
    assert 'href="/risks?level=high"' in page and 'href="/risks?level=low"' in page
    assert 'class="risk-filter-btn active" href="/risks">全部' in page
    assert "有 1 封邮件的风险评估失败" in page and "重新评估失败邮件" in page
    assert 'action="/risks/retry"' in page and 'data-busy="评估中…"' in page

    # 卡片：等级、类型、结论、两栏依据与建议、来源与看板链接、重新评估表单
    assert f'id="risk-1"' in page and 'class="risk-card r-high"' in page
    assert 'class="risk-tag r-high">高风险</span>' in page
    assert f'<span class="risk-cat">{RISK_CATEGORIES["phishing"]}</span>' in page
    assert f'<span class="risk-cat">{RISK_CATEGORIES["account"]}</span>' in page
    assert "索要密码 &lt;b&gt;并&lt;/b&gt; 点击链接" in page
    assert "可疑依据" in page and "&lt;i&gt;x&lt;/i&gt;" in page and "发件域名可疑" in page
    assert "处置建议" in page and "不要点击链接" in page and "不要提供验证码" in page
    assert 'href="/#2026-12-15"' in page
    assert 'action="/risks/assess"' in page and 'name="email_id" value="1"' in page
    assert 'name="csrf" value="csrf-risk"' in page
    assert f'id="risk-2"' in page and 'class="risk-card r-low"' in page
    assert "风险-box evidence" not in page or page.count("risk-box evidence") == 1
    assert "可疑邮件 <script>1</script>" not in page
    assert "&lt;script&gt;1&lt;/script&gt;" in page
    assert "sk-test" not in page and "form[data-busy]" in page
    assert "不会自动修改邮件分类" in page

    # 筛选：active 高亮与只显示筛选后的视图
    filtered = risks_page.render_risks_page(
        email="me@163.com",
        csrf="csrf-risk",
        topbar_html="",
        flash_html="",
        views=[views[0]],
        counts={"high": 1, "medium": 0, "low": 1},
        failed_count=0,
        active_level="high",
    )
    assert 'class="risk-filter-btn active" href="/risks?level=high"' in filtered
    assert 'id="risk-1"' in filtered and 'id="risk-2"' not in filtered
    assert "重新评估失败邮件" not in filtered

    # 空状态
    empty = risks_page.render_risks_page(
        email="me@163.com",
        csrf="csrf-empty",
        topbar_html="",
        flash_html="",
        views=[],
        counts={"high": 0, "medium": 0, "low": 0},
        failed_count=0,
    )
    assert "暂无风险评估结果" in empty and "mailwatch risk" in empty
    assert 'class="risk-filter-btn active" href="/risks">全部 <b>0</b></a>' in empty


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_risk_command_parses_and_runs(conn, tmp_path, monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(
        ["risk", "--force", "--email-id", "7", "--date", "2026-12-15", "--account", "163"]
    )
    assert args.command == "risk" and args.force is True
    assert args.email_id == 7 and args.date == "2026-12-15" and args.account == ["163"]
    defaults = parser.parse_args(["risk"])
    assert defaults.force is False and defaults.email_id is None and defaults.account is None

    _seed(conn, 1, subject="退款通知", sender="refund@evil.example", body="点击链接输入验证码")
    llm, seen = _make_llm(
        lambda subject, payload: _high_payload() if "退款" in subject else _risk_payload()
    )
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: llm))
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())

    assert cli._run_risk(tmp_path, snapshot, parser.parse_args(["risk"])) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "风险评估完成：扫描 1 封，已评估 1 封" in out
    assert "高风险 1、中风险 0、低风险 0" in out and "失败 0 封，跳过 0 封" in out
    assert "LLM 调用 1 次" in out
    assert store.count_high_risks(conn) == 1

    assert cli._run_risk(tmp_path, snapshot, parser.parse_args(["risk"])) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "已评估 0 封" in out and "跳过 1 封" in out and len(seen) == 1

    assert cli._run_risk(
        tmp_path, snapshot, parser.parse_args(["risk", "--force"])
    ) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "已评估 1 封" in out and len(seen) == 2

    # 参数非法
    bad_date = SimpleNamespace(date="2026/12/15", email_id=None, account=None, force=False)
    assert cli._run_risk(tmp_path, snapshot, bad_date) == cli.EXIT_CONFIG
    bad_id = SimpleNamespace(date=None, email_id=0, account=None, force=False)
    assert cli._run_risk(tmp_path, snapshot, bad_id) == cli.EXIT_CONFIG
    capsys.readouterr()

    # 未配置 Key：明确原因并返回配置错误
    no_key = _snapshot(tmp_path, agents=_agents_cfg(), llm_key="")
    _seed(conn, 2, subject="无 Key 邮件")
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: None))
    assert cli._run_risk(tmp_path, no_key, parser.parse_args(["risk", "--force"])) == cli.EXIT_CONFIG
    out = capsys.readouterr().out
    assert "未配置 LLM API Key" in out

    # main 分发：验证参数解析与调用入口
    captured: dict = {}

    def fake_run(root, snapshot_obj, parsed_args):
        captured["args"] = vars(parsed_args)
        return 0

    monkeypatch.setattr(cli, "_run_risk", fake_run)
    assert cli.main(["risk", "--force", "--email-id", "3", "--account", "163"]) == 0
    assert captured["args"]["email_id"] == 3 and captured["args"]["force"] is True
    assert captured["args"]["account"] == ["163"]


def test_recent_mail_dates_and_date_window_filters(conn):
    days = [
        "2026-11-30",
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-05",
        "2026-12-06",
    ]
    ids = {
        day: _seed(conn, index, day=day, subject=f"邮件{day}")
        for index, day in enumerate(days, start=1)
    }
    _seed(conn, 9, day="2026-12-06", subject="其他账号", account="other@126.com")
    _save_risk(conn, ids["2026-11-30"], level="high", categories=("phishing",), summary="旧高风险", evidences=("认证失败",), advice=("不要点击",))
    _save_risk(conn, ids["2026-12-03"], level="low", summary="近期低风险")
    _save_risk(conn, ids["2026-12-06"], level="medium", categories=("business",), summary="近期中风险")
    _save_risk(conn, ids["2026-12-01"], status="failed", error="旧失败")
    _save_risk(conn, ids["2026-12-05"], status="failed", error="近期失败")
    _save_opp(conn, ids["2026-11-30"], summary="旧商机")
    _save_opp(conn, ids["2026-12-06"], summary="近期商机")
    _save_opp(conn, ids["2026-12-01"], status="failed", is_opportunity=False, summary="旧失败商机")
    _save_opp(conn, ids["2026-12-05"], status="failed", is_opportunity=False, summary="近期失败商机")

    # 最近 5 个有邮件记录的日期（与看板一致），按时间升序
    window = store.recent_mail_dates(conn, 5, accounts=["163"])
    assert window == days[-5:]
    assert store.recent_mail_dates(conn, 2, accounts=["163"]) == days[-2:]
    assert store.recent_mail_dates(conn, 5, accounts=["other@126.com"]) == ["2026-12-06"]
    with pytest.raises(ValueError):
        store.recent_mail_dates(conn, 0)

    # 风险视图/失败列表按日期窗口过滤，可与等级筛选叠加
    views = store.list_risk_views(conn, accounts=["163"], dates=window)
    assert [v.risk.email_id for v in views] == [ids["2026-12-06"], ids["2026-12-03"]]
    assert store.list_risk_views(conn, accounts=["163"], dates=window, level="high") == []
    assert store.list_risk_views(conn, accounts=["163"], dates=[]) == []
    assert [v.risk.email_id for v in store.list_risk_views(conn, accounts=["163"])] == [
        ids["2026-11-30"],
        ids["2026-12-06"],
        ids["2026-12-03"],
    ]
    assert store.list_failed_risk_ids(conn, accounts=["163"], dates=window) == [ids["2026-12-05"]]
    assert store.list_failed_risk_ids(conn, accounts=["163"]) == [
        ids["2026-12-01"],
        ids["2026-12-05"],
    ]

    # 商机列表、阶段计数与失败列表按日期窗口过滤
    opps = store.list_opportunity_views(conn, accounts=["163"], dates=window)
    assert [v.opportunity.email_id for v in opps] == [ids["2026-12-06"]]
    assert store.list_opportunity_views(conn, accounts=["163"], dates=[]) == []
    all_opps = store.list_opportunity_views(conn, accounts=["163"])
    assert {v.opportunity.email_id for v in all_opps} == {
        ids["2026-11-30"],
        ids["2026-12-06"],
    }
    assert store.opportunity_stage_counts(conn, accounts=["163"], dates=window) == {
        "new": 1,
        "following": 0,
        "closed": 0,
        "ignored": 0,
    }
    assert store.opportunity_stage_counts(conn, accounts=["163"])["new"] == 2
    assert store.opportunity_stage_counts(conn, accounts=["163"], dates=[])["new"] == 0
    assert store.list_failed_opportunity_ids(conn, accounts=["163"], dates=window) == [
        ids["2026-12-05"]
    ]
    assert store.list_failed_opportunity_ids(conn, accounts=["163"]) == [
        ids["2026-12-01"],
        ids["2026-12-05"],
    ]
