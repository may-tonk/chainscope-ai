"""可恢复的分块摘要图：来源及边界由 PG 快照确定，模型不能直接提交数据库。"""

import json
from typing import TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from chainscope_research.memory.contracts.summaries import SummaryDocument
from chainscope_research.memory.services.summary_rules import validate_summary
from chainscope_research.memory.storage.conversations import MemoryStoreError


class SummaryState(TypedDict):
    """全部字段为 JSON 数据；取消器、模型、连接及租约放在调用依赖中。"""

    schema_version: int
    source_digest: str
    chunks: list[list[dict]]
    index: int
    document: dict | None
    prompt_digest: str
    model_name: str
    chunk_characters: int


def source_chunks(messages, maximum):
    """按字符预算分块且保留完整来源；同一长消息的各片段沿用真实消息编号。"""
    result, chunk, size = [], [], 0
    for message in messages:
        text = message["content"]
        for offset in range(0, len(text), maximum):
            piece = {
                **message,
                "content": text[offset : offset + maximum],
                "fragment_offset": offset,
            }
            if chunk and size + len(piece["content"]) > maximum:
                result.append(chunk)
                chunk, size = [], 0
            chunk.append(piece)
            size += len(piece["content"])
    if chunk:
        result.append(chunk)
    return result


class SessionSummaryAgent:
    """有限图循环，每个来源分块最多一次调用，已保存的块恢复时不重复调用。"""

    def __init__(self, model, prompt, settings):
        """接收已装配模型、不可变提示词及分块参数；不创建数据库或启动任务。"""
        prompt.require_variables(("summary_schema",))
        self.model, self.prompt, self.settings = model, prompt, settings

    async def run(self, snapshot, digest, saver, reserve_call):
        """先读取兼容 checkpoint，再从未完成的分块继续；提交摘要由外层服务完成。"""
        from langsmith import tracing_context

        system = self.prompt.render(
            summary_schema=json.dumps(
                SummaryDocument.model_json_schema(), ensure_ascii=False
            )
        )

        async def summarize(state):
            """先占用 PG 模型次数，再生成并校验当前块；失败不推进 index。"""
            await reserve_call()
            raw = await self.model.generate(
                [
                    SystemMessage(content=system),
                    HumanMessage(
                        content=json.dumps(
                            {
                                "previous_summary": state["document"],
                                "messages": state["chunks"][state["index"]],
                            },
                            ensure_ascii=False,
                        )
                    ),
                ]
            )
            # 累积摘要的来源包含上一版以及本次完整冻结批次，不能增加其他消息引用。
            document = validate_summary(
                raw, {**snapshot, "previous_summary": state["document"]}
            )
            return {
                "document": document.model_dump(mode="json"),
                "index": state["index"] + 1,
            }

        def next_step(state):
            """循环次数由来源块数决定，模型不能选择下一节点或无限自我调用。"""
            return "summarize" if state["index"] < len(state["chunks"]) else END

        builder = StateGraph(SummaryState)
        builder.add_node("summarize", summarize)
        builder.add_edge(START, "summarize")
        builder.add_conditional_edges("summarize", next_step)
        graph = builder.compile(checkpointer=saver, name="chainscope_session_summary")
        config = {
            "configurable": {"thread_id": saver.thread_id},
            "recursion_limit": self.settings.jobs.max_provider_calls + 4,
        }
        stored = await graph.aget_state(config)
        initial = {
            "schema_version": 1,
            "source_digest": digest,
            "chunks": source_chunks(
                snapshot["messages"], self.settings.summary.chunk_characters
            ),
            "index": 0,
            "document": snapshot["previous_summary"],
            "prompt_digest": self.prompt.reference.content_sha256,
            "model_name": self.model.name,
            "chunk_characters": self.settings.summary.chunk_characters,
        }
        if stored.values:
            if (
                stored.values.get("schema_version") != 1
                or stored.values.get("source_digest") != digest
                or stored.values.get("prompt_digest")
                != self.prompt.reference.content_sha256
                or stored.values.get("model_name") != self.model.name
                or stored.values.get("chunk_characters")
                != self.settings.summary.chunk_characters
            ):
                raise MemoryStoreError("CHECKPOINT_STATE_INCOMPATIBLE")
            if not stored.next:
                return validate_summary(json.dumps(stored.values["document"]), snapshot)
            initial = None
        with tracing_context(enabled=False):
            final = await graph.ainvoke(initial, config, durability="sync")
        return validate_summary(json.dumps(final["document"]), snapshot)
