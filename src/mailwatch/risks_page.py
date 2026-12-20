"""独立「风险评估」页面渲染（只做展示与表单，不访问数据库）。

风险由风险评估智能体评估：展示风险等级、类型、结论、可疑依据与处置建议；
支持按等级筛选与重新评估单封 / 失败邮件。所有动态文本均做 HTML 转义；表单
提交由 web.py 校验登录、CSRF 与邮箱归属。风险结果只作提示，不修改邮件分类。
"""

from __future__ import annotations

import html
from datetime import datetime

from .html_report import _CSS as _BASE_CSS
from .models import RISK_CATEGORIES, RISK_LABELS, RiskView

_RISK_CSS = """
.risks-hero{margin-bottom:16px}
.risk-scope{margin:0 2px 10px;font-size:12px;color:#64748b;line-height:1.65}
.risk-filters{display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin:0 2px 14px}
.risk-filter-btn{display:inline-flex;align-items:center;gap:5px;padding:5px 12px;border-radius:999px;border:1px solid #dbe3ee;background:#fff;color:#475569;font-size:12.5px;font-weight:600;text-decoration:none}
.risk-filter-btn b{font-weight:750}
.risk-filter-btn:hover{background:#f8fafc;color:#0f172a}
.risk-filter-btn.active{background:#0f1b2d;border-color:#0f1b2d;color:#fff}
.risk-list{display:flex;flex-direction:column;gap:14px}
.risk-card{position:relative;display:flex;flex-direction:column;gap:10px;padding:18px 20px 16px;background:#fff;border:1px solid #e4e9f1;border-left:5px solid #64748b;border-radius:18px;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -24px rgba(15,23,42,.3);scroll-margin-top:78px}
.risk-card.r-high{border-left-color:#dc2626;background:#fffafa}
.risk-card.r-medium{border-left-color:#d97706;background:#fffdf7}
.risk-card.r-low{border-left-color:#0ea5e9}
.risk-card:target{box-shadow:0 0 0 3px rgba(37,99,235,.2),0 14px 30px -24px rgba(37,99,235,.5)}
.risk-head{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.risk-tag{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:750}
.risk-tag.r-high{background:#fdecea;color:#b42318}
.risk-tag.r-medium{background:#fff7ed;color:#9a3412}
.risk-tag.r-low{background:#eff6ff;color:#1d4ed8}
.risk-cat{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;background:#f1f5f9;color:#334155;font-size:11.5px;font-weight:600}
.risk-meta{margin-left:auto;font-size:12px;color:#64748b;word-break:break-word}
.risk-reassess{display:inline-flex;margin:0}
.risk-btn{appearance:none;-webkit-appearance:none;display:inline-flex;align-items:center;font:inherit;font-size:12.5px;font-weight:600;line-height:1.5;border-radius:999px;padding:6px 14px;cursor:pointer;border:1px solid #dbe3ee;background:#fff;color:#475569;white-space:nowrap}
.risk-btn:hover{background:#f8fafc;color:#0f172a}
.risk-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.risk-btn:disabled{opacity:.65;cursor:progress}
.risk-summary{margin:0;font-size:15px;font-weight:700;line-height:1.6;color:#0f172a;word-break:break-word}
.risk-cols{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px 18px}
.risk-box{padding:10px 12px;border:1px solid #e8eef6;border-radius:12px;background:#f8fafc;font-size:13px;color:#334155;min-width:0}
.risk-box h4{margin:0 0 5px;font-size:11.5px;font-weight:700;color:#64748b;letter-spacing:.04em}
.risk-box ul{margin:0;padding-left:17px}
.risk-box li{margin:2px 0;line-height:1.55;word-break:break-word}
.risk-box.evidence{border-color:#fde3e1;background:#fffafa}
.risk-box.evidence h4{color:#b42318}
.risk-box.advice{border-color:#bfdbfe;background:#f5faff}
.risk-box.advice h4{color:#1d4ed8}
.risk-src{font-size:12px;color:#64748b;word-break:break-word;line-height:1.7}
.risk-src a{color:#1d4ed8;font-weight:600;text-decoration:none}
.risk-alert{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;border-color:#fde3e1;background:#fffafa;margin-bottom:14px}
.risk-alert p{margin:0;color:#991b1b;font-size:13px}
.risk-empty{text-align:center;padding:34px 18px;color:#64748b;font-size:13px;line-height:1.9}
.risk-empty code{background:#f1f5f9;border-radius:6px;padding:1px 6px;font-size:12px}
@media (max-width:720px){.risk-cols{grid-template-columns:1fr}.risk-card{padding:14px 14px 12px}.risk-meta{margin-left:0}}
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


def _fmt_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value is not None else "—"


def _fmt_received(mail) -> str:
    if mail is None or mail.received_at is None:
        return "—"
    return mail.received_at.strftime("%Y-%m-%d %H:%M")


def _risk_card(view: RiskView, csrf: str, *, assess_action: str) -> str:
    risk = view.risk
    mail = view.mail
    level = risk.level if risk.level in RISK_LABELS else "low"
    categories = "".join(
        f'<span class="risk-cat">{_e(RISK_CATEGORIES.get(cat, cat))}</span>'
        for cat in risk.categories[:3]
    )
    meta = f'模型 {_e(risk.model or "LLM")} · 更新 {_e(_fmt_dt(risk.updated_at))}'
    head = (
        f'<div class="risk-head"><span class="risk-tag r-{level}">{_e(RISK_LABELS[level])}</span>'
        f'{categories}<span class="risk-meta">{meta}</span>'
        f'<form class="risk-reassess" method="post" action="{_e(assess_action)}" '
        'data-busy="评估中…">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="email_id" value="{int(risk.email_id)}">'
        '<button class="risk-btn" type="submit">重新评估</button></form></div>'
    )
    parts = [
        f'<article class="risk-card r-{level}" id="risk-{int(risk.email_id)}" '
        f'data-risk-level="{_e(level)}">{head}',
        f'<p class="risk-summary">{_e(risk.summary)}</p>',
    ]
    cols: list[str] = []
    if risk.evidences:
        lis = "".join(f"<li>{_e(item)}</li>" for item in risk.evidences)
        cols.append(f'<div class="risk-box evidence"><h4>可疑依据</h4><ul>{lis}</ul></div>')
    if risk.advice:
        lis = "".join(f"<li>{_e(item)}</li>" for item in risk.advice)
        cols.append(f'<div class="risk-box advice"><h4>处置建议</h4><ul>{lis}</ul></div>')
    if cols:
        parts.append(f'<div class="risk-cols">{"".join(cols)}</div>')

    day = mail.received_at.isoformat()[:10] if mail.received_at else ""
    day_link = f' · <a href="/#{_e(day)}">查看当日看板</a>' if day else ""
    subject = mail.subject or "(无主题)"
    parts.append(
        f'<div class="risk-src">来源邮件：{_e(mail.sender)} · {_e(subject)} · '
        f"{_e(_fmt_received(mail))}{day_link}</div>"
    )
    parts.append("</article>")
    return "".join(parts)


def render_risks_page(
    *,
    email: str,
    csrf: str,
    topbar_html: str,
    flash_html: str,
    views: list[RiskView],
    counts: dict[str, int],
    failed_count: int,
    active_level: str = "",
    assess_action: str = "/risks/assess",
    retry_action: str = "/risks/retry",
    scope_note: str = "",
) -> str:
    """渲染独立风险评估页：按高风险在前展示卡片，可按等级筛选与重新评估。"""
    total = sum(int(counts.get(level, 0)) for level in RISK_LABELS)
    chips = "".join(
        f'<span class="chip">{_e(RISK_LABELS[level])} {int(counts.get(level, 0))}</span>'
        for level in ("high", "medium", "low")
    )
    filter_defs = [("", "全部", total)] + [
        (level, RISK_LABELS[level], int(counts.get(level, 0)))
        for level in ("high", "medium", "low")
    ]
    filters = "".join(
        f'<a class="risk-filter-btn{" active" if key == active_level else ""}" '
        f'href="/risks{"?level=" + key if key else ""}">{_e(name)} <b>{value}</b></a>'
        for key, name, value in filter_defs
    )

    scope_html = (
        f'<div class="risk-scope">{_e(scope_note)}</div>' if scope_note else ""
    )

    if failed_count > 0:
        alert = (
            '<section class="card risk-alert"><p>'
            f"有 {failed_count} 封邮件的风险评估失败（模型超时或输出未通过校验），可重新评估。"
            "</p>"
            f'<form class="inline-form" method="post" action="{_e(retry_action)}" '
            'data-busy="评估中…">'
            f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
            '<button class="risk-btn" type="submit">重新评估失败邮件</button></form></section>'
        )
    else:
        alert = ""

    if views:
        cards = (
            '<div class="risk-list">'
            + "".join(_risk_card(view, csrf, assess_action=assess_action) for view in views)
            + "</div>"
        )
    else:
        cards = (
            '<div class="card risk-empty">暂无风险评估结果。同步邮件后会自动评估新邮件；'
            "也可运行 <code>mailwatch risk</code> 批量评估。</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>风险评估 · MailWatch</title>
<style>{_BASE_CSS}{_RISK_CSS}</style>
</head>
<body>
<div class="page">
{topbar_html}{flash_html}
<header class="hero risks-hero">
  <div class="hero-main">
    <div class="eyebrow">MAILWATCH · 风险评估智能体</div>
    <h1>风险评估</h1>
    <div class="hero-sub">结合发件人、邮件头认证、附件特征与正文摘录评估钓鱼、诈骗/可疑招聘、账号安全、商务与隐私风险，给出等级、可疑依据与处置建议。结果只作提示，不会自动修改邮件分类。</div>
  </div>
  <div class="hero-side">{chips}</div>
</header>
{scope_html}<nav class="risk-filters" aria-label="按风险等级筛选">{filters}</nav>
{alert}
{cards}
<div class="foot">由 mailwatch 生成 · 数据来自本地 SQLite · 页面不含任何凭证</div>
</div>
<script>{_PAGE_JS}</script>
</body>
</html>
"""
