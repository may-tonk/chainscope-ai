"""执行独立提取图、维护作业租约，并将最终批次交给 PG 短事务。"""

import asyncio
import logging
from contextlib import ExitStack

from chainscope_research.core.prompt_loader import load_prompt_registry
from chainscope_research.memory.agent.memory_extraction import MemoryExtractionAgent
from chainscope_research.memory.contracts.memories import CandidateBatch, DecisionBatch
from chainscope_research.memory.model.summary import load_memory_json_model
from chainscope_research.memory.retrieval.hybrid import open_hybrid_retriever
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.memory_extraction import (
    MemoryExtractionService,
)
from chainscope_research.memory.storage.memories import LongTermMemoryStore

log = logging.getLogger("chainscope.memory.extraction")


async def run_extraction(root, profile, jobs, work, *, model=None, retriever=None):
    """读冻结来源，执行图，提交业务；替身与真实服务使用相同的提取和写入路径。"""
    settings = jobs.settings
    service = MemoryExtractionService(
        jobs,
        LongTermMemoryService(LongTermMemoryStore(jobs.engine, settings=settings)),
        work,
    )
    source = await asyncio.to_thread(service.source)
    if len(source.content) > settings.extraction.max_source_characters:
        await asyncio.to_thread(
            service.commit,
            None,
            source,
            CandidateBatch(facts=()),
            DecisionBatch(decisions=()),
            {},
            empty_reason="SOURCE_TOO_LARGE",
        )
        return

    async def reserve():
        """模型或候选向量调用前增加持久预算，进程中断也不会返还。"""
        await asyncio.to_thread(
            jobs.reserve_provider_call,
            work["job_id"],
            work["lease_token"],
            kind="extract",
        )

    stop = asyncio.Event()

    async def heartbeat():
        """网络推理期间使用独立短事务续租；结束后由提交事务再次验证资格。"""
        while not stop.is_set():
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=settings.jobs.heartbeat_seconds
                )
            except TimeoutError:
                await asyncio.to_thread(
                    jobs.heartbeat, "extract", work["job_id"], work["lease_token"]
                )

    prompts = load_prompt_registry(root, configuration="config/memory/prompts.yaml")
    actual_model = model or load_memory_json_model(root, "extraction")
    with ExitStack() as resources:
        active_retriever = retriever

        def search(context, query, **kwargs):
            """首次稳定候选才打开只读向量和索引连接，空提取无需连接这些服务。"""
            nonlocal active_retriever
            if active_retriever is None:
                active_retriever = resources.enter_context(
                    open_hybrid_retriever(root, profile.name, service.memories)
                )
            return active_retriever.search(context, query, **kwargs)

        renewer = asyncio.create_task(heartbeat())
        try:
            agent = MemoryExtractionAgent(
                actual_model,
                prompts.get("extract_candidates"),
                prompts.get("decide_memory"),
                settings.extraction.max_candidates,
            )
            state = await agent.run(source, service, search, reserve)
        finally:
            stop.set()
            try:
                await renewer
            finally:
                if model is None:
                    try:
                        await actual_model.aclose()
                    except Exception as error:  # noqa: BLE001 -- 清理错误不输出用户数据。
                        log.warning(
                            "extraction client close failed type=%s",
                            type(error).__name__,
                        )

    model_decisions = state.get("decisions", DecisionBatch(decisions=()))
    await asyncio.to_thread(
        service.commit,
        state["revision"],
        source,
        state["candidates"],
        DecisionBatch(decisions=state["skipped"] + model_decisions.decisions),
        state.get("targets", {}),
        empty_reason="NO_CANDIDATES",
    )
