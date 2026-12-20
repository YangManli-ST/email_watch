"""独立「商机跟进」页面渲染（只做展示与表单，不访问数据库）。

与看板共用配色与顶栏样式；所有动态文本（模型输出、备注、邮件字段等）均做
HTML 转义；表单提交由 web.py 校验登录、CSRF 与邮箱归属。
"""

from __future__ import annotations

import html

from .html_report import _CSS as _BASE_CSS
from .html_report import _OPP_SORT_JS
from .models import (
    ACTIVE_STAGES,
    OPPORTUNITY_CATEGORIES,
    OPPORTUNITY_STAGES,
    PRIORITY_LABELS,
    RISK_LABELS,
    EmailDraft,
    Opportunity,
    OpportunityView,
    RiskAssessment,
)

_OPP_CSS = """
.opp-page-hero{margin-bottom:16px}
.opp-scope{margin:0 2px 10px;font-size:12px;color:#64748b;line-height:1.65}
.opp-hero-num{display:inline-flex;align-items:baseline;gap:5px;margin-right:4px}
.opp-alert{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;border-color:#fde3e1;background:#fffafa}
.opp-alert p{margin:0;color:#991b1b;font-size:13px}
.opp-sec-title{display:flex;align-items:baseline;gap:8px;margin:22px 2px 10px;font-size:15px;font-weight:700;color:#0f172a}
.opp-sec-title small{font-size:12px;font-weight:500;color:#64748b}
.opp-sec-head{margin:22px 2px 10px}
.opp-sec-head .opp-sec-title{margin:0}
.opp-list{display:flex;flex-direction:column;gap:14px}
.opp-full{position:relative;display:flex;flex-direction:column;gap:10px;padding:18px 20px 16px;background:#fff;border:1px solid #e4e9f1;border-left:5px solid #0ea5e9;border-radius:18px;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -24px rgba(15,23,42,.3);scroll-margin-top:78px}
.opp-full.p-high{border-left-color:#dc4c3e}
.opp-full.p-low{border-left-color:#94a3b8}
.opp-full.st-closed,.opp-full.st-ignored{box-shadow:none;background:#fbfcfe}
.opp-full:target{box-shadow:0 0 0 3px rgba(37,99,235,.2),0 14px 30px -24px rgba(37,99,235,.5)}
.opp-full-head{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.opp-full h3{margin:0;font-size:17px;font-weight:750;line-height:1.5;color:#0f172a;word-break:break-word}
.opp-party{font-size:13px;color:#334155;word-break:break-word}
.opp-party b{color:#64748b;font-weight:600;margin-right:3px}
.opp-points{margin:0;padding-left:18px;color:#334155;font-size:13px}
.opp-points li{margin:2px 0;line-height:1.6;word-break:break-word}
.opp-cols{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px 20px}
.opp-box{padding:10px 12px;border:1px solid #e8eef6;border-radius:12px;background:#f8fafc;font-size:13px;color:#334155;min-width:0}
.opp-box h4{margin:0 0 5px;font-size:11.5px;font-weight:700;color:#64748b;letter-spacing:.04em}
.opp-box ul{margin:0;padding-left:17px}
.opp-box li{margin:2px 0;line-height:1.55;word-break:break-word}
.opp-box.risk{border-color:#fde3e1;background:#fffafa}
.opp-box.risk h4{color:#b42318}
.opp-box.next{border-color:#bfdbfe;background:#f5faff}
.opp-box.next h4{color:#1d4ed8}
.opp-next{font-weight:650;color:#0f172a;margin:0 0 4px;line-height:1.55}
.opp-due{display:inline-flex;margin-top:4px;padding:1px 8px;border-radius:999px;background:#fff7ed;color:#9a3412;font-size:11.5px;font-weight:600}
.opp-due.over{background:#fdecea;color:#b42318}
.opp-src{font-size:12px;color:#64748b;word-break:break-word;line-height:1.7}
.opp-src a{color:#1d4ed8;font-weight:600;text-decoration:none}
.opp-note{font-size:12.5px;color:#334155;background:#fff;border:1px dashed #d7e0ec;border-radius:10px;padding:6px 10px;word-break:break-word}
.opp-form{display:flex;align-items:flex-end;flex-wrap:wrap;gap:8px 10px;margin-top:4px;padding-top:10px;border-top:1px dashed #e2e8f0}
.opp-field{display:flex;flex-direction:column;gap:4px;font-size:11.5px;font-weight:600;color:#64748b}
.opp-field select,.opp-field input{font:inherit;font-size:13px;color:#0f172a;background:#fff;border:1px solid #dbe3ee;border-radius:10px;padding:6px 10px;min-height:34px}
.opp-field input{width:300px;max-width:100%}
.opp-field select:focus,.opp-field input:focus{outline:none;border-color:#2563eb;box-shadow:0 0 0 3px rgba(37,99,235,.12)}
.opp-form .btn-sync{margin-left:auto}
.opp-fold{margin-top:20px;border:1px solid #e4e9f1;border-radius:16px;background:#fff;padding:12px 16px}
.opp-fold summary{cursor:pointer;font-size:13px;font-weight:650;color:#475569}
.opp-fold .opp-list{margin-top:12px}
.opp-empty{text-align:center;padding:34px 18px;color:#64748b;font-size:13px;line-height:1.9}
.opp-empty code{background:#f1f5f9;border-radius:6px;padding:1px 6px;font-size:12px}
.opp-draft{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:#64748b}
.opp-draft-form{display:inline;margin:0}
.opp-risk-note{padding:8px 10px;border:1px solid #fde3e1;border-radius:10px;background:#fffafa;font-size:12.5px;color:#7f1d1d;line-height:1.6;word-break:break-word}
.opp-risk-note b{margin-right:5px;color:#b42318}
@media (max-width:720px){.opp-cols{grid-template-columns:1fr}.opp-full{padding:14px 14px 12px}.opp-form .btn-sync{margin-left:0}}
"""

_PAGE_JS = """
(function () {
  Array.prototype.forEach.call(document.querySelectorAll("form[data-busy]"), function (form) {
    form.addEventListener("submit", function () {
      var btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.textContent = form.getAttribute("data-busy") || "处理中…";
      }
    });
  });
})();
"""


def _e(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_received(mail) -> str:
    if mail is None or mail.received_at is None:
        return "—"
    return mail.received_at.strftime("%Y-%m-%d %H:%M")


def _received_ts(mail) -> int:
    if mail is None or mail.received_at is None:
        return 0
    return int(mail.received_at.timestamp())


def _source_line(view: OpportunityView) -> str:
    mail = view.mail
    day = mail.received_at.isoformat()[:10] if mail.received_at else ""
    link = f' · <a href="/#{_e(day)}">查看当天日报</a>' if day else ""
    return (
        f'<div class="opp-src">来源邮件：{_e(mail.sender)} · {_e(mail.subject or "(无主题)")}'
        f" · {_e(_fmt_received(mail))}{link}</div>"
    )


def _stage_form(opp: Opportunity, csrf: str, update_action: str) -> str:
    options = "".join(
        f'<option value="{key}"{" selected" if key == opp.stage else ""}>{_e(name)}</option>'
        for key, name in OPPORTUNITY_STAGES.items()
    )
    return (
        f'<form class="opp-form" method="post" action="{_e(update_action)}" data-busy="保存中…">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="email_id" value="{int(opp.email_id)}">'
        f'<label class="opp-field">跟进状态<select name="stage">{options}</select></label>'
        f'<label class="opp-field">跟进备注'
        f'<input type="text" name="note" maxlength="500" value="{_e(opp.note)}" '
        'placeholder="例如：已回复确认参加面试"></label>'
        '<button class="btn-sync" type="submit">保存跟进状态</button></form>'
    )


def _opp_draft_action(
    email_id: int,
    draft: EmailDraft | None,
    csrf: str,
    generate_action: str,
    drafts_url: str,
) -> str:
    """商机卡片上的「生成回复 / 查看回复草稿」入口；只生成草稿，不发送。"""
    if draft is not None and draft.status == "ok":
        if not drafts_url:
            return ""
        return (
            f'<a class="draft-link" href="{_e(drafts_url)}#draft-{int(email_id)}">'
            "查看回复草稿 →</a>"
        )
    if not generate_action:
        return ""
    return (
        f'<form class="opp-draft-form draft-gen" method="post" action="{_e(generate_action)}" '
        'data-busy="生成中…">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="email_id" value="{int(email_id)}">'
        '<input type="hidden" name="tone" value="formal">'
        '<button class="draft-btn" type="submit">生成回复</button></form>'
    )


def _opportunity_card(
    view: OpportunityView,
    csrf: str,
    update_action: str,
    today: str,
    drafts: dict[int, EmailDraft] | None = None,
    draft_action: str = "/drafts/generate",
    drafts_url: str = "/drafts",
    risks: dict[int, RiskAssessment] | None = None,
) -> str:
    opp = view.opportunity
    prio = opp.priority if opp.priority in PRIORITY_LABELS else "medium"
    risk = opp.risk_level if opp.risk_level in RISK_LABELS else "low"
    stage = opp.stage if opp.stage in OPPORTUNITY_STAGES else "new"
    cat = opp.category if opp.category in OPPORTUNITY_CATEGORIES else ""
    urgency_cls = "high" if prio == "high" else ("low" if prio == "low" else "medium")
    assessed = (risks or {}).get(opp.email_id)
    assessed_flag = (
        assessed is not None
        and assessed.status == "ok"
        and assessed.level in ("high", "medium")
    )

    head = (
        '<div class="opp-full-head">'
        f'<span class="opp-cat {_e(cat)}">{_e(OPPORTUNITY_CATEGORIES.get(cat, "商机"))}</span>'
    )
    if opp.opportunity_type:
        head += f'<span class="opp-type">{_e(opp.opportunity_type)}</span>'
    head += (
        f'<span class="urgency u-{urgency_cls}">优先级：{PRIORITY_LABELS[prio]}</span>'
        f'<span class="risk r-{risk}">{RISK_LABELS[risk]}</span>'
    )
    if assessed_flag and assessed is not None:
        head += (
            f'<a class="risk-badge r-{assessed.level}" href="/risks#risk-{int(assessed.email_id)}" '
            f'title="{_e(assessed.summary or "风险评估提示")}">{_e(RISK_LABELS[assessed.level])}</a>'
        )
    head += f'<span class="opp-stage st-{stage}">{OPPORTUNITY_STAGES[stage]}</span></div>'

    parts = [f'<article class="opp-full p-{prio} st-{stage}" id="opp-{int(opp.email_id)}" '
             f'data-opp-time="{_received_ts(view.mail)}">{head}']
    parts.append(f"<h3>{_e(opp.summary or opp.reason)}</h3>")

    party: list[str] = []
    if opp.counterparty:
        party.append(f"<span><b>对方机构</b>{_e(opp.counterparty)}</span>")
    if opp.contact_name or opp.contact_info:
        contact = " ".join(x for x in (opp.contact_name, opp.contact_info) if x)
        party.append(f"<span><b>联系人</b>{_e(contact)}</span>")
    if opp.amount:
        party.append(f"<span><b>金额/待遇</b>{_e(opp.amount)}</span>")
    if party:
        parts.append('<div class="opp-party">' + "　·　".join(party) + "</div>")

    if opp.key_points:
        lis = "".join(f"<li>{_e(point)}</li>" for point in opp.key_points)
        parts.append(f'<ul class="opp-points">{lis}</ul>')

    cols: list[str] = []
    timeline_html = ""
    if opp.timeline:
        lis = "".join(
            f"<li>{_e(item.when + ' ' if item.when else '')}{_e(item.what)}</li>"
            for item in opp.timeline
        )
        timeline_html = f'<div class="opp-box"><h4>关键时间节点</h4><ul>{lis}</ul></div>'
    next_html = ""
    if opp.next_action or opp.follow_up_date:
        due = ""
        if opp.follow_up_date:
            overdue = opp.follow_up_date < today and stage in ACTIVE_STAGES
            due_text = f"跟进日期：{opp.follow_up_date}" + ("（已逾期）" if overdue else "")
            due = f'<span class="opp-due{" over" if overdue else ""}">{_e(due_text)}</span>'
        next_html = (
            '<div class="opp-box next"><h4>跟进计划</h4>'
            f'<p class="opp-next">{_e(opp.next_action or "按跟进日期联系对方")}</p>{due}</div>'
        )
    if timeline_html or next_html:
        cols.append(f'<div class="opp-cols">{timeline_html}{next_html}</div>')
    parts.extend(cols)

    if opp.risk_notes:
        lis = "".join(f"<li>{_e(note)}</li>" for note in opp.risk_notes)
        parts.append(f'<div class="opp-box risk"><h4>风险提示</h4><ul>{lis}</ul></div>')
    if assessed_flag and assessed is not None:
        parts.append(
            f'<div class="opp-risk-note"><b>{_e(RISK_LABELS[assessed.level])}</b>'
            f"{_e(assessed.summary)}</div>"
        )
    if opp.reason:
        parts.append(f'<div class="opp-src">判断依据：{_e(opp.reason)}</div>')
    if opp.note:
        parts.append(f'<div class="opp-note">当前备注：{_e(opp.note)}</div>')
    parts.append(_source_line(view))
    draft_html = _opp_draft_action(
        opp.email_id, (drafts or {}).get(opp.email_id), csrf, draft_action, drafts_url
    )
    if draft_html:
        parts.append(f'<div class="opp-draft">{draft_html}</div>')
    parts.append(_stage_form(opp, csrf, update_action))
    parts.append("</article>")
    return "".join(parts)


def render_opportunities_page(
    *,
    email: str,
    csrf: str,
    topbar_html: str,
    flash_html: str,
    views: list[OpportunityView],
    stage_counts: dict[str, int],
    failed_count: int,
    today: str,
    update_action: str = "/opportunities/update",
    retry_action: str = "/followup/retry",
    drafts: dict[int, EmailDraft] | None = None,
    draft_action: str = "/drafts/generate",
    drafts_url: str = "/drafts",
    risks: dict[int, RiskAssessment] | None = None,
    scope_note: str = "",
) -> str:
    """渲染独立商机跟进页：活跃商机卡片 + 已结束/已忽略折叠 + 失败重试。"""
    active = [view for view in views if view.opportunity.stage in ACTIVE_STAGES]
    inactive = [view for view in views if view.opportunity.stage not in ACTIVE_STAGES]

    def render_card(view: OpportunityView) -> str:
        return _opportunity_card(
            view,
            csrf,
            update_action,
            today,
            drafts=drafts,
            draft_action=draft_action,
            drafts_url=drafts_url,
            risks=risks,
        )

    def count(stage: str) -> int:
        return int(stage_counts.get(stage, 0))

    chips = "".join(
        f'<span class="chip">{_e(OPPORTUNITY_STAGES[stage])} {count(stage)}</span>'
        for stage in ("new", "following", "closed", "ignored")
    )

    scope_html = (
        f'<div class="opp-scope">{_e(scope_note)}</div>' if scope_note else ""
    )

    if failed_count > 0:
        alert = (
            '<section class="card opp-alert"><p>'
            f"有 {failed_count} 封邮件的商机识别失败（模型超时或输出未通过校验），可重新识别。"
            "</p>"
            f'<form class="inline-form" method="post" action="{_e(retry_action)}" data-busy="识别中…">'
            f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
            '<button class="btn-sync" type="submit">重新识别失败邮件</button></form></section>'
        )
    else:
        alert = ""

    if active:
        active_html = (
            '<div class="opp-list">'
            + "".join(render_card(view) for view in active)
            + "</div>"
        )
    else:
        active_html = (
            '<div class="card opp-empty">暂无活跃商机。同步新邮件或运行 '
            "<code>mailwatch followup</code> 后，识别出的商机会出现在这里。</div>"
        )

    if inactive:
        inactive_html = (
            f'<details class="opp-fold"><summary>已结束 / 已忽略（{len(inactive)}）</summary>'
            '<div class="opp-list">'
            + "".join(render_card(view) for view in inactive)
            + "</div></details>"
        )
    else:
        inactive_html = ""

    sort_btn = (
        '<button type="button" class="opp-sort-btn" data-opp-sort aria-pressed="false" '
        'title="按来源邮件接收时间从新到旧排序">按时间排序</button>'
        if views
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>商机跟进 · MailWatch</title>
<style>{_BASE_CSS}{_OPP_CSS}</style>
</head>
<body>
<div class="page" data-opp-scope>
{topbar_html}{flash_html}
<header class="hero opp-page-hero">
  <div class="hero-main">
    <div class="eyebrow">MAILWATCH · 客户跟进智能体</div>
    <h1>商机跟进</h1>
    <div class="hero-sub">从邮件中识别出的求职与商务机会，默认按优先级与跟进日期排列；点击「按时间排序」可按来源邮件时间从新到旧查看，并更新跟进状态与备注。</div>
  </div>
  <div class="hero-side">{chips}</div>
</header>
{scope_html}{alert}
<div class="opp-sec-head"><div class="opp-sec-title">活跃商机 <small>共 {len(active)} 条 · 待跟进与跟进中</small></div>{sort_btn}</div>
{active_html}
{inactive_html}
<div class="foot">由 mailwatch 生成 · 数据来自本地 SQLite · 页面不含任何凭证</div>
</div>
<script>{_PAGE_JS}{_OPP_SORT_JS}</script>
</body>
</html>
"""
