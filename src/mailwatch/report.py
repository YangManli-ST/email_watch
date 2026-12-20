"""M9 报告：查询统计与明细，渲染 Markdown 日报并打印终端摘要。

不重新计算统计、不修改数据、不负责投递（M11 本期不实施）。
日报固定八段：日期与账号 → 总量与四类分布 → 重要邮件置顶（含智能解读）
→ 商机线索 → 待复核清单 → Top 发件人域名 → 通知类折叠（含智能解读）→ 运行状态。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import html_report, store
from .config import ConfigSnapshot, load, project_root
from .models import (
    ACTIVE_STAGES,
    OPPORTUNITY_CATEGORIES,
    OPPORTUNITY_STAGES,
    PRIORITY_LABELS,
    RISK_LABELS,
    UNKNOWN_LABEL,
    Mail,
    MailInsight,
    Opportunity,
    Report,
    Verdict,
)

LABEL_NAMES: dict[str, str] = {
    "important": "重要",
    "notice": "通知",
    "promo": "推广",
    "spam": "垃圾",
    UNKNOWN_LABEL: "未定性",
}


def _cell(value: object) -> str:
    """表格单元格转义：竖线与换行不能破坏 Markdown 表格。"""
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return text.replace("|", "\\|") or "—"


def _clock(value: object) -> str:
    """取 ISO 时间的 HH:MM；缺失返回 —。"""
    text = str(value or "")
    if len(text) >= 16 and text[10] in ("T", " "):
        return text[11:16]
    return "—"


def _pct(part: int, total: int) -> str:
    return f"{(part / total * 100):.0f}%" if total else "0%"


def _summary(
    date: str,
    account_names: list[str],
    total: int,
    counts: dict[str, int],
    pending: int,
    important: list[Verdict],
    path: str,
    opportunities: list[Opportunity] | None = None,
) -> str:
    lines = [f"日报 {date}（账号：{'、'.join(account_names) or '无'}）"]
    lines.append(
        f"总量 {total}：重要 {counts['important']} / 通知 {counts['notice']} / "
        f"推广 {counts['promo']} / 垃圾 {counts['spam']}；待复核 {pending}"
    )
    if important:
        lines.append("重要邮件：")
        for verdict in important[:5]:
            mail = verdict.mail
            assert mail is not None
            lines.append(f"  - [{mail.sender}] {mail.subject or '(无主题)'} — {verdict.reason}")
        if len(important) > 5:
            lines.append(f"  … 其余 {len(important) - 5} 封见日报")
    if opportunities:
        lines.append(f"商机线索 {len(opportunities)} 条（客户跟进智能体识别，详见日报第 4 节）")
    if path:
        lines.append(f"已写入：{path}")
    return "\n".join(lines)


_URGENCY_ZH = {"high": "高", "medium": "中", "low": "低"}


def _insight_block(verdict: Verdict, insight: MailInsight) -> list[str]:
    """把一封邮件的智能解读渲染为 Markdown 小节；失败/无内容返回空。"""
    mail = verdict.mail
    if mail is None or insight.status != "ok" or not insight.summary:
        return []
    lines = [f"#### 智能解读：{_cell(mail.subject or '(无主题)')}", ""]
    lines.append(f"- 摘要：{_cell(insight.summary)}")
    lines.append(f"- 紧急程度：{_URGENCY_ZH.get(insight.urgency, '中')}")
    if insight.key_points:
        lines.append("- 关键要点：")
        for point in insight.key_points:
            lines.append(f"  - {_cell(point)}")
    if insight.actions:
        lines.append("- 需要我做的事：")
        for action in insight.actions:
            lines.append(f"  - {_cell(action)}")
    if insight.deadlines:
        lines.append("- 关键时间：")
        for deadline in insight.deadlines:
            lines.append(f"  - {_cell(deadline)}")
    if insight.facts:
        lines.append("- 关键数据：")
        for fact in insight.facts:
            lines.append(f"  - {_cell(fact.label)}：{_cell(fact.value)}")
    if insight.suggested_action:
        lines.append(f"- 建议：{_cell(insight.suggested_action)}")
    lines.append("")
    return lines


def _insight_blocks(verdicts: list[Verdict], insights: dict[int, MailInsight]) -> list[str]:
    blocks: list[str] = []
    for verdict in verdicts:
        mail = verdict.mail
        if mail is None or mail.email_id <= 0:
            continue
        insight = insights.get(mail.email_id)
        if insight is not None:
            blocks.extend(_insight_block(verdict, insight))
    return blocks


_OPP_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}


def _opportunity_blocks(
    opportunities: list[Opportunity], mail_by_id: dict[int, Mail]
) -> list[str]:
    """把当日商机渲染为 Markdown 小节列表。"""
    blocks: list[str] = []
    for opp in opportunities:
        cat = OPPORTUNITY_CATEGORIES.get(opp.category, "商机")
        kind = f"{cat} / {opp.opportunity_type}" if opp.opportunity_type else cat
        blocks.append(f"### 商机：{_cell(opp.summary or opp.reason)}")
        blocks.append("")
        blocks.append(f"- 类型：{_cell(kind)}")
        if opp.counterparty or opp.contact_name or opp.contact_info:
            party = opp.counterparty or "—"
            contact = " ".join(x for x in (opp.contact_name, opp.contact_info) if x)
            blocks.append(
                f"- 对方：{_cell(party)}" + (f"（联系人：{_cell(contact)}）" if contact else "")
            )
        risk = RISK_LABELS.get(opp.risk_level, "低风险")
        blocks.append(
            f"- 优先级：{PRIORITY_LABELS.get(opp.priority, '中')}；风险：{risk}"
        )
        if not opp.is_opportunity:
            continue
        blocks.append(f"- 商机摘要：{_cell(opp.summary)}")
        if opp.reason:
            blocks.append(f"- 判断依据：{_cell(opp.reason)}")
        if opp.key_points:
            blocks.append("- 关键要点：")
            for point in opp.key_points:
                blocks.append(f"  - {_cell(point)}")
        if opp.timeline:
            blocks.append("- 关键时间：")
            for item in opp.timeline:
                text = " ".join(x for x in (item.when, item.what) if x)
                blocks.append(f"  - {_cell(text)}")
        if opp.amount:
            blocks.append(f"- 金额/待遇：{_cell(opp.amount)}")
        if opp.next_action or opp.follow_up_date:
            follow = f"（建议跟进日期：{opp.follow_up_date}）" if opp.follow_up_date else ""
            blocks.append(f"- 下一步：{_cell(opp.next_action or '待定')}{follow}")
        if opp.risk_notes:
            blocks.append("- 风险提示：")
            for note in opp.risk_notes:
                blocks.append(f"  - {_cell(note)}")
        mail = mail_by_id.get(opp.email_id)
        if mail is not None:
            received = mail.received_at.isoformat() if mail.received_at else ""
            blocks.append(
                f"- 来源邮件：{_cell(mail.subject or '(无主题)')}（{_cell(mail.sender)}，"
                f"{_cell(received)}）"
            )
        blocks.append(f"- 跟进状态：{OPPORTUNITY_STAGES.get(opp.stage, '待跟进')}")
        if opp.note:
            blocks.append(f"- 跟进备注：{_cell(opp.note)}")
        blocks.append("")
    return blocks


def build(
    conn: sqlite3.Connection,
    snapshot: ConfigSnapshot,
    date: str,
    accounts: list[str] | None = None,
    *,
    path: str = "",
) -> Report:
    """从库内统计与明细渲染日报（只读，不重算统计）。"""
    account_names = list(accounts) if accounts else [a.name for a in snapshot.accounts]
    stats = store.query_stats(conn, date, accounts)
    verdicts = store.list_verdicts(conn, date, accounts)

    total = sum(s.total for s in stats)
    counts = {
        "important": sum(s.important for s in stats),
        "notice": sum(s.notice for s in stats),
        "promo": sum(s.promo for s in stats),
        "spam": sum(s.spam for s in stats),
    }

    pending_items = [
        item
        for item in store.list_pending(conn)
        if item.verdict.mail is not None
        and (item.verdict.mail.received_at is not None)
        and item.verdict.mail.received_at.isoformat()[:10] == date
        and (not accounts or item.verdict.mail.account in account_names)
    ]
    important = [v for v in verdicts if v.label == "important" and not v.needs_review]
    notices = [v for v in verdicts if v.label == "notice"]
    insights = store.get_insights(
        conn,
        [
            verdict.mail.email_id
            for verdict in (*important, *notices)
            if verdict.mail is not None and verdict.mail.email_id > 0
        ],
    )

    opportunity_records = store.get_opportunities(
        conn,
        [
            verdict.mail.email_id
            for verdict in verdicts
            if verdict.mail is not None and verdict.mail.email_id > 0
        ],
    )
    mail_by_id = {
        verdict.mail.email_id: verdict.mail
        for verdict in verdicts
        if verdict.mail is not None and verdict.mail.email_id > 0
    }
    opportunities = [
        opp for opp in opportunity_records.values() if opp.status == "ok" and opp.is_opportunity
    ]
    opportunities.sort(
        key=lambda opp: (
            0 if opp.stage in ACTIVE_STAGES else 1,
            _OPP_PRIORITY_RANK.get(opp.priority, 1) if opp.stage in ACTIVE_STAGES else 0,
            (opp.follow_up_date or "9999-99-99") if opp.stage in ACTIVE_STAGES else "",
            -opp.email_id,
        )
    )

    top_n = int(snapshot.config.get("report", {}).get("top_senders", 10))
    domain_counts: dict[str, int] = {}
    for stat in stats:
        for domain, n in stat.by_domain.items():
            domain_counts[domain] = domain_counts.get(domain, 0) + int(n)
    top_domains = sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_n]

    run = store.latest_run_record(conn)
    last_ok = store.last_success_at(conn)

    lines: list[str] = [f"# 邮件监控日报 {date}", ""]

    # 1 日期范围与账号
    lines.append("## 1. 日期范围与账号")
    lines.append("")
    lines.append(f"- 统计日期：{date}（按接收时间、本地时区归日）")
    lines.append(f"- 账号：{'、'.join(account_names) or '无'}")
    lines.append(f"- 规则版本：{snapshot.rule_version}")
    lines.append("")

    # 2 总量与四类分布
    lines.append("## 2. 总量与分类分布")
    lines.append("")
    if not stats:
        lines.append("该日暂无统计数据。")
        lines.append("")
    else:
        lines.append("| 账号 | 总数 | 重要 | 通知 | 推广 | 垃圾 | 未定性 |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for stat in stats:
            unlabeled = max(0, stat.total - stat.spam - stat.promo - stat.notice - stat.important)
            lines.append(
                f"| {_cell(stat.account)} | {stat.total} | {stat.important} ({_pct(stat.important, stat.total)}) | "
                f"{stat.notice} ({_pct(stat.notice, stat.total)}) | {stat.promo} ({_pct(stat.promo, stat.total)}) | "
                f"{stat.spam} ({_pct(stat.spam, stat.total)}) | {unlabeled} |"
            )
        if len(stats) > 1:
            unlabeled = max(0, total - sum(counts.values()))
            lines.append(
                f"| **合计** | **{total}** | **{counts['important']}** | **{counts['notice']}** | "
                f"**{counts['promo']}** | **{counts['spam']}** | **{unlabeled}** |"
            )
        lines.append("")

    # 3 重要邮件置顶
    lines.append("## 3. 重要邮件置顶")
    lines.append("")
    if not important:
        lines.append("今日无重要邮件。")
        lines.append("")
    else:
        lines.append("| 时间 | 账号 | 发件人 | 标题 | 理由 |")
        lines.append("|---|---|---|---|---|")
        for verdict in important:
            mail = verdict.mail
            assert mail is not None
            lines.append(
                f"| {_clock(mail.received_at.isoformat() if mail.received_at else '')} | "
                f"{_cell(mail.account)} | {_cell(mail.sender)} | "
                f"{_cell(mail.subject or '(无主题)')} | {_cell(verdict.reason)} |"
            )
        lines.append("")
        important_insights = _insight_blocks(important, insights)
        if important_insights:
            lines.append("### 重要邮件智能解读")
            lines.append("")
            lines.extend(important_insights)

    # 4 商机线索（客户跟进智能体）
    lines.append("## 4. 商机线索")
    lines.append("")
    if not opportunities:
        lines.append("今日未识别到商机。")
        lines.append("")
    else:
        stage_counts = {stage: 0 for stage in OPPORTUNITY_STAGES}
        for opp in opportunities:
            stage = opp.stage if opp.stage in stage_counts else "new"
            stage_counts[stage] += 1
        lines.append(
            f"共识别 {len(opportunities)} 条商机：待跟进 {stage_counts['new']} / "
            f"跟进中 {stage_counts['following']} / 已结束 {stage_counts['closed']} / "
            f"已忽略 {stage_counts['ignored']}。"
        )
        lines.append("")
        lines.extend(_opportunity_blocks(opportunities, mail_by_id))

    # 5 待复核清单
    lines.append("## 5. 待复核清单")
    lines.append("")
    if not pending_items:
        lines.append("今日无待复核邮件。")
        lines.append("")
    else:
        lines.append(f"共 {len(pending_items)} 封，可用 `mailwatch review --list` 查看并处理。")
        lines.append("")
        lines.append("| 时间 | 账号 | 发件人 | 标题 | 候选标签 | 置信度 | 来源 | 理由 |")
        lines.append("|---|---|---|---|---|---:|---|---|")
        for item in pending_items:
            verdict = item.verdict
            mail = verdict.mail
            assert mail is not None
            lines.append(
                f"| {_clock(mail.received_at.isoformat() if mail.received_at else '')} | "
                f"{_cell(mail.account)} | {_cell(mail.sender)} | "
                f"{_cell(mail.subject or '(无主题)')} | "
                f"{LABEL_NAMES.get(verdict.label, verdict.label)} | "
                f"{verdict.confidence:.2f} | {_cell(verdict.source)} | {_cell(verdict.reason)} |"
            )
        lines.append("")

    # 6 Top 发件人域名
    lines.append("## 6. Top 发件人域名")
    lines.append("")
    if not top_domains:
        lines.append("今日无发件人域名数据。")
        lines.append("")
    else:
        lines.append("| 排名 | 域名 | 邮件数 |")
        lines.append("|---:|---|---:|")
        for rank, (domain, n) in enumerate(top_domains, start=1):
            lines.append(f"| {rank} | {_cell(domain)} | {n} |")
        lines.append("")

    # 7 通知类折叠
    lines.append("## 7. 通知类邮件")
    lines.append("")
    if not notices:
        lines.append("今日无通知类邮件。")
        lines.append("")
    else:
        lines.append(f"<details><summary>通知类 {len(notices)} 封（点击展开）</summary>")
        lines.append("")
        lines.append("| 时间 | 账号 | 发件人 | 标题 | 理由 |")
        lines.append("|---|---|---|---|---|")
        for verdict in notices:
            mail = verdict.mail
            assert mail is not None
            lines.append(
                f"| {_clock(mail.received_at.isoformat() if mail.received_at else '')} | "
                f"{_cell(mail.account)} | {_cell(mail.sender)} | "
                f"{_cell(mail.subject or '(无主题)')} | {_cell(verdict.reason)} |"
            )
        lines.append("")
        notice_insights = _insight_blocks(notices, insights)
        if notice_insights:
            lines.append("### 通知类邮件智能解读")
            lines.append("")
            lines.extend(notice_insights)
        lines.append("</details>")
        lines.append("")

    # 8 运行状态
    lines.append("## 8. 运行状态")
    lines.append("")
    if run is None:
        lines.append("- 暂无运行记录。")
    else:
        finished = run.finished_at.isoformat() if run.finished_at else "—"
        lines.append(f"- 最近运行完成时间：{finished}")
        lines.append(
            f"- 拉取 {run.fetched} 封 / 新增 {run.inserted} 封 / 失败 {run.failed} 封"
        )
        lines.append(
            f"- 规则命中 {run.rule_hits} 封；LLM 调用 {run.llm_calls} 次、{run.llm_tokens} token"
        )
        lines.append(f"- 耗时 {run.duration_ms} ms，退出码 {run.exit_code}")
        if run.errors:
            lines.append("- 异常：")
            for error in run.errors:
                lines.append(f"  - {_cell(error)}")
        else:
            lines.append("- 异常：无")
    lines.append(f"- 上次成功时间：{last_ok or '—'}")
    lines.append("")

    markdown = "\n".join(lines)
    summary = _summary(
        date, account_names, total, counts, len(pending_items), important, path, opportunities
    )
    return Report(date=date, accounts=tuple(account_names), markdown=markdown, path=path, summary=summary)


def render(
    date: str,
    accounts: list[str] | None = None,
    *,
    root: str | Path | None = None,
    snapshot: ConfigSnapshot | None = None,
    conn: sqlite3.Connection | None = None,
) -> Report:
    """渲染日报并写入 reports/YYYY-MM-DD.md 与同名 .html 可视化日报。"""
    base = Path(root).resolve() if root is not None else project_root()
    snapshot = snapshot or load(base)
    own_conn = conn is None
    if conn is None:
        conn = store.connect(base / snapshot.config["database"]["path"])
    try:
        output_dir = base / snapshot.config["report"]["output_dir"]
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / f"{date}.md"
        report = build(conn, snapshot, date, accounts, path=str(path))
        path.write_text(report.markdown, encoding="utf-8")

        html_path = output_dir / f"{date}.html"
        html_path.write_text(
            html_report.build_html(conn, snapshot, date, accounts), encoding="utf-8"
        )
        dashboard_path = render_dashboard(
            root=base, snapshot=snapshot, conn=conn, days=5, accounts=accounts
        )
        return Report(
            date=report.date,
            accounts=report.accounts,
            markdown=report.markdown,
            path=str(path),
            summary=(
                report.summary
                + f"\n可视化日报：{html_path}\n近 5 天看板：{dashboard_path}"
            ),
            html_path=str(html_path),
        )
    finally:
        if own_conn:
            conn.close()


def render_dashboard(
    *,
    root: str | Path | None = None,
    snapshot: ConfigSnapshot | None = None,
    conn: sqlite3.Connection | None = None,
    days: int = 5,
    accounts: list[str] | None = None,
) -> Path:
    """渲染近 N 个有记录日期的看板到 reports/dashboard.html，返回文件路径。"""
    if days < 1:
        raise ValueError(f"--days 必须 >= 1，实际：{days}")
    base = Path(root).resolve() if root is not None else project_root()
    snapshot = snapshot or load(base)
    own_conn = conn is None
    if conn is None:
        conn = store.connect(base / snapshot.config["database"]["path"])
    try:
        output_dir = base / snapshot.config["report"]["output_dir"]
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "dashboard.html"
        path.write_text(
            html_report.build_dashboard(conn, snapshot, days=days, accounts=accounts),
            encoding="utf-8",
        )
        return path
    finally:
        if own_conn:
            conn.close()
