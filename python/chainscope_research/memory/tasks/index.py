"""将现有 Outbox 执行器接到 Worker，索引作业拥有独立租约和重试预算。"""

import os
from contextlib import ExitStack

from chainscope_research.memory.model.embedding import EmbeddingError, open_embedding
from chainscope_research.memory.service_settings import load_memory_service_settings
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.memory_index import MemoryIndexExecutor
from chainscope_research.memory.services.outbox import (
    IndexExecutionError,
    OutboxProcessor,
)
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.storage.qdrant_index import (
    QdrantIndexError,
    QdrantMemoryIndex,
    open_qdrant,
    profile_collection,
)


def execute_index_job(root, profile, memories, identifier):
    """领取编号后才打开同环境的 Qdrant，失败写入独立 Outbox 状态。"""
    outbox = OutboxStore(memories)

    def index_event(event):
        """只处理当前租约给出的精确版本；删除不请求 Embedding。"""
        settings = load_memory_service_settings(root)
        with ExitStack() as resources:
            try:
                client = resources.enter_context(
                    open_qdrant(settings.qdrant, write=True)
                )
            except QdrantIndexError as error:
                raise IndexExecutionError(
                    error.code, retryable=error.retryable
                ) from None
            index = QdrantMemoryIndex(
                client,
                profile_collection(settings.qdrant, profile.name),
                settings.qdrant.index_revision,
                settings.embedding.dimensions,
            )

            def embed(text):
                """真正需要 upsert 时才初始化 Embedding 客户端。"""
                try:
                    embedding = resources.enter_context(
                        open_embedding(root, settings.embedding)
                    )
                    return embedding.embed(text)
                except EmbeddingError as error:
                    raise IndexExecutionError(
                        error.code, retryable=error.retryable
                    ) from None

            return MemoryIndexExecutor(
                LongTermMemoryService(memories), outbox, index, embed
            )(event)

    result = OutboxProcessor(outbox, index_event).process(
        identifier, f"memory-index-{os.getpid()}"
    )
    return result.status if result else "not_claimed"
