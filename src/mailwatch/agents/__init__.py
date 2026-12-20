"""基于 LangGraph 编排的四类智能体（均已启用：邮件解析、客户跟进、邮件生成、风险评估）。

- specs             智能体规格与状态（邮件解析 / 客户跟进 / 邮件生成 / 风险评估）
- llm               智能体通用 OpenAI 兼容 JSON 调用
- parsing           邮件解析子图（guard → extract → validate → 重试回环 → finalize）
- customer_followup 客户跟进（商机识别）子图（同样的重试回环结构）
- email_generation  邮件生成（回复草稿）子图（同样的重试回环结构，只出草稿不发送）
- risk_assessment   风险评估子图（同样的重试回环结构，只提示风险不改分类）
- orchestrator      顶层编排图：按名称路由到子图
- service           批量执行、跳过逻辑、结果落库
"""

from .llm import AgentLLM, AgentLLMError
from .specs import AGENT_KEYS, AGENT_SPEC_BY_KEY, AGENT_SPECS, AgentSpec

__all__ = [
    "AGENT_KEYS",
    "AGENT_SPECS",
    "AGENT_SPEC_BY_KEY",
    "AgentSpec",
    "AgentLLM",
    "AgentLLMError",
]
