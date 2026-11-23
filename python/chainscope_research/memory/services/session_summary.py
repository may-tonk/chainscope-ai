"""摘要作业生命周期：模型等待期间续租，完成后按来源和基础版本提交。"""

import asyncio

from chainscope_research.memory.agent.session_summary import SessionSummaryAgent
from chainscope_research.memory.contracts.common import MemoryUserContext


class SessionSummaryService:
    """摘要图只产生结果，业务版本与作业终态由 PG 存储原子提交。"""

    def __init__(self, store, checkpoints, model, prompt):
        """接收已装配依赖，不在构造时读取用户消息或请求模型。"""
        self.store, self.checkpoints, self.model, self.prompt = (
            store,
            checkpoints,
            model,
            prompt,
        )

    async def run(self, work):
        """执行已领取作业；租约丢失即取消模型，旧作业没有提交资格。"""
        saver = self.checkpoints.bind(
            user_id=work["user_id"],
            conversation_id=work["conversation_id"],
            kind="summary",
            target_id=work["job_id"],
            lease_token=work["lease_token"],
        )

        async def reserve():
            """每块请求前在 PG 分配调用次数，SDK 和图节点都不自行加重试。"""
            await asyncio.to_thread(
                self.store.reserve_provider_call, work["job_id"], work["lease_token"]
            )

        async def heartbeat():
            """只维护有效租约；会话删除或其他 Worker 接管后抛错唤醒外层。"""
            while True:
                await asyncio.sleep(self.store.settings.jobs.heartbeat_seconds)
                await asyncio.to_thread(
                    self.store.heartbeat, "summary", work["job_id"], work["lease_token"]
                )

        agent = SessionSummaryAgent(self.model, self.prompt, self.store.settings)
        generation = asyncio.create_task(
            agent.run(work["source_snapshot"], work["source_digest"], saver, reserve)
        )
        renewal = asyncio.create_task(heartbeat())
        try:
            done, _ = await asyncio.wait(
                {generation, renewal}, return_when=asyncio.FIRST_COMPLETED
            )
            if renewal in done:
                await renewal
            document = await generation
            result = await asyncio.to_thread(
                self.store.commit,
                work,
                document,
                model_name=self.model.name,
                prompt_version=self.prompt.reference.version,
            )
            context = MemoryUserContext(
                user_id=work["user_id"], memory_generation=work["memory_generation"]
            )
            await asyncio.to_thread(
                self.store.enqueue, context, work["conversation_id"]
            )
            return result
        finally:
            for task in (generation, renewal):
                if not task.done():
                    task.cancel()
            await asyncio.gather(generation, renewal, return_exceptions=True)
