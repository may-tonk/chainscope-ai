"""长期记忆内部服务的真实 PostgreSQL 实验。

使用虚构用户和消息检验业务事务及索引事件，不连接模型和外部索引。
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa

from chainscope_research.memory.contracts.conversations import SendMessageInput
from chainscope_research.memory.contracts.memories import (
    EvmEntity,
    MemoryContent,
    MemoryMetadata,
    MemorySourceTurn,
    SourceEvidence,
)
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.memories import LongTermMemoryStore

ADDRESS = "0x" + "ab" * 20


@pytest.fixture
def memory_service(memory_store):
    """复用会话账号夹具。待办和 checkpoint 均由夹具按测试账号清理。"""
    conversations, user, other, migrator = memory_store
    with conversations.engine.connect() as connection:
        revision = connection.exec_driver_sql(
            "SELECT version_num FROM research.memory_alembic_version"
        ).scalar_one()
        if revision not in {"mem0003", "mem0004"}:
            pytest.skip("requires the mem0003 test schema")
    service = LongTermMemoryService(
        LongTermMemoryStore(conversations.engine, settings=conversations.settings)
    )
    return service, conversations, user, other, migrator


def content(text="默认使用北京时间", *, chains=("bsc", "ethereum")):
    """创建含同一地址跨链关联的样例；链地址比较使用现有小写规范。"""
    return MemoryContent(
        text=text,
        category="preference",
        metadata=MemoryMetadata(
            chains=chains,
            entities=tuple(
                EvmEntity(chain=chain, address="0x" + ADDRESS[2:].upper())
                for chain in chains
            ),
        ),
    )


def chat_source(conversations, user, *, complete=True):
    """通过真实会话入口保存样例原文和回答，返回已接受轮次与其可信来源。"""
    conversation = conversations.create_conversation(user, "长期记忆测试")
    accepted = conversations.accept_message(
        user,
        SendMessageInput(
            conversation_id=conversation.conversation_id,
            client_request_id=uuid4(),
            expected_revision=conversation.revision,
            content="🔍 默认使用北京时间，后续也一样。",
        ),
    )
    if complete:
        args = (
            user,
            accepted.turn.conversation_id,
            accepted.turn.turn_id,
            accepted.turn.request_revision,
        )
        conversations.mark_running(*args)
        conversations.append_reply(*args, expected_length=0, text="确认了这个偏好。")
        conversations.finish_turn(*args, status="completed")
    return accepted, MemorySourceTurn(
        conversation_id=conversation.conversation_id,
        turn_id=accepted.turn.turn_id,
        evidence=(
            SourceEvidence(
                message_id=accepted.user_message.message_id, quote="默认使用北京时间"
            ),
        ),
    )


def pending_points(conversations, user):
    """从另一事务读回当前测试账号的待办，保留事件目标和同步状态。"""
    with conversations.engine.connect() as connection:
        rows = connection.execute(
            sa.text("""
                SELECT version,operation,point_id,status FROM research.memory_index_outbox
                WHERE user_id=:uid
            """),
            {"uid": user.user_id},
        )
        return {tuple(row) for row in rows}


def test_add_reads_source_and_exact_entities_with_owner_scope(memory_service):
    """验证真实用户来源、字符定位、跨链精确匹配、账户隔离和同次操作重放。"""
    service, conversations, user, other, _ = memory_service
    accepted, source = chat_source(conversations, user)
    assert service.context(user.user_id) == user
    operation = uuid4()
    result = service.add(user, content(), operation_id=operation, source=source)
    read = service.get_current(user, result.target.memory_id)
    assert read.version == 1
    assert read.origin == "automatic"
    assert read.source_message_ids == (accepted.user_message.message_id,)
    assert not read.source_detached
    assert read.content == content()
    assert service.find_by_entity(user, EvmEntity(chain="bsc", address=ADDRESS)) == (
        read,
    )
    assert service.find_by_entity(
        user, EvmEntity(chain="ethereum", address=ADDRESS)
    ) == (read,)
    assert not service.find_by_entity(
        user, EvmEntity(chain="arbitrum", address=ADDRESS)
    )
    assert not service.find_by_entity(other, EvmEntity(chain="bsc", address=ADDRESS))
    with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
        service.get_current(other, result.target.memory_id)
    with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
        service.delete(other, result.target, operation_id=uuid4())
    with conversations.engine.connect() as connection:
        assert connection.execute(
            sa.text("""
            SELECT quote_start,quote_end FROM research.memory_sources WHERE memory_id=:mid
        """),
            {"mid": result.target.memory_id},
        ).one() == (2, 10)
    replay = service.add(user, content(), operation_id=operation, source=source)
    assert replay.replayed and replay.target == result.target
    assert pending_points(conversations, user) == {
        (1, "upsert", result.target.point_id, "pending")
    }


def test_rejects_wrong_source_and_inactive_or_stale_account(memory_service):
    """写入必须重读完成的归属会话；伪造、助手、跨会话与过期代次均拒绝。"""
    service, conversations, user, other, migrator = memory_service
    accepted, source = chat_source(conversations, user)
    _, unfinished = chat_source(conversations, user, complete=False)
    _, foreign = chat_source(conversations, other)
    first = source.evidence[0]
    invalid = (
        source.model_copy(
            update={
                "evidence": (
                    SourceEvidence(message_id=first.message_id, quote="虚构引文"),
                )
            }
        ),
        source.model_copy(
            update={
                "evidence": (
                    SourceEvidence(
                        message_id=accepted.assistant_message.message_id,
                        quote="确认了这个偏好。",
                    ),
                )
            }
        ),
        source.model_copy(update={"evidence": (foreign.evidence[0],)}),
        unfinished,
        foreign,
    )
    for item in invalid:
        with pytest.raises(MemoryStoreError, match="^MEMORY_SOURCE_INVALID$"):
            service.add(user, content(), operation_id=uuid4(), source=item)
    assert not pending_points(conversations, user)
    with migrator.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO research.memory_user_state (user_id,memory_generation) VALUES (:uid, 1)"
            ),
            {"uid": user.user_id},
        )
    with pytest.raises(MemoryStoreError, match="^MEMORY_GENERATION_CONFLICT$"):
        service.add(user, content(), operation_id=uuid4(), source=source)
    updated_context = service.context(user.user_id)
    assert updated_context.memory_generation == 1
    with migrator.begin() as connection:
        connection.execute(
            sa.text("UPDATE public.app_users SET status='disabled' WHERE user_id=:uid"),
            {"uid": user.user_id},
        )
    with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
        service.add(updated_context, content(), operation_id=uuid4(), source=source)


def test_versions_delete_suppress_and_explicit_restore(memory_service):
    """验证更正保留原版、删除后拒绝旧提交、恢复只释放所选正文的抑制。"""
    service, conversations, user, other, _ = memory_service
    original = content("默认使用北京时间")
    revision = content("使用北京时间和UTC双列")
    create_id, update_id, delete_id, restore_id = (uuid4() for _ in range(4))
    v1 = service.add(user, original, operation_id=create_id).target
    v2 = service.update(user, v1, revision, operation_id=update_id).target
    assert v2.memory_id == v1.memory_id and v2.version == 2
    assert service.get_current(user, v2.memory_id).content == revision
    assert service.update(user, v1, revision, operation_id=update_id).replayed
    with pytest.raises(MemoryStoreError, match="^MEMORY_OPERATION_CONFLICT$"):
        service.delete(user, v2, operation_id=update_id)
    with pytest.raises(MemoryStoreError, match="^MEMORY_VERSION_CONFLICT$"):
        service.delete(user, v1, operation_id=uuid4())

    service.delete(user, v2, operation_id=delete_id)
    with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
        service.get_current(user, v2.memory_id)
    assert not service.find_by_entity(user, EvmEntity(chain="bsc", address=ADDRESS))
    with pytest.raises(MemoryStoreError, match="^MEMORY_VERSION_CONFLICT$"):
        service.update(user, v2, revision, operation_id=uuid4())
    with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
        service.restore_confirmed(other, v2, operation_id=uuid4())
    for value in (original, revision):
        with pytest.raises(MemoryStoreError, match="^MEMORY_SUPPRESSED$"):
            service.add(user, value, operation_id=uuid4())

    v3 = service.restore_confirmed(user, v2, operation_id=restore_id).target
    assert v3.memory_id == v2.memory_id and v3.version == 3
    assert service.restore_confirmed(user, v2, operation_id=restore_id).replayed
    assert service.delete(user, v2, operation_id=delete_id).replayed
    assert service.get_current(user, v3.memory_id).content == revision
    with pytest.raises(MemoryStoreError, match="^MEMORY_SUPPRESSED$"):
        service.add(user, original, operation_id=uuid4())
    with pytest.raises(MemoryStoreError, match="^MEMORY_DUPLICATE$"):
        service.add(user, revision, operation_id=uuid4())
    with conversations.engine.connect() as connection:
        historical = connection.execute(
            sa.text("""
            SELECT version,status,content FROM research.memory_versions WHERE memory_id=:mid ORDER BY version
        """),
            {"mid": v1.memory_id},
        ).all()
    assert historical == [
        (1, "superseded", original.text),
        (2, "deleted_by_user", revision.text),
        (3, "active", revision.text),
    ]
    assert pending_points(conversations, user) == {
        (1, "upsert", v1.point_id, "pending"),
        (1, "purge", v1.point_id, "pending"),
        (2, "upsert", v2.point_id, "pending"),
        (2, "tombstone", v2.point_id, "pending"),
        (3, "upsert", v3.point_id, "pending"),
    }


def test_suppression_matches_exact_content_and_chain_without_using_labels(
    memory_service,
):
    """同文同链的改分类或改标签不能绕过删除，另一条链的同文事实可以独立保存。"""
    service, _, user, _, _ = memory_service
    first = content("跟踪这个地址", chains=("bsc",))
    ref = service.add(user, first, operation_id=uuid4()).target
    service.delete(user, ref, operation_id=uuid4())
    relabelled = MemoryContent(
        text=first.text,
        category="focus",
        metadata=MemoryMetadata(
            chains=first.metadata.chains,
            entities=first.metadata.entities,
            entity_tags=("重点",),
        ),
    )
    with pytest.raises(MemoryStoreError, match="^MEMORY_SUPPRESSED$"):
        service.add(user, relabelled, operation_id=uuid4())
    independently_scoped = content(first.text, chains=("ethereum",))
    second_ref = service.add(user, independently_scoped, operation_id=uuid4()).target
    assert not service.find_by_entity(user, EvmEntity(chain="bsc", address=ADDRESS))
    (match,) = service.find_by_entity(
        user, EvmEntity(chain="ethereum", address=ADDRESS)
    )
    assert match.memory_id == second_ref.memory_id


def test_source_deletion_detaches_and_does_not_allow_a_new_write(memory_service):
    """旧自动版本可读但标注失去原文，引用已删会话的新操作不能写。"""
    service, conversations, user, _, _ = memory_service
    accepted, source = chat_source(conversations, user)
    operation = uuid4()
    ref = service.add(user, content(), operation_id=operation, source=source).target
    conversations.delete_conversation(
        user,
        source.conversation_id,
        expected_revision=accepted.conversation.revision,
    )
    current = service.get_current(user, ref.memory_id)
    assert current.origin == "automatic" and current.source_detached
    assert not current.source_message_ids
    assert service.add(user, content(), operation_id=operation, source=source).replayed
    with pytest.raises(MemoryStoreError, match="^MEMORY_SOURCE_INVALID$"):
        service.update(
            user, ref, content("新内容"), operation_id=uuid4(), source=source
        )


def test_outbox_failure_rolls_back_version_and_events(memory_service, monkeypatch):
    """最终索引登记失败后，已写入的新版本、旧状态和清理事件全部回滚。"""
    service, conversations, user, _, _ = memory_service
    initial = service.add(user, content(), operation_id=uuid4()).target
    enqueue = service.store.enqueue_index

    def fail(connection, context, target, operation):
        """模拟 Outbox 插入之后的异常，只在新版登记时触发。"""
        enqueue(connection, context, target, operation)
        if operation == "upsert":
            raise MemoryStoreError("SIMULATED_OUTBOX_FAILURE")

    with monkeypatch.context() as patch:
        patch.setattr(service.store, "enqueue_index", fail)
        with pytest.raises(MemoryStoreError, match="^SIMULATED_OUTBOX_FAILURE$"):
            service.update(user, initial, content("新偏好"), operation_id=uuid4())
    assert service.get_current(user, initial.memory_id).version == 1
    assert pending_points(conversations, user) == {
        (1, "upsert", initial.point_id, "pending")
    }
    with conversations.engine.connect() as connection:
        assert (
            connection.execute(
                sa.text("""
            SELECT count(*) FROM research.memory_versions WHERE memory_id=:mid
        """),
                {"mid": initial.memory_id},
            ).scalar_one()
            == 1
        )


def test_concurrent_same_request_and_update_vs_delete(memory_service):
    """并发重放只保存一次；更新和删除基于同一旧版本时只有一方提交。"""
    service, conversations, user, _, _ = memory_service
    start = Barrier(2)
    operation = uuid4()

    def send():
        """两个数据库事务同时提交同一操作。"""
        start.wait(timeout=5)
        return service.add(user, content(), operation_id=operation)

    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = [pool.submit(send) for _ in range(2)]
        first, second = (job.result(timeout=10) for job in submitted)
    assert first.target == second.target and first.replayed != second.replayed

    start = Barrier(2)
    target = first.target

    def compete(action):
        """同时对当前首版发起更新和删除，返回提交者或持久化冲突。"""
        start.wait(timeout=5)
        try:
            if action == "update":
                service.update(
                    user, target, content("更新后的偏好"), operation_id=uuid4()
                )
            else:
                service.delete(user, target, operation_id=uuid4())
        except MemoryStoreError as error:
            return error.code
        return action

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = set(pool.map(compete, ("update", "delete")))
    assert "MEMORY_VERSION_CONFLICT" in outcomes
    assert ("update" in outcomes) != ("delete" in outcomes)
    if "update" in outcomes:
        assert service.get_current(user, target.memory_id).version == 2
    else:
        with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
            service.get_current(user, target.memory_id)
    assert (
        sum(event[:2] == (1, "upsert") for event in pending_points(conversations, user))
        == 1
    )
