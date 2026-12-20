"""M13 运行入口与调度：子命令、文件锁、退出码与结构化日志。

业务逻辑由各模块实现；本模块只做编排与错误收敛，不实现业务规则。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__, fetcher, parser, report, store
from .classifier import Classifier, create_classifier, judge
from .config import ConfigError, ConfigSnapshot, load
from .models import DRAFT_TONES, LABELS, Report, RunRecord, SyncOutcome

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_CONFIG = 2

_DAILY_STAT_HINT = "可用 `mailwatch run --date YYYY-MM-DD` 生成该日统计"

_LOG = logging.getLogger("mailwatch")


class JsonFormatter(logging.Formatter):
    """输出单行 JSON 日志，便于定时任务收集；禁止打印凭证。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(JsonFormatter())
    _LOG.handlers.clear()
    _LOG.addHandler(handler)
    _LOG.setLevel(level.upper())


class FileLock:
    """跨进程互斥锁：同一时刻只允许一个实例运行。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise RuntimeError(f"已有实例正在运行（锁文件 {self.path}）") from exc
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        return self

    def __exit__(self, *_exc: object) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--date", help="目标日期 YYYY-MM-DD，默认昨天")
    parser.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mailwatch",
        description="邮件监控与智能分类系统：只读采集、分类统计与日报",
    )
    parser.add_argument("--version", action="version", version=f"mailwatch {__version__}")
    parser.add_argument("--verbose", action="store_true", help="输出 DEBUG 日志")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="完整运行：采集 → 判定 → 落库 → 统计 → 日报")
    _add_common(p_run)

    p_report = sub.add_parser("report", help="按日期渲染日报（Markdown + 可视化 HTML + 近 5 天看板）")
    _add_common(p_report)

    p_dashboard = sub.add_parser("dashboard", help="生成近 N 天可视化日报看板（reports/dashboard.html）")
    p_dashboard.add_argument("--days", type=int, default=5, help="展示最近 N 个有邮件记录的日期，默认 5")
    p_dashboard.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")

    p_insights = sub.add_parser(
        "insights", help="用邮件解析智能体为重要/通知邮件生成或重新生成智能解读"
    )
    p_insights.add_argument("--date", help="只处理该接收日期 YYYY-MM-DD，默认全部日期")
    p_insights.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")
    p_insights.add_argument("--email-id", type=int, dest="email_id", help="只处理指定邮件编号")
    p_insights.add_argument("--force", action="store_true", help="已生成过的也重新生成")

    p_followup = sub.add_parser(
        "followup", help="用客户跟进智能体识别邮件中的商机，抽取商机画像与跟进计划"
    )
    p_followup.add_argument("--date", help="只处理该接收日期 YYYY-MM-DD，默认全部日期")
    p_followup.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")
    p_followup.add_argument("--email-id", type=int, dest="email_id", help="只处理指定邮件编号")
    p_followup.add_argument("--force", action="store_true", help="已识别过的也重新识别")

    p_draft = sub.add_parser(
        "draft", help="用邮件生成智能体为邮件起草回复草稿（只生成草稿，不发送邮件）"
    )
    p_draft.add_argument("--date", help="只处理该接收日期 YYYY-MM-DD，默认全部日期")
    p_draft.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")
    p_draft.add_argument("--email-id", type=int, dest="email_id", help="只处理指定邮件编号")
    p_draft.add_argument(
        "--tone",
        choices=tuple(DRAFT_TONES),
        default="formal",
        help="回复语气：formal 正式得体 / concise 简洁直接 / friendly 友好亲切，默认 formal",
    )
    p_draft.add_argument(
        "--intent", default="", help="可选：写信意图（最多 200 字），例如“婉拒报价并保留合作可能”"
    )
    p_draft.add_argument("--force", action="store_true", help="已生成过的也重新生成")

    p_risk = sub.add_parser(
        "risk", help="用风险评估智能体评估邮件的钓鱼/诈骗/账号安全/商务风险并给出处置建议"
    )
    p_risk.add_argument("--date", help="只处理该接收日期 YYYY-MM-DD，默认全部日期")
    p_risk.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")
    p_risk.add_argument("--email-id", type=int, dest="email_id", help="只处理指定邮件编号")
    p_risk.add_argument("--force", action="store_true", help="已评估过的也重新评估")

    p_web = sub.add_parser("web", help="启动本地 Web 看板：登录页 → 个人近 N 天日报")
    p_web.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机 127.0.0.1")
    p_web.add_argument("--port", type=int, default=8000, help="监听端口，默认 8000")
    p_web.add_argument("--days", type=int, default=5, help="看板展示最近 N 个有记录的日期，默认 5")
    p_web.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")

    p_stats = sub.add_parser("stats", help="查看周/月趋势与来源分布")
    p_stats.add_argument("--period", choices=("day", "week", "month"), default="day")
    _add_common(p_stats)

    p_review = sub.add_parser("review", help="查看并处理待复核队列")
    p_review.add_argument("--list", action="store_true", help="列出待复核邮件（默认行为）")
    p_review.add_argument("--id", type=int, dest="email_id", help="待复核邮件编号（与 --label 同时使用）")
    p_review.add_argument("--label", choices=LABELS, help="人工确认的标签")
    p_review.add_argument("--note", default="", help="复核备注")

    p_reclassify = sub.add_parser("reclassify", help="重跑待复核邮件的规则与 LLM 分类")
    p_reclassify.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")

    p_probe = sub.add_parser("probe", help="只读连通性检查：登录并列出最近邮件头")
    p_probe.add_argument("--account", action="append", help="账号名，可重复；默认全部账号")
    p_probe.add_argument("--limit", type=int, default=10, help="每账号列出邮件数，默认 10")

    sub.add_parser("doctor", help="检查配置结构、凭证与运行环境")

    return parser


def _resolve_date(value: str | None) -> str:
    """解析目标日期，默认取本地时区的昨天。"""
    if value:
        try:
            return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        except ValueError as exc:
            raise ValueError(f"--date 格式应为 YYYY-MM-DD，实际：{value}") from exc
    return (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()


def _select_accounts(snapshot: ConfigSnapshot, names: list[str] | None):
    accounts = list(snapshot.accounts)
    if not names:
        return accounts
    known = {a.name for a in accounts}
    unknown = sorted(set(names) - known)
    if unknown:
        raise ConfigError(f"字段取值非法：--account 指定了不存在的账号 {'、'.join(unknown)}")
    selected = [a for a in accounts if a.name in set(names)]
    if not selected:
        raise ConfigError("字段取值非法：--account 未选中任何已配置账号")
    return selected


def _doctor(root: Path) -> int:
    snapshot = load(root)
    accounts = snapshot.accounts
    missing = [
        item["token_env"]
        for item in snapshot.config["accounts"]
        if not snapshot.secrets.get(item["name"])
    ]
    if not snapshot.secrets.get("llm_api_key"):
        missing.append(snapshot.config["llm"]["api_key_env"])

    _LOG.info(
        "配置校验通过",
        extra={
            "fields": {
                "accounts": [a.name for a in accounts],
                "rule_version": snapshot.rule_version,
                "confidence_threshold": snapshot.rules["confidence_threshold"],
                "model": snapshot.config["llm"]["model"],
            }
        },
    )
    if missing:
        _LOG.warning("凭证未配置（不影响配置结构检查）", extra={"fields": {"missing_env": missing}})
    else:
        _LOG.info("凭证已就绪")

    db_path = root / snapshot.config["database"]["path"]
    _LOG.info(
        "运行环境",
        extra={
            "fields": {
                "database": str(db_path),
                "database_exists": db_path.is_file(),
                "report_dir": str(root / snapshot.config["report"]["output_dir"]),
            }
        },
    )
    return EXIT_OK


def _probe(root: Path, snapshot: ConfigSnapshot, accounts: list[str] | None, limit: int) -> int:
    """只读连通性验证：登录每个账号并列出最近 limit 封邮件头，不写库、不推进水位线。"""
    if limit < 1:
        _LOG.error("参数非法：--limit 必须 >= 1")
        return EXIT_CONFIG
    selected = _select_accounts(snapshot, accounts)
    token_env = {item["name"]: item["token_env"] for item in snapshot.config["accounts"]}
    exit_code = EXIT_OK
    for account in selected:
        token = account.token or snapshot.secrets.get(account.name, "")
        if not token:
            _LOG.error(
                "缺少凭证：环境变量 %s 未配置（账号 %s）",
                token_env.get(account.name, ""),
                account.name,
            )
            exit_code = EXIT_CONFIG
            continue
        target = account if account.token else replace(account, token=token)
        try:
            headers = fetcher.probe(target, limit=limit)
        except Exception as exc:  # noqa: BLE001 - 单个账号失败不中断其他账号
            _LOG.error(
                "连通性检查失败（账号 %s）：%s: %s",
                account.name,
                type(exc).__name__,
                exc,
            )
            if exit_code == EXIT_OK:
                exit_code = EXIT_PARTIAL
            continue
        _LOG.info(
            "连通性检查通过",
            extra={"fields": {"account": account.name, "recent": len(headers)}},
        )
        print(f"[{account.name}] {account.username}@{account.host}:{account.port} 最近 {len(headers)} 封（只读）：")
        if not headers:
            print("  （无邮件）")
        for header in headers:
            print(f"  UID {header.uid} | {header.date} | {header.sender} | {header.subject}")
    return exit_code


def trigger_insights(
    root: Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    force: bool = False,
    trigger: str = "sync",
):
    """同步/重分类后自动触发邮件解析智能体；异常收敛为结果，不影响主流程。"""
    try:
        from .agents import service as agents_service

        return agents_service.run_parsing_for_accounts(
            root,
            snapshot,
            accounts=accounts,
            email_ids=email_ids,
            date=date,
            force=force,
            trigger=trigger,
        )
    except Exception as exc:  # noqa: BLE001 - 智能解读失败不应让同步/重分类整体失败
        from .agents.service import InsightBatchResult

        _LOG.error("智能解读触发失败：%s: %s", type(exc).__name__, exc)
        return InsightBatchResult(error=f"智能解读失败：{type(exc).__name__}: {exc}")


def trigger_followup(
    root: Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    force: bool = False,
    trigger: str = "sync",
):
    """同步后自动触发客户跟进智能体；异常收敛为结果，不影响主流程。"""
    try:
        from .agents import service as agents_service

        return agents_service.run_followup_for_accounts(
            root,
            snapshot,
            accounts=accounts,
            email_ids=email_ids,
            date=date,
            force=force,
            trigger=trigger,
        )
    except Exception as exc:  # noqa: BLE001 - 商机识别失败不应让同步/页面整体失败
        from .agents.service import FollowupBatchResult

        _LOG.error("商机识别触发失败：%s: %s", type(exc).__name__, exc)
        return FollowupBatchResult(error=f"商机识别失败：{type(exc).__name__}: {exc}")


def trigger_risk(
    root: Path,
    snapshot: ConfigSnapshot,
    *,
    accounts: list[str] | None = None,
    email_ids: list[int] | None = None,
    date: str | None = None,
    force: bool = False,
    trigger: str = "sync",
):
    """同步后自动触发风险评估智能体；异常收敛为结果，不影响主流程。"""
    try:
        from .agents import service as agents_service

        return agents_service.run_risk_for_accounts(
            root,
            snapshot,
            accounts=accounts,
            email_ids=email_ids,
            date=date,
            force=force,
            trigger=trigger,
        )
    except Exception as exc:  # noqa: BLE001 - 风险评估失败不应让同步/页面整体失败
        from .agents.service import RiskBatchResult

        _LOG.error("风险评估触发失败：%s: %s", type(exc).__name__, exc)
        return RiskBatchResult(error=f"风险评估失败：{type(exc).__name__}: {exc}")


def _agents_enabled(snapshot: ConfigSnapshot) -> bool:
    return bool((snapshot.config.get("agents") or {}).get("enabled", False))


def sync_accounts(
    root: Path,
    snapshot: ConfigSnapshot,
    date: str,
    accounts: list[str] | None = None,
) -> SyncOutcome:
    """同步核心：采集 → 解析 → 判定 → 落库 → 重算受影响日期的统计。

    不做日报渲染与文件写入，供 `run` 与 Web「同步邮件」共用；部分账号/邮件失败
    不中断，记入运行记录与 errors 并返回 EXIT_PARTIAL。统计覆盖本次新邮件实际
    落入的所有接收日期（含 date），避免跨日邮件入库后看板当天缺少统计。
    """
    config = snapshot.config
    selected = _select_accounts(snapshot, accounts)
    names = [a.name for a in selected]
    sync_cfg = config.get("sync", {})
    classify_cfg = config.get("classify", {})
    body_max_chars = int(classify_cfg.get("body_max_chars", 1500))

    started = datetime.now(timezone.utc)
    conn = store.connect(root / config["database"]["path"])
    errors: list[str] = []
    try:
        mails = []
        watermarks = []
        fetched = 0
        for account in selected:
            watermark = store.get_watermark(conn, account)
            result = fetcher.fetch(
                account,
                watermark,
                retry_times=int(sync_cfg.get("retry_times", 3)),
                backoff_base=float(sync_cfg.get("backoff_base", 2)),
            )
            fetched += len(result.messages)
            for failure in result.failures:
                errors.append(f"[{account.name}] {failure}")
            for raw in result.messages:
                try:
                    mails.append(parser.parse(raw, body_max_chars=body_max_chars))
                except parser.ParseError as exc:
                    errors.append(f"[{account.name}] uid={raw.uid} 解析失败：{exc}")
            if result.watermark is not None:
                watermarks.append(result.watermark)

        llm: Classifier | None = create_classifier(snapshot)
        if llm is None:
            errors.append("未配置 LLM API Key，待定性邮件转待复核")

        verdicts = judge(
            mails,
            store.sender_priors(conn),
            rules=snapshot.rules,
            llm=llm,
        )
        rule_hits = sum(
            1
            for verdict in verdicts
            if verdict.source == "rule" and not verdict.reason.startswith("[prior]")
        )
        finished = datetime.now(timezone.utc)
        exit_code = EXIT_OK if not errors else EXIT_PARTIAL
        record = RunRecord(
            started_at=started,
            finished_at=finished,
            fetched=fetched,
            failed=len(errors),
            rule_hits=rule_hits,
            llm_calls=llm.calls if llm else 0,
            llm_tokens=llm.tokens if llm else 0,
            duration_ms=int((finished - started).total_seconds() * 1000),
            exit_code=exit_code,
            errors=tuple(errors),
        )
        inserted = store.save_run(conn, mails, verdicts, watermarks, record)

        affected = sorted(
            {
                mail.received_at.isoformat()[:10]
                for mail in mails
                if mail.received_at is not None
            }
        )
        # 统计重算覆盖 date 与本次邮件实际落入的每个接收日期
        for target in sorted(set(affected) | {date}):
            store.compute(conn, target, names)

        # 智能解读：分类落库完成后，为新的重要/通知邮件自动生成（可在配置中关闭）
        insights_generated = 0
        insights_failed = 0
        insights_skipped = 0
        insight_error = ""
        if _agents_enabled(snapshot):
            batch = trigger_insights(root, snapshot, accounts=names, trigger="sync")
            insights_generated = batch.generated
            insights_failed = batch.failed
            insights_skipped = batch.skipped
            insight_error = batch.error or (batch.errors[0] if batch.errors else "")
            if batch.generated or batch.failed:
                _LOG.info(
                    "同步后智能解读完成",
                    extra={
                        "fields": {
                            "generated": batch.generated,
                            "failed": batch.failed,
                            "skipped": batch.skipped,
                            "duration_ms": batch.duration_ms,
                        }
                    },
                )

        # 商机识别：分类落库完成后，对全部已同步邮件识别商机（已识别且内容未变则跳过）
        opportunities_found = 0
        opportunities_failed = 0
        opportunities_skipped = 0
        opportunity_error = ""
        if _agents_enabled(snapshot):
            followup = trigger_followup(root, snapshot, accounts=names, trigger="sync")
            opportunities_found = followup.opportunities
            opportunities_failed = followup.failed
            opportunities_skipped = followup.skipped
            opportunity_error = followup.error or (
                followup.errors[0] if followup.errors else ""
            )
            if followup.analyzed or followup.failed:
                _LOG.info(
                    "同步后商机识别完成",
                    extra={
                        "fields": {
                            "analyzed": followup.analyzed,
                            "opportunities": followup.opportunities,
                            "failed": followup.failed,
                            "skipped": followup.skipped,
                            "duration_ms": followup.duration_ms,
                        }
                    },
                )

        # 风险评估：分类与商机识别后，对全部已同步邮件评估风险（已评估且未变化则跳过）
        risks_assessed = 0
        risks_high = 0
        risks_failed = 0
        risk_error = ""
        if _agents_enabled(snapshot):
            risk_batch = trigger_risk(root, snapshot, accounts=names, trigger="sync")
            risks_assessed = risk_batch.assessed
            risks_high = risk_batch.high_risk
            risks_failed = risk_batch.failed
            risk_error = risk_batch.error or (
                risk_batch.errors[0] if risk_batch.errors else ""
            )
            if risk_batch.assessed or risk_batch.failed:
                _LOG.info(
                    "同步后风险评估完成",
                    extra={
                        "fields": {
                            "assessed": risk_batch.assessed,
                            "high_risk": risk_batch.high_risk,
                            "medium_risk": risk_batch.medium_risk,
                            "low_risk": risk_batch.low_risk,
                            "failed": risk_batch.failed,
                            "skipped": risk_batch.skipped,
                            "duration_ms": risk_batch.duration_ms,
                        }
                    },
                )

        return SyncOutcome(
            exit_code=exit_code,
            fetched=fetched,
            inserted=inserted,
            failed=len(errors),
            rule_hits=rule_hits,
            llm_calls=llm.calls if llm else 0,
            llm_tokens=llm.tokens if llm else 0,
            duration_ms=record.duration_ms,
            errors=tuple(errors),
            dates=tuple(affected),
            insights_generated=insights_generated,
            insights_failed=insights_failed,
            insights_skipped=insights_skipped,
            insight_error=insight_error,
            opportunities_found=opportunities_found,
            opportunities_failed=opportunities_failed,
            opportunities_skipped=opportunities_skipped,
            opportunity_error=opportunity_error,
            risks_assessed=risks_assessed,
            risks_high=risks_high,
            risks_failed=risks_failed,
            risk_error=risk_error,
        )
    finally:
        conn.close()


def run_pipeline(
    root: Path,
    snapshot: ConfigSnapshot,
    date: str,
    accounts: list[str] | None = None,
) -> tuple[int, Report]:
    """一次完整运行：采集 → 解析 → 判定 → 落库 → 统计 → 日报。

    返回 (退出码, 日报)。部分账号/邮件失败不中断，记入运行记录并返回 EXIT_PARTIAL。
    """
    names = [a.name for a in _select_accounts(snapshot, accounts)]
    outcome = sync_accounts(root, snapshot, date, accounts)

    conn = store.connect(root / snapshot.config["database"]["path"])
    try:
        rendered = report.render(date, names, root=root, snapshot=snapshot, conn=conn)
    finally:
        conn.close()

    _LOG.info(
        "运行完成",
        extra={
            "fields": {
                "date": date,
                "accounts": names,
                "fetched": outcome.fetched,
                "inserted": outcome.inserted,
                "failed": outcome.failed,
                "rule_hits": outcome.rule_hits,
                "llm_calls": outcome.llm_calls,
                "report": rendered.path,
                "html_report": rendered.html_path,
                "exit_code": outcome.exit_code,
            }
        },
    )
    return outcome.exit_code, rendered


def _print_stats(root: Path, snapshot: ConfigSnapshot, date: str, period: str, accounts: list[str] | None) -> int:
    conn = store.connect(root / snapshot.config["database"]["path"])
    try:
        if period == "day":
            stats = store.query_stats(conn, date, accounts)
            label = date
        else:
            days = 6 if period == "week" else 29
            start = (datetime.fromisoformat(date) - timedelta(days=days)).date().isoformat()
            stats = store.query_stats_range(conn, start, date, accounts)
            label = f"{start} ~ {date}"
        if not stats:
            print(f"{label} 暂无统计数据。{_DAILY_STAT_HINT}")
            return EXIT_OK
        if period == "day":
            print(f"统计 {label}")
            print("账号\t总数\t重要\t通知\t推广\t垃圾")
            for stat in stats:
                print(f"{stat.account}\t{stat.total}\t{stat.important}\t{stat.notice}\t{stat.promo}\t{stat.spam}")
        else:
            print(f"统计 {label}（按日汇总）")
            print("日期\t账号\t总数\t重要\t通知\t推广\t垃圾")
            for stat in stats:
                print(
                    f"{stat.date}\t{stat.account}\t{stat.total}\t{stat.important}\t"
                    f"{stat.notice}\t{stat.promo}\t{stat.spam}"
                )
        return EXIT_OK
    finally:
        conn.close()


def _print_review(root: Path, snapshot: ConfigSnapshot) -> int:
    conn = store.connect(root / snapshot.config["database"]["path"])
    try:
        items = store.list_pending(conn)
        if not items:
            print("待复核队列为空。")
            return EXIT_OK
        print(f"待复核 {len(items)} 封")
        print("ID\t时间\t账号\t发件人\t标题\t候选标签\t置信度\t来源\t理由")
        for item in items:
            verdict = item.verdict
            mail = verdict.mail
            assert mail is not None
            received = mail.received_at.isoformat() if mail.received_at else "—"
            print(
                f"{item.email_id}\t{received}\t{mail.account}\t{mail.sender}\t"
                f"{mail.subject or '(无主题)'}\t{verdict.label}\t"
                f"{verdict.confidence:.2f}\t{verdict.source}\t{verdict.reason}"
            )
        print("写入结论：mailwatch review --id <编号> --label spam|promo|notice|important [--note 备注]")
        return EXIT_OK
    finally:
        conn.close()


def _apply_review(
    root: Path,
    snapshot: ConfigSnapshot,
    email_id: int | None,
    label: str | None,
    note: str = "",
) -> int:
    """M10：记录人工复核结论，后续运行作为同发件人历史先验。"""
    if email_id is None or label is None:
        _LOG.error("参数不完整：--id 与 --label 必须同时提供")
        return EXIT_CONFIG
    conn = store.connect(root / snapshot.config["database"]["path"])
    try:
        store.apply_correction(conn, email_id, label, note)
    finally:
        conn.close()
    _LOG.info(
        "复核已记录",
        extra={"fields": {"email_id": email_id, "human_label": label}},
    )
    print(f"已记录复核结论：#{email_id} → {label}")
    return EXIT_OK


def _reclassify_pending(
    root: Path,
    snapshot: ConfigSnapshot,
    accounts: list[str] | None = None,
) -> int:
    """重跑待复核队列：规则 → 历史先验 → LLM，写回数据库并重算受影响日期统计。"""
    names = [a.name for a in _select_accounts(snapshot, accounts)] if accounts else None
    conn = store.connect(root / snapshot.config["database"]["path"])
    try:
        items = [
            item
            for item in store.list_pending(conn)
            if names is None or (item.verdict.mail and item.verdict.mail.account in names)
        ]
        if not items:
            print("待复核队列为空，无需重分类。")
            return EXIT_OK

        mails = [item.verdict.mail for item in items if item.verdict.mail is not None]
        llm = create_classifier(snapshot)
        if llm is None:
            _LOG.warning("未配置 LLM API Key，本次仅重跑规则与历史先验")
        verdicts = judge(mails, store.sender_priors(conn), rules=snapshot.rules, llm=llm)
        updates = [(item.email_id, verdict) for item, verdict in zip(items, verdicts)]
        updated = store.update_verdicts(conn, updates)

        dates: set[str] = set()
        for _email_id, verdict in updates:
            mail = verdict.mail
            if mail is not None and mail.received_at is not None:
                dates.add(mail.received_at.isoformat()[:10])
        for affected in sorted(dates):
            store.compute(conn, affected, names)

        rule_hits = sum(
            1
            for verdict in verdicts
            if verdict.source == "rule" and not verdict.reason.startswith("[prior]")
        )
        llm_classified = sum(
            1 for verdict in verdicts if verdict.source == "llm" and verdict.label != "unknown"
        )
        still_review = sum(1 for verdict in verdicts if verdict.needs_review)
        llm_calls = llm.calls if llm else 0
        llm_tokens = llm.tokens if llm else 0
        _LOG.info(
            "重分类完成",
            extra={
                "fields": {
                    "pending": len(items),
                    "updated": updated,
                    "rule_hits": rule_hits,
                    "llm_classified": llm_classified,
                    "still_review": still_review,
                    "llm_calls": llm_calls,
                    "llm_tokens": llm_tokens,
                }
            },
        )
        print(
            f"重分类完成：待复核 {len(items)} 封，写回 {updated} 封；"
            f"规则命中 {rule_hits}，LLM 分类 {llm_classified}，仍待复核 {still_review}；"
            f"LLM 调用 {llm_calls} 次、{llm_tokens} token"
        )
        if dates:
            print(f"受影响日期统计已重算：{'、'.join(sorted(dates))}")
        if updated and _agents_enabled(snapshot):
            batch = trigger_insights(
                root,
                snapshot,
                email_ids=[item.email_id for item in items],
                trigger="reclassify",
            )
            if batch.generated or batch.failed:
                print(f"智能解读：新生成 {batch.generated} 封，失败 {batch.failed} 封")
            if batch.error:
                print(f"智能解读错误：{batch.error}")
            if batch.errors:
                for error in batch.errors[:3]:
                    print(f"  - {error}")
        return EXIT_OK
    finally:
        conn.close()


def _run_insights(root: Path, snapshot: ConfigSnapshot, args) -> int:
    """CLI：批量回填/重新生成智能解读（默认只处理未生成的，--force 全部重跑）。"""
    date = None
    if args.date:
        try:
            date = datetime.strptime(args.date, "%Y-%m-%d").date().isoformat()
        except ValueError:
            _LOG.error("参数非法：--date 格式应为 YYYY-MM-DD，实际：%s", args.date)
            return EXIT_CONFIG
    if args.email_id is not None and args.email_id <= 0:
        _LOG.error("参数非法：--email-id 必须为正整数")
        return EXIT_CONFIG
    names = [a.name for a in _select_accounts(snapshot, args.account)] if args.account else None
    from .agents import service as agents_service

    batch = agents_service.run_parsing_for_accounts(
        root,
        snapshot,
        accounts=names,
        email_ids=[args.email_id] if args.email_id is not None else None,
        date=date,
        force=bool(args.force),
        trigger="cli",
    )
    print(
        f"智能解读完成：候选 {batch.total} 封，新生成 {batch.generated} 封，"
        f"失败 {batch.failed} 封，跳过 {batch.skipped} 封；"
        f"LLM 调用 {batch.llm_calls} 次、{batch.llm_tokens} token；耗时 {batch.duration_ms} ms"
    )
    if batch.error:
        print(f"错误：{batch.error}")
    for error in batch.errors[:5]:
        print(f"  - {error}")
    if batch.error and batch.generated == 0 and batch.failed == 0:
        return EXIT_CONFIG if "未配置 LLM" in batch.error else EXIT_PARTIAL
    return EXIT_OK if batch.failed == 0 and not batch.error else EXIT_PARTIAL


def _run_followup(root: Path, snapshot: ConfigSnapshot, args) -> int:
    """CLI：识别全部已同步邮件中的商机（默认只处理未识别的，--force 全部重跑）。"""
    date = None
    if args.date:
        try:
            date = datetime.strptime(args.date, "%Y-%m-%d").date().isoformat()
        except ValueError:
            _LOG.error("参数非法：--date 格式应为 YYYY-MM-DD，实际：%s", args.date)
            return EXIT_CONFIG
    if args.email_id is not None and args.email_id <= 0:
        _LOG.error("参数非法：--email-id 必须为正整数")
        return EXIT_CONFIG
    names = [a.name for a in _select_accounts(snapshot, args.account)] if args.account else None
    from .agents import service as agents_service

    batch = agents_service.run_followup_for_accounts(
        root,
        snapshot,
        accounts=names,
        email_ids=[args.email_id] if args.email_id is not None else None,
        date=date,
        force=bool(args.force),
        trigger="cli",
    )
    print(
        f"商机识别完成：扫描 {batch.total} 封，已识别 {batch.analyzed} 封"
        f"（其中商机 {batch.opportunities} 条），失败 {batch.failed} 封，跳过 {batch.skipped} 封；"
        f"LLM 调用 {batch.llm_calls} 次、{batch.llm_tokens} token；耗时 {batch.duration_ms} ms"
    )
    if batch.error:
        print(f"错误：{batch.error}")
    for error in batch.errors[:5]:
        print(f"  - {error}")
    if batch.error and batch.analyzed == 0 and batch.failed == 0:
        return EXIT_CONFIG if "未配置 LLM" in batch.error else EXIT_PARTIAL
    return EXIT_OK if batch.failed == 0 and not batch.error else EXIT_PARTIAL


def _run_draft(root: Path, snapshot: ConfigSnapshot, args) -> int:
    """CLI：为邮件按需起草回复草稿（默认只处理未生成的，--force 全部重跑；只出草稿不发送）。"""
    date = None
    if args.date:
        try:
            date = datetime.strptime(args.date, "%Y-%m-%d").date().isoformat()
        except ValueError:
            _LOG.error("参数非法：--date 格式应为 YYYY-MM-DD，实际：%s", args.date)
            return EXIT_CONFIG
    if args.email_id is not None and args.email_id <= 0:
        _LOG.error("参数非法：--email-id 必须为正整数")
        return EXIT_CONFIG
    intent = " ".join((args.intent or "").split())
    if len(intent) > 200:
        _LOG.error("参数非法：--intent 最多 200 字")
        return EXIT_CONFIG
    names = [a.name for a in _select_accounts(snapshot, args.account)] if args.account else None
    from .agents import service as agents_service

    batch = agents_service.run_draft_for_accounts(
        root,
        snapshot,
        accounts=names,
        email_ids=[args.email_id] if args.email_id is not None else None,
        date=date,
        tone=args.tone,
        intent=intent,
        force=bool(args.force),
        trigger="cli",
    )
    print(
        f"邮件草稿完成：候选 {batch.total} 封，新生成 {batch.generated} 封，"
        f"失败 {batch.failed} 封，跳过 {batch.skipped} 封；"
        f"LLM 调用 {batch.llm_calls} 次、{batch.llm_tokens} token；耗时 {batch.duration_ms} ms"
    )
    print("提示：草稿只保存在本地，不会自动发送；请在网站「草稿」页查看、编辑、复制或下载 .eml。")
    if batch.error:
        print(f"错误：{batch.error}")
    for error in batch.errors[:5]:
        print(f"  - {error}")
    if batch.error and batch.generated == 0 and batch.failed == 0:
        return EXIT_CONFIG if "未配置 LLM" in batch.error else EXIT_PARTIAL
    return EXIT_OK if batch.failed == 0 and not batch.error else EXIT_PARTIAL


def _run_risk(root: Path, snapshot: ConfigSnapshot, args) -> int:
    """CLI：评估全部已同步邮件的风险（默认只处理未评估的，--force 全部重评）。"""
    date = None
    if args.date:
        try:
            date = datetime.strptime(args.date, "%Y-%m-%d").date().isoformat()
        except ValueError:
            _LOG.error("参数非法：--date 格式应为 YYYY-MM-DD，实际：%s", args.date)
            return EXIT_CONFIG
    if args.email_id is not None and args.email_id <= 0:
        _LOG.error("参数非法：--email-id 必须为正整数")
        return EXIT_CONFIG
    names = [a.name for a in _select_accounts(snapshot, args.account)] if args.account else None
    from .agents import service as agents_service

    batch = agents_service.run_risk_for_accounts(
        root,
        snapshot,
        accounts=names,
        email_ids=[args.email_id] if args.email_id is not None else None,
        date=date,
        force=bool(args.force),
        trigger="cli",
    )
    print(
        f"风险评估完成：扫描 {batch.total} 封，已评估 {batch.assessed} 封"
        f"（高风险 {batch.high_risk}、中风险 {batch.medium_risk}、低风险 {batch.low_risk}），"
        f"失败 {batch.failed} 封，跳过 {batch.skipped} 封；"
        f"LLM 调用 {batch.llm_calls} 次、{batch.llm_tokens} token；耗时 {batch.duration_ms} ms"
    )
    if batch.error:
        print(f"错误：{batch.error}")
    for error in batch.errors[:5]:
        print(f"  - {error}")
    if batch.error and batch.assessed == 0 and batch.failed == 0:
        return EXIT_CONFIG if "未配置 LLM" in batch.error else EXIT_PARTIAL
    return EXIT_OK if batch.failed == 0 and not batch.error else EXIT_PARTIAL


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging("DEBUG" if args.verbose else "INFO")
    root = Path(__file__).resolve().parents[2]

    try:
        if args.command == "doctor":
            return _doctor(root)

        if args.command == "probe":
            snapshot = load(root)
            return _probe(root, snapshot, args.account, args.limit)

        if args.command == "dashboard":
            snapshot = load(root)
            names = (
                [a.name for a in _select_accounts(snapshot, args.account)]
                if args.account
                else None
            )
            try:
                path = report.render_dashboard(
                    root=root, snapshot=snapshot, days=args.days, accounts=names
                )
            except ValueError as exc:
                _LOG.error("参数非法：%s", exc)
                return EXIT_CONFIG
            print(f"近 {args.days} 天看板已生成：{path}")
            return EXIT_OK

        if args.command == "web":
            from . import web

            return web.serve(
                root,
                host=args.host,
                port=args.port,
                days=args.days,
                open_browser=not args.no_browser,
            )

        if args.command == "insights":
            snapshot = load(root)
            return _run_insights(root, snapshot, args)

        if args.command == "followup":
            snapshot = load(root)
            return _run_followup(root, snapshot, args)

        if args.command == "draft":
            snapshot = load(root)
            return _run_draft(root, snapshot, args)

        if args.command == "risk":
            snapshot = load(root)
            return _run_risk(root, snapshot, args)

        date = _resolve_date(getattr(args, "date", None))

        if args.command == "run":
            snapshot = load(root, require_tokens=True)
            lock_path = root / "logs" / "mailwatch.lock"
            with FileLock(lock_path):
                _LOG.info(
                    "配置与锁就绪",
                    extra={
                        "fields": {
                            "accounts": [a.name for a in snapshot.accounts],
                            "rule_version": snapshot.rule_version,
                            "date": date,
                        }
                    },
                )
                code, rendered = run_pipeline(root, snapshot, date, args.account)
            print(rendered.summary)
            return code

        if args.command == "report":
            snapshot = load(root)
            rendered = report.render(date, args.account, root=root, snapshot=snapshot)
            print(rendered.summary)
            return EXIT_OK

        if args.command == "stats":
            snapshot = load(root)
            return _print_stats(root, snapshot, date, args.period, args.account)

        if args.command == "review":
            snapshot = load(root)
            if args.email_id is not None or args.label is not None:
                return _apply_review(root, snapshot, args.email_id, args.label, args.note)
            return _print_review(root, snapshot)

        if args.command == "reclassify":
            snapshot = load(root)
            return _reclassify_pending(root, snapshot, args.account)

        return EXIT_PARTIAL
    except ConfigError as exc:
        _LOG.error("配置错误：%s", exc)
        return EXIT_CONFIG
    except RuntimeError as exc:
        _LOG.error("运行冲突：%s", exc)
        return EXIT_PARTIAL
    except Exception as exc:  # noqa: BLE001 - 运行入口统一收敛异常
        _LOG.error("运行失败：%s: %s", type(exc).__name__, exc)
        return EXIT_PARTIAL


if __name__ == "__main__":
    raise SystemExit(main())
