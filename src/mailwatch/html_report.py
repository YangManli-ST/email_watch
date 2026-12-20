"""可视化日报：单日 HTML 与近 N 天看板。

只读查询、零外部依赖（样式与脚本内联、无 CDN），浏览器直接打开即可。
内容沿用日报口径：日期与账号、分类分布、重要邮件（含智能解析）、商机线索、
待复核、Top 域名、通知类（含智能解析）、运行状态；Web 端邮件行与商机卡片
带「生成回复 / 查看草稿」入口，评估出的高风险/中风险邮件显示风险徽标与
当日风险提醒（静态日报无操作按钮，仅带只读展示与链接）。所有动态文本均做
HTML 转义，报表不含任何凭证。
"""

from __future__ import annotations

import html
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from . import store
from .config import ConfigSnapshot
from .models import (
    ACTIVE_STAGES,
    OPPORTUNITY_CATEGORIES,
    OPPORTUNITY_STAGES,
    PRIORITY_LABELS,
    RISK_LABELS,
    UNKNOWN_LABEL,
    EmailDraft,
    MailInsight,
    Opportunity,
    RiskAssessment,
    RunRecord,
    Verdict,
)

LABEL_ORDER = ("important", "notice", "promo", "spam", UNKNOWN_LABEL)
LABEL_NAMES: dict[str, str] = {
    "important": "重要",
    "notice": "通知",
    "promo": "推广",
    "spam": "垃圾",
    UNKNOWN_LABEL: "未定性",
}
LABEL_COLORS: dict[str, str] = {
    "important": "#dc4c3e",
    "notice": "#2563eb",
    "promo": "#d97706",
    "spam": "#64748b",
    UNKNOWN_LABEL: "#7c3aed",
}
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_CSS = """
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#eef2f7;color:#0f172a;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;font-size:14px;line-height:1.6}
.page{max-width:1120px;margin:0 auto;padding:28px 24px 40px}
.hero{position:relative;overflow:hidden;display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:18px;padding:30px 32px;border-radius:22px;background:linear-gradient(135deg,#0f1b2d 0%,#16283f 55%,#1c3d63 100%);color:#fff;box-shadow:0 18px 40px -28px rgba(15,27,45,.7)}
.hero::after{content:"";position:absolute;right:-70px;top:-90px;width:260px;height:260px;border-radius:50%;background:radial-gradient(circle,rgba(96,165,250,.28),rgba(96,165,250,0) 68%);pointer-events:none}
.eyebrow{font-size:12px;letter-spacing:.16em;color:#8fb3d9;font-weight:600}
.hero h1{margin:6px 0 4px;font-size:40px;line-height:1.15;letter-spacing:-.01em;font-weight:700}
.hero-sub{font-size:13px;color:#a9bdd4}
.hero-side{display:flex;flex-wrap:wrap;gap:8px;max-width:520px;justify-content:flex-end}
.chip{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border-radius:999px;background:rgba(255,255,255,.09);border:1px solid rgba(255,255,255,.16);font-size:12px;color:#dbe7f5;white-space:nowrap}
.chip.ghost{color:#a9bdd4;background:transparent}
.kpi-grid{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:14px;margin-top:16px}
.kpi{background:#fff;border:1px solid #e4e9f1;border-radius:16px;padding:16px 18px;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -24px rgba(15,23,42,.3)}
.kpi-top{display:flex;align-items:center;gap:7px}
.kpi-dot{width:8px;height:8px;border-radius:50%;background:var(--accent,#0f1b2d);flex:none}
.kpi-label{font-size:12.5px;color:#64748b;font-weight:500}
.kpi-num{margin-top:6px;font-size:30px;font-weight:700;line-height:1.2;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.kpi-note{margin-top:2px;font-size:11.5px;color:#94a3b8}
.kpi-pending .kpi-note{color:#b45309;font-weight:600}
.kpi-pending.zero .kpi-note{color:#94a3b8;font-weight:400}
.kpi-num,.kpi-note{display:block}
.kpi-link{display:block;width:100%;text-align:left;font:inherit;color:inherit;cursor:pointer;appearance:none;-webkit-appearance:none;transition:transform .15s ease,border-color .15s ease,box-shadow .15s ease}
.kpi-link:hover{border-color:#bfd3ef;transform:translateY(-1px);box-shadow:0 10px 24px -18px rgba(15,27,45,.45)}
.kpi-link:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.kpi-link.is-active{border-color:#2563eb;box-shadow:0 0 0 2px rgba(37,99,235,.16),0 10px 24px -18px rgba(15,27,45,.45)}
.mail-filter{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 12px}
.mf-btn{appearance:none;-webkit-appearance:none;font:inherit;font-size:12.5px;font-weight:600;color:#475569;background:#f8fafc;border:1px solid #dfe6ef;border-radius:999px;padding:4px 12px;cursor:pointer;display:inline-flex;align-items:center;gap:6px;line-height:1.5}
.mf-btn b{font-variant-numeric:tabular-nums;color:#64748b;font-weight:700}
.mf-btn:hover{background:#eff6ff;border-color:#bfd3ef}
.mf-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.mf-btn.active{background:#1d4ed8;border-color:#1d4ed8;color:#fff}
.mf-btn.active b{color:#dbeafe}
.mail-shown{margin-left:auto;font-size:12px;color:#94a3b8;font-variant-numeric:tabular-nums}
.mail-row[hidden],.mail-table-wrap[hidden],.mail-empty[hidden]{display:none}
.mail-row:target{background:#eff6ff}
.mail-row:hover{background:#f8fafc}
.mail-subject{font-weight:600}
.mail-snippet{display:block;margin-top:2px;font-size:12px;color:#64748b;white-space:normal;word-break:break-word;max-width:520px}
.grid-2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.3fr);gap:16px;margin-top:16px}
.card{margin-top:16px;background:#fff;border:1px solid #e4e9f1;border-radius:18px;padding:20px 22px;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -22px rgba(15,23,42,.25)}
.grid-2 .card{margin-top:0}
.card h2{margin:0;font-size:15px;font-weight:650;display:flex;align-items:center;gap:9px}
.idx{display:inline-flex;align-items:center;justify-content:center;min-width:24px;height:20px;padding:0 6px;border-radius:6px;background:#eef3fa;color:#3b6ea8;font-size:11px;font-weight:700;letter-spacing:.04em;font-variant-numeric:tabular-nums}
.card-sub{margin:3px 0 14px;color:#64748b;font-size:12.5px}
.donut-wrap{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
.donut{width:190px;height:190px;flex:none}
.donut-total{font-size:34px;font-weight:700;fill:#0f172a}
.donut-cap{font-size:12px;fill:#64748b}
.legend{list-style:none;margin:0;padding:0;flex:1;min-width:170px;display:flex;flex-direction:column;gap:9px}
.legend li{display:grid;grid-template-columns:10px 1fr auto 46px;gap:8px;align-items:center;font-size:13px}
.legend .dot{width:10px;height:10px;border-radius:50%}
.legend .num{font-weight:650;font-variant-numeric:tabular-nums}
.legend .pct{text-align:right;color:#64748b;font-variant-numeric:tabular-nums}
.hours{display:flex;align-items:flex-end;gap:4px;height:168px;padding-top:6px}
.hour{flex:1;min-width:0;height:100%;display:flex;flex-direction:column;align-items:center;gap:5px}
.hour-track{flex:1;width:100%;display:flex;align-items:flex-end}
.hour-bar{width:100%;max-width:15px;margin:0 auto;border-radius:5px 5px 2px 2px;background:linear-gradient(180deg,#5b9bf0,#2563eb);min-height:2px}
.hour-bar.zero{background:#eef2f7}
.hour-label{height:14px;line-height:14px;font-size:10.5px;color:#94a3b8;font-variant-numeric:tabular-nums}
.empty{padding:24px 12px;text-align:center;color:#94a3b8;background:#f8fafc;border:1px dashed #dfe6ef;border-radius:12px;font-size:13px}
.table-wrap{overflow-x:auto;margin:0 -4px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;font-weight:600;font-size:12px;color:#64748b;padding:8px 10px;border-bottom:1px solid #e4e9f1;white-space:nowrap}
td{padding:10px;border-bottom:1px solid #f0f3f8;vertical-align:top}
tbody tr:last-child td{border-bottom:0}
td.time{white-space:nowrap;color:#64748b;font-variant-numeric:tabular-nums}
td.subject{font-weight:600;color:#0f172a;min-width:150px}
td.sender{color:#334155;min-width:150px;word-break:break-all}
td.reason{color:#475569;min-width:170px;word-break:break-word}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.badge{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}
.badge-important{background:#fdecea;color:#b42318}
.badge-notice{background:#e8f0fe;color:#1d4ed8}
.badge-promo{background:#fef3e2;color:#b45309}
.badge-spam{background:#eef1f5;color:#475569}
.badge-unknown{background:#f1eafe;color:#6d28d9}
.conf{display:inline-flex;align-items:center;gap:8px;white-space:nowrap;font-variant-numeric:tabular-nums}
.conf-track{display:inline-block;width:42px;height:6px;border-radius:999px;background:#e8edf5;overflow:hidden}
.conf-track i{display:block;height:100%;border-radius:999px;background:#f59e0b}
.conf-num{color:#475569;font-size:12.5px}
.source{display:inline-block;padding:1px 6px;border-radius:6px;background:#f1f5f9;color:#475569;font-family:ui-monospace,Consolas,monospace;font-size:11.5px}
.bars{list-style:none;margin:0;padding:0}
.bar-row{display:grid;grid-template-columns:24px minmax(120px,210px) 1fr 42px;gap:10px;align-items:center;padding:7px 0}
.bar-rank{color:#94a3b8;font-size:12px;font-variant-numeric:tabular-nums}
.bar-name{font-size:13px;color:#334155;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar-track{height:8px;border-radius:999px;background:#f1f5f9;overflow:hidden}
.bar-fill{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,#60a5fa,#2563eb)}
.bar-num{text-align:right;font-size:13px;font-weight:650;font-variant-numeric:tabular-nums}
details.fold{margin-top:16px;background:#fff;border:1px solid #e4e9f1;border-radius:18px;overflow:hidden;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -22px rgba(15,23,42,.25)}
details.fold>summary{display:flex;align-items:center;gap:9px;padding:18px 22px;cursor:pointer;list-style:none;font-size:15px;font-weight:650;user-select:none}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary::after{content:"展开";margin-left:auto;padding:2px 10px;border:1px solid #e4e9f1;border-radius:999px;font-size:12px;font-weight:500;color:#64748b}
details.fold[open]>summary::after{content:"收起"}
.fold-body{padding:0 22px 18px;border-top:1px solid #f0f3f8}
.fold-body .table-wrap{margin-top:6px}
.status-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.status-item{background:#f8fafc;border:1px solid #eef2f7;border-radius:12px;padding:11px 14px}
.status-label{display:block;font-size:11.5px;color:#64748b}
.status-value{display:block;margin-top:2px;font-size:16px;font-weight:650;font-variant-numeric:tabular-nums}
.status-value.ok{color:#15803d}
.status-value.bad{color:#b42318}
.errors{margin-top:12px;padding:12px 14px;border-radius:12px;background:#fef2f2;border:1px solid #fde3e1;color:#991b1b;font-size:12.5px;word-break:break-word}
.errors ul{margin:4px 0 0;padding-left:18px}
.footnote{margin-top:12px;font-size:12.5px;color:#64748b}
.foot{margin-top:24px;text-align:center;font-size:12px;color:#94a3b8}
.strip-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:22px 2px 0;flex-wrap:wrap}
.strip-title{font-size:13px;font-weight:650;color:#334155;letter-spacing:.02em}
.strip-legend{display:flex;flex-wrap:wrap;gap:12px;font-size:11.5px;color:#64748b}
.strip-legend span{display:inline-flex;align-items:center;gap:5px}
.strip-legend i{display:inline-block;width:7px;height:7px;border-radius:50%}
.day-strip{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin-top:10px}
.day-card{appearance:none;-webkit-appearance:none;display:flex;flex-direction:column;gap:8px;text-align:left;font:inherit;color:#0f172a;background:#fff;border:1.5px solid #e4e9f1;border-radius:16px;padding:14px 16px;cursor:pointer;box-shadow:0 1px 2px rgba(15,23,42,.03),0 10px 24px -20px rgba(15,23,42,.3);transition:transform .16s ease,border-color .16s ease,box-shadow .16s ease}
.day-card:hover{transform:translateY(-2px);border-color:#bfd3ef}
.day-card:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.day-card[aria-selected="true"]{border-color:#2563eb;background:linear-gradient(180deg,#f7fbff,#fff);box-shadow:0 0 0 3px rgba(37,99,235,.12),0 14px 28px -20px rgba(37,99,235,.5)}
.day-head{display:flex;align-items:baseline;justify-content:space-between;gap:6px}
.day-date{font-size:17px;font-weight:700;letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.day-week{font-size:11.5px;color:#94a3b8}
.day-total{font-size:12.5px;color:#64748b}
.day-total strong{margin-right:2px;font-size:22px;font-weight:700;color:#0f172a;font-variant-numeric:tabular-nums}
.day-stack{display:flex;height:6px;border-radius:999px;overflow:hidden;background:#eef2f7}
.day-stack i{display:block;height:100%}
.day-counts{display:flex;flex-wrap:wrap;align-items:center;gap:8px;font-size:11.5px;color:#64748b}
.mini{display:inline-flex;align-items:center;gap:4px;font-variant-numeric:tabular-nums}
.mini i{display:inline-block;width:7px;height:7px;border-radius:50%}
.day-pending{margin-left:auto;font-weight:650;color:#b45309;white-space:nowrap}
.day-panel[hidden]{display:none}
.day-panel.is-entering{animation:fadeUp .22s ease}
@keyframes fadeUp{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.day-panel .kpi-grid{margin-top:14px}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:18px 2px 0}
.panel-date{font-size:13px;font-weight:650;color:#334155;letter-spacing:.02em}
.panel-note{font-size:11.5px;color:#94a3b8}
@media (max-width:960px){.kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr))}.grid-2{grid-template-columns:1fr}.day-strip{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:640px){.page{padding:16px 12px 28px}.hero{padding:24px 20px}.hero h1{font-size:30px}.hero-side{justify-content:flex-start}.kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.status-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.card{padding:18px 16px}.bar-row{grid-template-columns:20px minmax(90px,1fr) 1fr 36px}.day-strip{grid-template-columns:repeat(2,minmax(0,1fr))}}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:14px;padding:10px 14px;background:#fff;border:1px solid #e4e9f1;border-radius:16px;box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 28px -24px rgba(15,23,42,.3)}
.topbar-brand{display:flex;align-items:center;gap:8px;min-width:0}
.brand-dot{width:11px;height:11px;border-radius:4px;background:linear-gradient(135deg,#60a5fa,#1d4ed8);flex:none}
.brand-text{font-size:13px;font-weight:750;letter-spacing:.12em;color:#0f172a}
.brand-sub{font-size:12px;color:#64748b}
.topbar-nav{display:inline-flex;align-items:center;gap:4px;margin-right:4px}
.topbar-link{display:inline-flex;align-items:center;gap:5px;padding:5px 12px;border-radius:999px;font-size:12.5px;font-weight:600;color:#475569;text-decoration:none;border:1px solid transparent}
.topbar-link:hover{background:#f8fafc;color:#0f172a}
.topbar-link.active{background:#eff6ff;color:#1d4ed8;border-color:#bfd3ef}
.topbar-count{display:inline-flex;min-width:17px;height:17px;padding:0 5px;align-items:center;justify-content:center;border-radius:999px;background:#2563eb;color:#fff;font-size:10.5px;font-weight:700;line-height:1}
.topbar-count-risk{background:#dc2626}
.topbar-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}
.user-chip{display:inline-flex;align-items:center;gap:6px;max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:4px 11px;border-radius:999px;background:#f1f5f9;color:#334155;font-size:12px;font-weight:500}
.inline-form{display:inline;margin:0}
.btn-sync,.btn-ghost{appearance:none;-webkit-appearance:none;font:inherit;font-size:12.5px;font-weight:600;line-height:1.5;border-radius:999px;padding:6px 14px;cursor:pointer;border:1px solid transparent;transition:background .15s ease,box-shadow .15s ease,color .15s ease}
.btn-sync{background:#2563eb;color:#fff;box-shadow:0 8px 16px -10px rgba(37,99,235,.9)}
.btn-sync:hover{background:#1d4ed8}
.btn-sync:focus-visible,.btn-ghost:focus-visible,.rv-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.btn-sync:disabled{opacity:.68;cursor:progress}
.btn-ghost{background:#fff;color:#475569;border-color:#dbe3ee}
.btn-ghost:hover{background:#f8fafc;color:#0f172a}
.flash{position:sticky;top:10px;z-index:60;display:flex;align-items:flex-start;gap:8px;margin:0 0 12px;padding:11px 14px;border-radius:12px;font-size:13px;line-height:1.55;border:1px solid #dbe6f4;background:#f5f9ff;color:#1e3a5f;word-break:break-word;box-shadow:0 10px 24px -18px rgba(15,23,42,.5)}
.flash-ok{background:#f0fdf4;border-color:#bbf7d0;color:#166534}
.flash-warn{background:#fffbeb;border-color:#fde68a;color:#92400e}
.flash-err{background:#fef2f2;border-color:#fecaca;color:#991b1b}
.rv-form{display:flex;flex-wrap:wrap;gap:4px;margin:0}
.rv-btn{appearance:none;-webkit-appearance:none;font:inherit;font-size:11.5px;font-weight:600;line-height:1.4;padding:2px 8px;border-radius:999px;border:1px solid transparent;cursor:pointer;white-space:nowrap;transition:filter .15s ease}
.rv-btn:hover{filter:brightness(.95)}
.rv-important{background:#fdecea;color:#b42318;border-color:#f7c9c4}
.rv-notice{background:#e8f0fe;color:#1d4ed8;border-color:#c7d9fb}
.rv-promo{background:#fef3e2;color:#b45309;border-color:#f8ddb4}
.rv-spam{background:#eef1f5;color:#475569;border-color:#d9dfe8}
@media (max-width:640px){.topbar{padding:10px 12px}.user-chip{max-width:100%}.topbar-actions{width:100%}}
.insight-row td{padding:0 10px 12px;border-bottom:1px solid #f0f3f8}
.insight{display:flex;flex-direction:column;gap:8px;padding:12px 14px;border:1px solid #dbe6f4;border-left:4px solid #2563eb;border-radius:12px;background:linear-gradient(180deg,#f8fbff,#fff);font-size:13px}
.insight.u-high{border-left-color:#dc4c3e;background:linear-gradient(180deg,#fff8f7,#fff)}
.insight.u-low{border-left-color:#94a3b8;background:linear-gradient(180deg,#f8fafc,#fff)}
.insight-head{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.insight-tag{display:inline-flex;align-items:center;padding:1px 8px;border-radius:999px;background:#e8f0fe;color:#1d4ed8;font-size:11.5px;font-weight:700;letter-spacing:.02em}
.urgency{display:inline-flex;align-items:center;padding:1px 8px;border-radius:999px;font-size:11.5px;font-weight:600}
.urgency.u-high{background:#fdecea;color:#b42318}
.urgency.u-medium{background:#fef3e2;color:#b45309}
.urgency.u-low{background:#eef1f5;color:#475569}
.insight-model{font-size:11px;color:#94a3b8;font-family:ui-monospace,Consolas,monospace}
.insight-summary{margin:0;font-size:14px;font-weight:650;color:#0f172a;line-height:1.6}
.insight-cols{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px 18px}
.insight-col h4{margin:0 0 3px;font-size:11.5px;font-weight:700;color:#64748b;letter-spacing:.04em}
.insight-col ul{margin:0;padding-left:17px;color:#334155}
.insight-col li{margin:2px 0;line-height:1.55;word-break:break-word}
.insight-col.actions ul{list-style:none;padding-left:0}
.insight-col.actions li{position:relative;padding-left:16px}
.insight-col.actions li::before{content:"";position:absolute;left:0;top:8px;width:7px;height:7px;border-radius:50%;background:#f59e0b}
.insight-meta{display:flex;flex-wrap:wrap;gap:6px}
.insight-chip{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:8px;background:#f1f5f9;color:#334155;font-size:12px;line-height:1.6;word-break:break-word}
.insight-chip b{color:#64748b;font-weight:600}
.insight-chip.time{background:#fff7ed;color:#9a3412}
.insight-advice{margin:0;font-size:12.5px;color:#334155;background:#f8fafc;border-radius:8px;padding:6px 10px}
.insight-advice b{color:#1d4ed8;margin-right:5px}
.insight-pending{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:8px 12px;border:1px dashed #d7e0ec;border-radius:10px;background:#f8fafc;color:#64748b;font-size:12.5px}
.insight-error{margin:0;color:#991b1b;font-size:12.5px;word-break:break-word}
.ins-form{display:inline;margin:0}
.insight-head .ins-form{margin-left:auto}
.ins-btn{appearance:none;-webkit-appearance:none;font:inherit;font-size:11.5px;font-weight:600;line-height:1.4;padding:3px 10px;border-radius:999px;border:1px solid #bfd3ef;background:#fff;color:#1d4ed8;cursor:pointer;white-space:nowrap}
.ins-btn:hover{background:#eff6ff}
.ins-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.ins-btn:disabled{opacity:.65;cursor:progress}
.draft-gen{display:inline;margin:0}
.draft-btn{appearance:none;-webkit-appearance:none;font:inherit;font-size:11.5px;font-weight:600;line-height:1.4;padding:3px 10px;border-radius:999px;border:1px solid #ddd6fe;background:#fff;color:#6d28d9;cursor:pointer;white-space:nowrap;text-decoration:none;display:inline-flex;align-items:center}
.draft-btn:hover{background:#f5f3ff}
.draft-btn:focus-visible{outline:2px solid #7c3aed;outline-offset:2px}
.draft-btn:disabled{opacity:.65;cursor:progress}
a.draft-link{display:inline-flex;align-items:center;font-size:11.5px;font-weight:650;line-height:1.4;padding:3px 10px;border-radius:999px;border:1px solid #ddd6fe;background:#f5f3ff;color:#6d28d9;text-decoration:none;white-space:nowrap}
a.draft-link:hover{background:#ede9fe}
.mail-action{white-space:nowrap}
.opp-draft{margin-top:2px}
@media (max-width:640px){.insight-cols{grid-template-columns:1fr}}
.opp-badge{display:inline-flex;align-items:center;gap:4px;margin-left:6px;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:650;line-height:1.6;white-space:nowrap;vertical-align:1px;border:1px solid transparent}
.opp-badge.p-high{background:#fdecea;color:#b42318;border-color:#f7c9c4}
.opp-badge.p-medium{background:#e0f2fe;color:#0369a1;border-color:#bae6fd}
.opp-badge.p-low{background:#eef1f5;color:#475569;border-color:#d9dfe8}
a.opp-badge{text-decoration:none}
a.opp-badge:hover{filter:brightness(.96)}
.opp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.opp-sec-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.opp-sort-btn{appearance:none;-webkit-appearance:none;font:inherit;font-size:12.5px;font-weight:650;color:#1d4ed8;background:#eff6ff;border:1px solid #bfd3ef;border-radius:999px;padding:5px 14px;cursor:pointer;line-height:1.5;white-space:nowrap}
.opp-sort-btn:hover{background:#dbeafe}
.opp-sort-btn:focus-visible{outline:2px solid #2563eb;outline-offset:2px}
.opp-sort-btn.active,.opp-sort-btn[aria-pressed="true"]{background:#1d4ed8;border-color:#1d4ed8;color:#fff}
.opp-card{display:flex;flex-direction:column;gap:7px;padding:14px 16px;border:1px solid #e4e9f1;border-left:4px solid #0ea5e9;border-radius:14px;background:linear-gradient(180deg,#f8fcff,#fff);font-size:13px;min-width:0}
.opp-card.p-high{border-left-color:#dc4c3e;background:linear-gradient(180deg,#fff9f8,#fff)}
.opp-card.p-low{border-left-color:#94a3b8;background:linear-gradient(180deg,#f8fafc,#fff)}
.opp-card.st-closed,.opp-card.st-ignored{opacity:.8}
.opp-head{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.opp-cat{display:inline-flex;padding:1px 8px;border-radius:999px;background:#e0f2fe;color:#0369a1;font-size:11.5px;font-weight:700}
.opp-cat.business{background:#ede9fe;color:#5b21b6}
.opp-type{font-size:12px;font-weight:650;color:#334155}
.opp-stage{margin-left:auto;display:inline-flex;padding:1px 8px;border-radius:999px;font-size:11.5px;font-weight:650;background:#f1f5f9;color:#475569}
.opp-stage.st-new{background:#fff7ed;color:#9a3412}
.opp-stage.st-following{background:#e0f2fe;color:#0369a1}
.opp-stage.st-closed{background:#f0fdf4;color:#166534}
.opp-title{margin:0;font-size:14px;font-weight:700;color:#0f172a;line-height:1.55;word-break:break-word}
.opp-party{font-size:12.5px;color:#334155;word-break:break-word}
.opp-line{margin:0;font-size:12.5px;color:#334155;line-height:1.6;word-break:break-word}
.opp-line b{color:#0369a1;margin-right:4px}
.opp-line.risk{color:#991b1b}
.opp-fund{font-size:11.5px;color:#94a3b8;border-top:1px dashed #e2e8f0;padding-top:6px;word-break:break-word}
.opp-link{color:#1d4ed8;font-weight:600;text-decoration:none}
.opp-link:hover{text-decoration:underline}
.risk{display:inline-flex;padding:1px 8px;border-radius:999px;font-size:11.5px;font-weight:600}
.risk.r-high{background:#fdecea;color:#b42318}
.risk.r-medium{background:#fef3e2;color:#b45309}
.risk.r-low{background:#eef1f5;color:#475569}
.risk-badge{display:inline-flex;align-items:center;gap:3px;margin-left:6px;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:700;line-height:1.6;white-space:nowrap;vertical-align:1px;border:1px solid transparent;text-decoration:none}
.risk-badge.r-high{background:#fdecea;color:#b42318;border-color:#f7c9c4}
.risk-badge.r-medium{background:#fff7ed;color:#9a3412;border-color:#fed7aa}
a.risk-badge:hover{filter:brightness(.96)}
.risk-alert-card{border-color:#fde3e1;background:#fffafa}
.risk-alert-card h2{color:#991b1b}
.risk-alert-list{margin:0;padding-left:18px;font-size:13px;color:#7f1d1d;line-height:1.75}
.risk-alert-list li{margin:2px 0;word-break:break-word}
.risk-alert-list a{color:#b42318;font-weight:650}
.opp-line.risk-assess b{color:#b42318}
"""

_DASHBOARD_JS = """
(function () {
  var cards = Array.prototype.slice.call(document.querySelectorAll(".day-card"));
  var panels = Array.prototype.slice.call(document.querySelectorAll(".day-panel"));
  if (!cards.length) return;
  function select(date, push) {
    var matched = false;
    cards.forEach(function (card) {
      var on = card.getAttribute("data-date") === date;
      card.setAttribute("aria-selected", on ? "true" : "false");
      card.tabIndex = on ? 0 : -1;
      if (on) matched = true;
    });
    if (!matched) return false;
    panels.forEach(function (panel) {
      var on = panel.getAttribute("data-date") === date;
      panel.hidden = !on;
      if (on) {
        panel.classList.remove("is-entering");
        void panel.offsetWidth;
        panel.classList.add("is-entering");
      }
    });
    if (push) {
      try {
        history.replaceState(null, "", "#" + date);
      } catch (err) {
        /* file:// 下部分浏览器限制 replaceState，忽略即可 */
      }
    }
    return true;
  }
  cards.forEach(function (card) {
    card.addEventListener("click", function () {
      select(card.getAttribute("data-date"), true);
    });
    card.addEventListener("keydown", function (event) {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      var index = cards.indexOf(card);
      var next = cards[event.key === "ArrowRight" ? index + 1 : index - 1];
      if (next) {
        next.focus();
        select(next.getAttribute("data-date"), true);
      }
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("form[data-sync]"), function (form) {
    form.addEventListener("submit", function () {
      var btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.textContent = "同步中…";
      }
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("form.ins-form, form.draft-gen"), function (form) {
    form.addEventListener("submit", function () {
      var btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.textContent = "生成中…";
      }
    });
  });
  var hash = (window.location.hash || "").replace("#", "");
  if (hash && select(hash, false)) return;
  select(cards[cards.length - 1].getAttribute("data-date"), false);
})();
"""

_MAIL_FILTER_JS = """
(function () {
  function applyFilter(root, filter) {
    var card = root.querySelector(".mail-card");
    if (!card) return;
    var rows = card.querySelectorAll("tr.mail-row");
    var shown = 0;
    Array.prototype.forEach.call(rows, function (row) {
      var label = row.getAttribute("data-label") || "";
      var pending = row.getAttribute("data-pending") === "1";
      var ok = filter === "all" || (filter === "pending" ? pending : label === filter);
      row.hidden = !ok;
      if (ok) shown += 1;
    });
    var table = card.querySelector(".mail-table-wrap");
    if (table) table.hidden = shown === 0;
    var empty = card.querySelector(".mail-empty");
    if (empty) empty.hidden = shown > 0;
    Array.prototype.forEach.call(card.querySelectorAll(".mf-btn"), function (btn) {
      var on = btn.getAttribute("data-mail-filter") === filter;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
    Array.prototype.forEach.call(root.querySelectorAll(".kpi-link"), function (kpi) {
      var on = kpi.getAttribute("data-mail-filter") === filter;
      kpi.classList.toggle("is-active", on);
      kpi.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var seen = card.querySelector(".mail-shown");
    if (seen) seen.textContent = (filter === "all" ? "显示 " : "筛选 ") + shown + " 封";
    card.setAttribute("data-active-filter", filter);
  }
  function bindRoot(root) {
    Array.prototype.forEach.call(root.querySelectorAll("[data-mail-filter]"), function (btn) {
      btn.addEventListener("click", function () {
        applyFilter(root, btn.getAttribute("data-mail-filter"));
        var card = root.querySelector(".mail-card");
        if (card && btn.classList.contains("kpi-link") && card.scrollIntoView) {
          card.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    });
  }
  var panels = document.querySelectorAll(".day-panel");
  if (panels.length) {
    Array.prototype.forEach.call(panels, bindRoot);
  } else {
    bindRoot(document);
  }
})();
"""

_OPP_SORT_JS = """
(function () {
  function cardsOf(container) {
    return Array.prototype.filter.call(container.children, function (el) {
      return el.hasAttribute && el.hasAttribute("data-opp-time");
    });
  }
  function applySort(scope, byTime) {
    Array.prototype.forEach.call(scope.querySelectorAll(".opp-list, .opp-grid"), function (container) {
      var items = cardsOf(container);
      items.forEach(function (el, index) {
        if (!el.hasAttribute("data-default-order")) {
          el.setAttribute("data-default-order", String(index));
        }
      });
      items.sort(function (a, b) {
        var da = parseInt(a.getAttribute("data-default-order"), 10) || 0;
        var db = parseInt(b.getAttribute("data-default-order"), 10) || 0;
        if (!byTime) return da - db;
        var ta = parseFloat(a.getAttribute("data-opp-time")) || 0;
        var tb = parseFloat(b.getAttribute("data-opp-time")) || 0;
        if (tb !== ta) return tb - ta;
        return da - db;
      });
      items.forEach(function (el) {
        container.appendChild(el);
      });
    });
  }
  Array.prototype.forEach.call(document.querySelectorAll("[data-opp-sort]"), function (btn) {
    btn.addEventListener("click", function () {
      var scope = (btn.closest && btn.closest("[data-opp-scope]")) || document;
      var on = btn.getAttribute("aria-pressed") !== "true";
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      btn.classList.toggle("active", on);
      btn.textContent = on ? "已按时间排序（最新在前）" : "按时间排序";
      applySort(scope, on);
    });
  });
})();
"""


@dataclass
class _DayData:
    date: str
    account_names: list[str]
    stats: list
    verdicts: list[Verdict]
    total: int
    counts: dict[str, int]
    pending: list
    important: list[Verdict]
    notices: list[Verdict]
    top_domains: list[tuple[str, int]]
    hours: list[int]
    run: RunRecord | None
    last_ok: str | None
    insights: dict[int, MailInsight] = field(default_factory=dict)
    opportunities: dict[int, Opportunity] = field(default_factory=dict)
    drafts: dict[int, EmailDraft] = field(default_factory=dict)
    risks: dict[int, RiskAssessment] = field(default_factory=dict)


@dataclass(frozen=True)
class DashboardOptions:
    """Web 版看板注入的页面外壳；默认值下静态看板输出不变。

    topbar_html / flash_html 由调用方生成并自行转义动态文本。
    """

    title: str = ""
    topbar_html: str = ""
    flash_html: str = ""
    extra_css: str = ""
    empty_hint: str = ""
    review_action: str = ""
    insight_action: str = ""
    opportunities_url: str = ""
    draft_action: str = ""
    drafts_url: str = ""
    risks_url: str = ""
    csrf_token: str = field(default="", repr=False)


def _e(value: object) -> str:
    """HTML 转义：所有动态文本（主题、发件人、错误信息等）都必须过这里。"""
    return html.escape("" if value is None else str(value), quote=True)


def _clock(value: datetime | None) -> str:
    if value is None:
        return "—"
    text = value.isoformat()
    return text[11:16] if len(text) >= 16 and text[10] == "T" else "—"


def _pct_text(part: int, total: int) -> str:
    return f"{part / total * 100:.0f}%" if total else "0%"


def _pct_note(part: int, total: int) -> str:
    return f"占比 {_pct_text(part, total)}" if total else "占比 0%"


def _weekday(date: str) -> str:
    try:
        return _WEEKDAYS[datetime.strptime(date, "%Y-%m-%d").weekday()]
    except ValueError:
        return ""


def _badge(label: str) -> str:
    key = label if label in LABEL_NAMES else UNKNOWN_LABEL
    name = LABEL_NAMES.get(label, label or "未定性")
    return f'<span class="badge badge-{key}">{_e(name)}</span>'


def _conf(value: float) -> str:
    pct = max(0, min(100, round(value * 100)))
    return (
        f'<span class="conf"><span class="conf-track"><i style="width:{pct}%"></i></span>'
        f'<span class="conf-num">{value:.2f}</span></span>'
    )


def _kpi(
    label: str,
    value: int,
    note: str,
    color: str,
    extra: str = "",
    *,
    filter_key: str = "",
) -> str:
    inner = (
        f'<span class="kpi-top"><span class="kpi-dot"></span><span class="kpi-label">{_e(label)}</span></span>'
        f'<span class="kpi-num">{value}</span><span class="kpi-note">{_e(note)}</span>'
    )
    if filter_key:
        cls = f"kpi kpi-link {extra}".strip()
        return (
            f'<button type="button" class="{cls}" style="--accent:{color}" '
            f'data-mail-filter="{_e(filter_key)}" aria-pressed="false" '
            f'title="点击查看对应邮件">{inner}</button>'
        )
    cls = f"kpi {extra}".strip()
    return f'<div class="{cls}" style="--accent:{color}">{inner}</div>'


def _donut(total: int, counts: dict[str, int]) -> str:
    radius = 78
    circumference = 2 * math.pi * radius
    ring = f'<circle cx="110" cy="110" r="{radius}" fill="none" stroke="#edf1f7" stroke-width="22"/>'
    segments: list[str] = []
    offset = 0.0
    if total > 0:
        for key in LABEL_ORDER:
            n = int(counts.get(key, 0))
            if n <= 0:
                continue
            length = circumference * n / total
            segments.append(
                f'<circle cx="110" cy="110" r="{radius}" fill="none" stroke="{LABEL_COLORS[key]}" '
                f'stroke-width="22" stroke-dasharray="{length:.2f} {circumference - length:.2f}" '
                f'stroke-dashoffset="{-offset:.2f}" transform="rotate(-90 110 110)">'
                f"<title>{LABEL_NAMES[key]} {n} 封（{n / total * 100:.0f}%）</title></circle>"
            )
            offset += length
    return (
        '<svg class="donut" viewBox="0 0 220 220" role="img" aria-label="邮件分类分布">'
        + ring
        + "".join(segments)
        + f'<text x="110" y="104" text-anchor="middle" class="donut-total">{total}</text>'
        '<text x="110" y="128" text-anchor="middle" class="donut-cap">封邮件</text></svg>'
    )


def _hours_chart(hours: list[int]) -> str:
    peak = max(hours) if hours else 0
    if peak <= 0:
        return '<div class="empty">该日暂无接收时段数据。</div>'
    cols: list[str] = []
    for hour, n in enumerate(hours):
        height = round(n / peak * 100) if n else 0
        bar_cls = "hour-bar" if n else "hour-bar zero"
        label = f"{hour:02d}" if hour % 3 == 0 else ""
        cols.append(
            f'<div class="hour" title="{hour:02d}:00–{hour:02d}:59 · {n} 封">'
            f'<div class="hour-track"><div class="{bar_cls}" style="height:{max(height, 2)}%"></div></div>'
            f'<span class="hour-label">{label}</span></div>'
        )
    return '<div class="hours">' + "".join(cols) + "</div>"


_URGENCY_TEXT = {"high": "紧急程度：高", "medium": "紧急程度：中", "low": "紧急程度：低"}


def _insight_form(email_id: int, options: DashboardOptions | None, label: str) -> str:
    """看板内生成/重新生成智能解读的按钮（静态日报无 action，不渲染）。"""
    if not (options and options.insight_action and options.csrf_token and email_id > 0):
        return ""
    return (
        f'<form class="ins-form" method="post" action="{_e(options.insight_action)}">'
        f'<input type="hidden" name="csrf" value="{_e(options.csrf_token)}">'
        f'<input type="hidden" name="email_id" value="{int(email_id)}">'
        f'<button class="ins-btn" type="submit">{_e(label)}</button></form>'
    )


def _insight_card(insight: MailInsight, mail, options: DashboardOptions | None) -> str:
    """渲染一封邮件的结构化智能解读卡片（全部动态文本已转义）。"""
    if insight.status == "ok":
        urgency = insight.urgency if insight.urgency in _URGENCY_TEXT else "medium"
        head = (
            '<div class="insight-head"><span class="insight-tag">智能解析</span>'
            f'<span class="urgency u-{urgency}">{_e(_URGENCY_TEXT[urgency])}</span>'
        )
        if insight.model:
            head += f'<span class="insight-model">{_e(insight.model)}</span>'
        head += _insight_form(mail.email_id, options, "重新生成") + "</div>"
        parts = [
            f'<div class="insight u-{urgency}">{head}',
            f'<p class="insight-summary">{_e(insight.summary)}</p>',
        ]
        cols: list[str] = []
        if insight.key_points:
            lis = "".join(f"<li>{_e(point)}</li>" for point in insight.key_points)
            cols.append(f'<div class="insight-col"><h4>关键要点</h4><ul>{lis}</ul></div>')
        if insight.actions:
            lis = "".join(f"<li>{_e(action)}</li>" for action in insight.actions)
            cols.append(f'<div class="insight-col actions"><h4>需要我做的事</h4><ul>{lis}</ul></div>')
        if cols:
            parts.append('<div class="insight-cols">' + "".join(cols) + "</div>")
        chips: list[str] = []
        for item in insight.deadlines:
            chips.append(f'<span class="insight-chip time"><b>时间</b>{_e(item)}</span>')
        for fact in insight.facts:
            chips.append(
                f'<span class="insight-chip"><b>{_e(fact.label)}</b>{_e(fact.value)}</span>'
            )
        if chips:
            parts.append('<div class="insight-meta">' + "".join(chips) + "</div>")
        if insight.suggested_action:
            parts.append(
                f'<p class="insight-advice"><b>建议</b>{_e(insight.suggested_action)}</p>'
            )
        parts.append("</div>")
        return "".join(parts)

    head = (
        '<div class="insight-head"><span class="insight-tag">智能解析</span>'
        + _insight_form(mail.email_id, options, "重新生成")
        + "</div>"
    )
    return (
        '<div class="insight insight-bad">'
        + head
        + f'<p class="insight-error">生成失败：{_e(insight.error or "未知原因")}</p></div>'
    )


def _insight_row(
    verdict: Verdict,
    options: DashboardOptions | None,
    insights: dict[int, MailInsight] | None,
) -> str:
    """紧跟邮件行的智能解读行；静态日报未生成时不占位，Web 端给出生成按钮。"""
    mail = verdict.mail
    if mail is None or mail.email_id <= 0:
        return ""
    insight = (insights or {}).get(mail.email_id)
    if insight is not None:
        body = _insight_card(insight, mail, options)
    elif options and options.insight_action and options.csrf_token:
        form = _insight_form(mail.email_id, options, "生成智能解读")
        if not form:
            return ""
        body = f'<div class="insight-pending"><span>尚未生成智能解读</span>{form}</div>'
    else:
        return ""
    return f'<tr class="insight-row"><td colspan="5">{body}</td></tr>'


_OPP_CAT_TEXT = {"job": "求职机会", "business": "商务机会"}
_OPP_PRIORITY_TEXT = {"high": "高", "medium": "中", "low": "低"}
_OPP_RISK_TEXT = {"high": "高风险", "medium": "中风险", "low": "低风险"}
_OPP_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}


def _active_opportunity(opp: Opportunity | None) -> bool:
    return opp is not None and opp.status == "ok" and opp.is_opportunity


def _risk_badge(risk: RiskAssessment | None, options: DashboardOptions | None = None) -> str:
    """高风险/中风险邮件徽标；静态日报不带链接，Web 端跳到风险页对应卡片。"""
    if risk is None or risk.status != "ok" or risk.level not in ("high", "medium"):
        return ""
    label = RISK_LABELS[risk.level]
    title = risk.summary or "风险评估提示"
    if options and options.risks_url:
        return (
            f'<a class="risk-badge r-{risk.level}" href="{_e(options.risks_url)}#risk-{int(risk.email_id)}"'
            f' title="{_e(title)}">{_e(label)}</a>'
        )
    return f'<span class="risk-badge r-{risk.level}" title="{_e(title)}">{_e(label)}</span>'


def _draft_action(
    email_id: int, draft: EmailDraft | None, options: DashboardOptions | None
) -> str:
    """Web 端「生成回复 / 查看草稿」入口；静态日报（未启用）返回空字符串。"""
    if not (options and options.csrf_token and email_id > 0):
        return ""
    if draft is not None and draft.status == "ok":
        if not options.drafts_url:
            return ""
        return (
            f'<a class="draft-link" href="{_e(options.drafts_url)}#draft-{int(email_id)}">'
            "查看草稿</a>"
        )
    if not options.draft_action:
        return ""
    return (
        f'<form class="draft-gen" method="post" action="{_e(options.draft_action)}">'
        f'<input type="hidden" name="csrf" value="{_e(options.csrf_token)}">'
        f'<input type="hidden" name="email_id" value="{int(email_id)}">'
        '<input type="hidden" name="tone" value="formal">'
        '<button class="draft-btn" type="submit">生成回复</button></form>'
    )


def _opp_badge(opp: Opportunity | None, options: DashboardOptions | None = None) -> str:
    """邮件行标题后的商机徽标；静态日报不带链接，Web 端跳转到商机页对应卡片。"""
    if opp is None or not _active_opportunity(opp):
        return ""
    prio = opp.priority if opp.priority in _OPP_PRIORITY_TEXT else "medium"
    label = _e(opp.opportunity_type or "待跟进")
    title = _e(opp.reason or opp.summary or "已识别为商机")
    if options and options.opportunities_url:
        return (
            f'<a class="opp-badge p-{prio}" href="{_e(options.opportunities_url)}#opp-{int(opp.email_id)}"'
            f' title="{title}">商机 · {label}</a>'
        )
    return f'<span class="opp-badge p-{prio}" title="{title}">商机 · {label}</span>'


def _opp_card(
    opp: Opportunity,
    mail,
    options: DashboardOptions | None = None,
    drafts: dict[int, EmailDraft] | None = None,
    risks: dict[int, RiskAssessment] | None = None,
) -> str:
    """单条商机卡片（看板内紧凑版，完整版在独立商机页）。"""
    prio = opp.priority if opp.priority in _OPP_PRIORITY_TEXT else "medium"
    risk = opp.risk_level if opp.risk_level in _OPP_RISK_TEXT else "low"
    stage = opp.stage if opp.stage in OPPORTUNITY_STAGES else "new"
    cat = opp.category if opp.category in _OPP_CAT_TEXT else ""
    urgency_cls = "high" if prio == "high" else ("low" if prio == "low" else "medium")
    assessed = (risks or {}).get(opp.email_id)
    head = (
        '<div class="opp-head">'
        f'<span class="opp-cat {_e(cat)}">{_e(_OPP_CAT_TEXT.get(cat, "商机"))}</span>'
    )
    if opp.opportunity_type:
        head += f'<span class="opp-type">{_e(opp.opportunity_type)}</span>'
    head += (
        f'<span class="urgency u-{urgency_cls}">优先级：{_OPP_PRIORITY_TEXT[prio]}</span>'
    )
    if risk != "low":
        head += f'<span class="risk r-{risk}">{_OPP_RISK_TEXT[risk]}</span>'
    if assessed is not None and assessed.status == "ok" and assessed.level in ("high", "medium"):
        head += _risk_badge(assessed, options)
    head += f'<span class="opp-stage st-{stage}">{_e(OPPORTUNITY_STAGES[stage])}</span></div>'
    ts = int(mail.received_at.timestamp()) if mail is not None and mail.received_at else 0
    parts = [f'<div class="opp-card p-{prio} st-{stage}" data-opp-time="{ts}">{head}']
    if opp.summary:
        parts.append(f'<p class="opp-title">{_e(opp.summary)}</p>')
    if opp.counterparty:
        parts.append(f'<div class="opp-party">对方：{_e(opp.counterparty)}</div>')
    chips: list[str] = []
    if opp.follow_up_date:
        chips.append(
            f'<span class="insight-chip time"><b>跟进日期</b>{_e(opp.follow_up_date)}</span>'
        )
    if opp.amount:
        chips.append(f'<span class="insight-chip"><b>金额/待遇</b>{_e(opp.amount)}</span>')
    for item in opp.timeline[:2]:
        text = f"{item.when} {item.what}".strip()
        if text:
            chips.append(f'<span class="insight-chip"><b>节点</b>{_e(text)}</span>')
    if chips:
        parts.append('<div class="insight-meta">' + "".join(chips) + "</div>")
    if opp.next_action:
        parts.append(f'<p class="opp-line"><b>下一步</b>{_e(opp.next_action)}</p>')
    if opp.risk_notes:
        parts.append(
            f'<p class="opp-line risk"><b>风险提示</b>{_e("；".join(opp.risk_notes[:2]))}</p>'
        )
    if assessed is not None and assessed.status == "ok" and assessed.level in ("high", "medium"):
        parts.append(
            f'<p class="opp-line risk-assess"><b>{_e(RISK_LABELS[assessed.level])}</b>'
            f"{_e(assessed.summary)}</p>"
        )
    if mail is not None:
        link = ""
        if options and options.opportunities_url:
            link = (
                f' · <a class="opp-link" href="{_e(options.opportunities_url)}#opp-{int(opp.email_id)}">'
                "在商机页跟进 →</a>"
            )
        src = f"{mail.sender} · {mail.subject or '(无主题)'}"
        parts.append(f'<div class="opp-fund">来源：{_e(src)}{link}</div>')
    draft_html = _draft_action(opp.email_id, (drafts or {}).get(opp.email_id), options)
    if draft_html:
        parts.append(f'<div class="opp-draft">{draft_html}</div>')
    parts.append("</div>")
    return "".join(parts)


def _opportunity_section(
    opportunities: dict[int, Opportunity] | None,
    verdicts: list[Verdict],
    options: DashboardOptions | None = None,
    drafts: dict[int, EmailDraft] | None = None,
    risks: dict[int, RiskAssessment] | None = None,
) -> str:
    """当日商机线索区块；无商机时返回空字符串（不影响没有商机的日报）。"""
    opps = [opp for opp in (opportunities or {}).values() if _active_opportunity(opp)]
    if not opps:
        return ""
    opps.sort(
        key=lambda opp: (
            0 if opp.stage in ACTIVE_STAGES else 1,
            _OPP_PRIORITY_RANK.get(opp.priority, 1) if opp.stage in ACTIVE_STAGES else 0,
            (opp.follow_up_date or "9999-99-99") if opp.stage in ACTIVE_STAGES else "",
            -int(opp.email_id),
        )
    )
    counts = {stage: 0 for stage in OPPORTUNITY_STAGES}
    for opp in opps:
        stage = opp.stage if opp.stage in counts else "new"
        counts[stage] += 1
    summary = (
        f"共识别 {len(opps)} 条商机：待跟进 {counts['new']} / 跟进中 {counts['following']} / "
        f"已结束 {counts['closed']} / 已忽略 {counts['ignored']}。"
    )
    if options and options.opportunities_url:
        summary += f' <a class="opp-link" href="{_e(options.opportunities_url)}">查看全部并跟进 →</a>'
    mail_by_id = {
        v.mail.email_id: v.mail for v in verdicts if v.mail is not None and v.mail.email_id > 0
    }
    cards = "".join(
        _opp_card(opp, mail_by_id.get(opp.email_id), options, drafts, risks) for opp in opps
    )
    return (
        '<section class="card" data-opp-scope>'
        '<div class="opp-sec-head"><h2><span class="idx">04</span> 商机线索</h2>'
        '<button type="button" class="opp-sort-btn" data-opp-sort aria-pressed="false" '
        'title="按来源邮件接收时间从新到旧排序">按时间排序</button></div>'
        f'<p class="card-sub">{summary}</p>'
        f'<div class="opp-grid">{cards}</div></section>'
    )


def _important_section(
    important: list[Verdict],
    options: DashboardOptions | None = None,
    insights: dict[int, MailInsight] | None = None,
    opportunities: dict[int, Opportunity] | None = None,
    risks: dict[int, RiskAssessment] | None = None,
) -> str:
    done = sum(
        1
        for verdict in important
        if verdict.mail is not None
        and verdict.mail.email_id > 0
        and (insights or {}).get(verdict.mail.email_id) is not None
        and (insights or {})[verdict.mail.email_id].status == "ok"
    )
    summary = f"共 {len(important)} 封，按规则命中或模型高置信度判定"
    summary += f"；其中 {done} 封已生成智能解读。" if done else "。"
    head = (
        '<section class="card"><h2><span class="idx">03</span> 重要邮件置顶</h2>'
        f'<p class="card-sub">{_e(summary)}</p>'
    )
    if not important:
        return head + '<div class="empty">今日无重要邮件。</div></section>'
    rows: list[str] = []
    for verdict in important:
        mail = verdict.mail
        if mail is None:
            continue
        rows.append(
            "<tr>"
            f'<td class="time">{_clock(mail.received_at)}</td>'
            f'<td>{_e(mail.account)}</td>'
            f'<td class="sender">{_e(mail.sender)}</td>'
            f'<td class="subject">{_e(mail.subject or "(无主题)")}'
            f"{_opp_badge((opportunities or {}).get(mail.email_id), options)}"
            f"{_risk_badge((risks or {}).get(mail.email_id), options)}</td>"
            f'<td class="reason">{_e(verdict.reason)}</td>'
            "</tr>"
        )
        extra = _insight_row(verdict, options, insights)
        if extra:
            rows.append(extra)
    return (
        head
        + '<div class="table-wrap"><table class="table-important"><thead><tr>'
        "<th>时间</th><th>账号</th><th>发件人</th><th>标题</th><th>判定理由</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div></section>"
    )


_REVIEW_BUTTONS = (
    ("important", "重要"),
    ("notice", "通知"),
    ("promo", "推广"),
    ("spam", "垃圾"),
)


def _review_form(email_id: int, date: str, options: DashboardOptions) -> str:
    buttons = "".join(
        f'<button type="submit" name="label" value="{label}" class="rv-btn rv-{label}" '
        f'title="确认为{name}">{name}</button>'
        for label, name in _REVIEW_BUTTONS
    )
    return (
        f'<form class="rv-form" method="post" action="{_e(options.review_action)}">'
        f'<input type="hidden" name="csrf" value="{_e(options.csrf_token)}">'
        f'<input type="hidden" name="email_id" value="{int(email_id)}">'
        f'<input type="hidden" name="date" value="{_e(date)}">'
        f"{buttons}</form>"
    )


def _pending_section(daily_pending: list, options: DashboardOptions | None = None) -> str:
    with_actions = bool(options and options.review_action)
    sub = (
        "共 "
        f"{len(daily_pending)} 封，置信度低于阈值或分类失败；点击标签即可人工确认，"
        "确认后作为同发件人的历史先验。"
        if with_actions
        else (
            f"共 {len(daily_pending)} 封，置信度低于阈值或分类失败；"
            "可用 <code>mailwatch review --list</code> 处理。"
        )
    )
    head = (
        '<section class="card"><h2><span class="idx">05</span> 待复核清单</h2>'
        f'<p class="card-sub">{sub}</p>'
    )
    if not daily_pending:
        return head + '<div class="empty">今日无待复核邮件。</div></section>'
    rows: list[str] = []
    for item in daily_pending:
        verdict = item.verdict
        mail = verdict.mail
        if mail is None:
            continue
        action_cell = ""
        if with_actions and options is not None:
            day = mail.received_at.isoformat()[:10] if mail.received_at else ""
            action_cell = f'<td class="review-cell">{_review_form(item.email_id, day, options)}</td>'
        rows.append(
            "<tr>"
            f'<td class="time">#{item.email_id}</td>'
            f'<td class="time">{_clock(mail.received_at)}</td>'
            f'<td>{_e(mail.account)}</td>'
            f'<td class="sender">{_e(mail.sender)}</td>'
            f'<td class="subject">{_e(mail.subject or "(无主题)")}</td>'
            f"<td>{_badge(verdict.label)}</td>"
            f"<td>{_conf(verdict.confidence)}</td>"
            f'<td><span class="source">{_e(verdict.source)}</span></td>'
            f'<td class="reason">{_e(verdict.reason)}</td>'
            f"{action_cell}"
            "</tr>"
        )
    action_head = "<th>人工确认</th>" if with_actions else ""
    return (
        head
        + '<div class="table-wrap"><table><thead><tr>'
        "<th>编号</th><th>时间</th><th>账号</th><th>发件人</th><th>标题</th>"
        f"<th>候选标签</th><th>置信度</th><th>来源</th><th>理由</th>{action_head}"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div></section>"
    )


def _domain_section(top_domains: list[tuple[str, int]]) -> str:
    head = (
        '<section class="card"><h2><span class="idx">06</span> Top 发件人域名</h2>'
        '<p class="card-sub">按当日邮件数排序，跨账号合并。</p>'
    )
    if not top_domains:
        return head + '<div class="empty">今日无发件人域名数据。</div></section>'
    peak = top_domains[0][1] or 1
    rows: list[str] = []
    for rank, (domain, n) in enumerate(top_domains, start=1):
        width = round(n / peak * 100)
        rows.append(
            '<li class="bar-row">'
            f'<span class="bar-rank">{rank}</span>'
            f'<span class="bar-name" title="{_e(domain)}">{_e(domain)}</span>'
            f'<span class="bar-track"><span class="bar-fill" style="width:{width}%"></span></span>'
            f'<span class="bar-num">{n}</span></li>'
        )
    return head + '<ul class="bars">' + "".join(rows) + "</ul></section>"


def _notice_section(
    notices: list[Verdict],
    options: DashboardOptions | None = None,
    insights: dict[int, MailInsight] | None = None,
    opportunities: dict[int, Opportunity] | None = None,
    risks: dict[int, RiskAssessment] | None = None,
) -> str:
    if not notices:
        return (
            '<section class="card"><h2><span class="idx">07</span> 通知类邮件</h2>'
            '<p class="card-sub">系统通知、账单、回执等低优先级但非营销邮件。</p>'
            '<div class="empty">今日无通知类邮件。</div></section>'
        )
    rows: list[str] = []
    for verdict in notices:
        mail = verdict.mail
        if mail is None:
            continue
        rows.append(
            "<tr>"
            f'<td class="time">{_clock(mail.received_at)}</td>'
            f'<td>{_e(mail.account)}</td>'
            f'<td class="sender">{_e(mail.sender)}</td>'
            f'<td class="subject">{_e(mail.subject or "(无主题)")}'
            f"{_opp_badge((opportunities or {}).get(mail.email_id), options)}"
            f"{_risk_badge((risks or {}).get(mail.email_id), options)}</td>"
            f'<td class="reason">{_e(verdict.reason)}</td>'
            "</tr>"
        )
        extra = _insight_row(verdict, options, insights)
        if extra:
            rows.append(extra)
    return (
        '<details class="fold"><summary><span class="idx">07</span> 通知类邮件'
        f'<span class="chip" style="background:#eef3fa;border-color:#dbe6f4;color:#3b6ea8">{len(notices)} 封</span>'
        "</summary>"
        '<div class="fold-body"><div class="table-wrap"><table><thead><tr>'
        "<th>时间</th><th>账号</th><th>发件人</th><th>标题</th><th>理由</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div></div></details>"
    )


def _status_section(run: RunRecord | None, last_ok: str | None) -> str:
    head = (
        '<section class="card"><h2><span class="idx">08</span> 运行状态</h2>'
        '<p class="card-sub">最近一次流水线运行记录与异常信息。</p>'
    )
    if run is None:
        return head + '<div class="empty">暂无运行记录。</div></section>'
    exit_cls = "ok" if run.exit_code == 0 else "bad"
    items = [
        ("拉取", f"{run.fetched} 封", ""),
        ("新增入库", f"{run.inserted} 封", ""),
        ("解析失败", f"{run.failed} 封", "bad" if run.failed else ""),
        ("规则命中", f"{run.rule_hits} 封", ""),
        ("LLM 调用", f"{run.llm_calls} 次", ""),
        ("Token 消耗", f"{run.llm_tokens}", ""),
        ("耗时", f"{run.duration_ms} ms", ""),
        ("退出码", str(run.exit_code), exit_cls),
    ]
    cards = "".join(
        f'<div class="status-item"><span class="status-label">{label}</span>'
        f'<span class="status-value {cls}">{value}</span></div>'
        for label, value, cls in items
    )
    if run.errors:
        lis = "".join(f"<li>{_e(err)}</li>" for err in run.errors)
        errors = f'<div class="errors"><strong>异常（{len(run.errors)}）</strong><ul>{lis}</ul></div>'
    else:
        errors = ""
    finished = run.finished_at.strftime("%Y-%m-%d %H:%M:%S") if run.finished_at else "—"
    return (
        head
        + f'<div class="status-grid">{cards}</div>'
        + errors
        + f'<div class="footnote">最近运行完成：{_e(finished)}　·　上次成功时间：{_e(last_ok or "—")}</div>'
        + "</section>"
    )


def _account_table(stats: list) -> str:
    if len(stats) <= 1:
        return ""
    rows: list[str] = []
    for stat in stats:
        unlabeled = max(0, stat.total - stat.spam - stat.promo - stat.notice - stat.important)
        rows.append(
            "<tr>"
            f'<td><span class="source">{_e(stat.account)}</span></td>'
            f'<td class="num">{stat.total}</td><td class="num">{stat.important}</td>'
            f'<td class="num">{stat.notice}</td><td class="num">{stat.promo}</td>'
            f'<td class="num">{stat.spam}</td><td class="num">{unlabeled}</td>'
            "</tr>"
        )
    return (
        '<section class="card"><h2><span class="idx">02</span> 按账号分布</h2>'
        '<p class="card-sub">同一日按账号拆分，汇总口径与上方一致。</p>'
        '<div class="table-wrap"><table><thead><tr>'
        "<th>账号</th><th>总数</th><th>重要</th><th>通知</th><th>推广</th><th>垃圾</th><th>未定性</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div></section>"
    )


def _mail_section(data: _DayData, options: DashboardOptions | None = None) -> str:
    """当日全部邮件明细：可按分类 / 待复核筛选；顶部 KPI 卡片点击后联动筛选。"""
    verdicts = [v for v in data.verdicts if v.mail is not None]
    pending_ids = {item.email_id for item in data.pending if item.email_id}
    counts = data.counts
    head = (
        '<section class="card mail-card">'
        '<h2><span class="idx">02</span> 邮件明细</h2>'
        f'<p class="card-sub">当日全部邮件共 {len(verdicts)} 封；点击上方指标卡片或下方分类可筛选查看对应邮件。</p>'
    )
    if not verdicts:
        return head + '<div class="empty">今日无邮件明细。</div></section>'

    filters: list[tuple[str, str, int]] = [
        ("all", "全部", data.total),
        ("important", "重要", counts.get("important", 0)),
        ("notice", "通知", counts.get("notice", 0)),
        ("promo", "推广", counts.get("promo", 0)),
        ("spam", "垃圾", counts.get("spam", 0)),
        ("pending", "待复核", len(data.pending)),
    ]
    if counts.get(UNKNOWN_LABEL, 0) > 0:
        filters.append((UNKNOWN_LABEL, "未定性", counts[UNKNOWN_LABEL]))
    chips = "".join(
        f'<button type="button" class="mf-btn{" active" if key == "all" else ""}" '
        f'data-mail-filter="{_e(key)}" aria-pressed="{"true" if key == "all" else "false"}">'
        f'{_e(name)} <b>{value}</b></button>'
        for key, name, value in filters
    )

    with_actions = bool(
        options and options.csrf_token and (options.draft_action or options.drafts_url)
    )
    rows: list[str] = []
    for verdict in verdicts:
        mail = verdict.mail
        if mail is None:
            continue
        label = verdict.label if verdict.label in LABEL_NAMES else UNKNOWN_LABEL
        pending = "1" if mail.email_id in pending_ids else "0"
        subject = mail.subject or "(无主题)"
        snippet = " ".join((mail.body_snippet or "").split())
        if len(snippet) > 90:
            snippet = snippet[:90] + "…"
        snippet_html = f'<span class="mail-snippet">{_e(snippet)}</span>' if snippet else ""
        badge = _opp_badge((data.opportunities or {}).get(mail.email_id), options)
        badge += _risk_badge((data.risks or {}).get(mail.email_id), options)
        action_td = ""
        if with_actions:
            action = _draft_action(mail.email_id, (data.drafts or {}).get(mail.email_id), options)
            action_td = f'<td class="mail-action">{action}</td>'
        rows.append(
            f'<tr class="mail-row" id="mail-{mail.email_id}" data-label="{_e(label)}" '
            f'data-pending="{pending}">'
            f'<td class="time">{_clock(mail.received_at)}</td>'
            f'<td>{_e(mail.account)}</td>'
            f'<td class="sender">{_e(mail.sender)}</td>'
            f'<td class="subject"><span class="mail-subject">{_e(subject)}</span>{badge}{snippet_html}</td>'
            f'<td>{_badge(label)}</td>'
            f'<td>{_conf(verdict.confidence)}</td>'
            f'<td class="reason">{_e(verdict.reason)}</td>'
            f"{action_td}</tr>"
        )
    action_head = "<th>操作</th>" if with_actions else ""
    return (
        head
        + f'<div class="mail-filter" role="group" aria-label="按分类筛选邮件">{chips}'
        f'<span class="mail-shown">显示 {len(verdicts)} 封</span></div>'
        '<div class="table-wrap mail-table-wrap"><table class="table-mail"><thead><tr>'
        "<th>时间</th><th>账号</th><th>发件人</th><th>标题</th><th>分类</th><th>置信度</th><th>判定理由</th>"
        f"{action_head}"
        "</tr></thead><tbody>"
        + "".join(rows)
        + '</tbody></table></div><div class="empty mail-empty" hidden>该分类下暂无邮件。</div></section>'
    )


def _collect_day(
    conn: sqlite3.Connection,
    snapshot: ConfigSnapshot,
    date: str,
    accounts: list[str] | None = None,
) -> _DayData:
    """收集某日渲染所需的统计与明细（只读）。"""
    account_names = list(accounts) if accounts else [a.name for a in snapshot.accounts]
    stats = store.query_stats(conn, date, accounts)
    verdicts = store.list_verdicts(conn, date, accounts)

    total = sum(stat.total for stat in stats)
    counts: dict[str, int] = {
        "important": sum(s.important for s in stats),
        "notice": sum(s.notice for s in stats),
        "promo": sum(s.promo for s in stats),
        "spam": sum(s.spam for s in stats),
    }
    counts[UNKNOWN_LABEL] = max(0, total - sum(counts.values()))

    pending = [
        item
        for item in store.list_pending(conn)
        if item.verdict.mail is not None
        and item.verdict.mail.received_at is not None
        and item.verdict.mail.received_at.isoformat()[:10] == date
        and (not accounts or item.verdict.mail.account in account_names)
    ]
    important = [v for v in verdicts if v.label == "important" and not v.needs_review]
    notices = [v for v in verdicts if v.label == "notice"]

    top_n = int(snapshot.config.get("report", {}).get("top_senders", 10))
    domain_counts: dict[str, int] = {}
    for stat in stats:
        for domain, n in stat.by_domain.items():
            domain_counts[domain] = domain_counts.get(domain, 0) + int(n)
    top_domains = sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_n]

    hours = [0] * 24
    for stat in stats:
        for hour, n in stat.by_hour.items():
            try:
                h = int(hour)
            except (TypeError, ValueError):
                continue
            if 0 <= h < 24:
                hours[h] += int(n)

    insight_ids = [
        verdict.mail.email_id
        for verdict in (*important, *notices)
        if verdict.mail is not None and verdict.mail.email_id > 0
    ]
    insights = store.get_insights(conn, insight_ids)

    day_opp_records = store.get_opportunities(
        conn,
        [
            verdict.mail.email_id
            for verdict in verdicts
            if verdict.mail is not None and verdict.mail.email_id > 0
        ],
    )
    opportunities = {
        email_id: opp
        for email_id, opp in day_opp_records.items()
        if _active_opportunity(opp)
    }

    day_drafts = store.get_drafts(
        conn,
        [
            verdict.mail.email_id
            for verdict in verdicts
            if verdict.mail is not None and verdict.mail.email_id > 0
        ],
    )
    drafts = {
        email_id: draft for email_id, draft in day_drafts.items() if draft.status == "ok"
    }

    day_risks = store.get_risks(
        conn,
        [
            verdict.mail.email_id
            for verdict in verdicts
            if verdict.mail is not None and verdict.mail.email_id > 0
        ],
    )
    risks = {email_id: risk for email_id, risk in day_risks.items() if risk.status == "ok"}

    return _DayData(
        date=date,
        account_names=account_names,
        stats=stats,
        verdicts=verdicts,
        total=total,
        counts=counts,
        pending=pending,
        important=important,
        notices=notices,
        top_domains=top_domains,
        hours=hours,
        run=store.latest_run_record(conn),
        last_ok=store.last_success_at(conn),
        insights=insights,
        opportunities=opportunities,
        drafts=drafts,
        risks=risks,
    )


def _risk_alert_section(
    risks: dict[int, RiskAssessment] | None,
    verdicts: list[Verdict],
    options: DashboardOptions | None = None,
) -> str:
    """当日高风险邮件提醒：列出高风险邮件主题与结论，Web 端可跳到风险页卡片。"""
    high = [
        risk
        for risk in (risks or {}).values()
        if risk.status == "ok" and risk.level == "high"
    ]
    if not high:
        return ""
    mail_by_id = {
        v.mail.email_id: v.mail
        for v in verdicts
        if v.mail is not None and v.mail.email_id > 0
    }

    def sort_key(risk: RiskAssessment) -> tuple:
        mail = mail_by_id.get(risk.email_id)
        received = mail.received_at.timestamp() if mail is not None and mail.received_at else 0.0
        return (-received, -risk.email_id)

    high.sort(key=sort_key)
    items: list[str] = []
    for risk in high:
        mail = mail_by_id.get(risk.email_id)
        subject = mail.subject if mail is not None and mail.subject else "(无主题)"
        text = f"{subject}：{risk.summary}" if risk.summary else subject
        if options and options.risks_url:
            items.append(
                f'<li><a href="{_e(options.risks_url)}#risk-{int(risk.email_id)}">'
                f"{_e(text)}</a></li>"
            )
        else:
            items.append(f"<li>{_e(text)}</li>")
    return (
        '<section class="card risk-alert-card">'
        '<h2><span class="idx">!</span> 风险提醒</h2>'
        f'<p class="card-sub">当日有 {len(high)} 封高风险邮件，请谨慎对待其中的链接、附件与付款/账号要求。</p>'
        f'<ul class="risk-alert-list">{"".join(items)}</ul></section>'
    )


def _day_sections(data: _DayData, options: DashboardOptions | None = None) -> str:
    """渲染单日日报主体：KPI、分布图、清单与运行状态（不含页头页脚）。"""
    date = data.date
    total = data.total
    counts = data.counts

    kpis = "".join(
        [
            _kpi(
                "邮件总量",
                total,
                f"{len(data.account_names)} 个账号 · {date}",
                "#0f1b2d",
                filter_key="all",
            ),
            _kpi(
                "重要",
                counts["important"],
                _pct_note(counts["important"], total),
                LABEL_COLORS["important"],
                filter_key="important",
            ),
            _kpi(
                "通知",
                counts["notice"],
                _pct_note(counts["notice"], total),
                LABEL_COLORS["notice"],
                filter_key="notice",
            ),
            _kpi(
                "推广",
                counts["promo"],
                _pct_note(counts["promo"], total),
                LABEL_COLORS["promo"],
                filter_key="promo",
            ),
            _kpi(
                "垃圾",
                counts["spam"],
                _pct_note(counts["spam"], total),
                LABEL_COLORS["spam"],
                filter_key="spam",
            ),
            _kpi(
                "待复核",
                len(data.pending),
                "需人工确认" if data.pending else "队列为空",
                "#b45309",
                "kpi-pending" if data.pending else "kpi-pending zero",
                filter_key="pending",
            ),
        ]
    )

    legend = "".join(
        f'<li><span class="dot" style="background:{LABEL_COLORS[key]}"></span>'
        f'<span>{LABEL_NAMES[key]}</span><span class="num">{counts[key]}</span>'
        f'<span class="pct">{_pct_text(counts[key], total)}</span></li>'
        for key in LABEL_ORDER
        if key != UNKNOWN_LABEL or counts[UNKNOWN_LABEL] > 0
    )

    if total == 0:
        dist_body = '<div class="empty">该日暂无统计数据。</div>'
        hour_sub = "按接收时间的小时分布。"
        hour_body = '<div class="empty">该日暂无统计数据。</div>'
    else:
        dist_body = (
            '<div class="donut-wrap">'
            + _donut(total, counts)
            + f'<ul class="legend">{legend}</ul></div>'
        )
        peak_hour = max(range(24), key=lambda h: data.hours[h])
        hour_sub = (
            f"按接收时间的小时分布，高峰 {peak_hour:02d}:00（{data.hours[peak_hour]} 封）。"
            if data.hours[peak_hour] > 0
            else "按接收时间的小时分布。"
        )
        hour_body = _hours_chart(data.hours)

    return f"""
<section class="kpi-grid" aria-label="关键指标">{kpis}</section>

{_risk_alert_section(data.risks, data.verdicts, options)}

<div class="grid-2">
  <section class="card">
    <h2><span class="idx">02</span> 分类分布</h2>
    <p class="card-sub">按重要 / 通知 / 推广 / 垃圾 / 未定性汇总。</p>
    {dist_body}
  </section>
  <section class="card">
    <h2><span class="idx">02</span> 接收时段</h2>
    <p class="card-sub">{hour_sub}</p>
    {hour_body}
  </section>
</div>

{_account_table(data.stats)}

{_mail_section(data, options)}

{_important_section(data.important, options, data.insights, data.opportunities, data.risks)}

{_opportunity_section(data.opportunities, data.verdicts, options, data.drafts, data.risks)}

{_pending_section(data.pending, options)}

{_domain_section(data.top_domains)}

{_notice_section(data.notices, options, data.insights, data.opportunities, data.risks)}

{_status_section(data.run, data.last_ok)}
"""


def build_html(
    conn: sqlite3.Connection,
    snapshot: ConfigSnapshot,
    date: str,
    accounts: list[str] | None = None,
) -> str:
    """从库内统计与明细渲染单日可视化日报 HTML（只读，不重算统计）。"""
    data = _collect_day(conn, snapshot, date, accounts)
    accounts_text = "、".join(data.account_names) or "无"
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    chips = (
        f'<span class="chip">账号 {_e(accounts_text)}</span>'
        f'<span class="chip">规则版本 {_e(snapshot.rule_version)}</span>'
        f'<span class="chip ghost">生成于 {_e(generated)}</span>'
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>邮件监控日报 {_e(date)}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="page">
<header class="hero">
  <div class="hero-main">
    <div class="eyebrow">MAILWATCH · 邮件监控日报</div>
    <h1>{_e(date)}</h1>
    <div class="hero-sub">统计日期按邮件接收时间、本地时区归日</div>
  </div>
  <div class="hero-side">{chips}</div>
</header>
{_day_sections(data)}
<div class="foot">由 mailwatch 生成 · 数据来自本地 SQLite · 报表不含任何凭证</div>
</div>
<script>{_MAIL_FILTER_JS}{_OPP_SORT_JS}</script>
</body>
</html>
"""


def dashboard_dates(
    conn: sqlite3.Connection,
    days: int = 5,
    accounts: list[str] | None = None,
) -> list[str]:
    """最近有邮件记录的 N 个日期，按时间升序返回（风险页与商机页复用同一口径）。"""
    return store.recent_mail_dates(conn, days, accounts=accounts)


def _day_card(data: _DayData, active: bool) -> str:
    total = data.total
    segments: list[str] = []
    if total > 0:
        for key in LABEL_ORDER:
            n = int(data.counts.get(key, 0))
            if n > 0:
                segments.append(
                    f'<i style="width:{n / total * 100:.2f}%;background:{LABEL_COLORS[key]}"></i>'
                )
    segments_html = "".join(segments) or '<i style="width:0"></i>'
    minis = "".join(
        f'<span class="mini" title="{LABEL_NAMES[key]}"><i style="background:{LABEL_COLORS[key]}"></i>'
        f"{data.counts[key]}</span>"
        for key in LABEL_ORDER
        if key != UNKNOWN_LABEL or data.counts[UNKNOWN_LABEL] > 0
    )
    pending = (
        f'<span class="day-pending">待复核 {len(data.pending)}</span>' if data.pending else ""
    )
    selected = "true" if active else "false"
    tabindex = "0" if active else "-1"
    return (
        f'<button type="button" class="day-card" role="tab" '
        f'id="tab-{_e(data.date)}" aria-controls="panel-{_e(data.date)}" '
        f'aria-selected="{selected}" tabindex="{tabindex}" data-date="{_e(data.date)}">'
        f'<span class="day-head"><span class="day-date">{_e(data.date[5:])}</span>'
        f'<span class="day-week">{_e(_weekday(data.date))}</span></span>'
        f'<span class="day-total"><strong>{total}</strong>封邮件</span>'
        f'<span class="day-stack" aria-hidden="true">{segments_html}</span>'
        f'<span class="day-counts">{minis}{pending}</span>'
        "</button>"
    )


def build_dashboard(
    conn: sqlite3.Connection,
    snapshot: ConfigSnapshot,
    *,
    days: int = 5,
    accounts: list[str] | None = None,
    options: DashboardOptions | None = None,
) -> str:
    """渲染近 N 个有记录日期的看板：点击日期卡片切换当日完整日报。

    options 供 Web 版注入顶栏、提示条与人工复核表单；默认 None 时输出与
    静态看板完全一致。
    """
    dates = dashboard_dates(conn, days=days, accounts=accounts)
    account_names = list(accounts) if accounts else [a.name for a in snapshot.accounts]
    accounts_text = "、".join(account_names) or "无"
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    chips = (
        f'<span class="chip">账号 {_e(accounts_text)}</span>'
        f'<span class="chip">规则版本 {_e(snapshot.rule_version)}</span>'
        f'<span class="chip ghost">生成于 {_e(generated)}</span>'
    )
    opt = options or DashboardOptions()
    empty_hint = opt.empty_hint or (
        "暂无日报数据，请先运行 <code>mailwatch run</code>。"
    )

    if not dates:
        content = f'<div class="empty" style="margin-top:16px">{empty_hint}</div>'
    else:
        day_data = [_collect_day(conn, snapshot, d, accounts) for d in dates]
        latest = dates[-1]
        cards = "".join(_day_card(data, data.date == latest) for data in day_data)
        panel_parts: list[str] = []
        for data in day_data:
            hidden = "" if data.date == latest else " hidden"
            panel_parts.append(
                f'<section class="day-panel" role="tabpanel" id="panel-{_e(data.date)}" '
                f'aria-labelledby="tab-{_e(data.date)}" data-date="{_e(data.date)}"{hidden}>'
                f'<div class="panel-head"><span class="panel-date">{_e(data.date)} · '
                f"{_e(_weekday(data.date))} · {data.total} 封邮件</span>"
                '<span class="panel-note">点击上方日期卡片切换</span></div>'
                f"{_day_sections(data, opt if options is not None else None)}</section>"
            )
        panels = "\n".join(panel_parts)
        legend = "".join(
            f'<span><i style="background:{LABEL_COLORS[key]}"></i>{LABEL_NAMES[key]}</span>'
            for key in LABEL_ORDER
        )
        content = f"""
<div class="strip-head">
  <span class="strip-title">近 {len(dates)} 天有邮件记录的日期（点击切换）</span>
  <span class="strip-legend">{legend}</span>
</div>
<nav class="day-strip" role="tablist" aria-label="选择日期">{cards}</nav>
{panels}
"""

    first, last = (dates[0], dates[-1]) if dates else ("—", "—")
    date_range = f"{first} — {last}" if len(dates) > 1 else first
    sub = (
        f"{date_range} · 最近 {len(dates)} 个有邮件记录的日期 · 点击日期查看当天日报"
        if dates
        else "暂无有邮件记录的日期"
    )
    title = opt.title or f"邮件监控日报看板 · 近 {len(dates) or days} 天"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title>
<style>{_CSS}{opt.extra_css}</style>
</head>
<body>
<div class="page">
{opt.topbar_html}{opt.flash_html}
<header class="hero">
  <div class="hero-main">
    <div class="eyebrow">MAILWATCH · 日报看板</div>
    <h1>近 {len(dates) or days} 天日报</h1>
    <div class="hero-sub">{_e(sub)}</div>
  </div>
  <div class="hero-side">{chips}</div>
</header>
{content}
<div class="foot">由 mailwatch 生成 · 数据来自本地 SQLite · 报表不含任何凭证</div>
</div>
<script>{_DASHBOARD_JS}</script>
<script>{_MAIL_FILTER_JS}{_OPP_SORT_JS}</script>
</body>
</html>
"""
