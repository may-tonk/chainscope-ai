"""会话摘要运行结构：版本化内容、持久任务及删除后仍可执行的 checkpoint 清理。

不修改官方 checkpoint 表；原文保持完整，删除触发器只登记清理，不进行网络调用。
"""

from alembic import context, op

revision = "mem0002"
down_revision = "mem0001"
branch_labels = None
depends_on = None

DDL = (
    """ALTER TABLE research.conversation_summaries
        ADD COLUMN document jsonb,
        ADD COLUMN schema_version integer NOT NULL DEFAULT 1 CHECK(schema_version=1),
        ADD COLUMN prompt_version text,
        ADD COLUMN model_name text,
        ADD COLUMN source_digest text CHECK(source_digest IS NULL OR source_digest ~ '^[0-9a-f]{64}$'),
        ADD COLUMN job_id uuid UNIQUE""",
    """CREATE TABLE research.memory_jobs (
        job_id uuid PRIMARY KEY,
        user_id uuid NOT NULL REFERENCES public.app_users(user_id) ON DELETE CASCADE,
        conversation_id uuid NOT NULL REFERENCES research.conversations(conversation_id) ON DELETE CASCADE,
        kind text NOT NULL CHECK(kind='summarize_session'),
        memory_generation bigint NOT NULL DEFAULT 0 CHECK(memory_generation>=0),
        based_on_version bigint NOT NULL CHECK(based_on_version>=0),
        covered_until_message_id uuid NOT NULL,
        covered_until_sequence bigint NOT NULL CHECK(covered_until_sequence>0),
        source_digest text NOT NULL CHECK(source_digest ~ '^[0-9a-f]{64}$'),
        source_snapshot jsonb NOT NULL,
        status text NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','running','retry_wait','succeeded','failed','cancelled')),
        attempt_count integer NOT NULL DEFAULT 0 CHECK(attempt_count>=0),
        max_attempts integer NOT NULL CHECK(max_attempts>0 AND attempt_count<=max_attempts),
        provider_calls integer NOT NULL DEFAULT 0 CHECK(provider_calls>=0),
        max_provider_calls integer NOT NULL CHECK(max_provider_calls>0 AND provider_calls<=max_provider_calls),
        next_retry_at timestamptz,
        lease_token uuid,
        worker_id text,
        lease_expires_at timestamptz,
        last_error_code text CHECK(last_error_code IS NULL OR last_error_code ~ '^[A-Z][A-Z0-9_]{0,79}$'),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(conversation_id,based_on_version,covered_until_sequence),
        FOREIGN KEY(conversation_id,covered_until_message_id,covered_until_sequence)
            REFERENCES research.conversation_messages(conversation_id,message_id,sequence) ON DELETE CASCADE,
        CHECK((status='running')=(lease_token IS NOT NULL AND worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
        CHECK((status='retry_wait')=(next_retry_at IS NOT NULL)),
        CHECK(status NOT IN ('failed','retry_wait') OR last_error_code IS NOT NULL)
    )""",
    """CREATE UNIQUE INDEX memory_jobs_one_active ON research.memory_jobs(conversation_id)
        WHERE status IN ('pending','running','retry_wait')""",
    """CREATE INDEX memory_jobs_dispatch ON research.memory_jobs(status,next_retry_at,lease_expires_at)""",
    """CREATE TABLE research.checkpoint_cleanup (
        cleanup_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id uuid NOT NULL,
        conversation_id uuid NOT NULL UNIQUE,
        thread_ids jsonb NOT NULL CHECK(jsonb_typeof(thread_ids)='array'),
        status text NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','running','retry_wait','succeeded','failed')),
        attempt_count integer NOT NULL DEFAULT 0 CHECK(attempt_count>=0),
        max_attempts integer NOT NULL DEFAULT 3 CHECK(max_attempts>0 AND attempt_count<=max_attempts),
        next_retry_at timestamptz,
        lease_token uuid,
        worker_id text,
        lease_expires_at timestamptz,
        last_error_code text,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CHECK((status='running')=(lease_token IS NOT NULL AND worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
        CHECK((status='retry_wait')=(next_retry_at IS NOT NULL))
    )""",
    """CREATE INDEX checkpoint_cleanup_dispatch ON research.checkpoint_cleanup(status,next_retry_at,lease_expires_at)""",
    """CREATE FUNCTION research.enqueue_checkpoint_cleanup() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE targets jsonb;
    BEGIN
        -- 与 saver 访问同一把会话锁；已开始的写入结束后才允许删除。
        PERFORM pg_advisory_xact_lock(hashtextextended('chainscope-memory:' || OLD.conversation_id::text,0));
        SELECT COALESCE(jsonb_agg(thread_id),'[]'::jsonb) INTO targets FROM (
            SELECT 'main:' || OLD.user_id::text || ':' || OLD.conversation_id::text || ':' || turn_id::text AS thread_id
              FROM research.conversation_turns WHERE conversation_id=OLD.conversation_id
            UNION ALL
            SELECT 'summary:' || OLD.user_id::text || ':' || OLD.conversation_id::text || ':' || job_id::text
              FROM research.memory_jobs WHERE conversation_id=OLD.conversation_id
        ) AS ids;
        -- 无外键是有意设计：账户/会话删除后，这项隐私清理工作仍须保留。
        INSERT INTO research.checkpoint_cleanup(user_id,conversation_id,thread_ids)
        VALUES(OLD.user_id,OLD.conversation_id,targets)
        ON CONFLICT(conversation_id) DO NOTHING;
        RETURN OLD;
    END $$""",
    """CREATE TRIGGER conversations_checkpoint_cleanup BEFORE DELETE ON research.conversations
        FOR EACH ROW EXECUTE FUNCTION research.enqueue_checkpoint_cleanup()""",
)


def upgrade():
    """在既有迁移事务内增加结构，失败全部回滚，不隐式初始化官方表。"""
    for statement in DDL:
        op.execute(statement)


def downgrade():
    """只允许专用测试 profile 显式回退，避免误删开发摘要与未完成清理。"""
    if context.config.attributes.get("active_profile") != "test":
        raise ValueError("摘要迁移只允许在显式 test profile 回退")
    op.execute(
        "DROP TRIGGER conversations_checkpoint_cleanup ON research.conversations"
    )
    op.execute("DROP FUNCTION research.enqueue_checkpoint_cleanup()")
    op.execute("DROP TABLE research.checkpoint_cleanup")
    op.execute("DROP TABLE research.memory_jobs")
    for column in (
        "document",
        "schema_version",
        "prompt_version",
        "model_name",
        "source_digest",
        "job_id",
    ):
        op.execute(f"ALTER TABLE research.conversation_summaries DROP COLUMN {column}")
