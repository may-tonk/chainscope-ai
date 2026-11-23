"""验证长期记忆的业务索引、三路召回、PG 复核和旧点补偿。

离线用例只访问专用 PG 和本地替身。真实 Qdrant 用例创建随机的隔离集合，
仅在显式启用时调用真实 Embedding，所有正文均为合成内容。
"""

import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from chainscope_research.memory.contracts.memories import (
    EvmEntity,
    MemoryContent,
    MemoryMetadata,
)
from chainscope_research.memory.model.embedding import (
    DashScopeEmbedding,
    EmbeddingError,
    open_embedding,
)
from chainscope_research.memory.retrieval.hybrid import HybridMemoryRetriever
from chainscope_research.memory.service_settings import load_memory_service_settings
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.memory_index import MemoryIndexExecutor
from chainscope_research.memory.services.outbox import OutboxProcessor
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.memories import LongTermMemoryStore
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.storage.qdrant_index import (
    QdrantMemoryIndex,
    open_qdrant,
    prepare_collection,
)

ROOT = Path(__file__).resolve().parents[4]
BSC = EvmEntity(chain="bsc", address="0x" + "ab" * 20)
ETH = EvmEntity(chain="ethereum", address=BSC.address)


@pytest.fixture
def pg_memory(memory_store):
    """装配专用测试库中使用随机账户的长记忆服务和 Outbox。"""
    conversations, user, other, _ = memory_store
    with conversations.engine.connect() as c:
        if (
            c.exec_driver_sql(
                "SELECT version_num FROM research.memory_alembic_version"
            ).scalar_one()
            != "mem0003"
        ):
            pytest.skip("requires the mem0003 test schema")
    store = LongTermMemoryStore(conversations.engine, settings=conversations.settings)
    return LongTermMemoryService(store), OutboxStore(store), user, other


@pytest.fixture
def qdrant_isolated():
    """只创建随机命名的测试集合，且只删除本例创建的同名集合。"""
    if os.environ.get("CHAINSCOPE_TEST_QDRANT") != "1":
        pytest.skip("requires explicit real Qdrant test opt-in")
    settings = load_memory_service_settings(ROOT)
    name = "chainscope_memory_envcheck_business_" + uuid4().hex
    with open_qdrant(settings.qdrant, write=True) as writer:
        assert not writer.collection_exists(name)
        try:
            prepare_collection(writer, name, settings.embedding.dimensions)
            with open_qdrant(settings.qdrant) as reader:
                args = (
                    name,
                    settings.qdrant.index_revision,
                    settings.embedding.dimensions,
                )
                yield QdrantMemoryIndex(writer, *args), QdrantMemoryIndex(reader, *args)
        finally:
            if writer.collection_exists(name):
                assert writer.delete_collection(name)


def _content(text, entity=None):
    """创建测试记忆正文和可选的明确实体配对。"""
    metadata = (
        MemoryMetadata(chains=(entity.chain,), entities=(entity,))
        if entity
        else MemoryMetadata()
    )
    return MemoryContent(text=text, category="preference", metadata=metadata)


def _vector(text):
    """用两个正交的 1024 维单位向量制造确定的测试语义顺序。"""
    vector = [0.0] * 1024
    vector[int("长期使用" in text)] = 1.0
    return vector


def _event(store, target, operation="upsert"):
    """只读本例精确版本的 Outbox 编号。"""
    with store.memories.engine.connect() as c:
        return c.execute(
            sa.text("""
            SELECT event_id FROM research.memory_index_outbox
            WHERE memory_id=:mid AND version=:version AND operation=:operation
        """),
            {
                "mid": target.memory_id,
                "version": target.version,
                "operation": operation,
            },
        ).scalar_one()


def test_embedding_http_contract_and_invalid_response():
    """复用已经选定的 API 合同，拒绝无效向量和非官方主机。"""
    parsed = []
    settings = load_memory_service_settings(ROOT).embedding
    responses = [[1.0] * 1024, [1.0], [True] + [0.0] * 1023]

    def transport(request):
        """只记录合成请求体，按顺序返回正常和异常向量。"""
        import json

        parsed.append((request.url.path, json.loads(request.content)))
        return httpx.Response(
            200, json={"data": [{"index": 0, "embedding": responses.pop(0)}]}
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        adapter = DashScopeEmbedding(
            client, "dashscope.aliyuncs.com", "dummy", settings
        )
        assert len(adapter.embed("合成测试正文")) == 1024
        for _ in range(2):
            with pytest.raises(EmbeddingError, match="^EMBEDDING_INVALID_RESPONSE$"):
                adapter.embed("合成测试正文")
        with pytest.raises(ValueError):
            DashScopeEmbedding(client, "https://example.invalid", "dummy", settings)
    assert parsed[0] == (
        "/compatible-mode/v1/embeddings",
        {
            "model": "text-embedding-v4",
            "input": ["合成测试正文"],
            "dimensions": 1024,
            "encoding_format": "float",
        },
    )


def test_pg_batch_rejects_old_deleted_foreign_and_false_entities(pg_memory):
    """索引返回错版、错用户或错误配对时，PG 不泄漏正文也不把旧命中替换为新版。"""
    service, _, user, other = pg_memory
    older = service.add(user, _content("旧的同会话习惯"), operation_id=uuid4()).target
    service.update(user, older, _content("更新后但未命中检索"), operation_id=uuid4())
    deleted = service.add(user, _content("已经删除的记忆"), operation_id=uuid4()).target
    service.delete(user, deleted, operation_id=uuid4())
    foreign = service.add(other, _content("另一用户记录"), operation_id=uuid4()).target
    correct = service.add(
        user, _content("BSC研究偏好", BSC), operation_id=uuid4()
    ).target
    wrong_chain = service.add(
        user, _content("Ethereum研究偏好", ETH), operation_id=uuid4()
    ).target

    class StaleCandidates:
        """模拟索引损坏或短暂滞后，含伪造的实体标签。"""

        def candidates(self, context, query, vector, entities, *, limit):
            """返回确定分支，验证三条路径合并后的读取边界。"""
            assert context == user and entities == (BSC,)
            return {
                "semantic": (older, foreign, correct),
                "bm25": (deleted, correct),
                "entity": (wrong_chain, correct),
            }

    search = HybridMemoryRetriever(
        service,
        StaleCandidates(),
        _vector,
        load_memory_service_settings(ROOT).retrieval,
    )
    (result,) = search.search(user, "合成检索", entities=(BSC,))
    assert result.record.memory_id == correct.memory_id
    assert result.channels == ("semantic", "bm25", "entity")
    with pytest.raises(MemoryStoreError, match="^MEMORY_GENERATION_CONFLICT$"):
        search.search(
            user.model_copy(update={"memory_generation": 1}),
            "合成检索",
            entities=(BSC,),
        )


def test_late_upsert_reopens_completed_purge_without_resetting_budget(pg_memory):
    """旧写入晚于已经确认的清理，则补偿已删除版本，不触及新版与累计预算。"""
    service, outbox, user, _ = pg_memory
    first = service.add(user, _content("旧的合成记忆"), operation_id=uuid4()).target
    purges = []
    points = set()

    class LateIndex:
        """在模拟 upsert 确认前让新版本和旧点清理先完成。"""

        def upsert(self, version, _vector_data):
            """模拟远端晚写的顺序，旧点重新出现后交由执行器登记补偿。"""
            assert (
                version.memory_id == first.memory_id
                and version.version == first.version
            )
            service.update(user, first, _content("新的合成记忆"), operation_id=uuid4())
            purge = _event(outbox, first, "purge")
            cleared = processor.process(purge, "cleanup-before-delayed-write")
            assert cleared is not None and cleared.status == "synced"
            purges.append(purge)
            points.add(version.point_id)

        def purge(self, target):
            """以同一稳定点编号移除旧点。"""
            points.discard(target.point_id)

    processor = OutboxProcessor(
        outbox, MemoryIndexExecutor(service, outbox, LateIndex(), _vector)
    )
    result = processor.process(_event(outbox, first), "late-indexer")
    assert result is not None and result.status == "obsolete"
    (purge,) = purges
    queued = outbox.inspect(purge)
    assert (
        queued.status == "pending"
        and queued.attempt_count == 1
        and queued.max_attempts == 3
    )
    assert queued.last_error_code == "INDEX_LATE_WRITE"
    assert points == {first.point_id}
    cleared = processor.process(purge, "cleanup-after-delayed-write")
    assert (
        cleared is not None
        and cleared.status == "synced"
        and cleared.attempt_count == 2
    )
    assert points == set()
    assert service.get_current(user, first.memory_id).version == 2


def test_qdrant_real_three_branches_and_version_lifecycle(pg_memory, qdrant_isolated):
    """真实 Qdrant 的 BM25、语义与实体分支独立命中，更新删除仍由 PG 复核。"""
    service, outbox, user, other = pg_memory
    writer, reader = qdrant_isolated
    settings = load_memory_service_settings(ROOT)
    processor = OutboxProcessor(
        outbox, MemoryIndexExecutor(service, outbox, writer, _vector)
    )
    search = HybridMemoryRetriever(service, reader, _vector, settings.retrieval)

    def sync(target, operation="upsert"):
        """领取指定版本的事件，验证真正的索引回执。"""
        event = processor.process(
            _event(outbox, target, operation), "qdrant-acceptance"
        )
        assert event is not None and event.status == "synced"

    semantic = service.add(
        user, _content("UTC+8 时间偏好", BSC), operation_id=uuid4()
    ).target
    lexical = service.add(
        user, _content("长期使用 PancakeSwap", ETH), operation_id=uuid4()
    ).target
    foreign = service.add(
        other, _content("长期使用 PancakeSwap", BSC), operation_id=uuid4()
    ).target
    for ref in (semantic, lexical, foreign):
        sync(ref)
    branches = reader.candidates(
        user, "PancakeSwap", _vector("PancakeSwap"), (BSC,), limit=5
    )
    assert branches["semantic"][0] == semantic
    assert branches["bm25"] == (lexical,)
    assert branches["entity"] == (semantic,)
    hits = search.search(user, "PancakeSwap", entities=(BSC,))
    assert [item.record.memory_id for item in hits] == [
        semantic.memory_id,
        lexical.memory_id,
    ]
    assert "entity" in hits[0].channels and "bm25" in hits[1].channels

    updated = service.update(
        user, semantic, _content("采用日本标准时间", BSC), operation_id=uuid4()
    ).target
    assert (
        semantic
        in reader.candidates(user, "UTC", _vector("UTC"), (BSC,), limit=5)["entity"]
    )
    assert all(
        hit.record.memory_id != semantic.memory_id
        for hit in search.search(user, "UTC", entities=(BSC,))
    )
    sync(semantic, "purge")
    sync(updated)
    service.delete(user, updated, operation_id=uuid4())
    sync(updated, "tombstone")
    (point,) = writer.client.retrieve(writer.collection, [str(updated.point_id)])
    assert point.payload and point.payload["status"] == "deleted_by_user"
    assert all(
        hit.record.memory_id != semantic.memory_id
        for hit in search.search(user, "UTC", entities=(BSC,))
    )
    restored = service.restore_confirmed(user, updated, operation_id=uuid4()).target
    sync(restored)
    first = search.search(user, "UTC", entities=(BSC,))[0]
    assert (
        first.record.version == restored.version
        and first.record.memory_id == restored.memory_id
    )


def test_real_embedding_qdrant_with_synthetic_memory(pg_memory, qdrant_isolated):
    """显式启用后用云向量和真实 Qdrant 完成合成记忆的语义回读。"""
    if os.environ.get("CHAINSCOPE_TEST_EMBEDDING") != "1":
        pytest.skip("requires explicit real embedding test opt-in")
    service, outbox, user, _ = pg_memory
    writer, reader = qdrant_isolated
    settings = load_memory_service_settings(ROOT)
    docs = (
        "用户要求报告里时间统一以北京时间（中国标准时间，UTC+8）显示。",
        "用户希望使用中文撰写报告，请加上关键发现的小标题。",
    )
    with open_embedding(ROOT, settings.embedding) as embedding:
        processor = OutboxProcessor(
            outbox, MemoryIndexExecutor(service, outbox, writer, embedding.embed)
        )
        for doc in docs:
            ref = service.add(user, _content(doc), operation_id=uuid4()).target
            result = processor.process(_event(outbox, ref), "real-embedding-acceptance")
            assert result is not None and result.status == "synced"
        query = "以后时间按中国标准时间展示。"
        search = HybridMemoryRetriever(
            service, reader, embedding.embed, settings.retrieval
        )
        first, *_ = search.search(user, query)
        assert first.record.content.text == docs[0] and "semantic" in first.channels
