"""持久任务及清理任务的租约存储；Redis 重复投递不改变 PG 执行资格。"""

from uuid import uuid4

import sqlalchemy as sa

from chainscope_research.memory.storage.conversations import (
    ConversationStore,
    MemoryStoreError,
)


class JobStore(ConversationStore):
    """共享会话存储的短事务和安全错误边界，不在类中启动后台线程。"""

    @staticmethod
    def _table(kind):
        """表名只由内部枚举选取，不能接受模型或请求传入的任意标识符。"""
        if kind not in {"summary", "extract", "cleanup"}:
            raise ValueError("未知 Memory 作业种类")
        return (
            ("research.memory_jobs", "job_id")
            if kind in {"summary", "extract"}
            else ("research.checkpoint_cleanup", "cleanup_id")
        )

    @staticmethod
    def _kind_filter(kind):
        """业务作业共享物理表但必须逐类查询；白名单产生固定 SQL 片段。"""
        return {
            "summary": " AND kind='summarize_session'",
            "extract": " AND kind='extract_memory'",
            "cleanup": "",
        }[kind]

    def due(self, kind):
        """读取可投递编号；领取时再比较状态，允许队列至少一次投递。"""
        table, key = self._table(kind)
        kind_filter = self._kind_filter(kind)
        with self._transaction() as connection:
            # 最后一次领取后进程死亡也必须收尾，不能永久停在 running。
            connection.execute(
                sa.text(f"""UPDATE {table}
                SET status='failed',lease_token=NULL,worker_id=NULL,lease_expires_at=NULL,
                    last_error_code='LEASE_EXHAUSTED',updated_at=clock_timestamp()
                WHERE status='running' AND lease_expires_at<clock_timestamp() AND attempt_count>=max_attempts{kind_filter}""")
            )
            return list(
                connection.execute(
                    sa.text(f"""SELECT {key} FROM {table}
                WHERE (status='pending'
                    OR (status='retry_wait' AND next_retry_at<=clock_timestamp())
                    OR (status='running' AND lease_expires_at<clock_timestamp()))
                    AND attempt_count<max_attempts{kind_filter}
                ORDER BY created_at LIMIT :limit"""),
                    {"limit": self.settings.jobs.dispatch_batch},
                ).scalars()
            )

    def claim(self, kind, identifier, worker_id):
        """原子领取一个编号；重复投递、终态和未到期租约返回 None。"""
        table, key = self._table(kind)
        kind_filter = self._kind_filter(kind)
        with self._transaction() as connection:
            row = (
                connection.execute(
                    sa.text(f"""UPDATE {table}
                SET status='running',attempt_count=attempt_count+1,next_retry_at=NULL,
                    lease_token=:token,worker_id=:worker,
                    lease_expires_at=clock_timestamp()+make_interval(secs=>:lease),updated_at=clock_timestamp()
                WHERE {key}=:id AND attempt_count<max_attempts AND
                    (status='pending' OR (status='retry_wait' AND next_retry_at<=clock_timestamp())
                     OR (status='running' AND lease_expires_at<clock_timestamp())){kind_filter}
                RETURNING *"""),
                    {
                        "id": identifier,
                        "token": uuid4(),
                        "worker": worker_id,
                        "lease": self.settings.jobs.lease_seconds,
                    },
                )
                .mappings()
                .one_or_none()
            )
            return dict(row) if row is not None else None

    def _lease(self, connection, kind, identifier, token):
        """以行锁确认当前租约；过期 Worker 的续租、预算分配和结果写入均拒绝。"""
        table, key = self._table(kind)
        kind_filter = self._kind_filter(kind)
        row = (
            connection.execute(
                sa.text(f"""SELECT * FROM {table}
            WHERE {key}=:id AND status='running' AND lease_token=:token
                AND lease_expires_at>clock_timestamp(){kind_filter} FOR UPDATE"""),
                {"id": identifier, "token": token},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise MemoryStoreError("JOB_LEASE_LOST")
        return dict(row)

    def heartbeat(self, kind, identifier, token):
        """只续当前有效租约，不复活已过期或已经完成的执行。"""
        table, key = self._table(kind)
        with self._transaction() as connection:
            self._lease(connection, kind, identifier, token)
            connection.execute(
                sa.text(f"""UPDATE {table} SET lease_expires_at=clock_timestamp()+make_interval(secs=>:lease),
                updated_at=clock_timestamp() WHERE {key}=:id"""),
                {"id": identifier, "lease": self.settings.jobs.lease_seconds},
            )

    def reserve_provider_call(self, identifier, token, *, kind="summary"):
        """在请求供应商前持久增加计数，进程死亡也不重置跨尝试预算。"""
        with self._transaction() as connection:
            if kind not in {"summary", "extract"}:
                raise ValueError("该作业没有模型预算")
            row = self._lease(connection, kind, identifier, token)
            if row["provider_calls"] >= row["max_provider_calls"]:
                raise MemoryStoreError(
                    "SUMMARY_BUDGET_EXHAUSTED"
                    if kind == "summary"
                    else "EXTRACTION_BUDGET_EXHAUSTED"
                )
            connection.execute(
                sa.text(
                    "UPDATE research.memory_jobs SET provider_calls=provider_calls+1 WHERE job_id=:id"
                ),
                {"id": identifier},
            )

    def finish_cleanup(self, identifier, token):
        """官方 saver 已确认删除全部目标后才将清理作业标为成功。"""
        with self._transaction() as connection:
            self._lease(connection, "cleanup", identifier, token)
            connection.execute(
                sa.text("""UPDATE research.checkpoint_cleanup SET status='succeeded',lease_token=NULL,
                worker_id=NULL,lease_expires_at=NULL,last_error_code=NULL,updated_at=clock_timestamp()
                WHERE cleanup_id=:id"""),
                {"id": identifier},
            )

    def inspect_job(self, kind, identifier):
        """供本机运维入口取内部快照；HTTP 路由不暴露任意用户的作业内容。"""
        table, key = self._table(kind)
        kind_filter = self._kind_filter(kind)
        with self._transaction() as connection:
            row = (
                connection.execute(
                    sa.text(f"SELECT * FROM {table} WHERE {key}=:id{kind_filter}"),
                    {"id": identifier},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise MemoryStoreError("NOT_FOUND")
            return dict(row)

    def retry_failed(self, kind, identifier):
        """显式运维修复追加一组预算，历史领取/调用计数保留，不在后台无限重试。"""
        table, key = self._table(kind)
        kind_filter = self._kind_filter(kind)
        with self._transaction() as connection:
            row = (
                connection.execute(
                    sa.text(
                        f"SELECT * FROM {table} WHERE {key}=:id{kind_filter} FOR UPDATE"
                    ),
                    {"id": identifier},
                )
                .mappings()
                .one_or_none()
            )
            if row is None or row["status"] != "failed":
                raise MemoryStoreError("JOB_NOT_FAILED")
            if kind == "summary":
                latest = connection.scalar(
                    sa.text(
                        "SELECT COALESCE(max(version),0) FROM research.conversation_summaries WHERE conversation_id=:cid"
                    ),
                    {"cid": row["conversation_id"]},
                )
                if latest != row["based_on_version"]:
                    raise MemoryStoreError("SUMMARY_SUPERSEDED")
                if connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM research.memory_jobs WHERE conversation_id=:cid AND kind='summarize_session' AND status IN ('pending','running','retry_wait')"
                    ),
                    {"cid": row["conversation_id"]},
                ):
                    raise MemoryStoreError("JOB_ALREADY_ACTIVE")
            extra = (
                ",max_provider_calls=provider_calls+:calls"
                if kind in {"summary", "extract"}
                else ""
            )
            connection.execute(
                sa.text(f"""UPDATE {table} SET status='pending',max_attempts=attempt_count+:attempts,
                last_error_code=NULL,updated_at=clock_timestamp(){extra} WHERE {key}=:id"""),
                {
                    "id": identifier,
                    "attempts": self.settings.jobs.max_attempts,
                    "calls": (
                        self.settings.extraction.max_provider_calls
                        if kind == "extract"
                        else self.settings.jobs.max_provider_calls
                    ),
                },
            )
            return {"requeued": True, "previous_attempts": row["attempt_count"]}

    def fail(self, kind, identifier, token, code, *, permanent=False):
        """保存安全错误码并有限退避；租约已被替换时拒绝迟到失败覆盖新结果。"""
        table, key = self._table(kind)
        with self._transaction() as connection:
            row = self._lease(connection, kind, identifier, token)
            retry = not permanent and row["attempt_count"] < row["max_attempts"]
            delay = (
                self.settings.jobs.retry_delays_seconds[
                    min(
                        row["attempt_count"] - 1,
                        len(self.settings.jobs.retry_delays_seconds) - 1,
                    )
                ]
                if retry
                else None
            )
            connection.execute(
                sa.text(f"""UPDATE {table} SET status=:status,lease_token=NULL,worker_id=NULL,
                lease_expires_at=NULL,next_retry_at=CASE WHEN CAST(:delay AS integer) IS NULL THEN NULL ELSE clock_timestamp()+make_interval(secs=>CAST(:delay AS integer)) END,
                last_error_code=:code,updated_at=clock_timestamp() WHERE {key}=:id"""),
                {
                    "id": identifier,
                    "status": "retry_wait" if retry else "failed",
                    "delay": delay,
                    "code": code,
                },
            )
