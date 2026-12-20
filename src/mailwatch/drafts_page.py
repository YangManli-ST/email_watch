"""独立「回复草稿」页面渲染（只做展示与表单，不访问数据库）。

草稿由邮件生成智能体按需生成；页面支持编辑主题与正文、复制、下载 .eml、
调整语气/意图重新生成与删除。所有动态文本均做 HTML 转义；表单提交由
web.py 校验登录、CSRF 与邮箱归属。MailWatch 不会自动发送任何邮件。
"""

from __future__ import annotations

import html

from .html_report import _CSS as _BASE_CSS
from .models import DRAFT_TONES, DraftView

_DRAFT_CSS = """
.drafts-hero{margin-bottom:16px}
.draft-list{display:flex;flex-direction:column;gap:14px}
.draft-card{position:relative;display:flex;flex-direction:column;gap:10px;padding:18px 20px 16px;background:#fff;border:1px solid #e4e9f1;border-left:5px solid #7c3aed;border-radius:18px;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -24px rgba(15,23,42,.3);scroll-margin-top:78px}
.draft-card:target{box-shadow:0 0 0 3px rgba(124,58,237,.2),0 14px 30px -24px rgba(124,58,237,.5)}
.draft-head{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.draft-tag{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;background:#f3e8ff;color:#6d28d9;font-size:11.5px;font-weight:700}
.draft-tone{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;background:#eff6ff;color:#1d4ed8;font-size:11.5px;font-weight:600}
.draft-src{font-size:13px;color:#334155;word-break:break-word;line-height:1.65}
.draft-src b{color:#64748b;font-weight:600;margin-right:3px}
.draft-src a{color:#1d4ed8;font-weight:600;text-decoration:none}
.draft-meta{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:#64748b;word-break:break-word}
.draft-form{display:flex;flex-direction:column;gap:10px}
.draft-field{display:flex;flex-direction:column;gap:5px;font-size:11.5px;font-weight:600;color:#64748b}
.draft-field input,.draft-field textarea,.draft-field select{font:inherit;font-size:13.5px;font-weight:400;color:#0f172a;background:#fff;border:1px solid #dbe3ee;border-radius:10px;padding:8px 10px;min-width:0}
.draft-field input,.draft-field select{min-height:36px}
.draft-field textarea{line-height:1.75;resize:vertical;white-space:pre-wrap}
.draft-field input:focus,.draft-field textarea:focus,.draft-field select:focus{outline:none;border-color:#2563eb;box-shadow:0 0 0 3px rgba(37,99,235,.12)}
.draft-field.compact select,.draft-field.compact input{min-height:34px;padding:6px 10px;font-size:13px}
.draft-field.compact input{width:320px;max-width:100%}
.draft-cols{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px 18px}
.draft-box{padding:10px 12px;border:1px solid #e8eef6;border-radius:12px;background:#f8fafc;font-size:13px;color:#334155;min-width:0}
.draft-box h4{margin:0 0 5px;font-size:11.5px;font-weight:700;color:#64748b;letter-spacing:.04em}
.draft-box ul{margin:0;padding-left:17px}
.draft-box li{margin:2px 0;line-height:1.55;word-break:break-word}
.draft-box.cautions{border-color:#fde3e1;background:#fffafa}
.draft-box.cautions h4{color:#b42318}
.draft-actions{display:flex;align-items:center;flex-wrap:wrap;gap:8px 10px;padding-top:10px;border-top:1px dashed #e2e8f0}
.draft-foot{margin-left:auto;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.draft-btn{appearance:none;-webkit-appearance:none;display:inline-flex;align-items:center;font:inherit;font-size:12.5px;font-weight:600;line-height:1.5;border-radius:999px;padding:6px 14px;cursor:pointer;border:1px solid #dbe3ee;background:#fff;color:#475569;text-decoration:none;white-space:nowrap}
.draft-btn:hover{background:#f8fafc;color:#0f172a}
.draft-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.draft-btn.primary{background:#2563eb;color:#fff;border-color:transparent;box-shadow:0 8px 16px -10px rgba(37,99,235,.9)}
.draft-btn.primary:hover{background:#1d4ed8}
.draft-btn.danger{color:#b42318;border-color:#fde3e1}
.draft-btn.danger:hover{background:#fff5f5}
.draft-btn:disabled{opacity:.65;cursor:progress}
.draft-regen{display:flex;align-items:flex-end;flex-wrap:wrap;gap:8px 10px}
.draft-orig{font-size:12px;color:#64748b}
.draft-orig summary{cursor:pointer;font-weight:600}
.draft-orig p{margin:6px 0 0;white-space:pre-wrap;line-height:1.7;word-break:break-word}
.drafts-empty{text-align:center;padding:34px 18px;color:#64748b;font-size:13px;line-height:1.9}
.drafts-empty code{background:#f1f5f9;border-radius:6px;padding:1px 6px;font-size:12px}
@media (max-width:720px){.draft-cols{grid-template-columns:1fr}.draft-card{padding:14px 14px 12px}.draft-foot{margin-left:0}}
"""

_PAGE_JS = """
(function () {
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      try {
        if (document.execCommand("copy")) resolve();
        else reject(new Error("copy failed"));
      } catch (err) {
        reject(err);
      } finally {
        document.body.removeChild(area);
      }
    });
  }
  Array.prototype.forEach.call(document.querySelectorAll("[data-draft-copy]"), function (btn) {
    var label = btn.textContent;
    btn.addEventListener("click", function () {
      var field = btn.getAttribute("data-draft-copy");
      var card = btn.closest ? btn.closest(".draft-card") : null;
      var form = card ? card.querySelector("form.draft-form") : null;
      var input = form ? form.querySelector('[name="' + field + '"]') : null;
      if (!input) return;
      copyText(input.value).then(function () {
        btn.textContent = "已复制";
        setTimeout(function () { btn.textContent = label; }, 1600);
      }, function () {
        btn.textContent = "复制失败，请手动选择";
        setTimeout(function () { btn.textContent = label; }, 2200);
      });
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("form[data-confirm]"), function (form) {
    form.addEventListener("submit", function (event) {
      var question = form.getAttribute("data-confirm") || "确定执行该操作？";
      if (!window.confirm(question)) event.preventDefault();
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("form[data-busy]"), function (form) {
    form.addEventListener("submit", function (event) {
      if (event.defaultPrevented) return;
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


def _draft_card(
    view: DraftView,
    csrf: str,
    *,
    update_action: str,
    generate_action: str,
    delete_action: str,
    eml_url: str,
) -> str:
    draft = view.draft
    mail = view.mail
    email_id = int(draft.email_id)
    day = mail.received_at.isoformat()[:10] if mail.received_at else ""
    source = (
        f'<div class="draft-src"><b>回复原邮件：</b>{_e(mail.subject or "(无主题)")}'
        f" · {_e(mail.sender)} · {_e(_fmt_received(mail))}"
    )
    if day:
        source += f' · <a href="/#{_e(day)}">查看当天日报</a>'
    source += "</div>"

    tone = draft.tone if draft.tone in DRAFT_TONES else "formal"
    head = (
        '<div class="draft-head"><span class="draft-tag">回复草稿</span>'
        f'<span class="draft-tone">语气：{_e(DRAFT_TONES[tone])}</span></div>'
    )
    meta_items = []
    if draft.intent:
        meta_items.append(f"写信意图：{draft.intent}")
    if draft.model:
        meta_items.append(f"生成模型：{draft.model}")
    if draft.updated_at is not None:
        meta_items.append(f"更新于：{draft.updated_at.strftime('%Y-%m-%d %H:%M')}")
    meta = (
        '<div class="draft-meta">'
        + "".join(f"<span>{_e(item)}</span>" for item in meta_items)
        + "</div>"
        if meta_items
        else ""
    )

    parts = [f'<article class="draft-card" id="draft-{email_id}">{head}{source}{meta}']

    boxes: list[str] = []
    if draft.key_points:
        lis = "".join(f"<li>{_e(point)}</li>" for point in draft.key_points)
        boxes.append(f'<div class="draft-box"><h4>草稿要点</h4><ul>{lis}</ul></div>')
    if draft.cautions:
        lis = "".join(f"<li>{_e(note)}</li>" for note in draft.cautions)
        boxes.append(f'<div class="draft-box cautions"><h4>发送前请确认</h4><ul>{lis}</ul></div>')
    if boxes:
        parts.append(f'<div class="draft-cols">{"".join(boxes)}</div>')

    form_id = f"draft-form-{email_id}"
    parts.append(
        f'<form class="draft-form" id="{form_id}" method="post" action="{_e(update_action)}">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="email_id" value="{email_id}">'
        f'<label class="draft-field">回复主题'
        f'<input type="text" name="subject" maxlength="200" value="{_e(draft.subject)}" required></label>'
        f'<label class="draft-field">回复正文'
        f'<textarea name="body" rows="11" maxlength="8000" required spellcheck="false">{_e(draft.body)}</textarea></label>'
        "</form>"
    )
    parts.append(
        '<div class="draft-actions">'
        f'<button class="draft-btn primary" type="submit" form="{form_id}">保存修改</button>'
        '<button class="draft-btn" type="button" data-draft-copy="subject">复制主题</button>'
        '<button class="draft-btn" type="button" data-draft-copy="body">复制正文</button>'
        f'<a class="draft-btn" href="{_e(eml_url)}?email_id={email_id}" download>下载 .eml</a>'
        '<span class="draft-foot">'
        f'<form class="inline-form" method="post" action="{_e(delete_action)}" '
        'data-confirm="确定删除这份回复草稿？删除后不可恢复。" data-busy="删除中…">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="email_id" value="{email_id}">'
        '<button class="draft-btn danger" type="submit">删除草稿</button>'
        "</form></span></div>"
    )

    tone_options = "".join(
        f'<option value="{key}"{" selected" if key == tone else ""}>{_e(name)}</option>'
        for key, name in DRAFT_TONES.items()
    )
    parts.append(
        f'<form class="draft-regen" method="post" action="{_e(generate_action)}" data-busy="生成中…">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="email_id" value="{email_id}">'
        f'<label class="draft-field compact">语气<select name="tone">{tone_options}</select></label>'
        '<label class="draft-field compact">写信意图（可选）'
        f'<input type="text" name="intent" maxlength="200" value="{_e(draft.intent)}" '
        'placeholder="例如：婉拒报价、确认参加面试"></label>'
        '<button class="draft-btn" type="submit">重新生成</button></form>'
    )

    snippet = " ".join((mail.body_snippet or "").split())
    if len(snippet) > 400:
        snippet = snippet[:400] + "…"
    if snippet:
        parts.append(
            f'<details class="draft-orig"><summary>查看原邮件正文摘录</summary>'
            f"<p>{_e(snippet)}</p></details>"
        )
    parts.append("</article>")
    return "".join(parts)


def render_drafts_page(
    *,
    email: str,
    csrf: str,
    topbar_html: str,
    flash_html: str,
    views: list[DraftView],
    update_action: str = "/drafts/update",
    generate_action: str = "/drafts/generate",
    delete_action: str = "/drafts/delete",
    eml_url: str = "/drafts/eml",
) -> str:
    """渲染独立回复草稿页：每封邮件一张可编辑草稿卡片。"""
    if views:
        cards = (
            '<div class="draft-list">'
            + "".join(
                _draft_card(
                    view,
                    csrf,
                    update_action=update_action,
                    generate_action=generate_action,
                    delete_action=delete_action,
                    eml_url=eml_url,
                )
                for view in views
            )
            + "</div>"
        )
    else:
        cards = (
            '<div class="card drafts-empty">暂无回复草稿。在看板「邮件明细」或「商机」卡片点击'
            "「生成回复」，草稿会出现在这里；也可运行 "
            "<code>mailwatch draft --email-id 编号</code> 生成。</div>"
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>回复草稿 · MailWatch</title>
<style>{_BASE_CSS}{_DRAFT_CSS}</style>
</head>
<body>
<div class="page">
{topbar_html}{flash_html}
<header class="hero drafts-hero">
  <div class="hero-main">
    <div class="eyebrow">MAILWATCH · 邮件生成智能体</div>
    <h1>回复草稿</h1>
    <div class="hero-sub">根据来信内容、语气与写信意图起草的回复草稿：可直接修改主题与正文、复制或下载 .eml 后在邮箱客户端发送。MailWatch 只生成草稿，不会自动发送任何邮件。</div>
  </div>
  <div class="hero-side"><span class="chip">共 {len(views)} 份草稿</span></div>
</header>
{cards}
<div class="foot">由 mailwatch 生成 · 数据来自本地 SQLite · 页面不含任何凭证</div>
</div>
<script>{_PAGE_JS}</script>
</body>
</html>
"""
