"""PostgreSQL 索引 Outbox 的扫描、租约和状态变更。

数据库保存执行资格和预算。读业务状态时不锁记忆行，避免与账户删除、记忆写入
反向争抢锁。索引执行在事务外，领取和写回之间可以安全重复投递。
"""

import logging
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import TypeAdapter

from chainscope_research.memory.contracts.common import (
    MemoryVersionReference,
    SafeErrorCode,
    ShortText,
)
from chainscope_research.memory.contracts.jobs import (
    MemoryOutboxRecord,
    OutboxStatus,
    WorkLease,
)
from chainscope_research.memory.services.state_rules import ensure_outbox_transition
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.memories import LongTermMemoryStore

log = logging.getLogger(__name__)
_WORKER_ID = TypeAdapter(ShortText)
_ERROR_CODE = TypeAdapter(SafeErrorCode)


def _target(row) -> MemoryVersionReference:
    """从可信事件行取得确定版本，重试时派生同一个索引 Point ID。"""
    return MemoryVersionReference(memory_id=row["memory_id"], version=row["version"])


def _record(row) -> MemoryOutboxRecord:
    """将数据库事件转换为合同，执行资格只由 PostgreSQL 当前租约保证。"""
    lease = None
    if row["lease_token"] is not None:
        lease = WorkLease(
            token=row["lease_token"],
            worker_id=row["worker_id"],
            expires_at=row["lease_expires_at"],
        )
    return MemoryOutboxRecord(
        event_id=row["event_id"],
        user_id=row["user_id"],
        memory_generation=row["memory_generation"],
        target=_target(row),
        operation=row["operation"],
        status=row["status"],
        attempt_count=row["attempt_count"],
        max_attempts=row["max_attempts"],
        lease=lease,
        next_retry_at=row["next_retry_at"],
        last_error_code=row["last_error_code"],
    )


class OutboxStore:
    """为后台消费者提供持久事件操作，复用 mem0003 短事务及连接池。"""

    def __init__(self, memories: LongTermMemoryStore) -> None:
        """接收已经装配的 PG 存储，直接使用独立 Outbox 配置；此时无 I/O。"""
        self.memories = memories
        self.settings = memories.settings.outbox

    def scan(self) -> tuple[UUID, ...]:
        """分批收尾已到期租约并返回可投递编号。扫描不领取，重复结果由领取去重。"""
        with self.memories.memory_transaction() as connection:
            expired = (
                connection.execute(
                    sa.text("""
                SELECT * FROM research.memory_index_outbox
                WHERE status = 'processing' AND lease_expires_at <= statement_timestamp()
                ORDER BY lease_expires_at, event_id LIMIT :limit FOR UPDATE SKIP LOCKED
            """),
                    {"limit": self.settings.dispatch_batch},
                )
                .mappings()
                .all()
            )
            for row in expired:
                self._expire(connection, row)
            return tuple(
                connection.execute(
                    sa.text("""
                SELECT event_id FROM research.memory_index_outbox
                WHERE status = 'pending'
                    OR (status = 'retry_wait' AND next_retry_at <= statement_timestamp())
                ORDER BY created_at, event_id LIMIT :limit
            """),
                    {"limit": self.settings.dispatch_batch},
                ).scalars()
            )

    def inspect(self, event_id: UUID) -> MemoryOutboxRecord:
        """读取内部事件快照，供测试或受信运维入口核对。"""
        with self.memories.memory_transaction(read_only=True) as connection:
            row = (
                connection.execute(
                    sa.text("""
                SELECT * FROM research.memory_index_outbox WHERE event_id = :id
            """),
                    {"id": event_id},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise MemoryStoreError("NOT_FOUND")
            return _record(row)

    def claim(self, event_id: UUID, worker_id: str) -> MemoryOutboxRecord | None:
        """领取一个已到期事件；锁住同一行，提交后才交付新的令牌和次数。"""
        worker_id = _WORKER_ID.validate_python(worker_id, strict=True)
        with self.memories.memory_transaction() as connection:
            # 到期的 processing 先经过失败和退避流程。重复投递不能跳过等待时间。
            row = (
                connection.execute(
                    sa.text("""
                SELECT * FROM research.memory_index_outbox WHERE event_id = :id AND (
                    status = 'pending'
                    OR (status = 'retry_wait' AND next_retry_at <= statement_timestamp())
                    OR (status = 'processing' AND lease_expires_at <= statement_timestamp())
                ) FOR UPDATE SKIP LOCKED
            """),
                    {"id": event_id},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            if row["status"] == "processing":
                self._expire(connection, row)
                return None
            if not self._applicable(connection, row):
                self._finish(connection, row, "obsolete", code="INDEX_TARGET_OBSOLETE")
                return None

            ensure_outbox_transition(row["status"], "processing")
            claimed = (
                connection.execute(
                    sa.text("""
                UPDATE research.memory_index_outbox
                SET status = 'processing', attempt_count = attempt_count + 1,
                    lease_token = :token, worker_id = :worker, next_retry_at = NULL,
                    lease_expires_at = clock_timestamp() + make_interval(secs => :duration),
                    updated_at = clock_timestamp()
                WHERE event_id = :id RETURNING *
            """),
                    {
                        "id": event_id,
                        "token": uuid4(),
                        "worker": worker_id,
                        "duration": self.settings.lease_seconds,
                    },
                )
                .mappings()
                .one()
            )
            return _record(claimed)

    def prepare(self, event_id: UUID, token: UUID) -> MemoryOutboxRecord:
        """索引 I/O 前再查租约和版本。失效事件落为 obsolete，再由调用方跳过执行。"""
        with self.memories.memory_transaction() as connection:
            row = self._lock_lease(connection, event_id, token)
            if not self._applicable(connection, row):
                return self._finish(
                    connection,
                    row,
                    "obsolete",
                    code="INDEX_TARGET_OBSOLETE",
                    live=True,
                )
            return _record(row)

    def renew(self, event_id: UUID, token: UUID) -> WorkLease:
        """只允许未过期的当前令牌续租；重新领取后旧进程不能复活原租约。"""
        with self.memories.memory_transaction() as connection:
            row = self._lock_lease(connection, event_id, token)
            expires = connection.execute(
                sa.text("""
                UPDATE research.memory_index_outbox
                SET lease_expires_at = clock_timestamp() + make_interval(secs => :duration),
                    updated_at = clock_timestamp()
                WHERE event_id = :id AND lease_expires_at > clock_timestamp()
                RETURNING lease_expires_at
            """),
                {"id": event_id, "duration": self.settings.lease_seconds},
            ).scalar_one_or_none()
            if expires is None:
                raise MemoryStoreError("OUTBOX_LEASE_LOST")
            return WorkLease(
                token=token, worker_id=row["worker_id"], expires_at=expires
            )

    def confirm(self, event_id: UUID, token: UUID) -> MemoryOutboxRecord:
        """确认执行器已成功且事件仍适用。过期令牌拒绝，版本已变化则记为 obsolete。"""
        with self.memories.memory_transaction() as connection:
            row = self._lock_lease(connection, event_id, token)
            if not self._applicable(connection, row):
                return self._finish(
                    connection,
                    row,
                    "obsolete",
                    code="INDEX_TARGET_OBSOLETE",
                    live=True,
                )
            return self._finish(connection, row, "synced", live=True)

    def fail(
        self,
        event_id: UUID,
        token: UUID,
        code: str,
        *,
        retryable: bool,
    ) -> MemoryOutboxRecord:
        """保存安全错误码，临时故障退避，永久错误或耗尽时结束本轮。"""
        code = _ERROR_CODE.validate_python(code, strict=True)
        with self.memories.memory_transaction() as connection:
            row = self._lock_lease(connection, event_id, token)
            if not self._applicable(connection, row):
                return self._finish(
                    connection,
                    row,
                    "obsolete",
                    code="INDEX_TARGET_OBSOLETE",
                    live=True,
                )
            return self._failure(connection, row, code, retryable=retryable, live=True)

    def repair_failed(self, event_id: UUID) -> MemoryOutboxRecord:
        """仅供显式修复。保留累计次数与错误码，活动的事件最多获得一轮新预算。"""
        with self.memories.memory_transaction() as connection:
            row = (
                connection.execute(
                    sa.text("""
                SELECT * FROM research.memory_index_outbox WHERE event_id = :id FOR UPDATE
            """),
                    {"id": event_id},
                )
                .mappings()
                .one_or_none()
            )
            if row is None or row["status"] != "failed_sync":
                raise MemoryStoreError("OUTBOX_NOT_FAILED")
            if not self._applicable(connection, row):
                return self._finish(
                    connection, row, "obsolete", code="INDEX_TARGET_OBSOLETE"
                )
            repaired = self._finish(
                connection,
                row,
                "pending",
                code=row["last_error_code"],
                repair=True,
            )
        # 在 PG 提交后记录修复，只写内部编号和预算，避免包含正文或服务异常。
        log.info(
            "outbox repair event=%s attempts=%d limit=%d",
            event_id,
            repaired.attempt_count,
            repaired.max_attempts,
        )
        return repaired

    def compensate_late_upsert(self, event: MemoryOutboxRecord) -> None:
        """旧 upsert 可能晚于清理落地，只重新登记其精确旧点的有限清理。"""
        if event.operation != "upsert":
            raise ValueError("只补偿迟到的索引写入")
        params = {
            "uid": event.user_id,
            "generation": event.memory_generation,
            "mid": event.target.memory_id,
            "version": event.target.version,
            "point_id": event.target.point_id,
            "operation": "purge",
            "budget": self.settings.max_attempts,
        }
        with self.memories.memory_transaction() as connection:
            candidate = {
                **params,
                "user_id": params["uid"],
                "memory_generation": params["generation"],
                "memory_id": params["mid"],
            }
            if not self._applicable(connection, candidate):
                return
            # 确认外部 upsert 已发出后才补偿；旧清理若还在执行则作废其令牌。
            # 不增加已给出的总预算，失败行继续等待运维修复。
            connection.execute(
                sa.text("""
                INSERT INTO research.memory_index_outbox AS existing
                    (user_id,memory_generation,memory_id,version,point_id,operation,max_attempts,last_error_code)
                VALUES (:uid,:generation,:mid,:version,:point_id,'purge',:budget,'INDEX_LATE_WRITE')
                ON CONFLICT (user_id,memory_generation,memory_id,version,operation)
                DO UPDATE SET status = CASE WHEN existing.attempt_count < existing.max_attempts
                                           THEN 'pending' ELSE 'failed_sync' END,
                    lease_token = NULL, worker_id = NULL, lease_expires_at = NULL,
                    next_retry_at = NULL, last_error_code = 'INDEX_LATE_WRITE',
                    updated_at = clock_timestamp()
                WHERE existing.point_id = EXCLUDED.point_id
                    AND existing.status IN ('processing', 'synced', 'obsolete')
            """),
                params,
            )

    @staticmethod
    def _lock_lease(connection, event_id: UUID, token: UUID):
        """先取得行锁，再用数据库实际时钟比较令牌，锁等待不能延长租约。"""
        row = (
            connection.execute(
                sa.text("""
            SELECT * FROM research.memory_index_outbox
            WHERE event_id = :id AND status = 'processing' AND lease_token = :token FOR UPDATE
        """),
                {"id": event_id, "token": token},
            )
            .mappings()
            .one_or_none()
        )
        if (
            row is None
            or row["lease_expires_at"]
            <= connection.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        ):
            raise MemoryStoreError("OUTBOX_LEASE_LOST")
        return row

    @staticmethod
    def _applicable(connection, row) -> bool:
        """从 PG 判断目标是否适用。物理清理由精确 Point ID 标识，可跨账户删除继续。"""
        target = _target(row)
        if row["point_id"] != target.point_id:
            return False
        scope = (
            connection.execute(
                sa.text("""
            SELECT v.status, v.point_id, m.current_version = v.version AS is_current,
                s.memory_generation = v.memory_generation AS current_generation,
                u.status = 'active' AS account_active
            FROM research.memory_versions v
            JOIN research.memories m ON m.memory_id = v.memory_id
            JOIN research.memory_user_state s ON s.user_id = v.user_id
            JOIN public.app_users u ON u.user_id = v.user_id
            WHERE v.memory_id = :mid AND v.version = :version AND v.user_id = :uid
                AND v.memory_generation = :generation
        """),
                {
                    "mid": target.memory_id,
                    "version": target.version,
                    "uid": row["user_id"],
                    "generation": row["memory_generation"],
                },
            )
            .mappings()
            .one_or_none()
        )
        if scope is None:
            return row["operation"] == "purge"
        if scope["point_id"] != target.point_id:
            return False
        current = (
            scope["is_current"]
            and scope["current_generation"]
            and scope["status"] == "active"
        )
        if row["operation"] == "purge":
            # 禁止清理当前有效内容，即使账户暂时禁用。
            return not current
        if row["operation"] == "tombstone":
            return scope["status"] == "deleted_by_user"
        return current and scope["account_active"]

    def _expire(self, connection, row) -> None:
        """已锁住的过期事件按失败收尾，包括最后一次领取后进程中断的情形。"""
        if not self._applicable(connection, row):
            self._finish(connection, row, "obsolete", code="INDEX_TARGET_OBSOLETE")
            return
        code = (
            "OUTBOX_LEASE_EXHAUSTED"
            if row["attempt_count"] >= row["max_attempts"]
            else "OUTBOX_LEASE_EXPIRED"
        )
        self._failure(connection, row, code, retryable=True)

    def _failure(
        self,
        connection,
        row,
        code: str,
        *,
        retryable: bool,
        live: bool = False,
    ) -> MemoryOutboxRecord:
        """用持久剩余次数选择退避。显式修复开启新窗口，累计领取次数不清零。"""
        remaining = row["max_attempts"] - row["attempt_count"]
        if not retryable or remaining <= 0:
            return self._finish(connection, row, "failed_sync", code=code, live=live)
        delays = self.settings.retry_delays_seconds
        delay = delays[max(0, len(delays) - remaining)]
        return self._finish(
            connection, row, "retry_wait", code=code, delay=delay, live=live
        )

    def _finish(
        self,
        connection,
        row,
        status: OutboxStatus,
        *,
        code: str | None = None,
        delay: int | None = None,
        live: bool = False,
        repair: bool = False,
    ) -> MemoryOutboxRecord:
        """行锁内更新状态、释放租约并设置退避。正常消费者写回仍须在到期前提交。"""
        ensure_outbox_transition(row["status"], status, repair_requested=repair)
        ceiling = (
            row["attempt_count"] + self.settings.max_attempts
            if repair
            else row["max_attempts"]
        )
        updated = (
            connection.execute(
                sa.text("""
            UPDATE research.memory_index_outbox
            SET status = :status, lease_token = NULL, worker_id = NULL, lease_expires_at = NULL,
                next_retry_at = clock_timestamp() + make_interval(secs => CAST(:delay AS integer)),
                last_error_code = :code, max_attempts = :ceiling, updated_at = clock_timestamp()
            WHERE event_id = :id AND (NOT :live OR lease_expires_at > clock_timestamp())
            RETURNING *
        """),
                {
                    "id": row["event_id"],
                    "status": status,
                    "code": code,
                    "delay": delay,
                    "ceiling": ceiling,
                    "live": live,
                },
            )
            .mappings()
            .one_or_none()
        )
        if updated is None:
            raise MemoryStoreError("OUTBOX_LEASE_LOST")
        return _record(updated)
