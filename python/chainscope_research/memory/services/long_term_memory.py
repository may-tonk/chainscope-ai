"""可信内部长期记忆入口，供后续网站与自动提取流程复用。

调用方从已验证身份或受信任务取得用户 UUID，模型参数不能构造用户作用域。
通过短事务提交版本、来源、墓碑和索引事件。本层不启动模型、队列或索引。
"""

import json
import unicodedata
from hashlib import sha256
from uuid import UUID, uuid4

from chainscope_research.memory.contracts.common import (
    MemoryUserContext,
    MemoryVersionReference,
)
from chainscope_research.memory.contracts.memories import (
    EvmEntity,
    MemoryContent,
    MemoryMutationResult,
    MemorySourceTurn,
    MemoryStatus,
    MemoryVersionRecord,
)
from chainscope_research.memory.services.state_rules import ensure_memory_transition
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.memories import LongTermMemoryStore

FINGERPRINT_VERSION = 1


def _digest(data: dict) -> bytes:
    """将结构化输入编码为确定的 SHA-256 摘要，不在数据库复制请求载荷。"""
    payload = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256(payload.encode("utf-8")).digest()


def _fingerprint(content: MemoryContent) -> bytes:
    """正文和明确链地址配对决定同一内容，类别、标签及元数据顺序不改变抑制键。"""
    return _digest(
        {
            "text": unicodedata.normalize("NFC", content.text).strip(),
            "chains": sorted(content.metadata.chains),
            "entities": sorted(
                (entity.chain, entity.address) for entity in content.metadata.entities
            ),
        }
    )


def _operation_digest(
    action: str,
    target: MemoryVersionReference | None = None,
    *,
    content: MemoryContent | None = None,
    source: MemorySourceTurn | None = None,
) -> bytes:
    """操作类型、版本、内容或来源变更时摘要随之变化，旧编号不能改作他用。"""
    return _digest(
        {
            "action": action,
            "target": [str(target.memory_id), target.version] if target else None,
            "content": content.model_dump(mode="json") if content else None,
            "source": source.model_dump(mode="json") if source else None,
        }
    )


def _transition(
    status: MemoryStatus, target: MemoryStatus, *, confirmed: bool = False
) -> None:
    """沿用记忆状态规则。旧状态不接受操作时统一返回可处理的版本冲突。"""
    try:
        ensure_memory_transition(status, target, restore_confirmed=confirmed)
    except ValueError:
        raise MemoryStoreError("MEMORY_VERSION_CONFLICT") from None


class LongTermMemoryService:
    """组织长期记忆读写。接入方负责登录或作业资格核验与存储装配。"""

    def __init__(self, store: LongTermMemoryStore) -> None:
        """接收使用 PostgreSQL 运行账号的存储，构造时不访问数据库。"""
        self.store = store

    def context(self, user_id: UUID) -> MemoryUserContext:
        """使用可信用户 UUID 读取真实代次，返回服务端快照，模型不能指定该值。"""
        with self.store.memory_transaction(read_only=True) as connection:
            return MemoryUserContext(
                user_id=user_id,
                memory_generation=self.store.generation(connection, user_id),
            )

    def _check_scope(
        self, connection, context: MemoryUserContext, *, lock: bool = False
    ) -> None:
        """重查用户与代次。在写操作中同时加锁，防止旧代次写入或跨账户恢复。"""
        if (
            self.store.generation(connection, context.user_id, lock=lock)
            != context.memory_generation
        ):
            raise MemoryStoreError("MEMORY_GENERATION_CONFLICT")

    def get_current(
        self, context: MemoryUserContext, memory_id: UUID
    ) -> MemoryVersionRecord:
        """读取自有有效的当前版本。已删除和未授权资源均按不存在处理。"""
        with self.store.memory_transaction(read_only=True) as connection:
            self._check_scope(connection, context)
            return self.store.current(connection, context, memory_id)

    def page(self, context, *, after=None, category=None, limit=20):
        """逐页查看有效条目，从 PG 多取一条确定下一页游标。"""
        if not 1 <= limit <= self.store.settings.history.max_page_size:
            raise MemoryStoreError("INVALID_INPUT")
        with self.store.memory_transaction(read_only=True) as connection:
            self._check_scope(connection, context)
            rows = self.store.page(
                connection, context, after=after, category=category, limit=limit + 1
            )
            return rows[:limit], rows[limit - 1].memory_id if len(
                rows
            ) > limit else None

    def detail(self, context, memory_id):
        """读取当前版和仍可访问的来源；删除与查看竞争时共享一个一致快照。"""
        with self.store.memory_transaction(read_only=True) as connection:
            self._check_scope(connection, context)
            row = self.store.current(connection, context, memory_id)
            return row, self.store.citations(connection, context, row)

    def find_by_entity(
        self,
        context: MemoryUserContext,
        entity: EvmEntity,
        *,
        limit: int = 20,
    ) -> tuple[MemoryVersionRecord, ...]:
        """从 PG 精确读链地址关联及当前版本，用于内部核对和后续检索接线。"""
        if not 1 <= limit <= self.store.settings.history.max_page_size:
            raise MemoryStoreError("INVALID_INPUT")
        with self.store.memory_transaction(read_only=True) as connection:
            self._check_scope(connection, context)
            return self.store.for_entity(connection, context, entity, limit=limit)

    def verify_current(
        self,
        context: MemoryUserContext,
        targets: tuple[MemoryVersionReference, ...],
    ) -> dict[MemoryVersionReference, MemoryVersionRecord]:
        """以同一个 PG 快照重新校验候选、所有权、当前代次与精确版本。"""
        with self.store.memory_transaction(read_only=True) as connection:
            self._check_scope(connection, context)
            return self.store.verify_current(connection, context, targets)

    def _head(
        self,
        connection,
        context: MemoryUserContext,
        target: MemoryVersionReference,
    ) -> MemoryVersionRecord:
        """锁定并读取真实当前版本。旧引用即使仍在历史中也不能用于变更。"""
        current = self.store.current(connection, context, target.memory_id, lock=True)
        if current.version != target.version:
            raise MemoryStoreError("MEMORY_VERSION_CONFLICT")
        return current

    def _replay(
        self,
        connection,
        context: MemoryUserContext,
        operation_id: UUID,
        digest: bytes,
    ) -> MemoryMutationResult | None:
        """检查同一操作是否已提交，重放仅返回原版本引用，不依赖仍存在的来源。"""
        target = self.store.replay(connection, context, operation_id, digest)
        return (
            None
            if target is None
            else MemoryMutationResult(target=target, replayed=True)
        )

    def add(
        self,
        context: MemoryUserContext,
        content: MemoryContent,
        *,
        operation_id: UUID,
        source: MemorySourceTurn | None = None,
    ) -> MemoryMutationResult:
        """保存首版；有来源时为自动记录，无来源时仅供可信主动写入。"""
        return self._save(context, content, operation_id=operation_id, source=source)

    def update(
        self,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        content: MemoryContent,
        *,
        operation_id: UUID,
        source: MemorySourceTurn | None = None,
    ) -> MemoryMutationResult:
        """基于有效的预期版本保存更正，旧版本随同新版本和索引事件原子切换。"""
        return self._save(
            context, content, operation_id=operation_id, source=source, target=target
        )

    def _save(
        self,
        context: MemoryUserContext,
        content: MemoryContent,
        *,
        operation_id: UUID,
        source: MemorySourceTurn | None,
        target: MemoryVersionReference | None = None,
    ) -> MemoryMutationResult:
        """共用 ADD/UPDATE 的查重和写入；锁定次序为账户、代次、来源会话、记忆。"""
        with self.store.memory_transaction() as connection:
            self._check_scope(connection, context, lock=True)
            return self._save_in_transaction(
                connection,
                context,
                content,
                operation_id=operation_id,
                source=source,
                target=target,
            )

    def _save_in_transaction(
        self, connection, context, content, *, operation_id, source, target=None
    ) -> MemoryMutationResult:
        """调用方持有代次锁。复用相同写入边界，允许整批和作业结果一起提交。"""
        digest = _operation_digest(
            "update" if target else "add", target, content=content, source=source
        )
        fingerprint = _fingerprint(content)
        if replay := self._replay(connection, context, operation_id, digest):
            return replay
        positions = (
            self.store.source_positions(connection, context, source) if source else ()
        )
        if target:
            current = self._head(connection, context, target)
            _transition(current.status, "superseded")
        self.store.check_fingerprint(
            connection,
            context,
            fingerprint,
            FINGERPRINT_VERSION,
            exclude_memory=target.memory_id if target else None,
        )
        if target:
            self.store.retire(connection, context, target, status="superseded")
            self.store.enqueue_index(connection, context, target, "purge")
            result = MemoryVersionReference(
                memory_id=target.memory_id, version=target.version + 1
            )
        else:
            result = MemoryVersionReference(memory_id=uuid4(), version=1)
        self.store.insert_version(
            connection,
            context,
            result,
            content,
            positions=positions,
            fingerprint=fingerprint,
            fingerprint_version=FINGERPRINT_VERSION,
            operation_id=operation_id,
            digest=digest,
        )
        self.store.enqueue_index(connection, context, result, "upsert")
        return MemoryMutationResult(target=result)

    def delete(
        self,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        *,
        operation_id: UUID,
    ) -> MemoryMutationResult:
        """根据预期版本执行逻辑删除，同事务登记所有已知内容的抑制和索引墓碑。"""
        digest = _operation_digest("delete", target)
        with self.store.memory_transaction() as connection:
            self._check_scope(connection, context, lock=True)
            if replay := self._replay(connection, context, operation_id, digest):
                return replay
            current = self._head(connection, context, target)
            _transition(current.status, "deleted_by_user")
            self.store.retire(connection, context, target, status="deleted_by_user")
            self.store.tombstone(
                connection, context, target, operation_id=operation_id, digest=digest
            )
            self.store.enqueue_index(connection, context, target, "tombstone")
            return MemoryMutationResult(
                target=MemoryVersionReference(
                    memory_id=target.memory_id, version=target.version
                )
            )

    def restore_confirmed(
        self,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        *,
        operation_id: UUID,
    ) -> MemoryMutationResult:
        """仅供可信调用方确认用户明确恢复该目标后调用，普通更正和模型建议不进入此处。"""
        digest = _operation_digest("restore", target)
        with self.store.memory_transaction() as connection:
            self._check_scope(connection, context, lock=True)
            if replay := self._replay(connection, context, operation_id, digest):
                return replay
            current = self._head(connection, context, target)
            _transition(current.status, "active", confirmed=True)
            fingerprint = _fingerprint(current.content)
            self.store.check_fingerprint(
                connection,
                context,
                fingerprint,
                FINGERPRINT_VERSION,
                exclude_memory=target.memory_id,
                restoring=True,
            )
            restored = MemoryVersionReference(
                memory_id=target.memory_id, version=target.version + 1
            )
            # 恢复是明确的手动操作；原版和墓碑仍保留审计关系，不重新挂接已删除的原文。
            self.store.insert_version(
                connection,
                context,
                restored,
                current.content,
                positions=(),
                fingerprint=fingerprint,
                fingerprint_version=FINGERPRINT_VERSION,
                operation_id=operation_id,
                digest=digest,
            )
            self.store.release_tombstone(
                connection,
                context,
                target,
                fingerprint=fingerprint,
                fingerprint_version=FINGERPRINT_VERSION,
            )
            self.store.enqueue_index(connection, context, restored, "upsert")
            return MemoryMutationResult(target=restored)
