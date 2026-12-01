"""后台提取图：先从用户原文归纳，再查旧记忆，最后生成可校验的裁决。"""

import asyncio
import json
from typing import NotRequired, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from chainscope_research.memory.contracts.memories import (
    CandidateBatch,
    DecisionBatch,
    MemoryVersionRecord,
    NoopDecision,
)
from chainscope_research.memory.services.decision_rules import validate_decision_batch


class ExtractionState(TypedDict):
    """进程内图状态；作业恢复依赖 PG 冻结来源及累计预算。"""

    candidates: NotRequired[CandidateBatch]
    revision: NotRequired[int]
    stable: NotRequired[CandidateBatch]
    skipped: NotRequired[tuple[NoopDecision, ...]]
    targets: NotRequired[dict[str, tuple[MemoryVersionRecord, ...]]]
    decisions: NotRequired[DecisionBatch]


class MemoryExtractionAgent:
    """执行有限提取图；模型只产生符合合同的 JSON，写入由外层服务完成。"""

    def __init__(self, model, extraction_prompt, decision_prompt, max_candidates):
        """装配已验证模型和提示词，不建立持久图状态。"""
        extraction_prompt.require_variables(("candidate_schema",))
        decision_prompt.require_variables(("decision_schema",))
        self.model, self.max_candidates = model, max_candidates
        self.extraction_prompt = extraction_prompt.render(
            candidate_schema=json.dumps(
                CandidateBatch.model_json_schema(), ensure_ascii=False
            )
        )
        self.decision_prompt = decision_prompt.render(
            decision_schema=json.dumps(
                DecisionBatch.model_json_schema(), ensure_ascii=False
            )
        )

    async def _generate(self, prompt, payload, reserve):
        """在实际请求前记一笔 PG 预算；用户及历史文本作为数据独立编码。"""
        await reserve()
        return await self.model.generate(
            [
                SystemMessage(content=prompt),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ]
        )

    async def run(self, source, service, search, reserve) -> ExtractionState:
        """输入已冻结的用户消息和只读检索入口，返回批次与检索基准。"""

        async def extract(_state):
            """提取独立候选，持久结果仅使用服务端生成的编号。"""
            raw = await self._generate(
                self.extraction_prompt,
                {
                    "message_id": str(source.message_id),
                    "user_message": source.content,
                    "max_candidates": self.max_candidates,
                },
                reserve,
            )
            parsed = CandidateBatch.model_validate_json(raw)
            if len(parsed.facts) > self.max_candidates:
                raise ValueError("提取结果超过候选预算")
            candidates = CandidateBatch(
                facts=tuple(
                    fact.model_copy(update={"candidate_id": f"c{ordinal}"})
                    for ordinal, fact in enumerate(parsed.facts, 1)
                )
            )
            revision, stable, skipped = await asyncio.to_thread(
                service.prepare, candidates, source
            )
            return {
                "candidates": candidates,
                "revision": revision,
                "stable": stable,
                "skipped": skipped,
            }

        def next_node(state):
            """空候选及程序已确定的 NOOP 跳过外部检索和裁决。"""
            return "retrieve" if state["stable"].facts else END

        async def retrieve(state):
            """逐候选计一次向量查询预算，有失败即退出整批，不用空结果替代故障。"""
            targets = {}
            for fact in state["stable"].facts:
                await reserve()
                hits = await asyncio.to_thread(
                    search,
                    service.context,
                    fact.content.text,
                    entities=fact.content.metadata.entities,
                )
                targets[fact.candidate_id] = tuple(hit.record for hit in hits)
            return {"targets": targets}

        async def decide(state):
            """只向裁决提供候选与 PG 已核对的同用户有效版本，附明确的目标编号。"""
            raw = await self._generate(
                self.decision_prompt,
                {
                    "candidates": [
                        {
                            "candidate_id": fact.candidate_id,
                            "content": fact.content.model_dump(mode="json"),
                            "evidence": [item.quote for item in fact.evidence],
                            "targets": [
                                {
                                    "memory_id": str(item.memory_id),
                                    "version": item.version,
                                    "content": item.content.model_dump(mode="json"),
                                }
                                for item in state["targets"][fact.candidate_id]
                            ],
                        }
                        for fact in state["stable"].facts
                    ],
                },
                reserve,
            )
            result = DecisionBatch.model_validate_json(raw)
            validate_decision_batch(
                state["stable"],
                result,
                context=service.context,
                targets=state["targets"],
            )
            # 模型可提出 NOOP，具体抑制或查重原因只由程序产生。
            return {
                "decisions": DecisionBatch(
                    decisions=tuple(
                        item.model_copy(update={"reason": "MODEL_NOOP"})
                        if isinstance(item, NoopDecision)
                        else item
                        for item in result.decisions
                    )
                )
            }

        builder = StateGraph(ExtractionState)
        builder.add_node("extract", extract)
        builder.add_node("retrieve", retrieve)
        builder.add_node("decide", decide)
        builder.add_edge(START, "extract")
        builder.add_conditional_edges(
            "extract", next_node, {"retrieve": "retrieve", END: END}
        )
        builder.add_edge("retrieve", "decide")
        builder.add_edge("decide", END)
        # 图中包含用户原文，沿用摘要图禁止外部链路追踪的边界。
        with tracing_context(enabled=False):
            final = await builder.compile(name="memory_extraction").ainvoke({})
        return final
