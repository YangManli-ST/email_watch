"""智能体规格：四类智能体的名称、状态与职责规划。

当前四类智能体均已启用：邮件解析、客户跟进、邮件生成与风险评估；由
LangGraph 编排层统一路由，后续调整时只需更新对应子图与这里的注册信息。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AgentSpec:
    key: str
    name: str
    status: str  # active / planned
    description: str


AGENT_SPECS: tuple[AgentSpec, ...] = (
    AgentSpec(
        key="parsing",
        name="邮件解析智能体",
        status="active",
        description="对重要/通知类邮件提取摘要、关键要点、行动项、时间、关键数据、紧急程度与建议动作",
    ),
    AgentSpec(
        key="customer_followup",
        name="客户跟进智能体",
        status="active",
        description="识别邮件中的求职与商务商机，抽取商机画像、风险提示与跟进计划并管理跟进状态",
    ),
    AgentSpec(
        key="email_generation",
        name="邮件生成智能体",
        status="active",
        description="根据来信内容、语气与写信人意图起草回复邮件（主题、正文、要点与发送前注意事项），只生成草稿不发送",
    ),
    AgentSpec(
        key="risk_assessment",
        name="风险评估智能体",
        status="active",
        description="评估邮件钓鱼、诈骗、账号安全、商务与隐私风险，给出风险等级、类型、依据与处置建议（只提示，不改分类）",
    ),
)

AGENT_SPEC_BY_KEY: dict[str, AgentSpec] = {spec.key: spec for spec in AGENT_SPECS}
AGENT_KEYS: tuple[str, ...] = tuple(spec.key for spec in AGENT_SPECS)
