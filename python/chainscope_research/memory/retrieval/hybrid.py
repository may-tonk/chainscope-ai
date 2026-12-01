"""内部混合召回。候选来自 Qdrant，最终正文、来源和版本从 PostgreSQL 读取。"""

from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from chainscope_research.memory.contracts.common import (
    MemoryUserContext,
    MemoryVersionReference,
    ShortText,
)
from chainscope_research.memory.contracts.memories import EvmEntity, MemoryVersionRecord
from chainscope_research.memory.model.embedding import open_embedding
from chainscope_research.memory.service_settings import (
    MemoryProfile,
    RetrievalSettings,
    load_memory_service_settings,
)
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.qdrant_index import (
    QdrantMemoryIndex,
    open_qdrant,
    profile_collection,
)

_QUERY = TypeAdapter(ShortText)


@dataclass(frozen=True)
class MemoryHit:
    """PG 核准的记忆及实际命中渠道，供后续裁决或上下文装配使用。"""

    record: MemoryVersionRecord
    channels: tuple[str, ...]


class HybridMemoryRetriever:
    """先分别取候选，再核对版本和合并排名。"""

    def __init__(
        self,
        memories: LongTermMemoryService,
        index: QdrantMemoryIndex,
        embed: Callable[[str], list[float]],
        settings: RetrievalSettings,
    ) -> None:
        """接收可信 PG 服务、已选择环境的索引和向量转换方法。"""
        self.memories, self.index, self.embed, self.settings = (
            memories,
            index,
            embed,
            settings,
        )

    def search(
        self,
        context: MemoryUserContext,
        query: str,
        *,
        entities: tuple[EvmEntity, ...] = (),
        limit: int | None = None,
        min_semantic_score: float | None = None,
    ) -> tuple[MemoryHit, ...]:
        """返回有效当前记忆。实体使用显式链地址，系统不猜测裸地址所属链。"""
        query = _QUERY.validate_python(query, strict=True)
        selected = self.settings.result_limit if limit is None else limit
        if (
            not 1 <= selected <= self.settings.result_limit
            or len(entities) > self.settings.max_entities
        ):
            raise MemoryStoreError("INVALID_INPUT")
        # 外部查询前先查身份和代次，回读时再校验一次，防止查询期间发生改变。
        if self.memories.context(context.user_id) != context:
            raise MemoryStoreError("MEMORY_GENERATION_CONFLICT")
        candidates = self.index.candidates(
            context,
            query,
            self.embed(query),
            tuple(dict.fromkeys(entities)),
            limit=self.settings.channel_limit,
            **(
                {"min_semantic_score": min_semantic_score}
                if min_semantic_score is not None
                else {}
            ),
        )
        refs = tuple(
            dict.fromkeys(ref for branch in candidates.values() for ref in branch)
        )
        current = self.memories.verify_current(context, refs)
        return self._rank(candidates, current, frozenset(entities))[:selected]

    def _rank(
        self,
        candidates: dict[str, tuple[MemoryVersionReference, ...]],
        current: dict[MemoryVersionReference, MemoryVersionRecord],
        entities: frozenset[EvmEntity],
    ) -> tuple[MemoryHit, ...]:
        """滤掉失效候选后计算两路文本 RRF，显式链地址命中优先且再次核对实际配对。"""
        channels: dict[MemoryVersionReference, list[str]] = defaultdict(list)
        scores: dict[MemoryVersionReference, float] = defaultdict(float)
        for name in ("semantic", "bm25"):
            verified = (ref for ref in candidates[name] if ref in current)
            for rank, ref in enumerate(verified, 1):
                channels[ref].append(name)
                scores[ref] += 1 / (self.settings.rrf_k + rank)
        for ref in candidates["entity"]:
            record = current.get(ref)
            if record is not None and entities.intersection(
                record.content.metadata.entities
            ):
                channels[ref].append("entity")

        refs = sorted(
            channels,
            key=lambda ref: (
                "entity" not in channels[ref],
                -scores[ref],
                ref.memory_id,
            ),
        )
        return tuple(MemoryHit(current[ref], tuple(channels[ref])) for ref in refs)


@contextmanager
def open_hybrid_retriever(
    root: Path,
    profile: MemoryProfile,
    memories: LongTermMemoryService,
) -> Iterator[HybridMemoryRetriever]:
    """用已验证的 PG 服务和匹配环境装配检索，Qdrant 始终使用只读凭证。"""
    settings = load_memory_service_settings(root)
    collection = profile_collection(settings.qdrant, profile)
    with (
        open_qdrant(settings.qdrant) as client,
        open_embedding(root, settings.embedding) as embedding,
    ):
        index = QdrantMemoryIndex(
            client,
            collection,
            settings.qdrant.index_revision,
            settings.embedding.dimensions,
        )
        yield HybridMemoryRetriever(
            memories, index, embedding.embed, settings.retrieval
        )
