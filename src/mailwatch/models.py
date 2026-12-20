"""领域对象定义：纯数据结构，不含业务逻辑。

对象名称与归属沿用需求文档表 4；跨模块传递一律使用这些对象，不传裸字典。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

#: 四类标签，判定结果必须取其中之一。
LABELS = ("spam", "promo", "notice", "important")

#: 未定性/待复核时的占位标签（不属于四类正式标签）。
UNKNOWN_LABEL = "unknown"


@dataclass(frozen=True)
class Account:
    """账号连接参数。token 仅在内存中传递，禁止落库、写日志或写报告。"""

    name: str
    host: str
    port: int
    username: str
    folder: str = "INBOX"
    token: str = field(default="", repr=False)


@dataclass(frozen=True)
class RawMessage:
    """IMAP 返回的原始邮件字节与 UID。"""

    account: str
    uid: int
    raw: bytes


@dataclass(frozen=True)
class Mail:
    """解析清洗后的邮件。"""

    account: str
    uid: int
    message_id: str
    sender: str
    sender_domain: str
    recipients: tuple[str, ...] = ()
    subject: str = ""
    sent_at: datetime | None = None
    received_at: datetime | None = None
    body_snippet: str = ""
    has_attachment: bool = False
    #: 附件文件名列表（可执行/脚本/压缩包等由规则与模型结合内容判断）。
    attachments: tuple[str, ...] = ()
    #: 邮件头认证结果摘要（如 "spf=fail; dkim=none; dmarc=fail"）。
    auth_result: str = ""
    #: 是否含加密/带密码压缩包附件（按 ZIP 本地文件头加密标志位检测）。
    encrypted_archive: bool = False
    raw_size: int = 0
    sender_name: str = ""
    #: 入库后才有值（emails.id）；解析阶段为 0，供看板关联复核与智能解读。
    email_id: int = 0


@dataclass(frozen=True)
class Watermark:
    """同步水位线：账号与已同步到的 UID。"""

    account: str
    uid: int = 0
    synced_at: datetime | None = None


@dataclass(frozen=True)
class FetchResult:
    """采集结果：原始邮件列表、新水位线与失败列表。"""

    account: str
    messages: tuple[RawMessage, ...] = ()
    watermark: Watermark | None = None
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeHeader:
    """连通性检查返回的最近邮件头（只读，不落库）。"""

    uid: int
    sender: str = ""
    subject: str = ""
    date: str = ""
    message_id: str = ""


@dataclass(frozen=True)
class RuleHit:
    """规则命中结果：规则标识、候选标签、理由、优先级。"""

    rule_id: str
    label: str
    reason: str
    priority: int = 99


@dataclass(frozen=True)
class Verdict:
    """判定结果：标签、置信度、来源、理由、是否待复核。"""

    label: str
    confidence: float
    source: str
    reason: str
    needs_review: bool = False
    mail: Mail | None = None


@dataclass(frozen=True)
class ReviewItem:
    """复核项：待复核邮件及其人工结论。"""

    verdict: Verdict
    email_id: int = 0
    human_label: str = ""
    note: str = ""
    reviewed_at: datetime | None = None


@dataclass(frozen=True)
class InsightFact:
    """智能解读中的一条关键数据（如 金额：¥399、订单号：123456）。"""

    label: str
    value: str


@dataclass(frozen=True)
class MailInsight:
    """邮件解析智能体对一封重要/通知邮件的结构化解读。

    status 为 ok 时其余字段有业务含义；failed 时 error 记录失败原因供重试。
    """

    email_id: int
    status: str = "ok"
    summary: str = ""
    key_points: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    deadlines: tuple[str, ...] = ()
    facts: tuple[InsightFact, ...] = ()
    urgency: str = "medium"
    suggested_action: str = ""
    model: str = ""
    error: str = ""
    input_hash: str = ""
    generated_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class InsightTarget:
    """待生成智能解读的邮件（已过滤为重要/通知类型）。"""

    email_id: int
    label: str
    mail: Mail


#: 商机类别（客户跟进智能体）：求职机会 / 商务机会。
OPPORTUNITY_CATEGORIES = {"job": "求职机会", "business": "商务机会"}

#: 商机优先级与风险等级。
PRIORITY_LABELS = {"high": "高", "medium": "中", "low": "低"}
RISK_LABELS = {"high": "高风险", "medium": "中风险", "low": "低风险"}

#: 商机跟进状态；前两个为活跃状态（计入待跟进徽标）。
OPPORTUNITY_STAGES = {
    "new": "待跟进",
    "following": "跟进中",
    "closed": "已结束",
    "ignored": "已忽略",
}
ACTIVE_STAGES = ("new", "following")


@dataclass(frozen=True)
class OpportunityTimelineItem:
    """商机时间节点：何时做什么（面试时间、入职报到、报价有效期等）。"""

    when: str
    what: str


@dataclass(frozen=True)
class Opportunity:
    """客户跟进智能体对一封邮件的商机识别与跟进计划。

    status 为 ok 时 is_opportunity 表示是否识别为商机（非商机也会留痕，避免重复调用）；
    failed 时 error 记录失败原因供重试。stage / note 由用户在商机页维护。
    """

    email_id: int
    status: str = "ok"
    is_opportunity: bool = False
    reason: str = ""
    category: str = ""
    opportunity_type: str = ""
    counterparty: str = ""
    contact_name: str = ""
    contact_info: str = ""
    summary: str = ""
    key_points: tuple[str, ...] = ()
    timeline: tuple[OpportunityTimelineItem, ...] = ()
    amount: str = ""
    priority: str = "medium"
    risk_level: str = "low"
    risk_notes: tuple[str, ...] = ()
    next_action: str = ""
    follow_up_date: str = ""
    stage: str = "new"
    note: str = ""
    model: str = ""
    error: str = ""
    input_hash: str = ""
    generated_at: datetime | None = None
    updated_at: datetime | None = None
    stage_updated_at: datetime | None = None


@dataclass(frozen=True)
class OpportunityTarget:
    """待识别商机的邮件（全部已同步邮件，不限标签）。"""

    email_id: int
    label: str
    mail: Mail


@dataclass(frozen=True)
class OpportunityView:
    """商机 + 来源邮件，用于商机页与看板展示。"""

    opportunity: Opportunity
    mail: Mail


#: 回复草稿语气（邮件生成智能体）
DRAFT_TONES = {"formal": "正式得体", "concise": "简洁直接", "friendly": "友好亲切"}


@dataclass(frozen=True)
class EmailDraft:
    """邮件生成智能体为某封来信起草的回复草稿（只生成文本，不发送）。

    status 为 ok 时 subject / body 有业务含义；failed 时 error 记录失败原因。
    """

    email_id: int
    status: str = "ok"
    subject: str = ""
    body: str = ""
    key_points: tuple[str, ...] = ()
    cautions: tuple[str, ...] = ()
    tone: str = "formal"
    intent: str = ""
    model: str = ""
    error: str = ""
    input_hash: str = ""
    generated_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class DraftTarget:
    """待起草回复草稿的邮件（任意已同步邮件）。"""

    email_id: int
    label: str
    mail: Mail


@dataclass(frozen=True)
class DraftView:
    """回复草稿 + 来源邮件，用于草稿页展示。"""

    draft: EmailDraft
    mail: Mail


#: 风险评估类型（风险评估智能体）
RISK_CATEGORIES = {
    "phishing": "钓鱼邮件",
    "scam": "诈骗/可疑招聘",
    "account": "账号安全",
    "business": "商务/合同风险",
    "privacy": "隐私泄露",
    "other": "其他风险",
}

#: 风险等级排序（高风险在前）
RISK_LEVEL_RANK = {"high": 0, "medium": 1, "low": 2}


@dataclass(frozen=True)
class RiskAssessment:
    """风险评估智能体对一封邮件的风险识别与处置建议（只提示，不改原分类）。

    status 为 ok 时 level 为 high/medium/low；failed 时 error 记录失败原因。
    """

    email_id: int
    status: str = "ok"
    level: str = "low"
    categories: tuple[str, ...] = ()
    summary: str = ""
    evidences: tuple[str, ...] = ()
    advice: tuple[str, ...] = ()
    model: str = ""
    error: str = ""
    input_hash: str = ""
    generated_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class RiskTarget:
    """待评估风险的邮件（全部已同步邮件，不限标签）。"""

    email_id: int
    label: str
    mail: Mail


@dataclass(frozen=True)
class RiskView:
    """风险评估 + 来源邮件，用于风险页与看板展示。"""

    risk: RiskAssessment
    mail: Mail


@dataclass(frozen=True)
class DailyStat:
    """统计结果：日、周、月、来源、时段。"""

    date: str
    account: str
    total: int = 0
    spam: int = 0
    promo: int = 0
    notice: int = 0
    important: int = 0
    by_domain: dict[str, int] = field(default_factory=dict)
    by_hour: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Report:
    """报告数据视图与渲染结果。"""

    date: str
    accounts: tuple[str, ...]
    markdown: str = ""
    path: str = ""
    summary: str = ""
    html_path: str = ""


@dataclass(frozen=True)
class RunRecord:
    """运行记录：拉取数、新增数、失败数、耗时、退出码。"""

    started_at: datetime
    finished_at: datetime | None = None
    fetched: int = 0
    inserted: int = 0
    failed: int = 0
    rule_hits: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    duration_ms: int = 0
    exit_code: int = 0
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebUser:
    """本站 Web 账号：邮箱、登录密码哈希与加密后的授权码。

    password_hash / token_blob 仅用于服务端校验与解密，不进入页面或日志。
    """

    id: int
    email: str
    password_hash: str = field(repr=False)
    account_name: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_folder: str = "INBOX"
    token_blob: str = field(default="", repr=False)
    created_at: datetime | None = None
    last_login_at: datetime | None = None


@dataclass(frozen=True)
class WebSession:
    """登录会话：cookie 中的随机令牌只存 SHA-256 摘要。"""

    token_hash: str = field(repr=False)
    user_id: int
    created_at: datetime | None = None
    expires_at: datetime | None = None
    flash: str = ""


@dataclass(frozen=True)
class WebAuthRemember:
    """「保存授权码 7 天」的设备令牌：Cookie 只带随机令牌，库内只存其摘要。"""

    token_hash: str = field(repr=False)
    user_id: int
    created_at: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class WebPasswordRemember:
    """「30 天内免输入密码」的设备令牌：Cookie 只带随机令牌，库内只存其摘要。"""

    token_hash: str = field(repr=False)
    user_id: int
    created_at: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class SyncOutcome:
    """一次同步（采集 → 判定 → 落库 → 统计重算）的结果，供 CLI 与 Web 复用。"""

    exit_code: int = 0
    fetched: int = 0
    inserted: int = 0
    failed: int = 0
    rule_hits: int = 0
    llm_calls: int = 0
    llm_tokens: int = 0
    duration_ms: int = 0
    errors: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()
    # 智能解读（邮件解析智能体）在本次同步中的产出统计
    insights_generated: int = 0
    insights_failed: int = 0
    insights_skipped: int = 0
    insight_error: str = ""
    # 商机识别（客户跟进智能体）在本次同步中的产出统计
    opportunities_found: int = 0
    opportunities_failed: int = 0
    opportunities_skipped: int = 0
    opportunity_error: str = ""
    # 风险评估（风险评估智能体）在本次同步中的产出统计
    risks_assessed: int = 0
    risks_high: int = 0
    risks_failed: int = 0
    risk_error: str = ""


@dataclass(frozen=True)
class ConfigSnapshot:
    """本次运行的配置、规则集与规则版本标识。

    secrets 仅在内存中传递，禁止落库、写日志或写报告。
    """

    config: dict[str, Any]
    rules: dict[str, Any]
    rule_version: str
    accounts: tuple[Account, ...] = ()
    base_dir: str = ""
    secrets: dict[str, str] = field(default_factory=dict, repr=False)
