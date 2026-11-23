"""从业务存储组装摘要和未覆盖原文；预算不足时有界等待后台整理，不静默截断。"""

import asyncio

from chainscope_research.contracts.main_agent import (
    ConversationMessage,
    MainTurnRequest,
)
from chainscope_research.memory.storage.conversations import MemoryStoreError


class SessionContextService:
    """只消费服务端可信会话范围；前端提交的历史或摘要不会进入此入口。"""

    def __init__(self, store, db):
        """注入摘要存储及网站受控数据库执行器，沿用已有取消/线程并发边界。"""
        self.store, self.db = store, db

    async def build(
        self, context, conversation_id, content, maximum, *, include_new=True
    ):
        """已在预算内则立即返回；否则申请紧急压缩并最多等待配置的秒数。"""
        if len(content) > maximum:
            raise MemoryStoreError("CURRENT_MESSAGE_TOO_LARGE")
        deadline = (
            asyncio.get_running_loop().time() + self.store.settings.summary.wait_seconds
        )
        while True:
            summary, rows = await self.db(
                self.store.read_context, context, conversation_id
            )
            messages = tuple(
                ConversationMessage(role=row["role"], content=row["content"])
                for row in rows
                if row["content"].strip()
                and (row["role"] == "user" or row["status"] == "completed")
            )
            background = summary["content"] if summary else None
            size = (
                sum(len(row.content) for row in messages)
                + (len(background) if background else 0)
                + (len(content) if include_new else 0)
            )
            if (
                len(rows) + (2 if include_new else 0)
                <= self.store.settings.history.max_context_messages
                and size <= maximum
            ):
                if include_new:
                    messages += (ConversationMessage(role="user", content=content),)
                return MainTurnRequest(messages=messages, session_summary=background)
            await self.db(
                self.store.enqueue, context, conversation_id, force=True, retain_turns=0
            )
            if asyncio.get_running_loop().time() >= deadline:
                raise MemoryStoreError("CONTEXT_COMPACTION_PENDING")
            await asyncio.sleep(self.store.settings.summary.poll_seconds)
