"""长期记忆的 PostgreSQL 事务及查询。

复用会话的数据库连接、安全错误边界和删除栅栏。业务服务负责发起、排序和提交操作。
本文件登记 Outbox 事件，领取和索引执行由后续消费者负责。
"""

from contextlib import contextmanager
from uuid import UUID

import sqlalchemy as sa

from chainscope_research.memory.contracts.common import (
    MemoryUserContext,
    MemoryVersionReference,
)
from chainscope_research.memory.contracts.conversations import MessageRecord
from chainscope_research.memory.contracts.memories import (
    EvmEntity,
    MemoryContent,
    MemoryMetadata,
    MemorySourceTurn,
    MemoryVersionRecord,
)
from chainscope_research.memory.services.decision_rules import validate_source_quotes
from chainscope_research.memory.storage.conversations import (
    ConversationStore,
    MemoryStoreError,
    _record,
)
from chainscope_research.memory.storage.tables import messages

# 版本和投影在一条查询中读取，在删除来源时也能区分从未引用和引用已失效。
_VERSION_QUERY = """
    SELECT v.*,
        ARRAY(SELECT s.source_message_id FROM research.memory_sources s
            WHERE s.memory_id = v.memory_id AND s.version = v.version
                AND s.source_message_id IS NOT NULL
            GROUP BY s.source_message_id ORDER BY min(s.source_ordinal)) AS source_message_ids,
        EXISTS (SELECT 1 FROM research.memory_sources s
            WHERE s.memory_id = v.memory_id AND s.version = v.version
                AND s.source_message_id IS NULL) AS source_detached,
        COALESCE((SELECT jsonb_agg(jsonb_build_object('chain', e.chain, 'address', e.address)
                                   ORDER BY e.chain, e.address)
            FROM research.memory_entities e WHERE e.memory_id = v.memory_id AND e.version = v.version),
            '[]'::jsonb) AS entities
    FROM research.memories m
    JOIN research.memory_versions v ON v.memory_id = m.memory_id AND v.version = m.current_version
    WHERE m.user_id = :uid AND m.memory_generation = :generation
"""


def _scope(context: MemoryUserContext) -> dict:
    """从服务端作用域取参数，保持所有长记忆读写使用同一归属和代次。"""
    return {"uid": context.user_id, "generation": context.memory_generation}


def _version(row) -> MemoryVersionRecord:
    """把 PG 当前版和来源投影组装为已校验快照，排除操作摘要和内部字段。"""
    content = MemoryContent(
        text=row["content"],
        category=row["category"],
        metadata=MemoryMetadata(
            chains=tuple(row["chains"]),
            entity_tags=tuple(row["entity_tags"]),
            entities=tuple(EvmEntity.model_validate(item) for item in row["entities"]),
        ),
    )
    return MemoryVersionRecord(
        memory_id=row["memory_id"],
        version=row["version"],
        user_id=row["user_id"],
        memory_generation=row["memory_generation"],
        status=row["status"],
        content=content,
        source_message_ids=tuple(row["source_message_ids"]),
        source_detached=row["source_detached"],
        origin=row["origin"],
        supersedes_version=row["supersedes_version"],
        created_at=row["created_at"],
    )


class LongTermMemoryStore(ConversationStore):
    """使用既有 PostgreSQL 运行连接池；事务外不持有业务锁。"""

    @contextmanager
    def memory_transaction(self, *, read_only: bool = False):
        """开启一个读写事务。只读调用使用一致快照；版本不符合时给出安全错误码。"""
        with self._transaction() as connection:
            if read_only:
                connection.exec_driver_sql(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
            revision = connection.exec_driver_sql(
                "SELECT version_num FROM research.memory_alembic_version"
            ).scalar_one_or_none()
            if revision not in {"mem0003", "mem0004"}:
                raise MemoryStoreError("MEMORY_SCHEMA_UNAVAILABLE")
            yield connection

    def generation(self, connection, user_id: UUID, *, lock: bool = False) -> int:
        """检查用户可用性，读取当前记忆代次；写入时锁定账户与代次行。"""
        account = "SELECT status FROM public.app_users WHERE user_id = :uid"
        if lock:
            # 先锁账户避免与账户删除的级联顺序倒置；FOR SHARE 允许同用户的普通读取。
            account += " FOR SHARE"
        values = {"uid": user_id}
        if (
            connection.execute(sa.text(account), values).scalar_one_or_none()
            != "active"
        ):
            raise MemoryStoreError("NOT_FOUND")
        query = "SELECT memory_generation FROM research.memory_user_state WHERE user_id = :uid"
        if lock:
            # 新用户按需创建代次行。同一用户即使尚无记忆也有一把行锁串行化查重和墓碑操作。
            connection.execute(
                sa.text("""
                INSERT INTO research.memory_user_state (user_id) VALUES (:uid)
                ON CONFLICT (user_id) DO NOTHING
            """),
                values,
            )
            query += " FOR UPDATE"
        value = connection.execute(sa.text(query), values).scalar_one_or_none()
        return 0 if value is None else value

    def memory_revision(self, connection, context: MemoryUserContext) -> int:
        """返回内容集的变更序号；尚无记忆的用户以零为基准。"""
        return (
            connection.scalar(
                sa.text("""
            SELECT memory_revision FROM research.memory_user_state
            WHERE user_id=:uid AND memory_generation=:generation
        """),
                _scope(context),
            )
            or 0
        )

    def require_current_index(self, connection, context: MemoryUserContext) -> None:
        """判定当前有效版本是否已索引，避免把 Outbox 积压误解成没有旧记忆。"""
        blocked = connection.execute(
            sa.text("""
            SELECT o.status FROM research.memories m
            JOIN research.memory_versions v ON v.memory_id=m.memory_id AND v.version=m.current_version
            LEFT JOIN research.memory_index_outbox o ON o.user_id=v.user_id
                AND o.memory_generation=v.memory_generation AND o.memory_id=v.memory_id
                AND o.version=v.version AND o.operation='upsert'
            WHERE m.user_id=:uid AND m.memory_generation=:generation AND v.status='active'
                AND o.status IS DISTINCT FROM 'synced'
            ORDER BY CASE WHEN o.status IS NULL OR o.status IN ('failed_sync','obsolete') THEN 0 ELSE 1 END
            LIMIT 1
        """),
            _scope(context),
        ).one_or_none()
        if blocked is not None:
            raise MemoryStoreError(
                "EXTRACTION_INDEX_PENDING"
                if blocked[0] in {"pending", "processing", "retry_wait"}
                else "EXTRACTION_INDEX_UNAVAILABLE"
            )

    def version_source_time(self, connection, record: MemoryVersionRecord):
        """以 PG 来源时间防止旧轮次覆盖新偏好；手工记录或来源已删时用提交时间。"""
        return (
            connection.scalar(
                sa.text("""
            SELECT max(m.created_at) FROM research.memory_sources s
            JOIN research.conversation_messages m ON m.message_id=s.source_message_id
            WHERE s.memory_id=:mid AND s.version=:version
        """),
                {"mid": record.memory_id, "version": record.version},
            )
            or record.created_at
        )

    def current(
        self,
        connection,
        context: MemoryUserContext,
        memory_id: UUID,
        *,
        lock: bool = False,
    ) -> MemoryVersionRecord:
        """读当前版。普通读仅返回有效版；写入锁定目标头，允许检查墓碑版本。"""
        suffix = " FOR UPDATE OF m" if lock else " AND v.status = 'active'"
        row = (
            connection.execute(
                sa.text(_VERSION_QUERY + " AND m.memory_id = :mid" + suffix),
                {**_scope(context), "mid": memory_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise MemoryStoreError("NOT_FOUND")
        return _version(row)

    def page(self, connection, context, *, after, category, limit):
        """按不变的 UUID 翻页；更正不会改变排序，查询仅返回当前用户有效版。"""
        query = _VERSION_QUERY + " AND v.status='active'"
        values = {**_scope(context), "limit": limit}
        if after is not None:
            query += " AND m.memory_id > :after"
            values["after"] = after
        if category is not None:
            query += " AND v.category = :category"
            values["category"] = category
        rows = connection.execute(
            sa.text(query + " ORDER BY m.memory_id LIMIT :limit"), values
        )
        return tuple(_version(row) for row in rows.mappings())

    def citations(self, connection, context, record):
        """在同一快照重查原会话归属，只投影原用户消息仍然存在的引文。"""
        return (
            connection.execute(
                sa.text("""
            SELECT c.conversation_id, substring(msg.content FROM s.quote_start + 1
                   FOR s.quote_end - s.quote_start) AS quote
            FROM research.memory_sources s
            JOIN research.conversation_messages msg ON msg.message_id=s.source_message_id
            JOIN research.conversations c ON c.conversation_id=msg.conversation_id
               AND c.conversation_id=s.source_conversation_id
            WHERE c.user_id=:uid AND s.user_id=:uid AND s.memory_generation=:generation
              AND msg.role='user' AND s.memory_id=:mid AND s.version=:version
            ORDER BY s.source_ordinal
        """),
                {**_scope(context), "mid": record.memory_id, "version": record.version},
            )
            .mappings()
            .all()
        )

    def for_entity(
        self, connection, context: MemoryUserContext, entity: EvmEntity, *, limit: int
    ) -> tuple[MemoryVersionRecord, ...]:
        """按同一用户、代次及链地址配对取有效当前版，返回有界结果。"""
        rows = connection.execute(
            sa.text(
                _VERSION_QUERY
                + """
                AND v.status = 'active' AND EXISTS (
                    SELECT 1 FROM research.memory_entities e
                    WHERE e.user_id = :uid AND e.memory_generation = :generation
                        AND e.chain = :chain AND e.address = :address
                        AND e.memory_id = v.memory_id AND e.version = v.version
                )
                ORDER BY m.updated_at DESC, m.memory_id DESC LIMIT :limit
            """
            ),
            {
                **_scope(context),
                "chain": entity.chain,
                "address": entity.address,
                "limit": limit,
            },
        ).mappings()
        return tuple(_version(row) for row in rows)

    def verify_current(
        self,
        connection,
        context: MemoryUserContext,
        targets: tuple[MemoryVersionReference, ...],
    ) -> dict[MemoryVersionReference, MemoryVersionRecord]:
        """单次查回有效当前版，拒绝同一记忆的旧候选，不把旧命中替换成新版本。"""
        expected = {(ref.memory_id, ref.version): ref for ref in targets}
        if not expected:
            return {}
        rows = connection.execute(
            sa.text(
                _VERSION_QUERY
                + """
                AND v.status = 'active' AND m.memory_id = ANY(CAST(:ids AS uuid[]))
            """
            ),
            {
                **_scope(context),
                "ids": list(dict.fromkeys(ref.memory_id for ref in targets)),
            },
        ).mappings()
        found = {}
        for row in rows:
            ref = expected.get((row["memory_id"], row["version"]))
            if ref is not None:
                found[ref] = _version(row)
        return found

    def replay(
        self, connection, context: MemoryUserContext, operation_id: UUID, digest: bytes
    ) -> MemoryVersionReference | None:
        """在版本与墓碑间共用操作编号域。旧请求只回放原编号，不能再次变更新版。"""
        row = (
            connection.execute(
                sa.text("""
            SELECT memory_id, version, operation_digest FROM research.memory_versions
            WHERE user_id = :uid AND memory_generation = :generation AND operation_id = :operation
            UNION ALL
            SELECT memory_id, deleted_version AS version, operation_digest FROM research.memory_tombstones
            WHERE user_id = :uid AND memory_generation = :generation AND operation_id = :operation
        """),
                {**_scope(context), "operation": operation_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        if row["operation_digest"] != digest:
            raise MemoryStoreError("MEMORY_OPERATION_CONFLICT")
        return MemoryVersionReference(
            memory_id=row["memory_id"], version=row["version"]
        )

    def source_positions(
        self,
        connection,
        context: MemoryUserContext,
        source: MemorySourceTurn,
    ) -> tuple[dict, ...]:
        """锁定归属会话并读取真实消息；返回引文字符范围，写表时不复制原文。"""
        try:
            # 会话删除使用同一栅栏，来源在同一写入事务内保持有效。
            self._conversation(connection, context, source.conversation_id, lock=True)
            turn = self._turn(connection, source.conversation_id, source.turn_id)
        except MemoryStoreError as error:
            if error.code != "NOT_FOUND":
                raise
            raise MemoryStoreError("MEMORY_SOURCE_INVALID") from None
        if turn["status"] != "completed":
            raise MemoryStoreError("MEMORY_SOURCE_INVALID")

        latest = connection.execute(
            sa.select(messages.c.message_id, messages.c.sequence).where(
                messages.c.conversation_id == source.conversation_id,
                messages.c.turn_id == source.turn_id,
                messages.c.role == "user",
            )
        ).one_or_none()
        if latest is None:
            raise MemoryStoreError("MEMORY_SOURCE_INVALID")
        rows = connection.execute(
            sa.select(messages).where(
                messages.c.conversation_id == source.conversation_id,
                messages.c.message_id.in_(
                    {item.message_id for item in source.evidence}
                ),
                messages.c.sequence <= latest.sequence,
                messages.c.role == "user",
            )
        ).mappings()
        records = tuple(_record(MessageRecord, row) for row in rows)
        try:
            validate_source_quotes(
                source.evidence, records, latest_user_message_id=latest.message_id
            )
        except ValueError:
            raise MemoryStoreError("MEMORY_SOURCE_INVALID") from None

        by_id = {message.message_id: message for message in records}
        positions = []
        for ordinal, item in enumerate(dict.fromkeys(source.evidence), 1):
            message = by_id[item.message_id]
            start = message.content.index(item.quote)
            positions.append(
                {
                    "ordinal": ordinal,
                    "cid": message.conversation_id,
                    "message": message.message_id,
                    "sequence": message.sequence,
                    "start": start,
                    "end": start + len(item.quote),
                }
            )
        return tuple(positions)

    def check_fingerprint(
        self,
        connection,
        context: MemoryUserContext,
        fingerprint: bytes,
        fingerprint_version: int,
        *,
        exclude_memory: UUID | None = None,
        restoring: bool = False,
    ) -> None:
        """在代次行锁下检查活跃重复和删除抑制。显式恢复只跳过目标自身的抑制。"""
        values = {
            **_scope(context),
            "fingerprint": fingerprint,
            "algorithm": fingerprint_version,
            "excluded": exclude_memory,
            "restoring": restoring,
        }
        suppressed, duplicate = connection.execute(
            sa.text("""
            SELECT EXISTS (
                SELECT 1 FROM research.memory_suppressions
                WHERE user_id = :uid AND memory_generation = :generation
                    AND fingerprint_version = :algorithm AND content_fingerprint = :fingerprint
                    AND released_at IS NULL
                    AND (NOT :restoring OR memory_id IS DISTINCT FROM CAST(:excluded AS uuid))
            ), EXISTS (
                SELECT 1 FROM research.memory_versions v
                JOIN research.memories m ON m.memory_id = v.memory_id AND m.current_version = v.version
                WHERE v.user_id = :uid AND v.memory_generation = :generation
                    AND v.fingerprint_version = :algorithm AND v.content_fingerprint = :fingerprint
                    AND v.status = 'active' AND v.memory_id IS DISTINCT FROM CAST(:excluded AS uuid)
            )
        """),
            values,
        ).one()
        if suppressed:
            raise MemoryStoreError("MEMORY_SUPPRESSED")
        if duplicate:
            raise MemoryStoreError("MEMORY_DUPLICATE")

    def insert_version(
        self,
        connection,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        content: MemoryContent,
        *,
        positions: tuple[dict, ...],
        fingerprint: bytes,
        fingerprint_version: int,
        operation_id: UUID,
        digest: bytes,
    ) -> None:
        """写新版本、来源和实体，首版建头；已有记忆通过比较旧指针推进。"""
        params = {
            **_scope(context),
            "mid": target.memory_id,
            "version": target.version,
            "previous": target.version - 1 or None,
            "point": target.point_id,
            "content": content.text,
            "category": content.category,
            "origin": "automatic" if positions else "manual",
            "chains": list(content.metadata.chains),
            "tags": list(content.metadata.entity_tags),
            "fingerprint": fingerprint,
            "algorithm": fingerprint_version,
            "operation": operation_id,
            "digest": digest,
        }
        if target.version == 1:
            connection.execute(
                sa.text("""
                INSERT INTO research.memories (memory_id,user_id,memory_generation,current_version)
                VALUES (:mid,:uid,:generation,:version)
            """),
                params,
            )

        connection.execute(
            sa.text("""
            INSERT INTO research.memory_versions
                (memory_id,version,user_id,memory_generation,supersedes_version,status,content,
                 category,origin,chains,entity_tags,content_fingerprint,fingerprint_version,
                 operation_id,operation_digest,point_id)
            VALUES (:mid,:version,:uid,:generation,:previous,'active',:content,:category,:origin,
                    :chains,:tags,:fingerprint,:algorithm,:operation,:digest,:point)
        """),
            params,
        )
        if positions:
            connection.execute(
                sa.text("""
                INSERT INTO research.memory_sources
                    (memory_id,version,user_id,memory_generation,source_ordinal,
                     source_conversation_id,source_message_id,source_sequence,quote_start,quote_end)
                VALUES (:mid,:version,:uid,:generation,:ordinal,:cid,:message,:sequence,:start,:end)
            """),
                [{**params, **position} for position in positions],
            )
        if content.metadata.entities:
            connection.execute(
                sa.text("""
                INSERT INTO research.memory_entities (memory_id,version,user_id,memory_generation,chain,address)
                VALUES (:mid,:version,:uid,:generation,:chain,:address)
            """),
                [
                    {**params, "chain": entity.chain, "address": entity.address}
                    for entity in content.metadata.entities
                ],
            )
        if target.version > 1:
            changed = connection.execute(
                sa.text("""
                UPDATE research.memories SET current_version = :version, updated_at = clock_timestamp()
                WHERE memory_id = :mid AND user_id = :uid AND memory_generation = :generation
                    AND current_version = :previous
            """),
                params,
            )
            if changed.rowcount != 1:
                raise MemoryStoreError("MEMORY_VERSION_CONFLICT")

    def retire(
        self,
        connection,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        *,
        status: str,
    ) -> None:
        """只允许当前作用域内的有效版本退出使用，正文和版本链继续保留。"""
        result = connection.execute(
            sa.text("""
            UPDATE research.memory_versions SET status = :status
            WHERE memory_id = :mid AND version = :version AND user_id = :uid
                AND memory_generation = :generation AND status = 'active'
        """),
            {
                **_scope(context),
                "mid": target.memory_id,
                "version": target.version,
                "status": status,
            },
        )
        if result.rowcount != 1:
            raise MemoryStoreError("MEMORY_VERSION_CONFLICT")

    def tombstone(
        self,
        connection,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        *,
        operation_id: UUID,
        digest: bytes,
    ) -> None:
        """记录当前版本的用户删除，并按全部已保存版本登记不同内容的指纹。"""
        params = {
            **_scope(context),
            "mid": target.memory_id,
            "version": target.version,
            "operation": operation_id,
            "digest": digest,
        }
        connection.execute(
            sa.text("""
            INSERT INTO research.memory_tombstones
                (memory_id,deleted_version,user_id,memory_generation,operation_id,operation_digest)
            VALUES (:mid,:version,:uid,:generation,:operation,:digest)
        """),
            params,
        )
        connection.execute(
            sa.text("""
            INSERT INTO research.memory_suppressions
                (memory_id,deleted_version,user_id,memory_generation,fingerprint_version,content_fingerprint)
            SELECT DISTINCT memory_id,:version,user_id,memory_generation,fingerprint_version,content_fingerprint
            FROM research.memory_versions
            WHERE memory_id = :mid AND user_id = :uid AND memory_generation = :generation
        """),
            params,
        )

    def release_tombstone(
        self,
        connection,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        *,
        fingerprint: bytes,
        fingerprint_version: int,
    ) -> None:
        """标记旧墓碑恢复，仅解除该记忆与本次恢复正文相同的指纹。"""
        params = {
            **_scope(context),
            "mid": target.memory_id,
            "version": target.version,
            "restored": target.version + 1,
            "fingerprint": fingerprint,
            "algorithm": fingerprint_version,
        }
        restored_at = connection.execute(
            sa.text("""
            UPDATE research.memory_tombstones SET restored_version = :restored, restored_at = clock_timestamp()
            WHERE memory_id = :mid AND deleted_version = :version AND user_id = :uid
                AND memory_generation = :generation AND restored_version IS NULL
            RETURNING restored_at
        """),
            params,
        ).scalar_one_or_none()
        if restored_at is None:
            raise MemoryStoreError("MEMORY_VERSION_CONFLICT")

        connection.execute(
            sa.text("""
            UPDATE research.memory_suppressions SET released_at = :released
            WHERE memory_id = :mid AND user_id = :uid AND memory_generation = :generation
                AND fingerprint_version = :algorithm AND content_fingerprint = :fingerprint
                AND released_at IS NULL
        """),
            {**params, "released": restored_at},
        )

    def enqueue_index(
        self,
        connection,
        context: MemoryUserContext,
        target: MemoryVersionReference,
        operation: str,
    ) -> None:
        """在调用方事务中登记精确版本索引事件。重复登记同一事件不会另建索引点。"""
        connection.execute(
            sa.text("""
            INSERT INTO research.memory_index_outbox
                (user_id,memory_generation,memory_id,version,point_id,operation,max_attempts)
            VALUES (:uid,:generation,:mid,:version,:point,:operation,:attempts)
            ON CONFLICT (user_id,memory_generation,memory_id,version,operation) DO NOTHING
        """),
            {
                **_scope(context),
                "mid": target.memory_id,
                "version": target.version,
                "point": target.point_id,
                "operation": operation,
                "attempts": self.settings.outbox.max_attempts,
            },
        )
