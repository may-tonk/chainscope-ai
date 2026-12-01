"""提取作业与记忆变更序号；在独立 Memory 迁移事务内生效。"""

from alembic import context, op

revision = "mem0004"
down_revision = "mem0003"
branch_labels = None
depends_on = None


def _checkpoint_cleanup(summary_filter: str) -> None:
    """继续清理主图和摘要图的线程；提取图没有持久 checkpoint。"""
    op.execute(f"""CREATE OR REPLACE FUNCTION research.enqueue_checkpoint_cleanup()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE targets jsonb;
    BEGIN
        PERFORM pg_advisory_xact_lock(hashtextextended('chainscope-memory:' || OLD.conversation_id::text,0));
        SELECT COALESCE(jsonb_agg(thread_id),'[]'::jsonb) INTO targets FROM (
            SELECT 'main:' || OLD.user_id::text || ':' || OLD.conversation_id::text || ':' || turn_id::text AS thread_id
              FROM research.conversation_turns WHERE conversation_id=OLD.conversation_id
            UNION ALL
            SELECT 'summary:' || OLD.user_id::text || ':' || OLD.conversation_id::text || ':' || job_id::text
              FROM research.memory_jobs WHERE conversation_id=OLD.conversation_id {summary_filter}
        ) AS ids;
        INSERT INTO research.checkpoint_cleanup(user_id,conversation_id,thread_ids)
        VALUES(OLD.user_id,OLD.conversation_id,targets)
        ON CONFLICT(conversation_id) DO NOTHING;
        RETURN OLD;
    END $$""")


def upgrade() -> None:
    """区分摘要与提取作业的结构，并追踪影响检索快照的记忆变更。"""
    op.execute("""ALTER TABLE research.memory_jobs
        DROP CONSTRAINT memory_jobs_kind_check,
        ALTER COLUMN based_on_version DROP NOT NULL,
        ALTER COLUMN covered_until_message_id DROP NOT NULL,
        ALTER COLUMN covered_until_sequence DROP NOT NULL,
        ADD COLUMN source_turn_id uuid,
        ADD COLUMN extraction_result jsonb,
        ADD CONSTRAINT memory_jobs_kind_check CHECK (
            (kind='summarize_session' AND source_turn_id IS NULL AND extraction_result IS NULL
             AND num_nonnulls(based_on_version,covered_until_message_id,covered_until_sequence)=3)
            OR (kind='extract_memory' AND source_turn_id IS NOT NULL
                AND num_nonnulls(based_on_version,covered_until_message_id,covered_until_sequence)=0
                AND (status='succeeded')=(extraction_result IS NOT NULL)
                AND (extraction_result IS NULL OR jsonb_typeof(extraction_result)='array'))
        ),
        ADD CONSTRAINT memory_jobs_source_turn_fk FOREIGN KEY(conversation_id,source_turn_id)
            REFERENCES research.conversation_turns(conversation_id,turn_id) ON DELETE CASCADE,
        ADD CONSTRAINT memory_jobs_owner_fk FOREIGN KEY(conversation_id,user_id)
            REFERENCES research.conversations(conversation_id,user_id) ON DELETE CASCADE""")
    op.execute("DROP INDEX research.memory_jobs_one_active")
    op.execute("""CREATE UNIQUE INDEX memory_jobs_one_active ON research.memory_jobs(conversation_id)
        WHERE kind='summarize_session' AND status IN ('pending','running','retry_wait')""")
    # 会话、轮次在最前，既服务复合外键，也支持按轮次幂等登记。
    op.execute("""CREATE UNIQUE INDEX memory_jobs_extract_source ON research.memory_jobs
        (conversation_id,source_turn_id,user_id,memory_generation) WHERE kind='extract_memory'""")
    op.execute(
        """CREATE INDEX memory_jobs_owner_fk_idx ON research.memory_jobs(conversation_id,user_id)"""
    )
    _checkpoint_cleanup("AND kind='summarize_session'")

    op.execute("""ALTER TABLE research.memory_user_state ADD COLUMN memory_revision bigint
        NOT NULL DEFAULT 0 CHECK(memory_revision>=0)""")
    op.execute("""CREATE FUNCTION research.bump_memory_revision() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE research.memory_user_state SET memory_revision=memory_revision+1
        WHERE user_id=NEW.user_id AND memory_generation=NEW.memory_generation;
        RETURN NEW;
    END $$""")
    # 建首版、切换当前版本和删除改变召回语义。确认索引事件无需改变业务序号。
    op.execute("""CREATE TRIGGER memory_revision_head AFTER INSERT OR UPDATE OF current_version ON research.memories
        FOR EACH ROW EXECUTE FUNCTION research.bump_memory_revision()""")
    op.execute("""CREATE TRIGGER memory_revision_delete AFTER UPDATE OF status ON research.memory_versions
        FOR EACH ROW WHEN (NEW.status='deleted_by_user' AND OLD.status IS DISTINCT FROM NEW.status)
        EXECUTE FUNCTION research.bump_memory_revision()""")


def downgrade() -> None:
    """只允许专用测试库在没有提取作业时回退，避免丢弃执行结果。"""
    if context.config.attributes.get("active_profile") != "test":
        raise ValueError("提取迁移只允许在显式 test profile 回退")
    op.execute("LOCK TABLE research.memory_jobs IN ACCESS EXCLUSIVE MODE")
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT EXISTS(SELECT 1 FROM research.memory_jobs WHERE kind='extract_memory')"
        )
        .scalar_one()
    ):
        raise ValueError("测试库仍有提取作业，拒绝回退")

    op.execute("DROP TRIGGER memory_revision_delete ON research.memory_versions")
    op.execute("DROP TRIGGER memory_revision_head ON research.memories")
    op.execute("DROP FUNCTION research.bump_memory_revision()")
    op.execute("ALTER TABLE research.memory_user_state DROP COLUMN memory_revision")
    _checkpoint_cleanup("")
    op.execute("DROP INDEX research.memory_jobs_extract_source")
    op.execute("DROP INDEX research.memory_jobs_owner_fk_idx")
    op.execute("DROP INDEX research.memory_jobs_one_active")
    op.execute("""CREATE UNIQUE INDEX memory_jobs_one_active ON research.memory_jobs(conversation_id)
        WHERE status IN ('pending','running','retry_wait')""")
    op.execute("""ALTER TABLE research.memory_jobs
        DROP CONSTRAINT memory_jobs_kind_check,
        DROP CONSTRAINT memory_jobs_source_turn_fk,
        DROP CONSTRAINT memory_jobs_owner_fk,
        DROP COLUMN source_turn_id,
        DROP COLUMN extraction_result,
        ALTER COLUMN based_on_version SET NOT NULL,
        ALTER COLUMN covered_until_message_id SET NOT NULL,
        ALTER COLUMN covered_until_sequence SET NOT NULL,
        ADD CONSTRAINT memory_jobs_kind_check CHECK(kind='summarize_session')""")
