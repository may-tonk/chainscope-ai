"""长期记忆的 PostgreSQL 数据结构及索引待办，不调用索引或模型。

版本及来源按用户隔离。会话删除仅解除来源引用，账户删除同时登记索引清理。
迁移通过既有 Memory 入口显式执行，运行账号不建表。
"""

from alembic import context, op

revision = "mem0003"
down_revision = "mem0002"
branch_labels = None
depends_on = None

# 回退按依赖关系倒序，仅用这份冻结清单处理本次迁移的表。
NEW_TABLES = (
    "memory_index_outbox",
    "memory_suppressions",
    "memory_tombstones",
    "memory_entities",
    "memory_sources",
    "memory_versions",
    "memories",
    "memory_user_state",
)

DDL = (
    # 来源先核对会话的用户归属，再用 mem0001 已有的复合键精确定位消息。
    """ALTER TABLE research.conversations
        ADD CONSTRAINT uq_memory_conversations_owner UNIQUE (conversation_id, user_id)""",
    """CREATE TABLE research.memory_user_state (
        user_id uuid PRIMARY KEY REFERENCES public.app_users(user_id) ON DELETE CASCADE,
        memory_generation bigint NOT NULL DEFAULT 0 CHECK (memory_generation >= 0)
    )""",
    """CREATE TABLE research.memories (
        memory_id uuid PRIMARY KEY,
        user_id uuid NOT NULL REFERENCES research.memory_user_state(user_id) ON DELETE CASCADE,
        memory_generation bigint NOT NULL CHECK (memory_generation >= 0),
        current_version bigint NOT NULL CHECK (current_version > 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (memory_id, user_id, memory_generation),
        CHECK (updated_at >= created_at)
    )""",
    """CREATE INDEX ix_memories_owner ON research.memories
        (user_id, memory_generation, updated_at DESC, memory_id DESC)""",
    """CREATE TABLE research.memory_versions (
        memory_id uuid NOT NULL,
        version bigint NOT NULL CHECK (version > 0),
        user_id uuid NOT NULL,
        memory_generation bigint NOT NULL,
        supersedes_version bigint,
        status text NOT NULL CHECK (status IN ('active', 'superseded', 'deleted_by_user')),
        content text NOT NULL CHECK (char_length(content) <= 2000 AND content ~ '[^[:space:]]'),
        category text NOT NULL CHECK (category IN ('preference', 'focus', 'research_background')),
        origin text NOT NULL CHECK (origin IN ('automatic', 'manual')),
        chains text[] NOT NULL DEFAULT '{}',
        entity_tags text[] NOT NULL DEFAULT '{}',
        content_fingerprint bytea NOT NULL CHECK (octet_length(content_fingerprint) = 32),
        fingerprint_version smallint NOT NULL DEFAULT 1 CHECK (fingerprint_version > 0),
        operation_id uuid NOT NULL,
        operation_digest bytea NOT NULL CHECK (octet_length(operation_digest) = 32),
        point_id uuid NOT NULL UNIQUE,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (memory_id, version),
        UNIQUE (memory_id, version, user_id, memory_generation),
        UNIQUE (user_id, memory_generation, operation_id),
        FOREIGN KEY (memory_id, user_id, memory_generation)
            REFERENCES research.memories(memory_id, user_id, memory_generation) ON DELETE CASCADE,
        FOREIGN KEY (memory_id, supersedes_version)
            REFERENCES research.memory_versions(memory_id, version) DEFERRABLE INITIALLY DEFERRED,
        CHECK (
            (version = 1 AND supersedes_version IS NULL)
            OR (version > 1 AND supersedes_version IS NOT NULL AND supersedes_version = version - 1)
        ),
        CHECK (array_position(chains, NULL) IS NULL AND array_position(entity_tags, NULL) IS NULL)
    )""",
    # 新建时先登记记忆再写首版，指针在同一事务提交时必须能找到该记忆的版本。
    """ALTER TABLE research.memories ADD CONSTRAINT fk_memories_current_version
        FOREIGN KEY (memory_id, current_version)
        REFERENCES research.memory_versions(memory_id, version) DEFERRABLE INITIALLY DEFERRED""",
    """CREATE UNIQUE INDEX ux_memory_versions_one_active ON research.memory_versions (memory_id)
        WHERE status = 'active'""",
    """CREATE INDEX ix_memory_versions_active_fingerprint ON research.memory_versions
        (user_id, memory_generation, fingerprint_version, content_fingerprint) WHERE status = 'active'""",
    """CREATE TABLE research.memory_sources (
        memory_id uuid NOT NULL,
        version bigint NOT NULL,
        user_id uuid NOT NULL,
        memory_generation bigint NOT NULL,
        source_ordinal integer NOT NULL CHECK (source_ordinal > 0),
        source_conversation_id uuid,
        source_message_id uuid,
        source_sequence bigint,
        quote_start integer NOT NULL CHECK (quote_start >= 0),
        quote_end integer NOT NULL CHECK (quote_end > quote_start AND quote_end <= 100000),
        PRIMARY KEY (memory_id, version, source_ordinal),
        FOREIGN KEY (memory_id, version, user_id, memory_generation)
            REFERENCES research.memory_versions(memory_id, version, user_id, memory_generation) ON DELETE CASCADE,
        FOREIGN KEY (source_conversation_id, user_id)
            REFERENCES research.conversations(conversation_id, user_id) DEFERRABLE INITIALLY DEFERRED,
        FOREIGN KEY (source_conversation_id, source_message_id, source_sequence)
            REFERENCES research.conversation_messages(conversation_id, message_id, sequence)
            ON DELETE SET NULL (source_conversation_id, source_message_id, source_sequence),
        CHECK (num_nonnulls(source_conversation_id, source_message_id, source_sequence) IN (0, 3))
    )""",
    # 删除会话时先由原消息外键解除三个定位字段，提交时再检查会话归属外键。
    # 只存引文位置和顺序，不存已删除原文的副本。
    """CREATE INDEX ix_memory_sources_message ON research.memory_sources
        (source_conversation_id, source_message_id, source_sequence)
        WHERE source_conversation_id IS NOT NULL""",
    """CREATE TABLE research.memory_entities (
        memory_id uuid NOT NULL,
        version bigint NOT NULL,
        user_id uuid NOT NULL,
        memory_generation bigint NOT NULL,
        chain text NOT NULL CHECK (chain ~ '^[a-z][a-z0-9_-]{0,63}$'),
        address text NOT NULL CHECK (address ~ '^0x[0-9a-f]{40}$'),
        PRIMARY KEY (memory_id, version, chain, address),
        FOREIGN KEY (memory_id, version, user_id, memory_generation)
            REFERENCES research.memory_versions(memory_id, version, user_id, memory_generation) ON DELETE CASCADE
    )""",
    """CREATE INDEX ix_memory_entities_owner_key ON research.memory_entities
        (user_id, memory_generation, chain, address)""",
    """CREATE TABLE research.memory_tombstones (
        memory_id uuid NOT NULL,
        deleted_version bigint NOT NULL,
        user_id uuid NOT NULL,
        memory_generation bigint NOT NULL,
        operation_id uuid NOT NULL,
        operation_digest bytea NOT NULL CHECK (octet_length(operation_digest) = 32),
        deleted_at timestamptz NOT NULL DEFAULT now(),
        restored_version bigint,
        restored_at timestamptz,
        PRIMARY KEY (memory_id, deleted_version),
        UNIQUE (memory_id, deleted_version, user_id, memory_generation),
        UNIQUE (user_id, memory_generation, operation_id),
        FOREIGN KEY (memory_id, deleted_version, user_id, memory_generation)
            REFERENCES research.memory_versions(memory_id, version, user_id, memory_generation) ON DELETE CASCADE,
        FOREIGN KEY (memory_id, restored_version)
            REFERENCES research.memory_versions(memory_id, version) DEFERRABLE INITIALLY DEFERRED,
        CHECK (
            (restored_version IS NULL AND restored_at IS NULL)
            OR (restored_version IS NOT NULL AND restored_at IS NOT NULL
                AND restored_version = deleted_version + 1 AND restored_at >= deleted_at)
        )
    )""",
    # 一个删除动作可以抑制多版内容。逐指纹记录解除时间，恢复一版不会放行其他已删内容。
    """CREATE TABLE research.memory_suppressions (
        memory_id uuid NOT NULL,
        deleted_version bigint NOT NULL,
        user_id uuid NOT NULL,
        memory_generation bigint NOT NULL,
        fingerprint_version smallint NOT NULL DEFAULT 1 CHECK (fingerprint_version > 0),
        content_fingerprint bytea NOT NULL CHECK (octet_length(content_fingerprint) = 32),
        released_at timestamptz,
        PRIMARY KEY (memory_id, deleted_version, fingerprint_version, content_fingerprint),
        FOREIGN KEY (memory_id, deleted_version, user_id, memory_generation)
            REFERENCES research.memory_tombstones(memory_id, deleted_version, user_id, memory_generation)
            ON DELETE CASCADE
    )""",
    """CREATE INDEX ix_memory_suppressions_active ON research.memory_suppressions
        (user_id, memory_generation, fingerprint_version, content_fingerprint)
        WHERE released_at IS NULL""",
    # 事件不引用业务表，账户或旧版本删除后仍保留完成索引清理所需的最小定位字段。
    """CREATE TABLE research.memory_index_outbox (
        event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id uuid NOT NULL,
        memory_generation bigint NOT NULL CHECK (memory_generation >= 0),
        memory_id uuid NOT NULL,
        version bigint NOT NULL CHECK (version > 0),
        point_id uuid NOT NULL,
        operation text NOT NULL CHECK (operation IN ('upsert', 'tombstone', 'purge')),
        status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'processing', 'retry_wait', 'synced', 'failed_sync', 'obsolete')),
        attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
        max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0 AND attempt_count <= max_attempts),
        lease_token uuid,
        worker_id text CHECK (worker_id IS NULL OR (char_length(worker_id) <= 2000 AND worker_id ~ '[^[:space:]]')),
        lease_expires_at timestamptz,
        next_retry_at timestamptz,
        last_error_code varchar(64) CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (user_id, memory_generation, memory_id, version, operation),
        CHECK ((status = 'processing' AND num_nonnulls(lease_token, worker_id, lease_expires_at) = 3)
            OR (status <> 'processing' AND num_nonnulls(lease_token, worker_id, lease_expires_at) = 0)),
        CHECK ((status = 'retry_wait') = (next_retry_at IS NOT NULL)),
        CHECK (status NOT IN ('processing', 'retry_wait', 'synced') OR attempt_count > 0),
        CHECK (status NOT IN ('pending', 'retry_wait') OR attempt_count < max_attempts),
        CHECK (status NOT IN ('retry_wait', 'failed_sync') OR last_error_code IS NOT NULL),
        CHECK (updated_at >= created_at)
    )""",
    """CREATE INDEX ix_memory_index_outbox_due ON research.memory_index_outbox
        (status, next_retry_at, created_at, event_id) WHERE status IN ('pending', 'retry_wait')""",
    """CREATE INDEX ix_memory_index_outbox_expired ON research.memory_index_outbox
        (lease_expires_at, event_id) WHERE status = 'processing'""",
    """CREATE FUNCTION research.enqueue_memory_index_purge() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        -- 级联删除尚未移除版本。仅复制目标 Point ID 等定位信息，禁止在触发器内访问索引。
        DELETE FROM research.memory_index_outbox
        WHERE user_id = OLD.user_id AND memory_generation = OLD.memory_generation
            AND memory_id = OLD.memory_id AND operation IN ('upsert', 'tombstone');

        INSERT INTO research.memory_index_outbox
            (user_id, memory_generation, memory_id, version, point_id, operation)
        SELECT user_id, memory_generation, memory_id, version, point_id, 'purge'
        FROM research.memory_versions
        WHERE memory_id = OLD.memory_id
        ON CONFLICT (user_id, memory_generation, memory_id, version, operation) DO NOTHING;
        RETURN OLD;
    END $$""",
    """CREATE TRIGGER memories_index_purge BEFORE DELETE ON research.memories
        FOR EACH ROW EXECUTE FUNCTION research.enqueue_memory_index_purge()""",
)


def upgrade() -> None:
    """在现有迁移事务内新增结构和触发器。任何 DDL 失败时同次升级整体回滚。"""
    for statement in DDL:
        op.execute(statement)


def downgrade() -> None:
    """只在空的专用测试结构中回退。锁定后检查，避免误删并发写入或未完成索引清理。"""
    if context.config.attributes.get("active_profile") != "test":
        raise ValueError("长期记忆迁移只允许在显式 test profile 回退")

    tables = tuple(f"research.{name}" for name in NEW_TABLES)
    op.execute(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE")
    has_rows = " OR ".join(f"EXISTS (SELECT 1 FROM {table})" for table in tables)
    if op.get_bind().exec_driver_sql(f"SELECT {has_rows}").scalar_one():
        raise ValueError("长期记忆测试表含数据，拒绝回退")

    op.execute("DROP TRIGGER memories_index_purge ON research.memories")
    op.execute("DROP FUNCTION research.enqueue_memory_index_purge()")
    op.execute(
        "ALTER TABLE research.memories DROP CONSTRAINT fk_memories_current_version"
    )
    for table in tables:
        op.execute(f"DROP TABLE {table}")
    op.execute(
        "ALTER TABLE research.conversations DROP CONSTRAINT uq_memory_conversations_owner"
    )
