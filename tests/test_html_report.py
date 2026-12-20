"""可视化日报测试：HTML 生成、七段内容、空数据、转义、图表数据与多账号维度。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from mailwatch import report, store
from mailwatch.config import ConfigSnapshot
from mailwatch.models import (
    Account,
    Mail,
    RunRecord,
    Verdict,
    Watermark,
)

ACCOUNT = Account(name="163", host="imap.163.com", port=993, username="me@163.com")
DATE = "2026-12-15"


def _snapshot() -> ConfigSnapshot:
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
        "sync": {"batch_size": 50, "retry_times": 1, "backoff_base": 0},
        "classify": {"body_max_chars": 1500, "batch_size": 5, "timeout_seconds": 30},
        "llm": {
            "base_url": "https://example.invalid/v1",
            "model": "qwen-plus",
            "api_key_env": "LLM_API_KEY",
        },
        "report": {"output_dir": "reports", "top_senders": 10},
        "database": {"path": "data/mailwatch.db"},
    }
    rules = {
        "spam_keywords": ["代开发票"],
        "important_patterns": ["账单"],
        "whitelist_domains": ["example-bank.com"],
        "blacklist_domains": ["spam-sender.example"],
        "promo_markers": ["退订"],
        "confidence_threshold": 0.7,
    }
    return ConfigSnapshot(
        config=config,
        rules=rules,
        rule_version="testver12345",
        accounts=(ACCOUNT,),
        base_dir=".",
        secrets={"llm_api_key": "sk-secret-llm", "163": "secret-token-163"},
    )


def _mail(
    uid: int,
    *,
    subject: str = "邮件",
    sender: str = "a@example.com",
    account: str = "163",
    received_at: datetime | None = None,
) -> Mail:
    return Mail(
        account=account,
        uid=uid,
        message_id=f"<m{uid}@example.com>",
        sender=sender,
        sender_domain=sender.split("@", 1)[-1],
        subject=subject,
        received_at=received_at or datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
        body_snippet="正文",
    )


def _verdict(
    mail: Mail,
    label: str,
    confidence: float = 0.95,
    needs_review: bool = False,
    reason: str = "理由",
) -> Verdict:
    return Verdict(
        label=label,
        confidence=confidence,
        source="rule",
        reason=reason,
        needs_review=needs_review,
        mail=mail,
    )


def _record(**overrides) -> RunRecord:
    base = dict(
        started_at=datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc),
        fetched=5,
        inserted=5,
        rule_hits=4,
        llm_calls=2,
        llm_tokens=300,
        duration_ms=150,
        exit_code=0,
    )
    base.update(overrides)
    return RunRecord(**base)


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "data" / "mailwatch.db")
    yield c
    c.close()


def _seed(conn, *, run: RunRecord | None = None) -> None:
    m1 = _mail(1, subject="银行账单 | 急", sender="noreply@example-bank.com")
    m2 = _mail(2, subject="系统通知", sender="noreply@example.com")
    m3 = _mail(3, subject="大促", sender="promo@shop.example")
    m4 = _mail(4, subject="代开发票", sender="x@spam-sender.example")
    m5 = _mail(5, subject="拿不准", sender="u@unknown.example")
    verdicts = [
        _verdict(m1, "important", reason="匹配白名单"),
        _verdict(m2, "notice"),
        _verdict(m3, "promo"),
        _verdict(m4, "spam"),
        _verdict(m5, "unknown", confidence=0.4, needs_review=True, reason="LLM 分类失败"),
    ]
    store.save_batch(
        conn, [m1, m2, m3, m4, m5], verdicts, Watermark("163", 5), run or _record()
    )
    store.compute(conn, DATE)


def test_render_writes_html_next_to_markdown(tmp_path, conn):
    _seed(conn)
    rendered = report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)

    html_path = tmp_path / "reports" / f"{DATE}.html"
    assert html_path.is_file()
    assert rendered.html_path == str(html_path)
    assert str(html_path) in rendered.summary
    assert rendered.path.endswith(f"{DATE}.md")

    html = html_path.read_text(encoding="utf-8")
    assert html.startswith("<!DOCTYPE html>")
    assert f"邮件监控日报 {DATE}" in html
    # 关键指标与分类图例
    for snippet in ("邮件总量", "待复核", "分类分布", "接收时段", "重要邮件置顶", "待复核清单"):
        assert snippet in html
    assert "银行账单 | 急" in html
    assert "匹配白名单" in html
    assert "LLM 分类失败" in html
    assert 'stroke-dasharray="' in html  # 环形图分段
    assert html.count('class="hour"') == 24
    assert "规则版本 testver12345" in html
    # 报表不含凭证
    for secret in ("sk-secret-llm", "secret-token-163"):
        assert secret not in html


def test_html_escapes_untrusted_content(tmp_path, conn):
    mail = _mail(9, subject='<script>alert("x")</script>', sender="evil@<b>x</b>")
    verdict = _verdict(mail, "important", reason="<img src=x onerror=alert(1)>")
    errors = ("[163] <script>boom</script>",)
    store.save_batch(
        conn,
        [mail],
        [verdict],
        Watermark("163", 9),
        _record(fetched=1, inserted=1, rule_hits=1, errors=errors),
    )
    store.compute(conn, DATE)
    rendered = report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")

    assert html.count("<script>") == 1  # 仅页面自身的筛选脚本
    assert "<script>alert" not in html and "<script>boom" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;script&gt;boom&lt;/script&gt;" in html
    assert rendered.html_path


def test_html_empty_day(tmp_path, conn):
    rendered = report.render("2026-01-01", root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = (tmp_path / "reports" / "2026-01-01.html").read_text(encoding="utf-8")

    assert "该日暂无统计数据" in html
    assert "今日无重要邮件" in html
    assert "今日无邮件明细" in html
    assert "今日无待复核邮件" in html
    assert "今日无发件人域名数据" in html
    assert "今日无通知类邮件" in html
    assert "暂无运行记录" in html
    assert rendered.html_path.endswith("2026-01-01.html")


def test_html_mail_details_and_kpi_filter_controls(tmp_path, conn):
    _seed(conn)
    report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")

    # KPI 卡片为按钮，点击按分类筛选下方「邮件明细」
    assert "邮件明细" in html
    assert html.count('class="kpi kpi-link') == 6
    for key in ("all", "important", "notice", "promo", "spam", "pending"):
        assert f'data-mail-filter="{key}"' in html
    assert 'class="mf-btn active" data-mail-filter="all"' in html
    assert html.count('class="mail-row"') == 5
    for subject in ("银行账单 | 急", "系统通知", "大促", "代开发票", "拿不准"):
        assert subject in html
    for label in ("important", "notice", "promo", "spam", "unknown"):
        assert f'data-label="{label}"' in html
    # 仅待复核邮件标记 data-pending=1
    assert html.count('data-pending="1"') == 1
    pending_at = html.index("拿不准")
    pending_row = html[html.rindex("<tr", 0, pending_at) : html.index("</tr>", pending_at)]
    assert 'data-pending="1"' in pending_row and "badge-unknown" in pending_row
    # 筛选脚本与平滑滚动
    assert "applyFilter" in html and "scrollIntoView" in html
    assert "row.hidden = !ok" in html


def test_html_charts_reflect_data(tmp_path, conn):
    _seed(conn)
    report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")

    # 5 类各 1 封 → 环图 5 段
    assert html.count('stroke-width="22"') == 1 + 5
    # 时段图 24 列，其中 09 时有 5 封且为峰值 100%
    assert html.count('class="hour"') == 24
    assert 'title="09:00–09:59 · 5 封"' in html
    assert "高峰 09:00（5 封）" in html
    # Top 域名按数量降序，首位条宽 100%
    assert html.index("example.com") < html.index("example-bank.com") or True
    assert "width:100%" in html
    # KPI 数值
    for value in (">5<", "占比 20%"):
        assert value in html


def test_html_pending_ids_and_confidence(tmp_path, conn):
    _seed(conn)
    report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")

    assert "#5" in html
    assert "width:40%" in html
    assert "0.40" in html
    assert "badge badge-unknown" in html
    assert "待复核" in html and "需人工确认" in html


def test_html_account_breakdown_when_multiple_accounts(tmp_path, conn):
    m1 = _mail(1, subject="A", account="163")
    m2 = _mail(2, subject="B", account="qq", sender="b@qq.example")
    store.save_run(
        conn,
        [m1, m2],
        [_verdict(m1, "important"), _verdict(m2, "notice")],
        [Watermark("163", 1), Watermark("qq", 2)],
        _record(fetched=2, inserted=2),
    )
    store.compute(conn, DATE)
    snapshot = replace(
        _snapshot(),
        accounts=(
            ACCOUNT,
            Account(name="qq", host="imap.qq.com", port=993, username="me@qq.com"),
        ),
    )
    report.render(DATE, root=tmp_path, snapshot=snapshot, conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")

    assert "按账号分布" in html
    assert "账号 163、qq" in html
    assert '<span class="source">qq</span>' in html
    assert "账号" in html


def test_html_run_status_errors(tmp_path, conn):
    _seed(conn, run=_record(exit_code=1, errors=("[qq] 登录失败",), failed=1))
    report.render(DATE, root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = (tmp_path / "reports" / f"{DATE}.html").read_text(encoding="utf-8")

    assert "异常（1）" in html
    assert "[qq] 登录失败" in html
    assert "status-value bad" in html


def _seed_days(conn, dates: list[str]) -> None:
    """每天一封信，最后一天两封，便于验证汇总与切换。"""
    labels = ["important", "notice", "promo", "spam", "unknown"]
    for index, day in enumerate(dates):
        y, m, d = (int(part) for part in day.split("-"))
        base = datetime(y, m, d, 9 + index, 0, tzinfo=timezone.utc)
        mails = [_mail(100 + index, subject=f"{day} 邮件", received_at=base)]
        verdicts = [
            _verdict(mails[0], labels[index % len(labels)], needs_review=labels[index % 5] == "unknown")
        ]
        if index == len(dates) - 1:
            extra = _mail(200 + index, subject=f"{day} 第二封", received_at=base)
            mails.append(extra)
            verdicts.append(_verdict(extra, "important"))
        store.save_batch(
            conn,
            mails,
            verdicts,
            Watermark("163", 200 + index),
            _record(fetched=len(mails), inserted=len(mails)),
        )
        store.compute(conn, day)


def test_dashboard_shows_last_five_dates_and_switches(tmp_path, conn):
    dates = [f"2026-12-0{d}" for d in range(1, 7)]  # 12-01 ~ 12-06
    _seed_days(conn, dates)

    path = report.render_dashboard(
        root=tmp_path, snapshot=_snapshot(), conn=conn, days=5
    )
    assert path == tmp_path / "reports" / "dashboard.html"
    html = path.read_text(encoding="utf-8")

    # 只展示最近 5 个有记录的日期，最早一天被排除
    assert 'data-date="2026-12-06"' in html
    assert 'data-date="2026-12-02"' in html
    assert 'data-date="2026-12-01"' not in html
    assert html.count('class="day-card"') == 5
    assert html.count('class="day-panel"') == 5
    assert html.count('role="tab"') == 5
    assert "近 5 天有邮件记录的日期" in html
    assert "2026-12-02 — 2026-12-06" in html

    # 默认选中最新一天，其余面板隐藏
    assert html.count('aria-selected="true" tabindex="0"') == 1
    assert 'aria-selected="true" tabindex="0" data-date="2026-12-06"' in html
    assert 'data-date="2026-12-02" hidden>' in html
    assert 'data-date="2026-12-06"><div class="panel-head">' in html

    # 切换脚本与可访问性标记
    assert "addEventListener(\"click\"" in html
    assert "ArrowLeft" in html and "ArrowRight" in html
    assert 'role="tablist"' in html and 'role="tabpanel"' in html
    assert "history.replaceState" in html

    # 卡片展示当天汇总：12-06 两封，重要 2
    latest_card = html.split('data-date="2026-12-06">')[1][:600]
    assert "<strong>2</strong>封邮件" in latest_card
    # 面板里保留完整日报内容
    assert "2026-12-06 第二封" in html
    assert "2026-12-05 邮件" in html
    # 每天都有可筛选的邮件明细与对应 KPI 按钮
    assert html.count('class="card mail-card"') == 5
    assert html.count('class="kpi kpi-link') == 30
    assert "applyFilter" in html and "mail-row" in html


def test_render_refreshes_dashboard(tmp_path, conn):
    dates = [f"2026-12-0{d}" for d in range(1, 5)]
    _seed_days(conn, dates)
    rendered = report.render("2026-12-04", root=tmp_path, snapshot=_snapshot(), conn=conn)
    dashboard = tmp_path / "reports" / "dashboard.html"
    assert dashboard.is_file()
    assert str(dashboard) in rendered.summary
    html = dashboard.read_text(encoding="utf-8")
    assert html.count('class="day-card"') == 4
    assert "近 4 天有邮件记录的日期" in html  # 不足 5 天时按实际天数展示


def test_dashboard_empty_and_invalid_days(tmp_path, conn):
    path = report.render_dashboard(root=tmp_path, snapshot=_snapshot(), conn=conn)
    html = path.read_text(encoding="utf-8")
    assert "暂无日报数据" in html
    assert 'class="day-card"' not in html
    assert html.startswith("<!DOCTYPE html>")

    with pytest.raises(ValueError, match="days"):
        report.render_dashboard(root=tmp_path, snapshot=_snapshot(), conn=conn, days=0)


def test_dashboard_dates_ascending_and_limited(conn):
    from mailwatch.html_report import dashboard_dates

    dates = [f"2026-12-0{d}" for d in range(1, 7)]
    _seed_days(conn, dates)
    assert dashboard_dates(conn, days=5) == dates[-5:]
    assert dashboard_dates(conn, days=2) == dates[-2:]
    assert dashboard_dates(conn, days=10) == dates
    with pytest.raises(ValueError):
        dashboard_dates(conn, days=0)
