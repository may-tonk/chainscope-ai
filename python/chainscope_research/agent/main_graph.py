"""主 Agent 单轮决策图：异步调用模型后执行 Pydantic 校验，不注册虚假工具。

正文流由 application 逐块交付，避免把整个回复缓存在图完成之后才发送。
"""

import json
from typing import TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from chainscope_research.contracts.main_agent import MainDecision, MainTurnRequest
from chainscope_research.core.errors import ResearchRuntimeError
from chainscope_research.core.prompt_loader import LoadedPrompt
from chainscope_research.model.factory import MainModel
from chainscope_research.services.turn_control import TurnControl


class MainState(TypedDict, total=False):
    """单轮状态；启用 checkpoint 时只放 JSON 数据，控制器通过构造依赖传入。"""

    request: MainTurnRequest
    control: TurnControl
    raw_decision: str
    decision: MainDecision
    state_version: int


def model_messages(
    system: str, request: MainTurnRequest, memory: str = ""
) -> list[BaseMessage]:
    """输入服务端系统提示与已校验历史，返回明确分角色消息；不上传可信身份。"""
    # 摘要作为明确标注的背景数据独立传入，正文不拼进系统规则区。
    background = (
        [
            HumanMessage(
                content=json.dumps(
                    {
                        "context_type": "session_summary",
                        "content": request.session_summary,
                    },
                    ensure_ascii=False,
                )
            )
        ]
        if request.session_summary
        else []
    )
    return (
        [SystemMessage(content=system)]
        + ([HumanMessage(content=memory)] if memory else [])
        + background
        + [
            HumanMessage(content=message.content)
            if message.role == "user"
            else AIMessage(content=message.content)
            for message in request.messages
        ]
    )


def decision_messages(
    system: str, request: MainTurnRequest, memory: str = ""
) -> list[BaseMessage]:
    """把带角色的对话序列化为决策输入数据，避免模型模仿历史助手的正文格式。

    决策阶段只分类本轮需求；正文阶段仍使用 model_messages 保留原始对话角色。
    所有历史内容由 Pydantic 序列化并转义，用户文本不会被提升为系统指令。
    """
    return [
        SystemMessage(content=system),
        *([HumanMessage(content=memory)] if memory else []),
        HumanMessage(content=request.model_dump_json(exclude_none=True)),
    ]


def build_main_graph(
    model: MainModel,
    decision_prompt: LoadedPrompt,
    *,
    control=None,
    checkpointer=None,
    background="",
):
    """绑定实际模型与提示词，返回可异步调用的图；不在构造时请求供应商。"""
    system = decision_prompt.render(
        decision_schema=json.dumps(MainDecision.model_json_schema(), ensure_ascii=False)
    )

    async def decide(state: MainState) -> dict:
        """根据当前历史调用模型；控制器允许新消息在供应商等待期间打断旧轮。"""
        request = state["request"]
        if isinstance(request, dict):
            request = MainTurnRequest.model_validate_json(json.dumps(request))
        raw = await (control or state["control"]).run(
            model.decide(decision_messages(system, request, background))
        )
        return {"raw_decision": raw}

    async def validate(state: MainState) -> dict:
        """解析受限决策；未知角色、额外字段与不完整 JSON 都失败，不自动修正重试。"""
        (control or state["control"]).check()
        try:
            decision = MainDecision.model_validate_json(state["raw_decision"])
        except ValidationError:
            raise ResearchRuntimeError(
                "MODEL_DECISION_INVALID", "主模型决策格式无效，本轮未派发任何任务。"
            ) from None
        return {
            "decision": decision.model_dump(mode="json") if checkpointer else decision
        }

    graph = StateGraph(MainState)
    graph.add_node("decide", decide)
    graph.add_node("validate", validate)
    graph.add_edge(START, "decide")
    graph.add_edge("decide", "validate")
    graph.add_edge("validate", END)
    return graph.compile(name="chainscope_main_turn", checkpointer=checkpointer)
