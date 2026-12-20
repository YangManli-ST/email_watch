"""LangGraph 顶层编排：按智能体名称把任务路由到对应子图。

四类智能体（邮件解析、客户跟进、邮件生成、风险评估）各对应一个子图；未注册
的处理器路由到 unsupported 节点返回说明，后续新增智能体时只需在 handlers
中注册即可。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from .specs import AGENT_SPEC_BY_KEY

AgentHandler = Callable[[dict[str, Any]], dict[str, Any]]


class OrchestratorState(TypedDict, total=False):
    agent: str
    task: dict[str, Any]
    result: dict[str, Any]


def build_orchestrator(handlers: Mapping[str, AgentHandler]):
    """编译顶层编排图：route → 命中的智能体节点 → END。"""
    active = {key: fn for key, fn in handlers.items() if key in AGENT_SPEC_BY_KEY}
    builder = StateGraph(OrchestratorState)

    def route_node(state: OrchestratorState) -> dict[str, Any]:
        return {}

    def unsupported(state: OrchestratorState) -> dict[str, Any]:
        agent = str(state.get("agent") or "")
        spec = AGENT_SPEC_BY_KEY.get(agent)
        enabled = "、".join(AGENT_SPEC_BY_KEY[key].name for key in active)
        message = (
            f"{spec.name}尚未启用（规划中），当前已启用：{enabled}"
            if spec is not None and enabled
            else (f"{spec.name}尚未启用（规划中）" if spec is not None else f"未知智能体：{agent or '空'}")
        )
        task = state.get("task") or {}
        return {
            "result": {
                "email_id": int(task.get("email_id") or 0),
                "status": "unsupported",
                "insight": None,
                "error": message,
                "attempts": 0,
                "fatal": False,
            }
        }

    builder.add_node("route", route_node)
    for key, fn in active.items():

        def make_node(handler: AgentHandler = fn):
            def node(state: OrchestratorState) -> dict[str, Any]:
                task = state.get("task") or {}
                return {"result": handler(dict(task))}

            return node

        builder.add_node(key, make_node())
    builder.add_node("unsupported", unsupported)

    def route(state: OrchestratorState) -> str:
        agent = str(state.get("agent") or "")
        return agent if agent in active else "unsupported"

    mapping = {key: key for key in active}
    mapping["unsupported"] = "unsupported"
    builder.add_edge(START, "route")
    builder.add_conditional_edges("route", route, mapping)
    for key in active:
        builder.add_edge(key, END)
    builder.add_edge("unsupported", END)
    return builder.compile()


def run_agent(agent: str, task: dict[str, Any], handlers: Mapping[str, AgentHandler]) -> dict[str, Any]:
    """执行一次顶层编排，返回结果字典。"""
    final = build_orchestrator(handlers).invoke({"agent": agent, "task": dict(task)})
    return dict(final.get("result") or {})
