"""小型网站入口：登录页（邮箱账号 + 密码 + 授权码）与个人近 N 天日报看板。

- 仅用标准库 `http.server`，默认只监听 127.0.0.1，不引入新依赖；
- 首次登录：校验 IMAP 授权码（只登录 + 只读选中收件箱）后注册本站账号，
  密码只存 PBKDF2 哈希，授权码加密保存（data/web_secret.key）；
- 再次登录：密码哈希匹配后校验授权码（与本机保存的密文一致则免联网，
  不一致则用新授权码走一次 IMAP 登录校验）；忘记本站密码时可用正确授权码重置；
- 登录后只看到自己邮箱（按账号隔离）的最近 N 个有记录日期，点击日期切换当天；
- 支持「同步邮件」（复用 cli.sync_accounts：采集 → 分类 → 落库 → 重算统计、
  生成智能解读、识别商机与评估风险）、待复核邮件在页面内一键人工确认、退出登录；
- 独立「商机」页（/opportunities）：查看客户跟进智能体识别出的商机、更新跟进
  状态与备注（POST /opportunities/update）、重新识别失败邮件（POST /followup/retry）；
- 独立「草稿」页（/drafts）：查看邮件生成智能体按需起草的回复草稿、编辑主题与正文
  （POST /drafts/update）、调整语气/意图重新生成（POST /drafts/generate）、下载 .eml
  （GET /drafts/eml）、删除（POST /drafts/delete）；只生成草稿，绝不发送邮件；
- 独立「风险」页（/risks）：查看风险评估智能体评出的风险等级、类型、依据与处置
  建议，可按等级筛选、重新评估单封（POST /risks/assess）与失败邮件
  （POST /risks/retry）；风险只作提示，不修改邮件分类；
- 会话：随机会话令牌放 HttpOnly + SameSite=Lax Cookie，库内只存摘要，7 天过期；
  POST 操作均校验由会话令牌与密钥派生的 CSRF 令牌；页面响应带 CSP 等安全头。
"""

from __future__ import annotations

import hmac
import html
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP as _SMTP_POLICY
from email.utils import formatdate
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import (
    cli,
    drafts_page,
    fetcher,
    html_report,
    opportunities_page,
    risks_page,
    store,
    webauth,
)
from .config import ConfigError, ConfigSnapshot, load
from .models import (
    DRAFT_TONES,
    LABELS,
    OPPORTUNITY_STAGES,
    RISK_LABELS,
    Account,
    EmailDraft,
    SyncOutcome,
    WebUser,
)

_LOG = logging.getLogger("mailwatch.web")

_COOKIE = "mw_session"
#: 「保存授权码 7 天」的设备令牌 Cookie：只存随机令牌，库内存摘要，不含授权码本身
_AUTH_COOKIE = "mw_auth"
#: 「30 天内免输入密码」的设备令牌 Cookie：只存随机令牌，库内存摘要，不含密码
_PASSWORD_COOKIE = "mw_pw"
_SESSION_TTL = timedelta(days=7)
#: 勾选「30 天内免输入密码」时的保持登录时长
_REMEMBER_SESSION_TTL = timedelta(days=30)
#: 勾选「保存授权码 7 天」时的免输入授权码时长
_AUTH_REMEMBER_TTL = timedelta(days=7)
#: 勾选「30 天内免输入密码」时的免输入密码时长
_PASSWORD_REMEMBER_TTL = timedelta(days=30)
_MAX_BODY = 128 * 1024
_MAX_OPP_NOTE = 500
_MAX_DRAFT_SUBJECT = 200
_MAX_DRAFT_BODY = 8000
_MIN_PASSWORD = 6
_MAX_PASSWORD = 128

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 支持的邮箱域名 → IMAP over SSL 服务器。配置里已存在的账号优先按 config.yaml 连接。
MAILBOX_PROVIDERS: dict[str, tuple[str, int]] = {
    "163.com": ("imap.163.com", 993),
    "126.com": ("imap.126.com", 993),
    "yeah.net": ("imap.yeah.net", 993),
    "qq.com": ("imap.qq.com", 993),
    "foxmail.com": ("imap.qq.com", 993),
    "vip.qq.com": ("imap.qq.com", 993),
    "gmail.com": ("imap.gmail.com", 993),
    "outlook.com": ("outlook.office365.com", 993),
    "hotmail.com": ("outlook.office365.com", 993),
    "live.com": ("outlook.office365.com", 993),
}

_LABEL_ZH = {"important": "重要", "notice": "通知", "promo": "推广", "spam": "垃圾"}

_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "img-src data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


def _e(value: object) -> str:
    """HTML 转义：所有进入页面的动态文本都必须经过这里。"""
    return html.escape("" if value is None else str(value), quote=True)


def _safe_text(value: object, limit: int = 180) -> str:
    """压缩空白并截断错误信息，避免把长堆栈或换行带进页面。"""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _safe_detail(exc: Exception) -> str:
    message = str(exc)
    return _safe_text(f"{type(exc).__name__}: {message}" if message else type(exc).__name__)


def _normalize_email(text: str) -> str:
    return text.strip().lower()


def _valid_email(text: str) -> bool:
    return len(text) <= 254 and bool(_EMAIL_RE.match(text))


def resolve_mailbox(email: str, snapshot: ConfigSnapshot) -> tuple[str, str, int, str] | None:
    """由邮箱地址确定 (账号名, IMAP 主机, 端口, 文件夹)；不支持的域名返回 None。

    已在 config.yaml 配置的邮箱沿用配置里的账号名与服务器（数据互通），
    其余邮箱以完整邮箱地址作为账号名，服务器按内置域名表选择。
    """
    target = _normalize_email(email)
    for account in snapshot.accounts:
        if account.username.strip().lower() == target:
            return account.name, account.host, account.port, account.folder
    domain = target.rsplit("@", 1)[-1] if "@" in target else ""
    provider = MAILBOX_PROVIDERS.get(domain)
    if provider is None:
        return None
    host, port = provider
    return target, host, port, "INBOX"


# ---------------------------------------------------------------------------
# 页面片段
# ---------------------------------------------------------------------------

_LOGIN_CSS = """
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body.auth-body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:28px 18px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;font-size:14px;line-height:1.6;color:#0f172a;background:radial-gradient(900px 520px at 8% 6%,#dbeafe 0%,rgba(219,234,254,0) 62%),radial-gradient(820px 520px at 94% 94%,#e0e7ff 0%,rgba(224,231,255,0) 58%),#eef2f7}
.auth-shell{display:grid;grid-template-columns:1.02fr 1fr;width:100%;max-width:1040px;min-width:0;min-height:660px;background:#fff;border-radius:28px;overflow:hidden;box-shadow:0 40px 90px -48px rgba(15,27,45,.55),0 2px 6px rgba(15,23,42,.05)}
.auth-brand,.auth-panel{min-width:0}
.auth-brand{position:relative;overflow:hidden;display:flex;flex-direction:column;justify-content:space-between;gap:28px;padding:42px 44px 36px;color:#fff;background:linear-gradient(152deg,#0f1b2d 0%,#152a45 52%,#1d4270 100%)}
.auth-brand::before{content:"";position:absolute;width:420px;height:420px;right:-170px;top:-150px;border-radius:50%;background:radial-gradient(circle,rgba(96,165,250,.34),rgba(96,165,250,0) 68%);pointer-events:none}
.auth-brand::after{content:"";position:absolute;width:340px;height:340px;left:-140px;bottom:-170px;border-radius:50%;background:radial-gradient(circle,rgba(56,189,248,.22),rgba(56,189,248,0) 70%);pointer-events:none}
.brand-row{position:relative;display:flex;align-items:center;gap:12px}
.brand-logo{width:40px;height:40px;border-radius:12px;display:flex;align-items:center;justify-content:center;background:linear-gradient(135deg,#3b82f6,#1d4ed8);box-shadow:0 10px 22px -10px rgba(59,130,246,.9);flex:none}
.brand-logo svg{width:21px;height:21px;stroke:#fff;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.brand-word{font-size:19px;font-weight:750;letter-spacing:.02em}
.brand-tag{font-size:11px;letter-spacing:.16em;color:#93b4d8;font-weight:600;margin-top:1px}
.brand-copy{position:relative}
.brand-eyebrow{font-size:11.5px;letter-spacing:.18em;color:#8fb3d9;font-weight:650}
.brand-headline{margin:12px 0 14px;font-size:38px;line-height:1.28;font-weight:750;letter-spacing:-.01em}
.brand-headline em{font-style:normal;color:#7dd3fc}
.brand-desc{margin:0;max-width:400px;font-size:14px;line-height:1.8;color:rgba(219,231,245,.82)}
.brand-points{position:relative;list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:12px}
.brand-points li{display:flex;align-items:flex-start;gap:10px;font-size:13px;color:#dbe7f5}
.brand-points .dot{flex:none;width:20px;height:20px;margin-top:1px;border-radius:50%;display:flex;align-items:center;justify-content:center;background:rgba(125,211,252,.14);border:1px solid rgba(125,211,252,.28)}
.brand-points .dot svg{width:11px;height:11px;stroke:#7dd3fc;fill:none;stroke-width:2.6;stroke-linecap:round;stroke-linejoin:round}
.brand-foot{position:relative;display:flex;align-items:center;gap:8px;font-size:11.5px;color:#8ba4c2;border-top:1px solid rgba(255,255,255,.1);padding-top:16px}
.auth-panel{display:flex;flex-direction:column;justify-content:center;padding:46px 46px 40px;background:#fff}
.form-eyebrow{font-size:11.5px;letter-spacing:.16em;font-weight:700;color:#3b6ea8}
.auth-form h2{margin:8px 0 4px;font-size:26px;font-weight:750;letter-spacing:-.01em}
.form-sub{margin:0 0 18px;font-size:13px;color:#64748b}
.field{display:block;margin-top:14px}
.field-label{display:block;margin-bottom:6px;font-size:12.5px;font-weight:600;color:#334155}
.control{display:block;position:relative}
.control>svg{position:absolute;left:13px;top:50%;transform:translateY(-50%);width:18px;height:18px;stroke:#94a3b8;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;pointer-events:none}
.control input{width:100%;height:46px;padding:0 14px 0 40px;border:1px solid #dbe3ee;border-radius:12px;background:#f8fafc;font:inherit;font-size:14px;color:#0f172a;outline:none;transition:border-color .15s ease,box-shadow .15s ease,background .15s ease}
.control input::placeholder{color:#9aa8b9}
.control input:hover{border-color:#c7d3e3}
.control input:focus{border-color:#2563eb;background:#fff;box-shadow:0 0 0 4px rgba(37,99,235,.12)}
.code-tip{margin-top:14px;padding:9px 12px;border:1px dashed #d7e0ec;border-radius:10px;background:#f8fafc;font-size:12px;line-height:1.7;color:#64748b}
.code-tip strong{color:#475569;font-weight:600}
.remember-row{display:flex;flex-direction:column;gap:8px;margin-top:14px}
.remember-opt{display:flex;align-items:center;gap:8px;font-size:12.5px;color:#334155;cursor:pointer;user-select:none}
.remember-opt input{width:15px;height:15px;margin:0;accent-color:#2563eb;flex:none}
.saved-hint{margin-top:10px;padding:9px 12px;border:1px solid #bbf7d0;border-radius:10px;background:#f0fdf4;font-size:12px;line-height:1.7;color:#166534}
.btn-primary{margin-top:18px;width:100%;height:48px;border:0;border-radius:12px;display:flex;align-items:center;justify-content:center;gap:8px;background:linear-gradient(135deg,#2563eb,#1d4ed8);color:#fff;font:inherit;font-size:15px;font-weight:650;cursor:pointer;box-shadow:0 16px 28px -16px rgba(37,99,235,.9);transition:transform .15s ease,box-shadow .15s ease,opacity .15s ease}
.btn-primary:hover{transform:translateY(-1px);box-shadow:0 18px 30px -14px rgba(37,99,235,.95)}
.btn-primary:focus-visible{outline:2px solid #2563eb;outline-offset:3px}
.btn-primary:disabled{opacity:.72;cursor:progress;transform:none}
.btn-primary svg{width:17px;height:17px;stroke:#fff;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;flex:none}
.form-foot{margin:16px 0 0;font-size:12px;line-height:1.7;color:#94a3b8;text-align:center}
.flash{display:flex;align-items:flex-start;gap:8px;margin:0 0 12px;padding:10px 12px;border-radius:10px;font-size:12.5px;line-height:1.6;border:1px solid #dbe6f4;background:#f5f9ff;color:#1e3a5f;word-break:break-word}
.flash-err{background:#fef2f2;border-color:#fecaca;color:#991b1b}
.flash-ok{background:#f0fdf4;border-color:#bbf7d0;color:#166534}
.flash-warn{background:#fffbeb;border-color:#fde68a;color:#92400e}
@media (max-width:880px){.auth-shell{grid-template-columns:1fr;max-width:520px;min-height:0}.auth-brand{padding:26px 26px 24px;gap:16px}.brand-points,.brand-foot{display:none}.brand-headline{font-size:26px;margin:8px 0 6px}.brand-desc{font-size:13px}.auth-panel{padding:26px 24px 30px}.auth-form h2{font-size:22px}}
"""

_LOGIN_JS = """
(function () {
  var form = document.querySelector("form.auth-form");
  if (!form) return;
  form.addEventListener("submit", function () {
    var btn = form.querySelector('button[type="submit"]');
    if (btn) {
      btn.disabled = true;
      btn.textContent = "正在校验…";
    }
  });
})();
"""

_CHECK_SVG = '<svg viewBox="0 0 24 24"><path d="m5 12 5 5 9-10"/></svg>'


def _render_flash(text: str, level: str = "info") -> str:
    if not text:
        return ""
    lvl = level if level in ("ok", "warn", "err", "info") else "info"
    role = "alert" if lvl in ("err", "warn") else "status"
    return f'<div class="flash flash-{lvl}" role="{role}">{_e(text)}</div>'


def render_login(
    *,
    email: str = "",
    error: str = "",
    notice: str = "",
    saved_auth_email: str = "",
    saved_auth_until: str = "",
    saved_password_email: str = "",
    saved_password_until: str = "",
) -> str:
    """登录页：邮箱账号 + 密码 + IMAP 授权码 + 两个记住选项；只回填邮箱，密码与授权码永不回显。"""
    alerts = _render_flash(error, "err") + _render_flash(notice, "info")
    saved_password = bool(saved_password_email)
    saved_auth = bool(saved_auth_email)
    if not email:
        email = saved_password_email or saved_auth_email
    password_required = "" if saved_password else " required"
    password_placeholder = (
        "已保存登录，可留空" if saved_password else "邮箱登录密码"
    )
    auth_required = "" if saved_auth else " required"
    auth_placeholder = "已保存授权码，可留空" if saved_auth else "IMAP 授权码（不是登录密码）"
    hints = []
    if saved_password:
        hints.append(
            f'<div class="saved-hint">已为此设备保存登录状态（{_e(saved_password_email)}），'
            f"{_e(saved_password_until)} 前登录可留空密码。</div>"
        )
    if saved_auth:
        hints.append(
            f'<div class="saved-hint">已为此设备保存授权码（{_e(saved_auth_email)}），'
            f"{_e(saved_auth_until)} 前登录可留空授权码。</div>"
        )
    saved_hint = "".join(hints)
    remember_login_checked = " checked" if saved_password else ""
    remember_auth_checked = " checked" if saved_auth else ""
    points = "".join(
        f'<li><span class="dot">{_CHECK_SVG}</span>{_e(text)}</li>'
        for text in (
            "只读采集，不改动、不删除邮箱里的任何邮件",
            "规则 + 通义千问混合分类，拿不准的邮件交给你确认",
            "近 5 天可视化日报，点哪一天看哪一天的完整情况",
        )
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 · MailWatch 邮箱看板</title>
<style>{_LOGIN_CSS}</style>
</head>
<body class="auth-body">
<main class="auth-shell">
  <section class="auth-brand" aria-label="产品介绍">
    <div class="brand-row">
      <span class="brand-logo" aria-hidden="true"><svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="3"/><path d="m4 7 8 6 8-6"/></svg></span>
      <div><div class="brand-word">MailWatch</div><div class="brand-tag">MAIL MONITOR</div></div>
    </div>
    <div class="brand-copy">
      <div class="brand-eyebrow">PERSONAL MAIL DASHBOARD</div>
      <h1 class="brand-headline">登录邮箱，<br>看见每天的<em>重要邮件</em>。</h1>
      <p class="brand-desc">只读采集你的邮箱，用规则与大模型自动分类，把每日概览和近 5 天日报集中在一个页面里。</p>
    </div>
    <ul class="brand-points">{points}</ul>
    <div class="brand-foot">本机运行 · 授权码加密保存 · 报表不含任何凭证</div>
  </section>
  <section class="auth-panel">
    <form class="auth-form" method="post" action="/login" autocomplete="on">
      <div class="form-eyebrow">SIGN IN</div>
      <h2>进入我的邮箱看板</h2>
      <p class="form-sub">填写邮箱账号、密码和授权码，首次登录将自动创建你的专属看板。</p>
      {alerts}
      <label class="field">
        <span class="field-label">邮箱账号</span>
        <span class="control">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="3"/><path d="m4 7 8 6 8-6"/></svg>
          <input name="email" type="email" value="{_e(email)}" placeholder="name@163.com" maxlength="254" autocomplete="username" autocapitalize="off" spellcheck="false" required autofocus>
        </span>
      </label>
      <label class="field">
        <span class="field-label">密码</span>
        <span class="control">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="10" width="16" height="10" rx="2.5"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/><path d="M12 14v2.5"/></svg>
          <input name="password" type="password" placeholder="{_e(password_placeholder)}" maxlength="128" autocomplete="current-password"{password_required}>
        </span>
      </label>
      <label class="field">
        <span class="field-label">授权码</span>
        <span class="control">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="8" cy="12" r="3.5"/><path d="M11.5 12H21M17 12v3M20 12v2"/></svg>
          <input name="auth_code" type="password" placeholder="{_e(auth_placeholder)}" maxlength="128" autocomplete="off" spellcheck="false"{auth_required}>
        </span>
      </label>
      {saved_hint}
      <div class="remember-row">
        <label class="remember-opt"><input type="checkbox" name="remember_login" value="1"{remember_login_checked}> 30 天内免输入密码（本机记住登录 30 天）</label>
        <label class="remember-opt"><input type="checkbox" name="remember_auth" value="1"{remember_auth_checked}> 保存授权码 7 天（7 天内免输入授权码）</label>
      </div>
      <div class="code-tip"><strong>授权码在哪？</strong>163 / 126 / QQ 邮箱登录网页版 → 设置 → 开启 IMAP 服务并生成授权码。授权码只用于本机校验与同步邮件。</div>
      <button class="btn-primary" type="submit">登录并进入看板<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button>
      <p class="form-foot">支持 163 / 126 / yeah.net / QQ / Foxmail / Gmail / Outlook 邮箱<br>密码仅以哈希形式保存在本机，用于保护你的看板</p>
    </form>
  </section>
</main>
<script>{_LOGIN_JS}</script>
</body>
</html>
"""


def _message_page(title: str, message: str) -> str:
    """错误/提示页（403、404、500 等），样式与看板保持同一套配色。"""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)} · MailWatch</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:#eef2f7;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;color:#0f172a;font-size:14px;line-height:1.7}}
.box{{max-width:440px;width:100%;padding:30px 30px 26px;background:#fff;border:1px solid #e4e9f1;border-radius:20px;box-shadow:0 24px 60px -36px rgba(15,27,45,.5);text-align:center}}
.mark{{width:44px;height:44px;margin:0 auto 12px;border-radius:13px;display:flex;align-items:center;justify-content:center;background:linear-gradient(135deg,#3b82f6,#1d4ed8);color:#fff;font-weight:750;font-size:18px}}
h1{{margin:0 0 6px;font-size:20px;font-weight:750}}
p{{margin:0 0 18px;color:#64748b;font-size:13px;word-break:break-word}}
a{{display:inline-flex;align-items:center;justify-content:center;height:40px;padding:0 22px;border-radius:999px;background:#2563eb;color:#fff;text-decoration:none;font-weight:600;font-size:13px}}
a:hover{{background:#1d4ed8}}
</style>
</head>
<body>
<main class="box">
  <div class="mark" aria-hidden="true">M</div>
  <h1>{_e(title)}</h1>
  <p>{_e(message)}</p>
  <a href="/">返回首页</a>
</main>
</body>
</html>
"""


def _render_topbar(
    user: WebUser,
    csrf: str,
    *,
    active: str = "dashboard",
    opportunity_count: int = 0,
    risk_count: int = 0,
) -> str:
    email = _e(user.email)
    count_badge = (
        f'<span class="topbar-count">{int(opportunity_count)}</span>' if opportunity_count > 0 else ""
    )
    risk_badge = (
        f'<span class="topbar-count topbar-count-risk">{int(risk_count)}</span>'
        if risk_count > 0
        else ""
    )
    return (
        '<nav class="topbar" aria-label="账号与操作">'
        '<div class="topbar-brand"><span class="brand-dot" aria-hidden="true"></span>'
        '<span class="brand-text">MAILWATCH</span>'
        '<span class="brand-sub">我的邮箱看板</span></div>'
        '<div class="topbar-actions">'
        '<span class="topbar-nav">'
        f'<a class="topbar-link{" active" if active == "dashboard" else ""}" href="/">看板</a>'
        f'<a class="topbar-link{" active" if active == "opportunities" else ""}" href="/opportunities">商机{count_badge}</a>'
        f'<a class="topbar-link{" active" if active == "risks" else ""}" href="/risks">风险{risk_badge}</a>'
        f'<a class="topbar-link{" active" if active == "drafts" else ""}" href="/drafts">草稿</a>'
        "</span>"
        f'<span class="user-chip" title="当前登录邮箱：{email}">{email}</span>'
        '<form class="inline-form" method="post" action="/sync" data-sync>'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        '<button class="btn-sync" type="submit" title="立即拉取新邮件并分类，刷新近 5 天日报">同步邮件</button>'
        "</form>"
        '<form class="inline-form" method="post" action="/logout">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        '<button class="btn-ghost" type="submit">退出登录</button>'
        "</form>"
        "</div></nav>"
    )


# ---------------------------------------------------------------------------
# 同步与提示文案
# ---------------------------------------------------------------------------


def _flash_pack(level: str, text: str) -> str:
    return f"{level}|{text}"


def _flash_split(raw: str) -> tuple[str, str]:
    if not raw:
        return "info", ""
    level, sep, text = raw.partition("|")
    if not sep:
        return "info", raw
    return (level, text) if level in ("ok", "warn", "err", "info") else ("info", text)


def _with_insight_note(text: str, level: str, outcome: SyncOutcome) -> tuple[str, str]:
    """把智能解读与商机识别的产出追加到同步提示末尾（不泄露任何凭证）。"""
    parts: list[str] = []
    if outcome.insights_generated:
        parts.append(f"智能解读新生成 {outcome.insights_generated} 封")
    if outcome.insights_failed:
        parts.append(f"智能解读失败 {outcome.insights_failed} 封")
    if outcome.opportunities_found:
        parts.append(f"新识别商机 {outcome.opportunities_found} 条")
    if outcome.opportunities_failed:
        parts.append(f"商机识别失败 {outcome.opportunities_failed} 封")
    if outcome.risks_assessed:
        risk_part = f"风险评估 {outcome.risks_assessed} 封"
        if outcome.risks_high:
            risk_part += f"（高风险 {outcome.risks_high}）"
        parts.append(risk_part)
    if outcome.risks_failed:
        parts.append(f"风险评估失败 {outcome.risks_failed} 封")
    errors: list[str] = []
    if outcome.insight_error:
        errors.append(f"智能解读未完成：{_safe_text(outcome.insight_error, 90)}")
    if outcome.opportunity_error:
        errors.append(f"商机识别未完成：{_safe_text(outcome.opportunity_error, 90)}")
    if outcome.risk_error:
        errors.append(f"风险评估未完成：{_safe_text(outcome.risk_error, 90)}")
    if parts:
        suffix = "；".join(parts)
        if errors:
            suffix += "；" + "；".join(errors)
        return level, f"{text.rstrip('。')}；{suffix}。"
    if errors:
        return ("warn" if level == "ok" else level), f"{text.rstrip('。')}；{'；'.join(errors)}。"
    return level, text


def _format_sync_outcome(outcome: SyncOutcome) -> tuple[str, str]:
    """把一次同步结果转成 (提示级别, 文案)，不包含任何凭证。"""
    if outcome.exit_code == 0:
        if outcome.inserted > 0:
            dates = "、".join(outcome.dates)
            suffix = f"；已更新 {dates} 的日报统计" if dates else ""
            return _with_insight_note(
                f"同步完成：拉取 {outcome.fetched} 封，新增 {outcome.inserted} 封{suffix}。",
                "ok",
                outcome,
            )
        if outcome.fetched == 0:
            return _with_insight_note("同步完成：暂无新邮件。", "ok", outcome)
        return _with_insight_note(
            f"同步完成：拉取 {outcome.fetched} 封，均已入库（新增 0 封）。", "ok", outcome
        )
    first = _safe_text(outcome.errors[0]) if outcome.errors else "未知错误"
    if outcome.fetched > 0 or outcome.inserted > 0:
        return _with_insight_note(
            f"同步部分完成：拉取 {outcome.fetched} 封，新增 {outcome.inserted} 封，"
            f"失败 {outcome.failed} 项。首个问题：{first}",
            "warn",
            outcome,
        )
    return _with_insight_note(f"同步失败（{outcome.failed} 项）：{first}", "err", outcome)


def _run_web_sync(
    root: Path,
    snapshot: ConfigSnapshot,
    account: Account,
    date: str,
) -> tuple[str, str]:
    """执行一次只针对当前用户的同步；锁冲突/网络/配置异常都转成页面提示。"""
    try:
        with cli.FileLock(root / "logs" / "mailwatch.lock"):
            outcome = cli.sync_accounts(root, snapshot, date, [account.name])
    except RuntimeError as exc:
        if "已有实例正在运行" in str(exc):
            return "warn", "已有同步任务正在运行，请稍后再试。"
        return "err", f"同步失败：{_safe_text(exc)}"
    except ConfigError as exc:
        return "err", f"同步失败（配置错误）：{_safe_text(exc)}"
    except Exception as exc:  # noqa: BLE001 - 页面统一转提示，不把异常直接抛给浏览器
        _LOG.error("Web 同步失败：%s: %s", type(exc).__name__, exc)
        return "err", f"同步失败：{_safe_detail(exc)}"
    return _format_sync_outcome(outcome)


def build_reply_eml(draft: EmailDraft, mail, *, from_email: str) -> bytes:
    """把回复草稿导出为标准 .eml 字节（CRLF 行尾；仅本地生成，不连接邮件服务器）。"""

    def _header(value: object) -> str:
        return " ".join(str(value or "").split())

    message = EmailMessage()
    message["From"] = _header(from_email)
    message["To"] = _header(mail.sender)
    message["Subject"] = _header(draft.subject)
    message["Date"] = formatdate(localtime=True)
    message.set_content(draft.body, charset="utf-8")
    return message.as_bytes(policy=_SMTP_POLICY)


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------


class _BadRequest(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class _Auth:
    """一次请求的登录上下文。token / key 只在内存中使用，repr 不输出。"""

    token: str = field(repr=False)
    token_hash: str
    user: WebUser
    key: bytes = field(repr=False)
    csrf: str = ""


SnapshotLoader = Callable[[], ConfigSnapshot]
VerifyLogin = Callable[[Account], None]
Clock = Callable[[], datetime]


class MailWatchServer(ThreadingHTTPServer):
    """带上下文（项目根目录、配置加载器、登录校验函数、时钟）的 HTTP 服务器。"""

    daemon_threads = True
    # Windows 上 SO_REUSEADDR 允许两个进程同时监听同一端口，关闭以免误判端口占用
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        address: tuple[str, int],
        root: Path,
        *,
        days: int = 5,
        snapshot_loader: SnapshotLoader | None = None,
        verify_login: VerifyLogin | None = None,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(address, MailWatchHandler)
        self.root = root
        self.days = days
        self.load_snapshot: SnapshotLoader = snapshot_loader or (lambda: load(root))
        self.verify_login: VerifyLogin = verify_login or (
            lambda account: fetcher.check_login(account)
        )
        self.clock: Clock = clock or (lambda: datetime.now(timezone.utc))


class MailWatchHandler(BaseHTTPRequestHandler):
    server: MailWatchServer
    protocol_version = "HTTP/1.1"
    _status = 0

    # -- 基础设施 ---------------------------------------------------------

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - 覆盖基类签名
        _LOG.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:  # noqa: N802 - 基类约定
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - 基类约定
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        started = time.perf_counter()
        path = urllib.parse.urlsplit(self.path).path
        try:
            if method == "GET":
                if path == "/":
                    self._get_dashboard()
                elif path == "/opportunities":
                    self._get_opportunities()
                elif path == "/risks":
                    self._get_risks()
                elif path == "/drafts":
                    self._get_drafts()
                elif path == "/drafts/eml":
                    self._get_draft_eml()
                elif path == "/login":
                    self._get_login()
                elif path == "/favicon.ico":
                    self._send(204, b"", "image/x-icon")
                else:
                    self._not_found()
            else:
                if path == "/login":
                    self._post_login()
                elif path == "/logout":
                    self._post_logout()
                elif path == "/sync":
                    self._post_sync()
                elif path == "/review":
                    self._post_review()
                elif path == "/insights":
                    self._post_insights()
                elif path == "/opportunities/update":
                    self._post_opportunity_update()
                elif path == "/followup/retry":
                    self._post_followup_retry()
                elif path == "/risks/assess":
                    self._post_risk_assess()
                elif path == "/risks/retry":
                    self._post_risk_retry()
                elif path == "/drafts/generate":
                    self._post_draft_generate()
                elif path == "/drafts/update":
                    self._post_draft_update()
                elif path == "/drafts/delete":
                    self._post_draft_delete()
                else:
                    self._not_found()
        except _BadRequest as exc:
            self._send_html(exc.status, _message_page("请求无法处理", exc.message))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ConfigError as exc:
            _LOG.error("页面请求遇到配置错误：%s", exc)
            self._send_html(
                500, _message_page("配置异常", f"{exc}。请先运行 mailwatch doctor 检查配置。")
            )
        except Exception as exc:  # noqa: BLE001 - 兜底，避免线程异常直接断开连接
            _LOG.error("请求处理失败：%s: %s", type(exc).__name__, exc)
            try:
                self._send_html(500, _message_page("服务暂时不可用", "处理请求时出现内部错误，请稍后重试。"))
            except Exception:  # noqa: BLE001 - 连接已断开时忽略
                pass
        finally:
            _LOG.info(
                "http",
                extra={
                    "fields": {
                        "method": method,
                        "path": path,
                        "status": getattr(self, "_status", 0),
                        "ms": int((time.perf_counter() - started) * 1000),
                    }
                },
            )

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        headers: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._status = int(status)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _send_html(
        self,
        status: int,
        text: str,
        headers: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._send(status, text.encode("utf-8"), "text/html; charset=utf-8", headers)

    def _redirect(self, location: str, headers: list[tuple[str, str]] | None = None) -> None:
        body = (
            '<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            f'<meta http-equiv="refresh" content="0;url={_e(location)}">'
            f'<a href="{_e(location)}">继续</a></html>'
        )
        self._send(303, body.encode("utf-8"), "text/html; charset=utf-8", [("Location", location), *(headers or [])])

    def _not_found(self) -> None:
        self._send_html(404, _message_page("页面不存在", "你访问的地址不存在，可能链接已失效。"))

    def _bad_csrf(self) -> None:
        self._send_html(
            403,
            _message_page("请求被拒绝", "页面已过期或请求来源无效，请返回看板刷新后重试。"),
        )

    def _read_form(self) -> dict[str, str]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise _BadRequest(400, "请求格式非法。") from exc
        if length < 0:
            raise _BadRequest(400, "请求格式非法。")
        if length > _MAX_BODY:
            raise _BadRequest(413, "请求内容过大。")
        raw = self.rfile.read(length) if length else b""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _BadRequest(400, "请求编码应为 UTF-8。") from exc
        parsed = urllib.parse.parse_qs(text, keep_blank_values=True)
        return {key: values[0] for key, values in parsed.items() if values}

    def _connect(self, snapshot: ConfigSnapshot) -> sqlite3.Connection:
        return store.connect(self.server.root / snapshot.config["database"]["path"])

    # -- 会话 -------------------------------------------------------------

    def _cookie_value(self, name: str) -> str:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except CookieError:
            return ""
        morsel = cookie.get(name)
        return morsel.value if morsel is not None else ""

    def _cookie_token(self) -> str:
        return self._cookie_value(_COOKIE)

    def _auth_cookie_token(self) -> str:
        return self._cookie_value(_AUTH_COOKIE)

    def _password_cookie_token(self) -> str:
        return self._cookie_value(_PASSWORD_COOKIE)

    def _saved_device_user(
        self, conn: sqlite3.Connection, token: str, *, kind: str
    ) -> tuple[WebUser, datetime] | None:
        """校验设备令牌（kind="auth" 授权码记忆 / "password" 密码记忆）：有效返回 (用户, 到期时间)。"""
        if not token:
            return None
        try:
            token_hash = webauth.session_token_hash(token)
        except UnicodeEncodeError:
            return None
        if kind == "password":
            record = store.get_password_remember(conn, token_hash)
            delete = store.delete_password_remember
        else:
            record = store.get_auth_remember(conn, token_hash)
            delete = store.delete_auth_remember
        if record is None:
            return None
        now = self.server.clock()
        if record.expires_at is not None and record.expires_at <= now:
            delete(conn, token_hash)
            return None
        user = store.get_web_user(conn, record.user_id)
        if user is None:
            return None
        return user, record.expires_at

    def _resolve_auth(self, conn: sqlite3.Connection) -> _Auth | None:
        token = self._cookie_token()
        if not token:
            return None
        try:
            token_hash = webauth.session_token_hash(token)
        except UnicodeEncodeError:
            return None
        session = store.get_web_session(conn, token_hash)
        if session is None:
            return None
        now = self.server.clock()
        if session.expires_at is not None and session.expires_at <= now:
            store.delete_web_session(conn, token_hash)
            return None
        user = store.get_web_user(conn, session.user_id)
        if user is None:
            return None
        key = webauth.load_or_create_key(self.server.root)
        return _Auth(
            token=token,
            token_hash=token_hash,
            user=user,
            key=key,
            csrf=webauth.csrf_token(token, key),
        )

    def _set_cookie_header(
        self, token: str, ttl: timedelta = _SESSION_TTL
    ) -> tuple[str, str]:
        return (
            "Set-Cookie",
            f"{_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={int(ttl.total_seconds())}",
        )

    def _set_auth_cookie_header(self, token: str) -> tuple[str, str]:
        return (
            "Set-Cookie",
            f"{_AUTH_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={int(_AUTH_REMEMBER_TTL.total_seconds())}",
        )

    def _clear_auth_cookie_header(self) -> tuple[str, str]:
        return (
            "Set-Cookie",
            f"{_AUTH_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
        )

    def _set_password_cookie_header(self, token: str) -> tuple[str, str]:
        return (
            "Set-Cookie",
            f"{_PASSWORD_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={int(_PASSWORD_REMEMBER_TTL.total_seconds())}",
        )

    def _clear_password_cookie_header(self) -> tuple[str, str]:
        return (
            "Set-Cookie",
            f"{_PASSWORD_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
        )

    # -- 登录 / 退出 -------------------------------------------------------

    def _get_login(self) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        notice = "已退出登录，本机会话已清除。" if query.get("bye") == ["1"] else ""
        snapshot = self.server.load_snapshot()
        saved_email = ""
        saved_until = ""
        saved_pw_email = ""
        saved_pw_until = ""
        conn = self._connect(snapshot)
        try:
            if self._resolve_auth(conn) is not None:
                self._redirect("/")
                return
            saved = self._saved_device_user(
                conn, self._auth_cookie_token(), kind="auth"
            )
            if saved is not None:
                saved_email = saved[0].email
                saved_until = saved[1].strftime("%Y-%m-%d")
            saved_pw = self._saved_device_user(
                conn, self._password_cookie_token(), kind="password"
            )
            if saved_pw is not None:
                saved_pw_email = saved_pw[0].email
                saved_pw_until = saved_pw[1].strftime("%Y-%m-%d")
        finally:
            conn.close()
        self._send_html(
            200,
            render_login(
                notice=notice,
                saved_auth_email=saved_email,
                saved_auth_until=saved_until,
                saved_password_email=saved_pw_email,
                saved_password_until=saved_pw_until,
            ),
        )

    def _authenticate(
        self,
        conn: sqlite3.Connection,
        snapshot: ConfigSnapshot,
        key: bytes,
        email: str,
        password: str,
        auth_code: str,
        *,
        auth_remembered: bool = False,
        password_remembered: bool = False,
    ) -> tuple[WebUser | None, str, str, bool]:
        """校验登录：返回 (用户, 错误, 提示, 是否本次新注册)。

        auth_remembered 为 True 表示本设备已保存该邮箱授权码（7 天内有效），
        本次未提交授权码即可继续；password_remembered 为 True 表示本设备已保存
        登录状态（30 天内有效），本次未提交密码即可继续。二者都只在本机已保存
        有效令牌时由登录入口传入，未提交的字段不会放宽其它校验。
        """
        mailbox = resolve_mailbox(email, snapshot)
        if mailbox is None:
            return (
                None,
                "暂不支持该邮箱域名：支持 163 / 126 / yeah.net / QQ / Foxmail / Gmail / Outlook。",
                "",
                False,
            )
        account_name, host, port, folder = mailbox
        user = store.get_web_user_by_email(conn, email)

        if user is None:
            account = Account(
                name=account_name,
                host=host,
                port=port,
                username=email,
                folder=folder,
                token=auth_code,
            )
            try:
                self.server.verify_login(account)
            except Exception as exc:  # noqa: BLE001 - 授权码校验失败转页面提示
                detail = _safe_detail(exc)
                return (
                    None,
                    f"授权码校验失败：{detail}。请确认网络正常、邮箱已开启 IMAP 服务，"
                    "并填写授权码（不是邮箱登录密码）。",
                    "",
                    False,
                )
            try:
                user_id = store.create_web_user(
                    conn,
                    email=email,
                    password_hash=webauth.hash_password(password),
                    account_name=account_name,
                    imap_host=host,
                    imap_port=port,
                    imap_folder=folder,
                    token_blob=webauth.encrypt_secret(auth_code, key),
                )
            except sqlite3.IntegrityError:
                return None, "该邮箱刚完成注册，请重新点击登录。", "", False
            return (
                store.get_web_user(conn, user_id),
                "",
                "首次登录成功：已创建你的专属看板，点击「同步邮件」可拉取最新邮件。",
                True,
            )

        account = Account(
            name=user.account_name,
            host=user.imap_host,
            port=user.imap_port,
            username=user.email,
            folder=user.imap_folder,
            token=auth_code,
        )
        if password_remembered and not password:
            password_ok = True
        else:
            password_ok = webauth.verify_password(password, user.password_hash)
        if password_ok:
            if not auth_code:
                if auth_remembered:
                    return user, "", "", False
                return None, "请输入 IMAP 授权码。", "", False
            stored_code = ""
            try:
                stored_code = webauth.decrypt_secret(user.token_blob, key)
            except webauth.InvalidToken:
                stored_code = ""
            if stored_code and hmac.compare_digest(stored_code, auth_code):
                return user, "", "", False
            try:
                self.server.verify_login(account)
            except Exception as exc:  # noqa: BLE001
                return None, f"授权码不正确：{_safe_detail(exc)}。", "", False
            store.update_web_user_credentials(
                conn, user.id, token_blob=webauth.encrypt_secret(auth_code, key)
            )
            return store.get_web_user(conn, user.id), "", "授权码已更新。", False

        # 密码不匹配：授权码能通过 IMAP 校验说明是邮箱本人，允许重置本站登录密码
        if not auth_code:
            return None, "邮箱账号、密码或授权码不正确（首次登录请填写正确的 IMAP 授权码）。", "", False
        try:
            self.server.verify_login(account)
        except Exception:  # noqa: BLE001 - 不区分具体原因，避免泄露账号是否存在
            return None, "邮箱账号、密码或授权码不正确（首次登录请填写正确的 IMAP 授权码）。", "", False
        store.update_web_user_credentials(
            conn,
            user.id,
            password_hash=webauth.hash_password(password),
            token_blob=webauth.encrypt_secret(auth_code, key),
        )
        return (
            store.get_web_user(conn, user.id),
            "",
            "已通过授权码验证，并把本站登录密码更新为本次输入的密码。",
            False,
        )

    def _post_login(self) -> None:
        form = self._read_form()
        email = _normalize_email(form.get("email", ""))
        password = form.get("password", "")
        auth_code = form.get("auth_code", "").strip()
        remember_login = form.get("remember_login") in ("1", "on", "true", "yes")
        remember_auth = form.get("remember_auth") in ("1", "on", "true", "yes")

        error = ""
        if not email or not _valid_email(email):
            error = "请输入正确的邮箱账号，例如 name@163.com。"
        elif password and len(password) < _MIN_PASSWORD:
            error = f"密码至少 {_MIN_PASSWORD} 位。"
        elif password and len(password) > _MAX_PASSWORD:
            error = f"密码最多 {_MAX_PASSWORD} 位。"
        if error:
            self._send_html(400, render_login(email=email, error=error))
            return

        snapshot = self.server.load_snapshot()
        key = webauth.load_or_create_key(self.server.root)
        conn = self._connect(snapshot)
        try:
            now = self.server.clock()
            store.purge_expired_web_sessions(conn, now.isoformat())
            store.purge_expired_auth_remembers(conn, now.isoformat())
            store.purge_expired_password_remembers(conn, now.isoformat())

            # 本设备已保存的「授权码 7 天」令牌
            old_auth_token = self._auth_cookie_token()
            old_auth_hash = ""
            if old_auth_token:
                try:
                    old_auth_hash = webauth.session_token_hash(old_auth_token)
                except UnicodeEncodeError:
                    old_auth_hash = ""
            saved = self._saved_device_user(conn, old_auth_token, kind="auth")

            # 本设备已保存的「密码 30 天」令牌
            old_pw_token = self._password_cookie_token()
            old_pw_hash = ""
            if old_pw_token:
                try:
                    old_pw_hash = webauth.session_token_hash(old_pw_token)
                except UnicodeEncodeError:
                    old_pw_hash = ""
            saved_pw = self._saved_device_user(conn, old_pw_token, kind="password")

            password_remembered = False
            if not password:
                if saved_pw is None:
                    self._send_html(400, render_login(email=email, error="请输入密码。"))
                    return
                if saved_pw[0].email.strip().lower() != email:
                    self._send_html(
                        400,
                        render_login(
                            email=email,
                            error="该设备已保存其他邮箱的登录状态，请输入当前邮箱的密码。",
                        ),
                    )
                    return
                password_remembered = True

            auth_remembered = False
            if not auth_code:
                if saved is None:
                    self._send_html(400, render_login(email=email, error="请输入 IMAP 授权码。"))
                    return
                if saved[0].email.strip().lower() != email:
                    self._send_html(
                        400,
                        render_login(
                            email=email,
                            error="该设备已保存其他邮箱的授权码，请输入当前邮箱的 IMAP 授权码。",
                        ),
                    )
                    return
                auth_remembered = True
            elif len(auth_code) > _MAX_PASSWORD:
                self._send_html(
                    400, render_login(email=email, error="授权码过长，请检查是否填写正确。")
                )
                return

            user, error, notice, _created = self._authenticate(
                conn,
                snapshot,
                key,
                email,
                password,
                auth_code,
                auth_remembered=auth_remembered,
                password_remembered=password_remembered,
            )
            if user is None:
                self._send_html(401, render_login(email=email, error=error))
                return

            token = webauth.new_session_token()
            token_hash = webauth.session_token_hash(token)
            session_ttl = _REMEMBER_SESSION_TTL if remember_login else _SESSION_TTL
            store.create_web_session(
                conn,
                token_hash=token_hash,
                user_id=user.id,
                created_at=now.isoformat(),
                expires_at=(now + session_ttl).isoformat(),
            )
            store.touch_web_user_login(conn, user.id)
            if notice:
                store.set_web_session_flash(
                    conn, token_hash, _flash_pack("ok", notice)
                )

            cookie_headers = [self._set_cookie_header(token, session_ttl)]

            # 「30 天内免输入密码」：勾选则轮换并保存设备令牌，不勾选则清除旧令牌
            if remember_login:
                if old_pw_hash:
                    store.delete_password_remember(conn, old_pw_hash)
                pw_token = webauth.new_session_token()
                store.create_password_remember(
                    conn,
                    token_hash=webauth.session_token_hash(pw_token),
                    user_id=user.id,
                    created_at=now.isoformat(),
                    expires_at=(now + _PASSWORD_REMEMBER_TTL).isoformat(),
                )
                cookie_headers.append(self._set_password_cookie_header(pw_token))
            elif old_pw_hash:
                store.delete_password_remember(conn, old_pw_hash)
                cookie_headers.append(self._clear_password_cookie_header())

            # 「保存授权码 7 天」：勾选则轮换并保存设备令牌，不勾选则清除旧令牌
            if remember_auth:
                if old_auth_hash:
                    store.delete_auth_remember(conn, old_auth_hash)
                auth_token = webauth.new_session_token()
                store.create_auth_remember(
                    conn,
                    token_hash=webauth.session_token_hash(auth_token),
                    user_id=user.id,
                    created_at=now.isoformat(),
                    expires_at=(now + _AUTH_REMEMBER_TTL).isoformat(),
                )
                cookie_headers.append(self._set_auth_cookie_header(auth_token))
            elif old_auth_hash:
                store.delete_auth_remember(conn, old_auth_hash)
                cookie_headers.append(self._clear_auth_cookie_header())
        finally:
            conn.close()
        self._redirect("/", cookie_headers)

    def _post_logout(self) -> None:
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            store.delete_web_session(conn, auth.token_hash)
        finally:
            conn.close()
        self._redirect(
            "/login?bye=1",
            [("Set-Cookie", f"{_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")],
        )

    # -- 个人看板 ---------------------------------------------------------

    def _get_dashboard(self) -> None:
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            flash_text = store.pop_web_session_flash(conn, auth.token_hash)
            level, text = _flash_split(flash_text)
            opportunity_count = store.count_active_opportunities(
                conn, accounts=[auth.user.account_name]
            )
            risk_count = store.count_high_risks(conn, accounts=[auth.user.account_name])
            options = html_report.DashboardOptions(
                title=f"我的邮箱看板 · {auth.user.email}",
                topbar_html=_render_topbar(
                    auth.user,
                    auth.csrf,
                    active="dashboard",
                    opportunity_count=opportunity_count,
                    risk_count=risk_count,
                ),
                flash_html=_render_flash(text, level),
                empty_hint="暂无日报数据：点击右上角「同步邮件」拉取该邮箱的邮件并生成日报。",
                review_action="/review",
                insight_action="/insights",
                opportunities_url="/opportunities",
                draft_action="/drafts/generate",
                drafts_url="/drafts",
                risks_url="/risks",
                csrf_token=auth.csrf,
            )
            page = html_report.build_dashboard(
                conn,
                snapshot,
                days=self.server.days,
                accounts=[auth.user.account_name],
                options=options,
            )
        finally:
            conn.close()
        self._send_html(200, page)

    # -- 同步邮件 ---------------------------------------------------------

    def _post_sync(self) -> None:
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                token_plain = webauth.decrypt_secret(auth.user.token_blob, auth.key)
            except webauth.InvalidToken:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack("err", "授权码解密失败，请退出登录后重新输入授权码。"),
                )
                self._redirect("/")
                return
            account = Account(
                name=auth.user.account_name,
                host=auth.user.imap_host,
                port=auth.user.imap_port,
                username=auth.user.email,
                folder=auth.user.imap_folder,
                token=token_plain,
            )
            scoped = replace(
                snapshot,
                accounts=(account,),
                secrets={**snapshot.secrets, account.name: token_plain},
            )
            today = datetime.now().astimezone().date().isoformat()
            level, text = _run_web_sync(self.server.root, scoped, account, today)
            store.set_web_session_flash(conn, auth.token_hash, _flash_pack(level, text))
        finally:
            conn.close()
        self._redirect("/")

    # -- 人工复核 ---------------------------------------------------------

    def _post_review(self) -> None:
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            label = form.get("label", "")
            if label not in LABELS:
                raise _BadRequest(400, "人工标签非法。")
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404, _message_page("邮件不存在", "该邮件不存在，或不属于当前登录的邮箱账号。")
                )
                return
            store.apply_correction(conn, email_id, label, note="网页人工确认")
            day = owner[1][:10] if owner[1] else ""
            if not _DATE_RE.match(day):
                day = ""
            store.set_web_session_flash(
                conn,
                auth.token_hash,
                _flash_pack(
                    "ok",
                    f"已记录人工确认：#{email_id} → {_LABEL_ZH[label]}。"
                    "该发件人后续邮件会参考本次结论。",
                ),
            )
        finally:
            conn.close()
        self._redirect(f"/#{day}" if day else "/")

    # -- 智能解读（邮件解析智能体） -----------------------------------------

    def _post_insights(self) -> None:
        """看板按钮：为当前用户的一封重要/通知邮件生成（或重新生成）智能解读。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("邮件不存在", "该邮件不存在，或不属于当前登录的邮箱账号。"),
                )
                return
            day = owner[1][:10] if owner[1] else ""
            if not _DATE_RE.match(day):
                day = ""
        finally:
            conn.close()

        # 模型调用可能较慢：不持有数据库连接；服务层会重新打开连接并写入结果
        try:
            from .agents import service as agents_service

            batch = agents_service.run_parsing_for_email(
                self.server.root, snapshot, email_id, force=True, trigger="web"
            )
        except Exception as exc:  # noqa: BLE001 - 页面统一转提示，不把异常抛给浏览器
            _LOG.error("Web 智能解读失败：%s: %s", type(exc).__name__, exc)
            level, text = "err", f"智能解读失败：{_safe_detail(exc)}"
        else:
            if batch.generated:
                level = "ok"
                text = (
                    f"智能解读已生成：#{email_id}（模型 {batch.model or 'LLM'}，"
                    f"耗时 {batch.duration_ms} ms）。"
                )
            elif batch.failed:
                detail = batch.errors[0] if batch.errors else batch.error or "未知原因"
                level, text = "err", f"智能解读生成失败：#{email_id} {_safe_text(detail, 110)}"
            elif batch.error:
                level, text = "err", f"智能解读生成失败：{_safe_text(batch.error, 120)}"
            elif batch.total == 0:
                level, text = "warn", "该邮件不是重要/通知类型，无需生成智能解读。"
            else:
                level, text = "warn", "智能解读未生成，请稍后重试。"

        conn = self._connect(snapshot)
        try:
            store.set_web_session_flash(conn, auth.token_hash, _flash_pack(level, text))
        finally:
            conn.close()
        self._redirect(f"/#{day}" if day else "/")

    # -- 商机跟进（客户跟进智能体） -----------------------------------------

    def _get_opportunities(self) -> None:
        """独立商机页：当前用户账号近 N 天（最近 N 个有邮件日期）的商机、跟进状态与失败重试。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            account_name = auth.user.account_name
            flash_text = store.pop_web_session_flash(conn, auth.token_hash)
            level, text = _flash_split(flash_text)
            dates = store.recent_mail_dates(
                conn, self.server.days, accounts=[account_name]
            )
            views = store.list_opportunity_views(
                conn, accounts=[account_name], dates=dates
            )
            stage_counts = store.opportunity_stage_counts(
                conn, accounts=[account_name], dates=dates
            )
            failed_count = len(
                store.list_failed_opportunity_ids(
                    conn, accounts=[account_name], dates=dates
                )
            )
            # 顶栏「商机」徽标保持全部历史的活跃商机数
            active_count = store.count_active_opportunities(
                conn, accounts=[account_name]
            )
            if dates:
                scope_note = (
                    f"当前仅显示最近 {self.server.days} 天（最近 {len(dates)} 个有邮件记录的日期："
                    f"{dates[0]} ～ {dates[-1]}）；顶栏商机数徽标仍按全部历史统计。"
                )
            else:
                scope_note = f"最近 {self.server.days} 天暂无有邮件记录的日期。"
            drafts = {
                email_id: draft
                for email_id, draft in store.get_drafts(
                    conn, [view.opportunity.email_id for view in views]
                ).items()
                if draft.status == "ok"
            }
            risks = {
                email_id: risk
                for email_id, risk in store.get_risks(
                    conn, [view.opportunity.email_id for view in views]
                ).items()
                if risk.status == "ok"
            }
            risk_count = store.count_high_risks(conn, accounts=[account_name])
            topbar = _render_topbar(
                auth.user,
                auth.csrf,
                active="opportunities",
                opportunity_count=active_count,
                risk_count=risk_count,
            )
            today = datetime.now().astimezone().date().isoformat()
            page = opportunities_page.render_opportunities_page(
                email=auth.user.email,
                csrf=auth.csrf,
                topbar_html=topbar,
                flash_html=_render_flash(text, level),
                views=views,
                stage_counts=stage_counts,
                failed_count=failed_count,
                today=today,
                drafts=drafts,
                risks=risks,
                scope_note=scope_note,
            )
        finally:
            conn.close()
        self._send_html(200, page)

    def _post_opportunity_update(self) -> None:
        """商机页表单：更新一条商机的跟进状态与备注（校验登录、CSRF 与归属）。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            stage = form.get("stage", "")
            if stage not in OPPORTUNITY_STAGES:
                raise _BadRequest(400, "跟进状态非法。")
            note = " ".join(form.get("note", "").split())
            if len(note) > _MAX_OPP_NOTE:
                raise _BadRequest(400, f"跟进备注最多 {_MAX_OPP_NOTE} 字。")
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("商机不存在", "该邮件不存在，或不属于当前登录的邮箱账号。"),
                )
                return
            updated = store.update_opportunity_stage(conn, email_id, stage=stage, note=note)
            if updated:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack(
                        "ok",
                        f"商机 #{email_id} 跟进状态已更新为「{OPPORTUNITY_STAGES[stage]}」。",
                    ),
                )
            else:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack("warn", f"邮件 #{email_id} 尚未识别为商机，无法更新跟进状态。"),
                )
        finally:
            conn.close()
        self._redirect(f"/opportunities#opp-{email_id}" if updated else "/opportunities")

    def _post_followup_retry(self) -> None:
        """商机页按钮：重新识别当前账号近 N 天窗口内识别失败的邮件。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            account_name = auth.user.account_name
            dates = store.recent_mail_dates(
                conn, self.server.days, accounts=[account_name]
            )
            failed_ids = store.list_failed_opportunity_ids(
                conn, accounts=[account_name], dates=dates
            )
            if not failed_ids:
                store.set_web_session_flash(
                    conn, auth.token_hash, _flash_pack("info", "没有需要重新识别的失败邮件。")
                )
                self._redirect("/opportunities")
                return
        finally:
            conn.close()

        # 模型调用可能较慢：不持有数据库连接；服务层会重新打开连接并写入结果
        try:
            from .agents import service as agents_service

            batch = agents_service.run_followup_for_accounts(
                self.server.root,
                snapshot,
                accounts=[account_name],
                email_ids=failed_ids,
                force=True,
                trigger="web",
            )
        except Exception as exc:  # noqa: BLE001 - 页面统一转提示，不把异常抛给浏览器
            _LOG.error("Web 商机重新识别失败：%s: %s", type(exc).__name__, exc)
            level, text = "err", f"商机识别失败：{_safe_detail(exc)}"
        else:
            if batch.analyzed:
                level = "ok"
                text = (
                    f"商机重新识别完成：已识别 {batch.analyzed} 封"
                    f"（其中商机 {batch.opportunities} 条），失败 {batch.failed} 封"
                )
                if batch.errors:
                    text += f"。首个问题：{_safe_text(batch.errors[0], 90)}"
                text += "。"
            elif batch.error:
                level, text = "err", f"商机识别失败：{_safe_text(batch.error, 120)}"
            elif batch.failed:
                detail = batch.errors[0] if batch.errors else "未知原因"
                level, text = "err", f"商机重新识别失败：{_safe_text(detail, 110)}"
            else:
                level, text = "warn", "商机未重新识别，请稍后重试。"

        conn = self._connect(snapshot)
        try:
            store.set_web_session_flash(conn, auth.token_hash, _flash_pack(level, text))
        finally:
            conn.close()
        self._redirect("/opportunities")

    # -- 风险评估（风险评估智能体） -------------------------------------------

    def _get_risks(self) -> None:
        """独立风险页：当前账号近 N 天（最近 N 个有邮件日期）的风险结果，可按等级筛选与重新评估。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            account_name = auth.user.account_name
            flash_text = store.pop_web_session_flash(conn, auth.token_hash)
            level, text = _flash_split(flash_text)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            active_level = (query.get("level") or [""])[0]
            if active_level not in RISK_LABELS:
                active_level = ""
            dates = store.recent_mail_dates(
                conn, self.server.days, accounts=[account_name]
            )
            all_views = store.list_risk_views(
                conn, accounts=[account_name], dates=dates
            )
            counts = {key: 0 for key in RISK_LABELS}
            for view in all_views:
                if view.risk.level in counts:
                    counts[view.risk.level] += 1
            views = (
                [view for view in all_views if view.risk.level == active_level]
                if active_level
                else all_views
            )
            failed_count = len(
                store.list_failed_risk_ids(
                    conn, accounts=[account_name], dates=dates
                )
            )
            risk_count = store.count_high_risks(conn, accounts=[account_name])
            if dates:
                scope_note = (
                    f"当前仅显示最近 {self.server.days} 天（最近 {len(dates)} 个有邮件记录的日期："
                    f"{dates[0]} ～ {dates[-1]}）；顶栏高危数徽标仍按全部历史统计。"
                )
            else:
                scope_note = f"最近 {self.server.days} 天暂无有邮件记录的日期。"
            opportunity_count = store.count_active_opportunities(
                conn, accounts=[account_name]
            )
            topbar = _render_topbar(
                auth.user,
                auth.csrf,
                active="risks",
                opportunity_count=opportunity_count,
                risk_count=risk_count,
            )
            page = risks_page.render_risks_page(
                email=auth.user.email,
                csrf=auth.csrf,
                topbar_html=topbar,
                flash_html=_render_flash(text, level),
                views=views,
                counts=counts,
                failed_count=failed_count,
                active_level=active_level,
                scope_note=scope_note,
            )
        finally:
            conn.close()
        self._send_html(200, page)

    def _post_risk_assess(self) -> None:
        """风险页卡片按钮：重新评估当前用户的一封邮件风险（只提示，不改分类）。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("邮件不存在", "该邮件不存在，或不属于当前登录的邮箱账号。"),
                )
                return
        finally:
            conn.close()

        # 模型调用可能较慢：不持有数据库连接；服务层会重新打开连接并写入结果
        try:
            from .agents import service as agents_service

            batch = agents_service.run_risk_for_email(
                self.server.root, snapshot, email_id, force=True, trigger="web"
            )
        except Exception as exc:  # noqa: BLE001 - 页面统一转提示，不把异常抛给浏览器
            _LOG.error("Web 风险评估失败：%s: %s", type(exc).__name__, exc)
            level, text = "err", f"风险评估失败：{_safe_detail(exc)}"
        else:
            if batch.assessed:
                result_level = (
                    "high" if batch.high_risk else ("medium" if batch.medium_risk else "low")
                )
                level = "ok"
                text = (
                    f"风险评估已更新：#{email_id}（{RISK_LABELS[result_level]}，"
                    f"模型 {batch.model or 'LLM'}，耗时 {batch.duration_ms} ms）。"
                    "可在下方查看依据与处置建议。"
                )
            elif batch.failed:
                detail = batch.errors[0] if batch.errors else batch.error or "未知原因"
                level, text = "err", f"风险评估失败：{_safe_text(detail, 110)}"
            elif batch.error:
                level, text = "err", f"风险评估失败：{_safe_text(batch.error, 120)}"
            elif batch.total == 0:
                level, text = "warn", "未找到该邮件，无法评估风险。"
            else:
                level, text = "warn", "风险评估未完成，请稍后重试。"

        conn = self._connect(snapshot)
        try:
            store.set_web_session_flash(conn, auth.token_hash, _flash_pack(level, text))
        finally:
            conn.close()
        self._redirect(f"/risks#risk-{email_id}" if level == "ok" else "/risks")

    def _post_risk_retry(self) -> None:
        """风险页按钮：重新评估当前账号近 N 天窗口内失败的邮件。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            account_name = auth.user.account_name
            dates = store.recent_mail_dates(
                conn, self.server.days, accounts=[account_name]
            )
            failed_ids = store.list_failed_risk_ids(
                conn, accounts=[account_name], dates=dates
            )
            if not failed_ids:
                store.set_web_session_flash(
                    conn, auth.token_hash, _flash_pack("info", "没有需要重新评估的失败邮件。")
                )
                self._redirect("/risks")
                return
        finally:
            conn.close()

        # 模型调用可能较慢：不持有数据库连接；服务层会重新打开连接并写入结果
        try:
            from .agents import service as agents_service

            batch = agents_service.run_risk_for_accounts(
                self.server.root,
                snapshot,
                accounts=[account_name],
                email_ids=failed_ids,
                force=True,
                trigger="web",
            )
        except Exception as exc:  # noqa: BLE001 - 页面统一转提示，不把异常抛给浏览器
            _LOG.error("Web 风险重新评估失败：%s: %s", type(exc).__name__, exc)
            level, text = "err", f"风险评估失败：{_safe_detail(exc)}"
        else:
            if batch.assessed:
                level = "ok"
                text = (
                    f"风险重新评估完成：已评估 {batch.assessed} 封"
                    f"（高风险 {batch.high_risk}、中风险 {batch.medium_risk}、"
                    f"低风险 {batch.low_risk}），失败 {batch.failed} 封"
                )
                if batch.errors:
                    text += f"。首个问题：{_safe_text(batch.errors[0], 90)}"
                text += "。"
            elif batch.error:
                level, text = "err", f"风险评估失败：{_safe_text(batch.error, 120)}"
            elif batch.failed:
                detail = batch.errors[0] if batch.errors else "未知原因"
                level, text = "err", f"风险重新评估失败：{_safe_text(detail, 110)}"
            else:
                level, text = "warn", "风险未重新评估，请稍后重试。"

        conn = self._connect(snapshot)
        try:
            store.set_web_session_flash(conn, auth.token_hash, _flash_pack(level, text))
        finally:
            conn.close()
        self._redirect("/risks")

    # -- 回复草稿（邮件生成智能体） -----------------------------------------

    def _get_drafts(self) -> None:
        """独立草稿页：当前用户账号的全部回复草稿（可编辑、复制、下载 .eml、删除）。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            account_name = auth.user.account_name
            flash_text = store.pop_web_session_flash(conn, auth.token_hash)
            level, text = _flash_split(flash_text)
            views = store.list_draft_views(conn, accounts=[account_name])
            opportunity_count = store.count_active_opportunities(
                conn, accounts=[account_name]
            )
            risk_count = store.count_high_risks(conn, accounts=[account_name])
            topbar = _render_topbar(
                auth.user,
                auth.csrf,
                active="drafts",
                opportunity_count=opportunity_count,
                risk_count=risk_count,
            )
            page = drafts_page.render_drafts_page(
                email=auth.user.email,
                csrf=auth.csrf,
                topbar_html=topbar,
                flash_html=_render_flash(text, level),
                views=views,
            )
        finally:
            conn.close()
        self._send_html(200, page)

    def _get_draft_eml(self) -> None:
        """下载一封回复草稿的 .eml 文件（校验登录与归属，仅本地生成不发送）。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            raw_id = (query.get("email_id") or [""])[0]
            try:
                email_id = int(raw_id)
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("草稿不存在", "该草稿不存在，或不属于当前登录的邮箱账号。"),
                )
                return
            draft = store.get_drafts(conn, [email_id]).get(email_id)
            mail = store.get_mail(conn, email_id)
            if draft is None or draft.status != "ok" or mail is None:
                self._send_html(
                    404, _message_page("草稿不存在", "该邮件尚未生成回复草稿。")
                )
                return
            raw = build_reply_eml(draft, mail, from_email=auth.user.email)
        finally:
            conn.close()
        self._send(
            200,
            raw,
            "message/rfc822",
            [
                (
                    "Content-Disposition",
                    f'attachment; filename="mailwatch-reply-{int(email_id)}.eml"',
                )
            ],
        )

    def _post_draft_generate(self) -> None:
        """看板邮件行、商机卡片与草稿页按钮：为当前用户的一封邮件生成回复草稿。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            tone = form.get("tone", "") or "formal"
            if tone not in DRAFT_TONES:
                raise _BadRequest(400, "回复语气非法。")
            intent = " ".join(form.get("intent", "").split())
            if len(intent) > 200:
                raise _BadRequest(400, "写信意图最多 200 字。")
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("邮件不存在", "该邮件不存在，或不属于当前登录的邮箱账号。"),
                )
                return
        finally:
            conn.close()

        # 模型调用可能较慢：不持有数据库连接；服务层会重新打开连接并写入结果
        try:
            from .agents import service as agents_service

            batch = agents_service.run_draft_for_email(
                self.server.root,
                snapshot,
                email_id,
                tone=tone,
                intent=intent,
                force=True,
                trigger="web",
            )
        except Exception as exc:  # noqa: BLE001 - 页面统一转提示，不把异常抛给浏览器
            _LOG.error("Web 回复草稿生成失败：%s: %s", type(exc).__name__, exc)
            level, text = "err", f"回复草稿生成失败：{_safe_detail(exc)}"
        else:
            if batch.generated:
                level = "ok"
                text = (
                    f"回复草稿已生成：#{email_id}（语气：{DRAFT_TONES[tone]}，"
                    f"模型 {batch.model or 'LLM'}，耗时 {batch.duration_ms} ms）。"
                    "可在下方修改并复制或下载 .eml 后自行发送。"
                )
            elif batch.failed:
                detail = batch.errors[0] if batch.errors else batch.error or "未知原因"
                level, text = "err", f"回复草稿生成失败：#{email_id} {_safe_text(detail, 110)}"
            elif batch.error:
                level, text = "err", f"回复草稿生成失败：{_safe_text(batch.error, 120)}"
            elif batch.total == 0:
                level, text = "warn", "未找到该邮件，无法生成回复草稿。"
            else:
                level, text = "warn", "回复草稿未生成，请稍后重试。"

        conn = self._connect(snapshot)
        try:
            store.set_web_session_flash(conn, auth.token_hash, _flash_pack(level, text))
        finally:
            conn.close()
        self._redirect(f"/drafts#draft-{email_id}" if level == "ok" else "/drafts")

    def _post_draft_update(self) -> None:
        """草稿页表单：保存用户编辑后的回复主题与正文（校验登录、CSRF 与归属）。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            subject = " ".join(form.get("subject", "").split())
            if not subject:
                raise _BadRequest(400, "回复主题不能为空。")
            if len(subject) > _MAX_DRAFT_SUBJECT:
                raise _BadRequest(400, f"回复主题最多 {_MAX_DRAFT_SUBJECT} 字。")
            body = form.get("body", "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if not body:
                raise _BadRequest(400, "回复正文不能为空。")
            if len(body) > _MAX_DRAFT_BODY:
                raise _BadRequest(400, f"回复正文最多 {_MAX_DRAFT_BODY} 字。")
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("草稿不存在", "该草稿不存在，或不属于当前登录的邮箱账号。"),
                )
                return
            updated = store.update_draft_content(
                conn, email_id, subject=subject, body=body
            )
            if updated:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack("ok", f"回复草稿已保存：#{email_id}。"),
                )
            else:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack("warn", f"邮件 #{email_id} 尚未生成回复草稿，无法保存。"),
                )
        finally:
            conn.close()
        self._redirect(f"/drafts#draft-{email_id}" if updated else "/drafts")

    def _post_draft_delete(self) -> None:
        """草稿页按钮：删除一封邮件的回复草稿（校验登录、CSRF 与归属）。"""
        snapshot = self.server.load_snapshot()
        conn = self._connect(snapshot)
        try:
            auth = self._resolve_auth(conn)
            if auth is None:
                self._redirect("/login")
                return
            form = self._read_form()
            if not webauth.verify_csrf(form.get("csrf"), auth.token, auth.key):
                self._bad_csrf()
                return
            try:
                email_id = int(form.get("email_id", ""))
            except ValueError as exc:
                raise _BadRequest(400, "邮件编号非法。") from exc
            owner = store.get_email_owner(conn, email_id)
            if owner is None or owner[0] != auth.user.account_name:
                self._send_html(
                    404,
                    _message_page("草稿不存在", "该草稿不存在，或不属于当前登录的邮箱账号。"),
                )
                return
            deleted = store.delete_draft(conn, email_id)
            if deleted:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack("ok", f"回复草稿已删除：#{email_id}。"),
                )
            else:
                store.set_web_session_flash(
                    conn,
                    auth.token_hash,
                    _flash_pack("warn", f"邮件 #{email_id} 尚无回复草稿。"),
                )
        finally:
            conn.close()
        self._redirect("/drafts")


# ---------------------------------------------------------------------------
# 启动入口
# ---------------------------------------------------------------------------


def create_server(
    root: str | Path,
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    days: int = 5,
    snapshot_loader: SnapshotLoader | None = None,
    verify_login: VerifyLogin | None = None,
    clock: Clock | None = None,
) -> MailWatchServer:
    """创建（但不启动）Web 服务器；测试与 `serve` 共用。"""
    if days < 1:
        raise ValueError(f"days 必须 >= 1，实际：{days}")
    if not 0 <= int(port) <= 65535:
        raise ValueError(f"port 必须在 0 到 65535 之间，实际：{port}")
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host 不能为空")
    base = Path(root).resolve()
    return MailWatchServer(
        (host.strip(), int(port)),
        base,
        days=int(days),
        snapshot_loader=snapshot_loader,
        verify_login=verify_login,
        clock=clock,
    )


def serve(
    root: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    days: int = 5,
    open_browser: bool = True,
) -> int:
    """启动 Web 服务并阻塞运行；返回进程退出码（0 正常，2 参数/启动失败）。"""
    if days < 1:
        _LOG.error("参数非法：--days 必须 >= 1")
        return 2
    if not 1 <= int(port) <= 65535:
        _LOG.error("参数非法：--port 必须在 1 到 65535 之间")
        return 2
    base = Path(root).resolve()
    try:
        server = create_server(base, host, int(port), days=int(days))
    except OSError as exc:
        _LOG.error("Web 服务启动失败（%s:%s 可能被占用）：%s", host, port, exc)
        print(f"启动失败：无法监听 {host}:{port}（端口可能被占用），可用 --port 换一个端口。")
        return 2
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{display_host}:{actual_port}/"
    print(f"MailWatch Web 看板已启动：{url}")
    print(f"打开后先进入登录页：输入邮箱账号、密码、IMAP 授权码，登录后查看近 {days} 天日报。")
    print("按 Ctrl+C 停止服务。")
    _LOG.info(
        "Web 服务已启动",
        extra={"fields": {"host": host, "port": actual_port, "days": days}},
    )
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n正在停止 MailWatch Web 服务…")
    finally:
        server.server_close()
    _LOG.info("Web 服务已停止")
    return 0
