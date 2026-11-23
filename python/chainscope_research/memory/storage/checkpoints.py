"""官方异步 saver 的受控适配：固定身份、JSON 状态及与删除共享的会话写入栅栏。"""

import asyncio
import json
from contextlib import asynccontextmanager

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.base import SerializerProtocol
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from chainscope_research.memory.storage.conversations import MemoryStoreError


def thread_id(user_id, conversation_id, kind, target):
    """从可信 UUID 构造确定执行标识；网站接口不接受浏览器自选 thread_id。"""
    if kind not in {"main", "summary"}:
        raise ValueError("未知图种类")
    return f"{kind}:{user_id}:{conversation_id}:{target}"


class JsonOnlySerializer(SerializerProtocol):
    """只允许普通 JSON；不使用 pickle，也不按状态中的模块名实例化 Python 类。"""

    def dumps(self, obj):
        """把已转成普通字典的图状态编码；未知运行对象直接拒绝。"""
        return json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()

    def loads(self, data):
        """仅解析 JSON 数据，业务层仍须重新执行 Pydantic 校验。"""
        return json.loads(data)

    def dumps_typed(self, obj):
        """为官方 saver 提供固定类型标识，不接受动态反序列化类型。"""
        return "json", self.dumps(obj)

    def loads_typed(self, data):
        """拒绝非本适配器格式，避免旧状态被不受控的反序列化后备接管。"""
        kind, value = data
        if kind != "json":
            raise ValueError("checkpoint 状态格式不兼容")
        return self.loads(value)


class CheckpointManager:
    """按事件循环拥有两个有界池；栅栏池与 saver 池分开以免嵌套占池死锁。"""

    def __init__(self, profile, settings):
        """输入运行 profile，不建立连接；必须在异步使用处显式 open/close。"""
        self.profile, self.settings = profile, settings
        self.pool = self.gate_pool = self.saver = None
        self._lock = asyncio.Lock()

    async def open(self):
        """验证运行账号和官方表，构造 saver；从不调用 setup 或迁移。"""
        async with self._lock:
            if self.saver is not None:
                return
            profile = self.profile
            account = profile.account("runtime")
            kwargs = dict(
                host=profile.host,
                port=profile.port,
                dbname=profile.database,
                user=account.user,
                password=account.password,
                **profile.connect_args(),
                options=f"-c search_path=research_checkpoint,public -c statement_timeout={self.settings.database.statement_timeout_ms} -c lock_timeout={self.settings.database.lock_timeout_ms}",
                autocommit=True,
                prepare_threshold=0,
                row_factory=dict_row,
            )
            kwargs["connect_timeout"] = self.settings.database.connect_timeout_seconds
            limits = self.settings.checkpoint
            self.pool = AsyncConnectionPool(
                kwargs=kwargs,
                open=False,
                min_size=0,
                max_size=limits.pool_size,
                timeout=limits.pool_timeout_seconds,
            )
            self.gate_pool = AsyncConnectionPool(
                kwargs=kwargs,
                open=False,
                min_size=0,
                max_size=limits.pool_size,
                timeout=limits.pool_timeout_seconds,
            )
            try:
                await self.pool.open()
                await self.gate_pool.open()
                async with self.pool.connection() as connection:
                    row = await (
                        await connection.execute("""SELECT current_database() AS db,current_user AS account,
                        (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()) AS tls,
                        has_schema_privilege(current_user,'research_checkpoint','CREATE') AS ddl,
                        to_regclass('research_checkpoint.checkpoints') IS NOT NULL AS ready""")
                    ).fetchone()
                    if (
                        not row
                        or row["db"] != profile.database
                        or row["account"] != account.user
                        or not row["tls"]
                        or row["ddl"]
                        or not row["ready"]
                    ):
                        raise MemoryStoreError("CHECKPOINT_UNAVAILABLE")
                self.saver = AsyncPostgresSaver(self.pool, serde=JsonOnlySerializer())
            except BaseException:
                await self.close()
                raise

    async def close(self):
        """关闭本实例拥有的异步池；不关闭装配方的业务 SQLAlchemy 池。"""
        for pool in (self.pool, self.gate_pool):
            if pool is not None:
                await pool.close()
        self.pool = self.gate_pool = self.saver = None

    def bind(
        self,
        *,
        user_id,
        conversation_id,
        kind,
        target_id,
        revision=None,
        lease_token=None,
    ):
        """给单轮/单作业绑定范围；返回对象不保存取消器或模型客户端。"""
        return OwnedSaver(
            self, user_id, conversation_id, kind, target_id, revision, lease_token
        )

    async def cleanup(self, work, heartbeat=None):
        """仅处理持久清理作业中的服务端编号；会话缺失时仍允许清除官方快照。"""
        await self.open()
        prefix = (
            f"main:{work['user_id']}:{work['conversation_id']}:",
            f"summary:{work['user_id']}:{work['conversation_id']}:",
        )
        from uuid import UUID

        for index, identifier in enumerate(work["thread_ids"]):
            if heartbeat is not None and index % 32 == 0:
                await heartbeat()
            if not identifier.startswith(prefix):
                raise MemoryStoreError("CHECKPOINT_SCOPE_INVALID")
            UUID(identifier.rsplit(":", 1)[1])
            await self.saver.adelete_thread(identifier)


class OwnedSaver(BaseCheckpointSaver):
    """官方 saver 的异步代理；每次读写校验 PG 归属，写入额外核对修订或租约。"""

    def __init__(
        self, manager, user_id, conversation_id, kind, target_id, revision, lease_token
    ):
        """绑定可信执行范围，thread_id 与删除触发器使用同一确定格式。"""
        super().__init__(serde=JsonOnlySerializer())
        if kind not in {"main", "summary"}:
            raise ValueError("未知图种类")
        self.manager, self.user_id, self.conversation_id = (
            manager,
            user_id,
            conversation_id,
        )
        self.kind, self.target_id, self.revision, self.lease_token = (
            kind,
            target_id,
            revision,
            lease_token,
        )
        self.thread_id = thread_id(user_id, conversation_id, kind, target_id)

    @asynccontextmanager
    async def gate(self, config, *, write=False):
        """短事务栅栏只覆盖数据库访问，不跨模型调用；删除后禁止重建孤儿快照。"""
        if config.get("configurable", {}).get("thread_id") != self.thread_id:
            raise MemoryStoreError("CHECKPOINT_SCOPE_INVALID")
        await self.manager.open()
        async with (
            self.manager.gate_pool.connection() as connection,
            connection.transaction(),
        ):
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('chainscope-memory:' || %s,0))",
                (str(self.conversation_id),),
            )
            row = await (
                await connection.execute(
                    """SELECT revision FROM research.conversations
                WHERE conversation_id=%s AND user_id=%s AND status='active'""",
                    (self.conversation_id, self.user_id),
                )
            ).fetchone()
            if row is None:
                raise MemoryStoreError("NOT_FOUND")
            if self.kind == "main":
                turn = await (
                    await connection.execute(
                        """SELECT status,request_revision FROM research.conversation_turns
                    WHERE conversation_id=%s AND turn_id=%s""",
                        (self.conversation_id, self.target_id),
                    )
                ).fetchone()
                if turn is None:
                    raise MemoryStoreError("NOT_FOUND")
                if write and (
                    self.revision != row["revision"]
                    or self.revision != turn["request_revision"]
                    or turn["status"] not in {"queued", "running"}
                ):
                    raise MemoryStoreError("STALE_TURN")
            else:
                job = await (
                    await connection.execute(
                        """SELECT status,lease_token,
                    lease_expires_at>clock_timestamp() AS alive FROM research.memory_jobs
                    WHERE job_id=%s AND conversation_id=%s AND user_id=%s""",
                        (self.target_id, self.conversation_id, self.user_id),
                    )
                ).fetchone()
                if job is None:
                    raise MemoryStoreError("NOT_FOUND")
                if write and (
                    job["status"] != "running"
                    or job["lease_token"] != self.lease_token
                    or not job["alive"]
                ):
                    raise MemoryStoreError("JOB_LEASE_LOST")
            yield self.manager.saver

    async def aget_tuple(self, config):
        """恢复状态前先验证归属，不能只依赖 thread_id 字符串过滤。"""
        async with self.gate(config) as saver:
            return await saver.aget_tuple(config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        """版本化图状态写入受当前业务执行资格限制。"""
        async with self.gate(config, write=True) as saver:
            return await saver.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        """节点中间结果同样经过栅栏，避免删除后留下 pending writes。"""
        async with self.gate(config, write=True) as saver:
            return await saver.aput_writes(config, writes, task_id, task_path)

    def get_next_version(self, current, channel):
        """沿用官方 Postgres 版本格式，不自行发明图状态版本序列。"""
        return self.manager.saver.get_next_version(current, channel)
