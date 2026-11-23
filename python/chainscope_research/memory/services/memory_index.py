"""把已领取的 PG 事件执行到 Qdrant，索引可重建且不改变业务版本。"""

from collections.abc import Callable

from chainscope_research.memory.contracts.common import MemoryUserContext
from chainscope_research.memory.contracts.jobs import MemoryOutboxRecord
from chainscope_research.memory.contracts.memories import MemoryVersionRecord
from chainscope_research.memory.model.embedding import EmbeddingError
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.outbox import IndexExecutionError
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.storage.qdrant_index import (
    QdrantIndexError,
    QdrantMemoryIndex,
)


class MemoryIndexExecutor:
    """Outbox 的真实执行器。只有确认索引生效，或发现事件已不适用时，才交回 Processor。"""

    def __init__(
        self,
        memories: LongTermMemoryService,
        outbox: OutboxStore,
        index: QdrantMemoryIndex,
        embed: Callable[[str], list[float]],
    ) -> None:
        """接收 PG 复核、清理登记和外部 I/O 的限定入口，不持有数据库事务。"""
        self.memories, self.outbox, self.index, self.embed = (
            memories,
            outbox,
            index,
            embed,
        )

    def __call__(self, event: MemoryOutboxRecord) -> bool:
        """执行一个锁定版本的写入或清理，转换成 Outbox 的安全失败合同。"""
        try:
            if event.operation == "tombstone":
                self.index.tombstone(event.target)
            elif event.operation == "purge":
                self.index.purge(event.target)
            else:
                self._upsert(event)
        except (EmbeddingError, QdrantIndexError) as error:
            raise IndexExecutionError(error.code, retryable=error.retryable) from None
        except MemoryStoreError as error:
            raise IndexExecutionError(
                error.code, retryable=error.code == "DATABASE_FAILURE"
            ) from None
        return True

    def _current(self, event: MemoryOutboxRecord) -> MemoryVersionRecord | None:
        """只取这个事件的归属和版本。账户已撤销或代次过期时没有可写内容。"""
        context = MemoryUserContext(
            user_id=event.user_id,
            memory_generation=event.memory_generation,
        )
        try:
            return self.memories.verify_current(context, (event.target,)).get(
                event.target
            )
        except MemoryStoreError as error:
            if error.code in {"NOT_FOUND", "MEMORY_GENERATION_CONFLICT"}:
                return None
            raise

    def _upsert(self, event: MemoryOutboxRecord) -> None:
        """Embedding 前后查 PG。请求可能迟到，所以实际发送后登记必要的旧点清理。"""
        current = self._current(event)
        if current is None:
            return
        vector = self.embed(current.content.text)
        latest = self._current(event)
        if latest is None:
            return
        # HTTP 超时不能证明服务端没有写入；外部调用已发出的两种结果都复核旧点。
        try:
            self.index.upsert(latest, vector)
        finally:
            self.outbox.compensate_late_upsert(event)
