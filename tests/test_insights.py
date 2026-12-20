"""智能解读测试：存储读写、批量服务、同步自动触发、CLI 与 HTML/Markdown 展示。"""

from __future__ import annotations

import io
import json
import re
import urllib.error
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from mailwatch import cli, html_report, report, store
from mailwatch.agents import service as agents_service
from mailwatch.agents.llm import AgentLLM
from mailwatch.config import ConfigSnapshot
from mailwatch.models import (
    Account,
    FetchResult,
    InsightFact,
    Mail,
    MailInsight,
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


def _snapshot(
    tmp_path,
    *,
    agents=None,
    llm_key: str = "sk-test-llm",
    max_attempts: int = 2,
    retry_times: int = 0,
) -> ConfigSnapshot:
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
        rule_version="insightstest",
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
    needs_review: bool = False,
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
        confidence=0.4 if needs_review else 0.95,
        source="rule",
        reason=f"测试-{label}",
        needs_review=needs_review,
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


def _payload_for(subject: str) -> dict:
    return {
        "summary": f"摘要：{subject}",
        "key_points": [f"要点A：{subject}", "要点B"],
        "actions": ["确认并处理"],
        "deadlines": ["本周五前"],
        "facts": [{"label": "应聘岗位", "value": "全栈开发工程师"}],
        "urgency": "high",
        "suggested_action": "尽快处理",
    }


def _followup_payload() -> dict:
    return {"is_opportunity": False, "reason": "推广或通知类邮件，不含商机", "risk_level": "low", "risk_notes": []}


def _is_followup_prompt(payload: dict) -> bool:
    system = payload["messages"][0]["content"]
    return "商机" in system


def _is_risk_prompt(payload: dict) -> bool:
    return "风险评估助手" in payload["messages"][0]["content"]


def _subject_from_payload(payload: dict) -> str:
    content = payload["messages"][-1]["content"]
    match = re.search(r"【标题】(.*)", content)
    return match.group(1).strip() if match else ""


def _make_llm(answer_fn=None, *, retry_times: int = 0, tokens: int = 30, followup_fn=None):
    seen: list[dict] = []

    def transport(url, payload, api_key, timeout):
        seen.append(payload)
        subject = _subject_from_payload(payload)
        if _is_followup_prompt(payload):
            obj = followup_fn(subject, payload) if followup_fn is not None else _followup_payload()
        elif _is_risk_prompt(payload):
            obj = {
                "level": "low",
                "categories": [],
                "summary": f"未见明显风险：{subject}",
                "evidences": [],
                "advice": [],
            }
        else:
            obj = answer_fn(subject, payload) if answer_fn is not None else _payload_for(subject)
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
# 存储
# ---------------------------------------------------------------------------


def test_store_insights_roundtrip_targets_and_corruption(conn):
    imp = _seed(conn, 1, label="important", subject="面试邀约")
    notice = _seed(conn, 2, label="notice", subject="系统通知")
    promo = _seed(conn, 3, label="promo", subject="促销")
    _seed(conn, 4, label="spam", subject="垃圾")

    targets = store.list_insight_targets(conn)
    assert [t.email_id for t in targets] == [imp, notice]
    assert [t.label for t in targets] == ["important", "notice"]
    assert [t.mail.email_id for t in targets] == [imp, notice]
    # 过滤条件
    assert [t.email_id for t in store.list_insight_targets(conn, accounts=["163"])] == [imp, notice]
    assert store.list_insight_targets(conn, accounts=["other"]) == []
    assert [t.email_id for t in store.list_insight_targets(conn, date=DATE)] == [imp, notice]
    assert store.list_insight_targets(conn, date="2026-12-16") == []
    assert store.list_insight_targets(conn, email_ids=[promo]) == []
    assert [t.email_id for t in store.list_insight_targets(conn, email_ids=[notice])] == [notice]
    assert store.list_insight_targets(conn, email_ids=[]) == []

    generated = datetime(2026, 12, 16, 1, 2, 3, tzinfo=timezone.utc)
    store.save_insight(
        conn,
        MailInsight(
            email_id=imp,
            status="ok",
            summary="面试邀约摘要",
            key_points=("要点1", "要点2"),
            actions=("确认参加",),
            deadlines=("周五前",),
            facts=(InsightFact("岗位", "全栈工程师"),),
            urgency="high",
            suggested_action="尽快回复",
            model="qwen4-max",
            input_hash="hash-1",
            generated_at=generated,
            updated_at=generated,
        ),
    )
    loaded = store.get_insights(conn, [imp, notice, 9999])
    assert set(loaded) == {imp}
    assert loaded[imp].status == "ok"
    assert loaded[imp].summary == "面试邀约摘要"
    assert loaded[imp].key_points == ("要点1", "要点2")
    assert loaded[imp].facts == (InsightFact("岗位", "全栈工程师"),)
    assert loaded[imp].generated_at == generated
    assert store.get_insights(conn, []) == {}

    # 覆盖为失败记录
    store.save_insight(
        conn,
        MailInsight(email_id=imp, status="failed", error="模型超时", model="qwen4-max", input_hash="hash-1"),
    )
    failed = store.get_insights(conn, [imp])[imp]
    assert failed.status == "failed" and failed.error == "模型超时" and failed.summary == ""

    # payload 损坏时降级为 failed，不抛异常
    conn.execute("UPDATE mail_insights SET payload='{bad', error='' WHERE email_id=?", (imp,))
    conn.commit()
    corrupt = store.get_insights(conn, [imp])[imp]
    assert corrupt.status == "failed" and "数据损坏" in corrupt.error


# ---------------------------------------------------------------------------
# 批量解析服务
# ---------------------------------------------------------------------------


def test_service_generates_only_eligible_and_is_idempotent(tmp_path, conn):
    imp = _seed(conn, 1, label="important", subject="面试邀约")
    notice = _seed(conn, 2, label="notice", subject="账单通知")
    promo = _seed(conn, 3, label="promo", subject="促销活动")
    _seed(conn, 4, label="spam", subject="垃圾广告")
    pending = _seed(conn, 5, label="notice", subject="待确认通知", needs_review=True)

    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    llm, seen = _make_llm(retry_times=0)
    result = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=llm)

    assert result.total == 3 and result.generated == 3
    assert result.failed == 0 and result.skipped == 0 and result.error == ""
    assert result.llm_calls == 3 and result.llm_tokens == 90
    assert result.model == "qwen4-max" and result.duration_ms >= 0
    assert [_subject_from_payload(p) for p in seen] == ["面试邀约", "账单通知", "待确认通知"]

    insights = store.get_insights(conn, [imp, notice, promo, pending])
    assert set(insights) == {imp, notice, pending}
    first = insights[imp]
    assert first.status == "ok" and first.summary == "摘要：面试邀约"
    assert first.key_points == ("要点A：面试邀约", "要点B")
    assert first.actions == ("确认并处理",) and first.deadlines == ("本周五前",)
    assert first.facts == (InsightFact("应聘岗位", "全栈开发工程师"),)
    assert first.urgency == "high" and first.suggested_action == "尽快处理"
    assert first.model == "qwen4-max" and len(first.input_hash) == 64
    assert first.generated_at is not None and first.updated_at is not None
    old_hash = first.input_hash

    # 幂等：再次运行全部跳过，不再调用模型（llm_calls 按本次运行计）
    again = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=llm)
    assert again.total == 3 and again.generated == 0 and again.failed == 0
    assert again.skipped == 3 and again.llm_calls == 0 and len(seen) == 3

    # 正文变化 → 只重新生成这一封
    conn.execute("UPDATE emails SET body_snippet=? WHERE id=?", ("正文已更新", imp))
    conn.commit()
    changed = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=llm)
    assert changed.generated == 1 and changed.skipped == 2 and changed.llm_calls == 1
    new_hash = store.get_insights(conn, [imp])[imp].input_hash
    assert new_hash != old_hash

    # force 全部重跑
    forced = agents_service.run_parsing_for_accounts(tmp_path, snapshot, force=True, llm=llm)
    assert forced.generated == 3 and forced.skipped == 0 and forced.llm_calls == 3

    # email_ids / date 过滤
    single = agents_service.run_parsing_for_accounts(
        tmp_path, snapshot, email_ids=[imp], force=True, llm=llm
    )
    assert single.total == 1 and single.generated == 1 and single.llm_calls == 1
    none = agents_service.run_parsing_for_accounts(
        tmp_path, snapshot, date="2026-12-16", llm=llm
    )
    assert none.total == 0 and none.generated == 0 and none.llm_calls == 0


def test_service_invalid_output_retries_and_records_failure(tmp_path, conn):
    bad = _seed(conn, 1, label="important", subject="坏输出")
    good = _seed(conn, 2, label="important", subject="好邮件")
    snapshot = _snapshot(tmp_path, agents=_agents_cfg(max_attempts=2, retry_times=0))

    def answer(subject, _payload):
        return {"summary": ""} if subject == "坏输出" else _payload_for(subject)

    llm, seen = _make_llm(answer, retry_times=0)
    result = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=llm)

    assert result.total == 2 and result.generated == 1 and result.failed == 1
    assert result.skipped == 0 and len(result.errors) == 1
    assert result.errors[0].startswith(f"#{bad} ") and "输出校验未通过" in result.errors[0]
    # 坏输出重试 2 次 + 好邮件 1 次；第二次请求带上了上次校验失败反馈
    assert result.llm_calls == 3 and len(seen) == 3
    assert "【标题】坏输出" in seen[1]["messages"][-1]["content"]
    assert "上一次输出未通过校验" in seen[1]["messages"][-1]["content"]

    insights = store.get_insights(conn, [bad, good])
    assert insights[bad].status == "failed"
    assert "输出校验未通过" in insights[bad].error and insights[bad].generated_at is None
    assert insights[good].status == "ok" and insights[good].summary == "摘要：好邮件"

    # 非 force：失败记录也不会每次同步都重试，避免浪费额度
    retry = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=llm)
    assert retry.generated == 0 and retry.failed == 0 and retry.skipped == 2
    assert retry.llm_calls == 0 and len(seen) == 3

    # force：失败与成功都重跑（坏输出重试 2 次 + 好邮件 1 次）
    forced = agents_service.run_parsing_for_accounts(tmp_path, snapshot, force=True, llm=llm)
    assert forced.generated == 1 and forced.failed == 1 and forced.llm_calls == 3
    assert len(seen) == 6


def test_service_fatal_error_aborts_batch_and_recovers(tmp_path, conn):
    ids = [_seed(conn, i, label="important", subject=f"邮件{i}") for i in (1, 2, 3)]
    snapshot = _snapshot(tmp_path, agents=_agents_cfg(max_attempts=3, retry_times=2))
    error = urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions",
        403,
        "Forbidden",
        {},
        io.BytesIO(b'{"error": "AllocationQuota.FreeTierOnly"}'),
    )
    failing_llm, seen = _make_llm(lambda _s, _p: error, retry_times=2)
    result = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=failing_llm)

    assert result.total == 3 and result.generated == 0 and result.failed == 1
    assert result.skipped == 2 and result.fatal is True
    assert "HTTP 403" in result.error and len(result.errors) == 1
    # 致命错误不重试、立即中止后续邮件，且不写失败记录
    assert result.llm_calls == 1 and len(seen) == 1
    assert conn.execute("SELECT COUNT(*) FROM mail_insights").fetchone()[0] == 0

    # 修复额度后重跑：此前未处理的邮件全部补上
    good_llm, _ = _make_llm(retry_times=0)
    recovered = agents_service.run_parsing_for_accounts(tmp_path, snapshot, llm=good_llm)
    assert recovered.generated == 3 and recovered.failed == 0 and recovered.fatal is False
    assert set(store.get_insights(conn, ids)) == set(ids)


def test_service_without_api_key_returns_clean_error(tmp_path, conn):
    _seed(conn, 1, label="important", subject="账单")
    snapshot = _snapshot(tmp_path, agents=_agents_cfg(), llm_key="")
    result = agents_service.run_parsing_for_accounts(tmp_path, snapshot)
    assert result.total == 1 and result.generated == 0 and result.skipped == 1
    assert "未配置 LLM API Key" in result.error
    assert conn.execute("SELECT COUNT(*) FROM mail_insights").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 同步自动触发 + 渲染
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
                    sender="bank@example-bank.com" if index == 1 else "promo@shop.example",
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

    calls: list[str] = []

    def fake_create_classifier(snapshot):
        calls.append("classifier")
        return SimpleNamespace(calls=1, tokens=10)

    monkeypatch.setattr(cli.fetcher, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "judge", fake_judge)
    monkeypatch.setattr(cli, "create_classifier", fake_create_classifier)
    if llm is not None:
        monkeypatch.setattr(
            AgentLLM, "from_snapshot", classmethod(lambda cls, snapshot, **kw: llm)
        )
    return calls


def test_sync_accounts_auto_generates_insights_and_renders(tmp_path, monkeypatch):
    llm, seen = _make_llm(retry_times=0)
    _patch_sync(
        monkeypatch,
        labels={"账户账单提醒": "important", "限时促销": "promo"},
        llm=llm,
    )
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    outcome = cli.sync_accounts(tmp_path, snapshot, DATE)

    assert outcome.exit_code == 0 and outcome.fetched == 2 and outcome.inserted == 2
    assert outcome.insights_generated == 1 and outcome.insights_failed == 0
    assert outcome.insights_skipped == 0 and outcome.insight_error == ""
    # 同步同时触发商机识别（全部邮件各一次），两封均判为非商机；随后自动评估风险
    assert outcome.opportunities_found == 0 and outcome.opportunities_failed == 0
    assert outcome.opportunity_error == ""
    assert outcome.risks_assessed == 2 and outcome.risks_high == 0
    assert outcome.risks_failed == 0 and outcome.risk_error == ""
    assert llm.calls == 5
    assert [_subject_from_payload(p) for p in seen] == [
        "账户账单提醒",
        "账户账单提醒",
        "限时促销",
        "账户账单提醒",
        "限时促销",
    ]

    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        rows = conn.execute(
            "SELECT e.subject, i.status, i.payload FROM emails e "
            "JOIN mail_insights i ON i.email_id = e.id"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["subject"] == "账户账单提醒" and rows[0]["status"] == "ok"
        assert "摘要：账户账单提醒" in rows[0]["payload"]
        opp_rows = conn.execute(
            "SELECT is_opportunity, status FROM opportunities ORDER BY email_id"
        ).fetchall()
        assert [(r["is_opportunity"], r["status"]) for r in opp_rows] == [(0, "ok"), (0, "ok")]
    finally:
        conn.close()

    rendered = report.render(DATE, root=tmp_path, snapshot=snapshot)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")
    dashboard = (tmp_path / "reports" / "dashboard.html").read_text(encoding="utf-8")
    md = (tmp_path / "reports" / f"{DATE}.md").read_text(encoding="utf-8")

    assert rendered.html_path.endswith(f"{DATE}.html")
    for page in (html, dashboard):
        assert "智能解析" in page
        assert "摘要：账户账单提醒" in page
        assert "需要我做的事" in page and "确认并处理" in page
        assert 'class="ins-form"' not in page  # 静态文件不渲染操作按钮
        assert "尚未生成智能解读" not in page
    assert 'class="insight u-high"' in html
    assert "### 重要邮件智能解读" in md and "#### 智能解读：账户账单提醒" in md
    assert "- 摘要：摘要：账户账单提醒" in md
    # 推广邮件不生成解读，也不进入日报重点段落
    assert "#### 智能解读：限时促销" not in md
    assert "限时促销" not in md


def test_sync_accounts_with_agents_disabled_skips_automation(tmp_path, monkeypatch):
    def forbid(*_args, **_kwargs):
        raise AssertionError("agents 未启用时不应调用模型")

    _patch_sync(monkeypatch, labels={"账户账单提醒": "important"}, llm=None)
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(forbid))
    snapshot = _snapshot(tmp_path, agents=None)  # 无 agents 段 → 默认关闭
    outcome = cli.sync_accounts(tmp_path, snapshot, DATE)

    assert outcome.exit_code == 0 and outcome.inserted == 1
    assert outcome.insights_generated == 0 and outcome.insight_error == ""
    conn = store.connect(tmp_path / "data" / "mailwatch.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM mail_insights").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 看板 / 日报渲染
# ---------------------------------------------------------------------------


def test_html_and_markdown_render_insight_cards_and_escape(tmp_path, conn):
    imp = _seed(conn, 1, label="important", subject="账单提醒 <b>")
    failed_id = _seed(conn, 2, label="important", subject="失败邮件")
    notice = _seed(conn, 3, label="notice", subject="系统通知")
    _seed(conn, 4, label="promo", subject="促销广告")
    now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    store.save_insight(
        conn,
        MailInsight(
            email_id=imp,
            status="ok",
            summary='请确认 <img src=x onerror=alert(1)> 账单',
            key_points=("要点一", "要点 <b>"),
            actions=("确认账单",),
            deadlines=("2026-12-20 前",),
            facts=(InsightFact("金额", "¥399"),),
            urgency="high",
            suggested_action="尽快处理",
            model="qwen4-max",
            input_hash="h1",
            generated_at=now,
            updated_at=now,
        ),
    )
    store.save_insight(
        conn,
        MailInsight(
            email_id=failed_id,
            status="failed",
            error="模型超时 <x>",
            model="qwen4-max",
            input_hash="h2",
            updated_at=now,
        ),
    )
    store.save_insight(
        conn,
        MailInsight(
            email_id=notice,
            status="ok",
            summary="通知摘要",
            key_points=("通知要点",),
            urgency="low",
            model="qwen4-max",
            input_hash="h3",
            generated_at=now,
            updated_at=now,
        ),
    )

    snapshot = _snapshot(tmp_path, agents=_agents_cfg())
    rendered = report.render(DATE, root=tmp_path, snapshot=snapshot, conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")
    md = rendered.markdown

    # HTML：结构化卡片、转义、失败提示、计数
    assert 'class="insight u-high"' in html and 'class="insight u-low"' in html
    assert "智能解析" in html and "紧急程度：高" in html and "紧急程度：中" not in html
    assert "请确认 &lt;img src=x onerror=alert(1)&gt; 账单" in html
    assert "<img src=x" not in html
    assert "要点 &lt;b&gt;" in html
    for text in ("确认账单", "2026-12-20 前", "金额", "¥399", "尽快处理", "qwen4-max"):
        assert text in html
    assert "生成失败：模型超时 &lt;x&gt;" in html
    assert "其中 1 封已生成智能解读" in html
    assert "通知摘要" in html and "通知要点" in html
    promo_at = html.index("促销广告")
    promo_row = html[html.rindex("<tr", 0, promo_at) : html.index("</tr>", promo_at)]
    assert "智能解析" not in promo_row and "insight" not in promo_row  # 推广邮件没有解读卡片

    # Markdown：重要/通知各有解读段落；失败邮件不输出空解读
    assert "### 重要邮件智能解读" in md and "### 通知类邮件智能解读" in md
    assert "#### 智能解读：账单提醒 <b>" in md
    assert "#### 智能解读：失败邮件" not in md
    for line in (
        "- 摘要：请确认 <img src=x onerror=alert(1)> 账单",
        "- 紧急程度：高",
        "- 关键要点：",
        "  - 要点一",
        "- 需要我做的事：",
        "  - 确认账单",
        "- 关键时间：",
        "  - 2026-12-20 前",
        "- 关键数据：",
        "  - 金额：¥399",
        "- 建议：尽快处理",
    ):
        assert line in md
    assert "#### 智能解读：系统通知" in md and "- 摘要：通知摘要" in md

    # 静态看板同样带解读卡片
    dashboard = (tmp_path / "reports" / "dashboard.html").read_text(encoding="utf-8")
    assert "智能解析" in dashboard and "通知摘要" in dashboard


def test_dashboard_web_options_add_generate_controls(tmp_path, conn):
    with_insight = _seed(conn, 1, label="important", subject="已有解读")
    missing = _seed(conn, 2, label="important", subject="缺少解读")
    now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    store.save_insight(
        conn,
        MailInsight(
            email_id=with_insight,
            status="ok",
            summary="已有摘要",
            key_points=("要点",),
            model="qwen4-max",
            input_hash="h",
            generated_at=now,
            updated_at=now,
        ),
    )
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())

    static = html_report.build_dashboard(conn, snapshot)
    assert "已有摘要" in static
    assert 'class="ins-form"' not in static and "尚未生成智能解读" not in static

    options = html_report.DashboardOptions(
        insight_action="/insights", csrf_token="csrf-123", review_action="/review"
    )
    web = html_report.build_dashboard(conn, snapshot, options=options)
    assert 'action="/insights"' in web
    assert 'name="csrf" value="csrf-123"' in web
    assert f'name="email_id" value="{with_insight}"' in web and "重新生成" in web
    assert f'name="email_id" value="{missing}"' in web and "生成智能解读" in web
    assert "尚未生成智能解读" in web
    # 提示条中不含任何凭证
    assert "sk-test-llm" not in web


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_insights_command_parses_and_runs(tmp_path, conn, monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(
        ["insights", "--force", "--email-id", "7", "--date", "2026-12-15", "--account", "163"]
    )
    assert args.command == "insights" and args.force is True
    assert args.email_id == 7 and args.date == "2026-12-15" and args.account == ["163"]

    imp = _seed(conn, 1, label="important", subject="账单提醒")
    llm, _ = _make_llm(retry_times=0)
    monkeypatch.setattr(AgentLLM, "from_snapshot", classmethod(lambda cls, snap, **kw: llm))
    snapshot = _snapshot(tmp_path, agents=_agents_cfg())

    args = parser.parse_args(["insights"])
    assert cli._run_insights(tmp_path, snapshot, args) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "智能解读完成" in out and "候选 1 封" in out and "新生成 1 封" in out
    assert store.get_insights(conn, [imp])[imp].status == "ok"

    assert cli._run_insights(tmp_path, snapshot, parser.parse_args(["insights"])) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "新生成 0 封" in out and "跳过 1 封" in out

    bad_date = SimpleNamespace(date="2026/12/15", email_id=None, account=None, force=False)
    assert cli._run_insights(tmp_path, snapshot, bad_date) == cli.EXIT_CONFIG
    bad_id = SimpleNamespace(date=None, email_id=0, account=None, force=False)
    assert cli._run_insights(tmp_path, snapshot, bad_id) == cli.EXIT_CONFIG
    capsys.readouterr()

    # main 分发：仅验证参数解析与调用入口（不触碰真实数据库）
    captured: dict = {}

    def fake_run(root, snapshot_obj, parsed_args):
        captured["args"] = vars(parsed_args)
        return 0

    monkeypatch.setattr(cli, "_run_insights", fake_run)
    assert cli.main(["insights", "--force", "--email-id", "3"]) == 0
    assert captured["args"]["force"] is True and captured["args"]["email_id"] == 3
    assert captured["args"]["date"] is None
