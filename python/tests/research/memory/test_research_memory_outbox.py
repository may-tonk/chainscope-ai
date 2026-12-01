"""索引 Outbox 的真实 PostgreSQL 并发和恢复实验。

通过长期记忆服务产生待办。索引用可控执行器替代，临时账号由原夹具按 UUID 清理。
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pytest
import sqlalchemy as sa

from chainscope_research.memory.contracts.memories import MemoryContent
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.outbox import (
    IndexExecutionError,
    OutboxProcessor,
)
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.memories import LongTermMemoryStore
from chainscope_research.memory.storage.outbox import OutboxStore


@pytest.fixture
def index_jobs(memory_store):
    """从专用 mem0003 测试结构装配生产形状的服务和 Outbox 存储。"""
    conversations, user, _, migrator = memory_store
    with conversations.engine.connect() as connection:
        revision = connection.exec_driver_sql(
            "SELECT version_num FROM research.memory_alembic_version"
        ).scalar_one()
        if revision not in {"mem0003", "mem0004"}:
            pytest.skip("requires the mem0003 test schema")
    memories = LongTermMemoryStore(
        conversations.engine, settings=conversations.settings
    )
    return LongTermMemoryService(memories), OutboxStore(memories), user, migrator


def _content(text="索引测试用记忆"):
    """返回可持久化的虚构内容，每个用例可自定义版本正文。"""
    return MemoryContent(text=text, category="preference")


def _event(store, target, operation="upsert"):
    """按本例写入的精确版本查询事件，返回其真实持久合同。"""
    with store.memories.engine.connect() as connection:
        identifier = connection.execute(
            sa.text("""
            SELECT event_id FROM research.memory_index_outbox
            WHERE memory_id=:id AND version=:version AND operation=:operation
        """),
            {"id": target.memory_id, "version": target.version, "operation": operation},
        ).scalar_one()
    return store.inspect(identifier)


def _clock_shift(store, event, *, lease=False):
    """移动本例的退避时间或租约，模拟真实时间经过而无需长时间等待。"""
    column = "lease_expires_at" if lease else "next_retry_at"
    with store.memories.engine.begin() as connection:
        changed = connection.execute(
            sa.text(f"""
            UPDATE research.memory_index_outbox SET {column}=clock_timestamp()-interval '1 second'
            WHERE event_id=:id AND {column} IS NOT NULL
        """),
            {"id": event.event_id},
        )
        assert changed.rowcount == 1


def test_pg_claim_excludes_duplicate_consumers_and_uses_a_new_lease(index_jobs):
    """两个消费者竞争同一编号时只有一个领取，续租与确认都要求它的令牌。"""
    service, store, user, _ = index_jobs
    target = service.add(user, _content(), operation_id=uuid4()).target
    event = _event(store, target)
    assert event.event_id in store.scan()
    barrier = Barrier(2)

    def compete(worker):
        """让两个连接同时进入真实 PG 领取。"""
        barrier.wait(timeout=5)
        return store.claim(event.event_id, worker)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(compete, ("consumer-a", "consumer-b")))
    assert (first is None) != (second is None)
    winning = first if first is not None else second
    assert winning is not None and winning.lease is not None
    assert winning.status == "processing" and winning.attempt_count == 1
    renewed = store.renew(winning.event_id, winning.lease.token)
    assert renewed.expires_at > winning.lease.expires_at
    with pytest.raises(MemoryStoreError, match="^OUTBOX_LEASE_LOST$"):
        store.confirm(winning.event_id, uuid4())
    assert store.confirm(winning.event_id, renewed.token).status == "synced"
    assert event.event_id not in store.scan()
    assert store.claim(event.event_id, "replayed-notification") is None


def test_retry_budget_backoff_and_explicit_repair(index_jobs):
    """默认两次退避和总次数生效；失败终点不自动重排，显式修复保留累计计数。"""
    service, store, user, _ = index_jobs
    target = service.add(user, _content(), operation_id=uuid4()).target
    event = _event(store, target)

    def unconfirmed(_work):
        """模拟索引只接受请求、尚未确认效果。"""
        return False

    processor = OutboxProcessor(store, unconfirmed)
    for count, delay in ((1, 30), (2, 120)):
        waiting = processor.process(event.event_id, "consumer")
        assert waiting is not None
        assert waiting.status == "retry_wait" and waiting.attempt_count == count
        assert (
            waiting.next_retry_at is not None
            and waiting.last_error_code == "INDEX_NOT_CONFIRMED"
        )
        with store.memories.engine.connect() as connection:
            now = connection.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        assert delay - 3 < (waiting.next_retry_at - now).total_seconds() <= delay
        assert event.event_id not in store.scan()
        assert processor.process(event.event_id, "too-early") is None
        _clock_shift(store, waiting)
        assert event.event_id in store.scan()

    failed = processor.process(event.event_id, "last-consumer")
    assert (
        failed is not None
        and failed.status == "failed_sync"
        and failed.attempt_count == 3
    )
    assert failed.next_retry_at is None and failed.lease is None
    assert event.event_id not in store.scan()
    repaired = store.repair_failed(event.event_id)
    assert (
        repaired.status == "pending"
        and repaired.attempt_count == 3
        and repaired.max_attempts == 6
    )
    assert repaired.last_error_code == failed.last_error_code
    with pytest.raises(MemoryStoreError, match="^OUTBOX_NOT_FAILED$"):
        store.repair_failed(event.event_id)
    finished = OutboxProcessor(store, lambda work: True).process(
        event.event_id, "after-repair"
    )
    assert (
        finished is not None
        and finished.status == "synced"
        and finished.attempt_count == 4
    )


def test_expired_late_ack_and_last_attempt_crash(index_jobs):
    """每次中断都获得新令牌，最后一次崩溃自动收尾，旧执行无法续租或确认。"""
    service, store, user, _ = index_jobs
    event = _event(store, service.add(user, _content(), operation_id=uuid4()).target)
    past_tokens = []
    for attempt in range(1, 4):
        claimed = store.claim(event.event_id, f"before-crash-{attempt}")
        assert claimed is not None and claimed.lease is not None
        assert claimed.lease.token not in past_tokens
        for token in past_tokens:
            with pytest.raises(MemoryStoreError, match="^OUTBOX_LEASE_LOST$"):
                store.confirm(event.event_id, token)
        past_tokens.append(claimed.lease.token)
        _clock_shift(store, event, lease=True)
        with pytest.raises(MemoryStoreError, match="^OUTBOX_LEASE_LOST$"):
            store.renew(event.event_id, claimed.lease.token)
        with pytest.raises(MemoryStoreError, match="^OUTBOX_LEASE_LOST$"):
            store.confirm(event.event_id, claimed.lease.token)
        assert event.event_id not in store.scan()
        recovered = store.inspect(event.event_id)
        if attempt < 3:
            assert recovered.status == "retry_wait"
            assert recovered.last_error_code == "OUTBOX_LEASE_EXPIRED"
            _clock_shift(store, recovered)
        else:
            assert recovered.status == "failed_sync"
            assert recovered.last_error_code == "OUTBOX_LEASE_EXHAUSTED"
        assert recovered.attempt_count == attempt and recovered.lease is None


def test_lost_index_ack_reuses_the_same_point_identity(index_jobs):
    """模拟索引已写入但网络断开，重试后同一事件仍对应同一个点。"""
    service, store, user, _ = index_jobs
    target = service.add(user, _content(), operation_id=uuid4()).target
    event = _event(store, target)
    points = set()
    requests = []

    def unreliable(work):
        """第一次确认前断开，第二次收到成功，替身以 Point ID 作为幂等主键。"""
        points.add(work.target.point_id)
        requests.append((work.event_id, work.target.point_id))
        if len(requests) == 1:
            raise ConnectionError("private diagnostic that must not be persisted")
        return True

    processor = OutboxProcessor(store, unreliable)
    lost = processor.process(event.event_id, "writer")
    assert lost is not None and lost.status == "retry_wait"
    assert lost.last_error_code == "INDEX_TEMPORARY_FAILURE"
    _clock_shift(store, lost)
    done = processor.process(event.event_id, "writer")
    assert done is not None and done.status == "synced"
    assert requests == [(event.event_id, target.point_id)] * 2
    assert points == {target.point_id}


def test_target_is_rechecked_before_and_after_index_operation(index_jobs):
    """已有版本更新时跳过旧 upsert；执行期间发生更新的旧回执不能标记成功。"""
    service, store, user, _ = index_jobs
    first = service.add(user, _content(), operation_id=uuid4()).target
    discarded = _event(store, first)
    second = service.update(
        user, first, _content("更正后的内容"), operation_id=uuid4()
    ).target
    valid = _event(store, second)

    def supersede_during_execution(work):
        """只允许预检通过的第二版调用替身，执行期间用下一版本代替。"""
        assert work.target == second
        service.update(user, second, _content("又一个新版本"), operation_id=uuid4())
        return True

    processor = OutboxProcessor(store, supersede_during_execution)
    assert processor.process(discarded.event_id, "worker") is None
    skipped = store.inspect(discarded.event_id)
    assert skipped.status == "obsolete" and skipped.attempt_count == 0
    result = processor.process(valid.event_id, "worker")
    assert (
        result is not None and result.status == "obsolete" and result.attempt_count == 1
    )
    assert _event(store, second, "purge").status == "pending"


def test_tombstone_after_restore_only_targets_the_deleted_version(index_jobs):
    """复活记忆写入新版本，迟到的删除事件仍可清理旧版本的唯一索引点。"""
    service, store, user, _ = index_jobs
    initial = service.add(user, _content(), operation_id=uuid4()).target
    service.delete(user, initial, operation_id=uuid4())
    tombstone = _event(store, initial, "tombstone")
    restored = service.restore_confirmed(user, initial, operation_id=uuid4()).target
    assert restored.point_id != initial.point_id
    applied = []

    def capture(work):
        """记录执行器收到的真实操作和索引点。"""
        applied.append((work.operation, work.target.point_id))
        return True

    outcome = OutboxProcessor(store, capture).process(tombstone.event_id, "cleanup")
    assert outcome is not None and outcome.status == "synced"
    assert applied == [("tombstone", initial.point_id)]
    assert _event(store, restored).status == "pending"
    assert service.get_current(user, restored.memory_id).version == restored.version


def test_deleted_account_purge_and_permanent_failure(index_jobs):
    """账户删除后仍可精确清理索引，永久失败后经修复方可再次执行。"""
    service, store, user, migrator = index_jobs
    target = service.add(user, _content(), operation_id=uuid4()).target
    original = _event(store, target)
    with migrator.begin() as connection:
        connection.execute(
            sa.text("DELETE FROM public.app_users WHERE user_id=:id"),
            {"id": user.user_id},
        )
    with pytest.raises(MemoryStoreError, match="^NOT_FOUND$"):
        store.inspect(original.event_id)
    purge = _event(store, target, "purge")

    def forbidden(work):
        """用一个稳定、不可重试的错误表示索引写权限未配置。"""
        assert work.target.point_id == target.point_id
        raise IndexExecutionError("INDEX_ACCESS_DENIED", retryable=False)

    failure = OutboxProcessor(store, forbidden).process(purge.event_id, "cleanup")
    assert (
        failure is not None
        and failure.status == "failed_sync"
        and failure.attempt_count == 1
    )
    assert (
        failure.last_error_code == "INDEX_ACCESS_DENIED"
        and purge.event_id not in store.scan()
    )
    assert store.repair_failed(purge.event_id).status == "pending"
    result = OutboxProcessor(store, lambda work: work.operation == "purge").process(
        purge.event_id, "cleanup"
    )
    assert result is not None and result.status == "synced"


def test_processor_heartbeats_and_persists_configured_new_budget(
    index_jobs, monkeypatch
):
    """执行器被占用时有真实续租，自定义 Outbox 次数不影响摘要作业配置。"""
    service, original_store, user, _ = index_jobs
    original = service.store.settings
    new_outbox = original.outbox.model_copy(
        update={
            "heartbeat_seconds": 1,
            "lease_seconds": 8,
            "max_attempts": 1,
        }
    )
    memories = LongTermMemoryStore(
        service.store.engine,
        settings=original.model_copy(update={"outbox": new_outbox}),
    )
    service = LongTermMemoryService(memories)
    store = OutboxStore(memories)
    target = service.add(user, _content(), operation_id=uuid4()).target
    event = _event(store, target)
    assert event.max_attempts == 1 and original_store.settings.max_attempts == 3
    assert memories.settings.jobs == original.jobs
    renewed = Event()
    real_renew = store.renew

    def observed_renew(event_id, token):
        """从处理器的后台线程实际续租，成功后通知测试执行器。"""
        lease = real_renew(event_id, token)
        renewed.set()
        return lease

    def wait_for_heartbeat(_work):
        """等待一次实际完成的 PG 续租，以验证心跳并非只配置未接线。"""
        assert renewed.wait(4)
        return True

    monkeypatch.setattr(store, "renew", observed_renew)
    result = OutboxProcessor(store, wait_for_heartbeat).process(
        event.event_id, "consumer"
    )
    assert result is not None and result.status == "synced"
