"""智能体批处理服务：数据库 + LangGraph 编排 + 落库。

调用方：
- 邮件解析：CLI `mailwatch insights`、同步流水线（agents.enabled 时自动触发）、
  看板「生成/重新生成智能解读」按钮；
- 客户跟进（商机识别）：CLI `mailwatch followup`、同步流水线自动触发、
  商机页「重新识别失败邮件」按钮；
- 邮件生成（回复草稿）：CLI `mailwatch draft`、看板邮件行/商机卡片与草稿页的
  「生成回复」按钮（按需触发，不同步自动生成）；只生成草稿，不发送邮件；
- 风险评估：CLI `mailwatch risk`、同步流水线自动触发、风险页「重新评估」与
  「重新评估失败邮件」按钮（只提示风险，不改邮件分类、不发送邮件）。
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import store
from ..config import ConfigSnapshot
from ..models import (
    DRAFT_TONES,
    OPPORTUNITY_CATEGORIES,
    DraftTarget,
    EmailDraft,
    InsightFact,
    InsightTarget,
    Mail,
    MailInsight,
    Opportunity,
    OpportunityTarget,
    OpportunityTimelineItem,
    RiskAssessment,
    RiskTarget,
)
from .customer_followup import CustomerFollowupAgent
from .email_generation import EmailGenerationAgent
from .llm import AgentLLM
from .orchestrator import build_orchestrator
from .parsing import ELIGIBLE_LABELS, ParsingAgent
from .risk_assessment import RiskAssessmentAgent

_LOG = logging.getLogger("mailwatch.agents.service")


@dataclass(frozen=True)
class InsightBatchResult:
    total: int = 0
    generated: int = 0
    failed: int = 0
    skipped: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    duration_ms: int = 0
    error: str = ""
    errors: tuple[str, ...] = ()
    fatal: bool = False
    model: str = ""


def content_hash(mail: Mail) -> str:
    """输入内容指纹：标题/发件人/正文摘要变化时重新生成；不含凭证。"""
    basis = "\x1f".join((mail.subject or "", mail.sender or "", mail.body_snippet or ""))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _target_task(target: InsightTarget | OpportunityTarget | DraftTarget) -> dict[str, Any]:
    mail = target.mail
    return {
        "email_id": target.email_id,
        "label": target.label,
        "account": mail.account,
        "sender": mail.sender,
        "subject": mail.subject,
        "received_at": mail.received_at.isoformat() if mail.received_at else "",
        "body": mail.body_snippet,
    }


def _insight_from_result(
    *,
    email_id: int,
    payload: dict[str, Any],
    model: str,
    input_hash: str,
    now: datetime,
) -> MailInsight:
    facts = tuple(
        InsightFact(label=str(item.get("label") or "信息"), value=str(item["value"]))
        for item in payload.get("facts", [])
        if isinstance(item, dict) and item.get("value")
    )
    return MailInsight(
        email_id=email_id,
        status="ok",
        summary=str(payload.get("summary") or ""),
        key_points=tuple(str(x) for x in payload.get("key_points") or ()),
        actions=tuple(str(x) for x in payload.get("actions") or ()),
        deadlines=tuple(str(x) for x in payload.get("deadlines") or ()),
        facts=facts,
        urgency=str(payload.get("urgency") or "medium"),
        suggested_action=str(payload.get("suggested_action") or ""),
        model=model,
        input_hash=input_hash,
        generated_at=now,
        updated_at=now,
    )


def run_parsing_for_accounts(
    root: str | Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    force: bool = False,
    trigger: str = "cli",
    llm: AgentLLM | None = None,
) -> InsightBatchResult:
    """为重要/通知类邮件批量生成智能解读。

    - 默认只处理尚未生成过（或正文变化）的邮件；force=True 时全部重新生成；
    - 模型鉴权/额度等致命错误立即停止，未处理邮件保持原状，便于修复后重试；
    - 单封解析失败会记录失败原因（status=failed）并继续处理下一封。
    """
    started = time.perf_counter()
    base = Path(root).resolve()
    agents_cfg = snapshot.config.get("agents") or {}
    conn = store.connect(base / snapshot.config["database"]["path"])
    try:
        targets = store.list_insight_targets(
            conn, accounts=accounts, email_ids=email_ids, date=date
        )
        total = len(targets)
        if not targets:
            return InsightBatchResult(total=0)

        existing = store.get_insights(conn, [t.email_id for t in targets])
        plan: list[tuple[InsightTarget, str]] = []
        for target in targets:
            digest = content_hash(target.mail)
            current = existing.get(target.email_id)
            if current is not None and not force:
                if current.status == "ok" and current.input_hash != digest:
                    pass  # 邮件内容已变化：重新生成
                else:
                    continue
            plan.append((target, digest))
        if not plan:
            return InsightBatchResult(total=total, skipped=total)

        client = llm or AgentLLM.from_snapshot(snapshot)
        if client is None:
            return InsightBatchResult(
                total=total,
                skipped=total,
                error="未配置 LLM API Key（LLM_API_KEY），无法生成智能解读",
            )

        max_attempts = int(agents_cfg.get("max_attempts", 2))
        parsing = ParsingAgent(client, max_attempts=max_attempts)
        orchestrator = build_orchestrator({"parsing": parsing.parse_task})
        base_calls = client.calls
        base_tokens = client.tokens

        generated = 0
        failed = 0
        errors: list[str] = []
        fatal_error = ""
        fatal = False
        for index, (target, digest) in enumerate(plan):
            now = datetime.now(timezone.utc)
            try:
                final = orchestrator.invoke(
                    {"agent": "parsing", "task": _target_task(target)}
                )
                result = dict(final.get("result") or {})
            except Exception as exc:  # noqa: BLE001 - 编排异常按致命处理，避免重复空转
                fatal = True
                fatal_error = f"智能解读编排异常：{type(exc).__name__}: {exc}"
                _LOG.error("%s", fatal_error)
                break

            status = str(result.get("status") or "failed")
            error = str(result.get("error") or "")
            if status == "ok" and isinstance(result.get("insight"), dict):
                insight = _insight_from_result(
                    email_id=target.email_id,
                    payload=result["insight"],
                    model=client.model,
                    input_hash=digest,
                    now=now,
                )
                store.save_insight(conn, insight)
                generated += 1
                continue

            if status == "skipped":
                continue

            failed += 1
            errors.append(f"#{target.email_id} {error or '解析失败'}")
            if result.get("fatal"):
                fatal = True
                fatal_error = error or "模型调用失败"
                _LOG.warning("智能解读因模型错误中止：%s", fatal_error)
                break
            store.save_insight(
                conn,
                MailInsight(
                    email_id=target.email_id,
                    status="failed",
                    model=client.model,
                    error=error or "解析失败",
                    input_hash=digest,
                    updated_at=now,
                ),
            )

        remaining = total - generated - failed
        duration_ms = int((time.perf_counter() - started) * 1000)
        run_calls = client.calls - base_calls
        run_tokens = client.tokens - base_tokens
        result_obj = InsightBatchResult(
            total=total,
            generated=generated,
            failed=failed,
            skipped=max(0, remaining),
            llm_calls=run_calls,
            llm_tokens=run_tokens,
            duration_ms=duration_ms,
            error=fatal_error or (errors[0] if errors and failed and generated == 0 and len(plan) == 1 else ""),
            errors=tuple(errors),
            fatal=fatal,
            model=client.model,
        )
        _LOG.info(
            "智能解读批处理完成",
            extra={
                "fields": {
                    "trigger": trigger,
                    "total": result_obj.total,
                    "generated": generated,
                    "failed": failed,
                    "skipped": result_obj.skipped,
                    "llm_calls": run_calls,
                    "llm_tokens": run_tokens,
                    "duration_ms": duration_ms,
                    "fatal": fatal,
                }
            },
        )
        return result_obj
    finally:
        conn.close()


def run_parsing_for_email(
    root: str | Path,
    snapshot: ConfigSnapshot,
    email_id: int,
    *,
    force: bool = True,
    trigger: str = "web",
    llm: AgentLLM | None = None,
) -> InsightBatchResult:
    """为单封邮件生成（默认强制重新生成）智能解读。"""
    return run_parsing_for_accounts(
        root,
        snapshot,
        email_ids=[int(email_id)],
        force=force,
        trigger=trigger,
        llm=llm,
    )


#: 便于调用方判断（测试/文档）；与解析子图保持同一口径。
ELIGIBLE = ELIGIBLE_LABELS


# ---------------------------------------------------------------------------
# 客户跟进（商机识别）批处理
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FollowupBatchResult:
    """一次商机识别批处理的结果统计。"""

    total: int = 0
    analyzed: int = 0
    opportunities: int = 0
    failed: int = 0
    skipped: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    duration_ms: int = 0
    error: str = ""
    errors: tuple[str, ...] = ()
    fatal: bool = False
    model: str = ""


def _opportunity_from_result(
    *,
    email_id: int,
    payload: dict[str, Any],
    model: str,
    input_hash: str,
    now: datetime,
) -> Opportunity:
    timeline = tuple(
        OpportunityTimelineItem(when=str(item.get("when") or ""), what=str(item.get("what") or ""))
        for item in payload.get("timeline", [])
        if isinstance(item, dict) and (item.get("when") or item.get("what"))
    )
    return Opportunity(
        email_id=email_id,
        status="ok",
        is_opportunity=bool(payload.get("is_opportunity")),
        reason=str(payload.get("reason") or ""),
        category=str(payload.get("category") or ""),
        opportunity_type=str(payload.get("opportunity_type") or ""),
        counterparty=str(payload.get("counterparty") or ""),
        contact_name=str(payload.get("contact_name") or ""),
        contact_info=str(payload.get("contact_info") or ""),
        summary=str(payload.get("summary") or ""),
        key_points=tuple(str(x) for x in payload.get("key_points") or ()),
        timeline=timeline,
        amount=str(payload.get("amount") or ""),
        priority=str(payload.get("priority") or "medium"),
        risk_level=str(payload.get("risk_level") or "low"),
        risk_notes=tuple(str(x) for x in payload.get("risk_notes") or ()),
        next_action=str(payload.get("next_action") or ""),
        follow_up_date=str(payload.get("follow_up_date") or ""),
        stage="new",
        model=model,
        input_hash=input_hash,
        generated_at=now,
        updated_at=now,
    )


def run_followup_for_accounts(
    root: str | Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    force: bool = False,
    trigger: str = "cli",
    llm: AgentLLM | None = None,
) -> FollowupBatchResult:
    """为全部已同步邮件批量识别商机并生成跟进计划。

    - 默认只处理尚未识别过（或内容变化）的邮件；识别为非商机也会留痕，避免重复调用；
    - force=True 时全部重新识别（重新识别为新商机时保留已有跟进状态与备注）；
    - 模型鉴权/额度等致命错误立即停止，未处理邮件保持原状，便于修复后重试；
    - 单封失败记录失败原因（status=failed）并继续处理下一封。
    """
    started = time.perf_counter()
    base = Path(root).resolve()
    agents_cfg = snapshot.config.get("agents") or {}
    conn = store.connect(base / snapshot.config["database"]["path"])
    try:
        targets = store.list_opportunity_targets(
            conn, accounts=accounts, email_ids=email_ids, date=date
        )
        total = len(targets)
        if not targets:
            return FollowupBatchResult(total=0)

        existing = store.get_opportunities(conn, [t.email_id for t in targets])
        plan: list[tuple[OpportunityTarget, str]] = []
        for target in targets:
            digest = content_hash(target.mail)
            current = existing.get(target.email_id)
            if current is not None and not force:
                if current.status == "ok" and current.input_hash != digest:
                    pass  # 邮件内容已变化：重新识别
                else:
                    continue
            plan.append((target, digest))
        if not plan:
            return FollowupBatchResult(total=total, skipped=total)

        client = llm or AgentLLM.from_snapshot(snapshot)
        if client is None:
            return FollowupBatchResult(
                total=total,
                skipped=total,
                error="未配置 LLM API Key（LLM_API_KEY），无法识别商机",
            )

        max_attempts = int(agents_cfg.get("max_attempts", 2))
        followup = CustomerFollowupAgent(client, max_attempts=max_attempts)
        orchestrator = build_orchestrator({"customer_followup": followup.analyze_task})
        base_calls = client.calls
        base_tokens = client.tokens

        analyzed = 0
        found = 0
        failed = 0
        errors: list[str] = []
        fatal_error = ""
        fatal = False
        for target, digest in plan:
            now = datetime.now(timezone.utc)
            try:
                final = orchestrator.invoke(
                    {"agent": "customer_followup", "task": _target_task(target)}
                )
                result = dict(final.get("result") or {})
            except Exception as exc:  # noqa: BLE001 - 编排异常按致命处理，避免重复空转
                fatal = True
                fatal_error = f"商机识别编排异常：{type(exc).__name__}: {exc}"
                _LOG.error("%s", fatal_error)
                break

            status = str(result.get("status") or "failed")
            error = str(result.get("error") or "")
            if status == "ok" and isinstance(result.get("opportunity"), dict):
                payload = result["opportunity"]
                store.save_opportunity(
                    conn,
                    _opportunity_from_result(
                        email_id=target.email_id,
                        payload=payload,
                        model=client.model,
                        input_hash=digest,
                        now=now,
                    ),
                )
                analyzed += 1
                if payload.get("is_opportunity"):
                    found += 1
                continue

            if status == "skipped":
                continue

            failed += 1
            errors.append(f"#{target.email_id} {error or '商机识别失败'}")
            if result.get("fatal"):
                fatal = True
                fatal_error = error or "模型调用失败"
                _LOG.warning("商机识别因模型错误中止：%s", fatal_error)
                break
            store.save_opportunity(
                conn,
                Opportunity(
                    email_id=target.email_id,
                    status="failed",
                    model=client.model,
                    error=error or "商机识别失败",
                    input_hash=digest,
                    updated_at=now,
                ),
            )

        remaining = total - analyzed - failed
        duration_ms = int((time.perf_counter() - started) * 1000)
        run_calls = client.calls - base_calls
        run_tokens = client.tokens - base_tokens
        result_obj = FollowupBatchResult(
            total=total,
            analyzed=analyzed,
            opportunities=found,
            failed=failed,
            skipped=max(0, remaining),
            llm_calls=run_calls,
            llm_tokens=run_tokens,
            duration_ms=duration_ms,
            error=fatal_error
            or (errors[0] if errors and failed and analyzed == 0 and len(plan) == 1 else ""),
            errors=tuple(errors),
            fatal=fatal,
            model=client.model,
        )
        _LOG.info(
            "商机识别批处理完成",
            extra={
                "fields": {
                    "trigger": trigger,
                    "total": result_obj.total,
                    "analyzed": analyzed,
                    "opportunities": found,
                    "failed": failed,
                    "skipped": result_obj.skipped,
                    "llm_calls": run_calls,
                    "llm_tokens": run_tokens,
                    "duration_ms": duration_ms,
                    "fatal": fatal,
                }
            },
        )
        return result_obj
    finally:
        conn.close()


def run_followup_for_email(
    root: str | Path,
    snapshot: ConfigSnapshot,
    email_id: int,
    *,
    force: bool = True,
    trigger: str = "web",
    llm: AgentLLM | None = None,
) -> FollowupBatchResult:
    """为单封邮件识别（默认强制重新识别）商机。"""
    return run_followup_for_accounts(
        root,
        snapshot,
        email_ids=[int(email_id)],
        force=force,
        trigger=trigger,
        llm=llm,
    )


# ---------------------------------------------------------------------------
# 邮件生成（回复草稿）批处理
# ---------------------------------------------------------------------------

#: 写信意图最大长度（与提示词限制一致）
MAX_INTENT_CHARS = 200


@dataclass(frozen=True)
class DraftBatchResult:
    """一次回复草稿批处理的结果统计。"""

    total: int = 0
    generated: int = 0
    failed: int = 0
    skipped: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    duration_ms: int = 0
    error: str = ""
    errors: tuple[str, ...] = ()
    fatal: bool = False
    model: str = ""


def clean_intent(intent: str | None) -> str:
    """规整写信意图：压缩空白并截断到最大长度。"""
    return " ".join(str(intent or "").split())[:MAX_INTENT_CHARS]


def draft_input_hash(mail: Mail, tone: str = "formal", intent: str = "") -> str:
    """草稿输入指纹：来信内容 + 语气 + 写信意图；任一变化即重新生成。"""
    basis = "\x1f".join((content_hash(mail), tone or "formal", clean_intent(intent)))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _draft_context(opp: Opportunity | None) -> str:
    """把该邮件的活跃商机信息作为可选背景，帮助回复紧扣跟进下一步。"""
    if opp is None or opp.status != "ok" or not opp.is_opportunity:
        return ""
    cat = OPPORTUNITY_CATEGORIES.get(opp.category, "")
    kind = opp.opportunity_type or "商机"
    parts = [f"该邮件被识别为{cat}{kind}；摘要：{opp.summary or opp.reason}"]
    if opp.next_action:
        parts.append(f"建议下一步：{opp.next_action}")
    if opp.follow_up_date:
        parts.append(f"建议跟进日期：{opp.follow_up_date}")
    return "；".join(parts)[:400]


def _draft_from_result(
    *,
    email_id: int,
    payload: dict[str, Any],
    tone: str,
    intent: str,
    model: str,
    input_hash: str,
    now: datetime,
) -> EmailDraft:
    return EmailDraft(
        email_id=email_id,
        status="ok",
        subject=str(payload.get("subject") or ""),
        body=str(payload.get("body") or ""),
        key_points=tuple(str(x) for x in payload.get("key_points") or ()),
        cautions=tuple(str(x) for x in payload.get("cautions") or ()),
        tone=tone,
        intent=intent,
        model=model,
        input_hash=input_hash,
        generated_at=now,
        updated_at=now,
    )


def run_draft_for_accounts(
    root: str | Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    tone: str = "formal",
    intent: str = "",
    force: bool = False,
    trigger: str = "cli",
    llm: AgentLLM | None = None,
) -> DraftBatchResult:
    """为已同步邮件批量起草回复草稿（只生成草稿，不发送）。

    - 默认只处理尚未生成过（或来信内容/语气/意图变化）的邮件；force=True 全部重新生成；
    - 重新生成会覆盖该邮件已有草稿（含用户编辑过的主题与正文）；
    - 模型鉴权/额度等致命错误立即停止，未处理邮件保持原状；
    - 单封失败记录失败原因（status=failed）并继续处理下一封。
    """
    started = time.perf_counter()
    base = Path(root).resolve()
    agents_cfg = snapshot.config.get("agents") or {}
    safe_tone = tone if tone in DRAFT_TONES else "formal"
    safe_intent = clean_intent(intent)
    conn = store.connect(base / snapshot.config["database"]["path"])
    try:
        targets = store.list_draft_targets(
            conn, accounts=accounts, email_ids=email_ids, date=date
        )
        total = len(targets)
        if not targets:
            return DraftBatchResult(total=0)

        existing = store.get_drafts(conn, [t.email_id for t in targets])
        plan: list[tuple[DraftTarget, str]] = []
        for target in targets:
            digest = draft_input_hash(target.mail, safe_tone, safe_intent)
            current = existing.get(target.email_id)
            if current is not None and not force:
                if current.status == "ok" and current.input_hash != digest:
                    pass  # 来信内容/语气/意图已变化：重新生成
                else:
                    continue
            plan.append((target, digest))
        if not plan:
            return DraftBatchResult(total=total, skipped=total)

        client = llm or AgentLLM.from_snapshot(snapshot)
        if client is None:
            return DraftBatchResult(
                total=total,
                skipped=total,
                error="未配置 LLM API Key（LLM_API_KEY），无法生成邮件草稿",
            )

        opportunities = store.get_opportunities(conn, [t.email_id for t, _ in plan])
        max_attempts = int(agents_cfg.get("max_attempts", 2))
        agent = EmailGenerationAgent(client, max_attempts=max_attempts)
        orchestrator = build_orchestrator({"email_generation": agent.draft_task})
        base_calls = client.calls
        base_tokens = client.tokens

        generated = 0
        failed = 0
        errors: list[str] = []
        fatal_error = ""
        fatal = False
        for target, digest in plan:
            now = datetime.now(timezone.utc)
            task = _target_task(target)
            task.update(
                {
                    "tone": safe_tone,
                    "intent": safe_intent,
                    "context": _draft_context(opportunities.get(target.email_id)),
                }
            )
            try:
                final = orchestrator.invoke({"agent": "email_generation", "task": task})
                result = dict(final.get("result") or {})
            except Exception as exc:  # noqa: BLE001 - 编排异常按致命处理，避免重复空转
                fatal = True
                fatal_error = f"邮件草稿编排异常：{type(exc).__name__}: {exc}"
                _LOG.error("%s", fatal_error)
                break

            status = str(result.get("status") or "failed")
            error = str(result.get("error") or "")
            if status == "ok" and isinstance(result.get("draft"), dict):
                store.save_draft(
                    conn,
                    _draft_from_result(
                        email_id=target.email_id,
                        payload=result["draft"],
                        tone=safe_tone,
                        intent=safe_intent,
                        model=client.model,
                        input_hash=digest,
                        now=now,
                    ),
                )
                generated += 1
                continue

            if status == "skipped":
                continue

            failed += 1
            errors.append(f"#{target.email_id} {error or '草稿生成失败'}")
            if result.get("fatal"):
                fatal = True
                fatal_error = error or "模型调用失败"
                _LOG.warning("邮件草稿因模型错误中止：%s", fatal_error)
                break
            store.save_draft(
                conn,
                EmailDraft(
                    email_id=target.email_id,
                    status="failed",
                    tone=safe_tone,
                    intent=safe_intent,
                    model=client.model,
                    error=error or "草稿生成失败",
                    input_hash=digest,
                    updated_at=now,
                ),
            )

        remaining = total - generated - failed
        duration_ms = int((time.perf_counter() - started) * 1000)
        run_calls = client.calls - base_calls
        run_tokens = client.tokens - base_tokens
        result_obj = DraftBatchResult(
            total=total,
            generated=generated,
            failed=failed,
            skipped=max(0, remaining),
            llm_calls=run_calls,
            llm_tokens=run_tokens,
            duration_ms=duration_ms,
            error=fatal_error
            or (errors[0] if errors and failed and generated == 0 and len(plan) == 1 else ""),
            errors=tuple(errors),
            fatal=fatal,
            model=client.model,
        )
        _LOG.info(
            "邮件草稿批处理完成",
            extra={
                "fields": {
                    "trigger": trigger,
                    "total": result_obj.total,
                    "generated": generated,
                    "failed": failed,
                    "skipped": result_obj.skipped,
                    "tone": safe_tone,
                    "llm_calls": run_calls,
                    "llm_tokens": run_tokens,
                    "duration_ms": duration_ms,
                    "fatal": fatal,
                }
            },
        )
        return result_obj
    finally:
        conn.close()


def run_draft_for_email(
    root: str | Path,
    snapshot: ConfigSnapshot,
    email_id: int,
    *,
    tone: str = "formal",
    intent: str = "",
    force: bool = True,
    trigger: str = "web",
    llm: AgentLLM | None = None,
) -> DraftBatchResult:
    """为单封邮件生成（默认强制重新生成）回复草稿。"""
    return run_draft_for_accounts(
        root,
        snapshot,
        email_ids=[int(email_id)],
        tone=tone,
        intent=intent,
        force=force,
        trigger=trigger,
        llm=llm,
    )


# ---------------------------------------------------------------------------
# 风险评估批处理
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskBatchResult:
    """一次风险评估批处理的结果统计。"""

    total: int = 0
    assessed: int = 0
    high_risk: int = 0
    medium_risk: int = 0
    low_risk: int = 0
    failed: int = 0
    skipped: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    duration_ms: int = 0
    error: str = ""
    errors: tuple[str, ...] = ()
    fatal: bool = False
    model: str = ""


def risk_input_hash(mail: Mail, label: str = "") -> str:
    """风险输入指纹：内容 + 分类 + 附件/认证特征；任一变化即重新评估。"""
    basis = "\x1f".join(
        (
            content_hash(mail),
            label or "",
            "|".join(mail.attachments or ()),
            mail.auth_result or "",
            "1" if mail.encrypted_archive else "0",
            "1" if mail.has_attachment else "0",
        )
    )
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _risk_task(target: RiskTarget) -> dict[str, Any]:
    task = _target_task(target)
    mail = target.mail
    task.update(
        {
            "attachments": tuple(mail.attachments or ()),
            "auth_result": mail.auth_result,
            "encrypted_archive": bool(mail.encrypted_archive),
            "has_attachment": bool(mail.has_attachment),
        }
    )
    return task


def _risk_from_result(
    *,
    email_id: int,
    payload: dict[str, Any],
    model: str,
    input_hash: str,
    now: datetime,
) -> RiskAssessment:
    return RiskAssessment(
        email_id=email_id,
        status="ok",
        level=str(payload.get("level") or "low"),
        categories=tuple(str(x) for x in payload.get("categories") or ()),
        summary=str(payload.get("summary") or ""),
        evidences=tuple(str(x) for x in payload.get("evidences") or ()),
        advice=tuple(str(x) for x in payload.get("advice") or ()),
        model=model,
        input_hash=input_hash,
        generated_at=now,
        updated_at=now,
    )


def run_risk_for_accounts(
    root: str | Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    force: bool = False,
    trigger: str = "cli",
    llm: AgentLLM | None = None,
) -> RiskBatchResult:
    """为全部已同步邮件批量评估风险并给出处置建议（只提示，不改分类）。

    - 默认只处理尚未评估过（或内容/特征变化）的邮件；force=True 时全部重新评估；
    - 模型鉴权/额度等致命错误立即停止，未处理邮件保持原状，便于修复后重试；
    - 单封失败记录失败原因（status=failed）并继续处理下一封。
    """
    started = time.perf_counter()
    base = Path(root).resolve()
    agents_cfg = snapshot.config.get("agents") or {}
    conn = store.connect(base / snapshot.config["database"]["path"])
    try:
        targets = store.list_risk_targets(
            conn, accounts=accounts, email_ids=email_ids, date=date
        )
        total = len(targets)
        if not targets:
            return RiskBatchResult(total=0)

        existing = store.get_risks(conn, [t.email_id for t in targets])
        plan: list[tuple[RiskTarget, str]] = []
        for target in targets:
            digest = risk_input_hash(target.mail, target.label)
            current = existing.get(target.email_id)
            if current is not None and not force:
                if current.status == "ok" and current.input_hash != digest:
                    pass  # 邮件内容/特征已变化：重新评估
                else:
                    continue
            plan.append((target, digest))
        if not plan:
            return RiskBatchResult(total=total, skipped=total)

        client = llm or AgentLLM.from_snapshot(snapshot)
        if client is None:
            return RiskBatchResult(
                total=total,
                skipped=total,
                error="未配置 LLM API Key（LLM_API_KEY），无法评估邮件风险",
            )

        max_attempts = int(agents_cfg.get("max_attempts", 2))
        risk_agent = RiskAssessmentAgent(client, max_attempts=max_attempts)
        orchestrator = build_orchestrator({"risk_assessment": risk_agent.assess_task})
        base_calls = client.calls
        base_tokens = client.tokens

        assessed = 0
        high = 0
        medium = 0
        low = 0
        failed = 0
        errors: list[str] = []
        fatal_error = ""
        fatal = False
        for target, digest in plan:
            now = datetime.now(timezone.utc)
            try:
                final = orchestrator.invoke(
                    {"agent": "risk_assessment", "task": _risk_task(target)}
                )
                result = dict(final.get("result") or {})
            except Exception as exc:  # noqa: BLE001 - 编排异常按致命处理，避免重复空转
                fatal = True
                fatal_error = f"风险评估编排异常：{type(exc).__name__}: {exc}"
                _LOG.error("%s", fatal_error)
                break

            status = str(result.get("status") or "failed")
            error = str(result.get("error") or "")
            if status == "ok" and isinstance(result.get("risk"), dict):
                payload = result["risk"]
                store.save_risk(
                    conn,
                    _risk_from_result(
                        email_id=target.email_id,
                        payload=payload,
                        model=client.model,
                        input_hash=digest,
                        now=now,
                    ),
                )
                assessed += 1
                level = str(payload.get("level") or "low")
                if level == "high":
                    high += 1
                elif level == "medium":
                    medium += 1
                else:
                    low += 1
                continue

            if status == "skipped":
                continue

            failed += 1
            errors.append(f"#{target.email_id} {error or '风险评估失败'}")
            if result.get("fatal"):
                fatal = True
                fatal_error = error or "模型调用失败"
                _LOG.warning("风险评估因模型错误中止：%s", fatal_error)
                break
            store.save_risk(
                conn,
                RiskAssessment(
                    email_id=target.email_id,
                    status="failed",
                    model=client.model,
                    error=error or "风险评估失败",
                    input_hash=digest,
                    updated_at=now,
                ),
            )

        remaining = total - assessed - failed
        duration_ms = int((time.perf_counter() - started) * 1000)
        run_calls = client.calls - base_calls
        run_tokens = client.tokens - base_tokens
        result_obj = RiskBatchResult(
            total=total,
            assessed=assessed,
            high_risk=high,
            medium_risk=medium,
            low_risk=low,
            failed=failed,
            skipped=max(0, remaining),
            llm_calls=run_calls,
            llm_tokens=run_tokens,
            duration_ms=duration_ms,
            error=fatal_error
            or (errors[0] if errors and failed and assessed == 0 and len(plan) == 1 else ""),
            errors=tuple(errors),
            fatal=fatal,
            model=client.model,
        )
        _LOG.info(
            "风险评估批处理完成",
            extra={
                "fields": {
                    "trigger": trigger,
                    "total": result_obj.total,
                    "assessed": assessed,
                    "high_risk": high,
                    "medium_risk": medium,
                    "low_risk": low,
                    "failed": failed,
                    "skipped": result_obj.skipped,
                    "llm_calls": run_calls,
                    "llm_tokens": run_tokens,
                    "duration_ms": duration_ms,
                    "fatal": fatal,
                }
            },
        )
        return result_obj
    finally:
        conn.close()


def run_risk_for_email(
    root: str | Path,
    snapshot: ConfigSnapshot,
    email_id: int,
    *,
    force: bool = True,
    trigger: str = "web",
    llm: AgentLLM | None = None,
) -> RiskBatchResult:
    """为单封邮件评估（默认强制重新评估）风险。"""
    return run_risk_for_accounts(
        root,
        snapshot,
        email_ids=[int(email_id)],
        force=force,
        trigger=trigger,
        llm=llm,
    )
