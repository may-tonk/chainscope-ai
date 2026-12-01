"""Linux Celery 装配与任务入口；PG 保存真实作业状态，Redis 消息只携带编号。"""

import asyncio
import logging
import os
import ssl
from pathlib import Path
from uuid import UUID

from celery import Celery
from dotenv import dotenv_values

from chainscope_research.core.prompt_loader import load_prompt_registry
from chainscope_research.memory.contracts.common import MemoryUserContext
from chainscope_research.memory.errors import MemoryRetrievalError
from chainscope_research.memory.model.summary import load_summary_model
from chainscope_research.memory.services.async_runtime import run_async
from chainscope_research.memory.services.session_summary import SessionSummaryService
from chainscope_research.memory.settings import load_memory_settings
from chainscope_research.memory.storage.checkpoints import CheckpointManager
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.database import engine_for, require_identity
from chainscope_research.memory.storage.extraction_jobs import ExtractionJobStore
from chainscope_research.memory.storage.memories import LongTermMemoryStore
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.storage.summaries import SummaryStore
from chainscope_research.model.factory import ModelCallError

log = logging.getLogger("chainscope.memory.worker")


def execute_job(
    root, profile, settings, kind, identifier, *, model=None, retriever=None
):
    """执行一个持久编号；每次建立自己的池，避免 Celery fork 或事件循环之间共享连接。"""
    engine = engine_for(profile, settings=settings)
    store_type = ExtractionJobStore if kind == "extract" else SummaryStore
    store, work = store_type(engine, settings=settings), None
    try:
        if (kind == "extract" and not settings.extraction.enabled) or (
            kind == "index" and not settings.index_enabled
        ):
            return "disabled"
        with engine.connect() as connection:
            require_identity(connection, profile)
            if kind in {"extract", "index"} and connection.exec_driver_sql(
                "SELECT version_num FROM research.memory_alembic_version"
            ).scalar_one_or_none() not in (
                {"mem0004"} if kind == "extract" else {"mem0003", "mem0004"}
            ):
                raise MemoryStoreError("EXTRACTION_SCHEMA_UNAVAILABLE")
        if kind == "index":
            # 摘要与清理可单独部署，仅索引任务需要加载 Qdrant SDK。
            from chainscope_research.memory.tasks.index import execute_index_job

            return execute_index_job(
                root,
                profile,
                LongTermMemoryStore(engine, settings=settings),
                identifier,
            )
        work = store.claim(kind, identifier, f"memory-{os.getpid()}")
        if work is None:
            return "not_claimed"

        if kind == "extract":
            # 与索引入口同样延迟装配，已有摘要 Worker 不依赖可选检索组件。
            from chainscope_research.memory.tasks.extraction import run_extraction

            run_async(
                run_extraction(
                    root, profile, store, work, model=model, retriever=retriever
                )
            )
            return "finished"

        async def run():
            """异步 saver 只在当前事件循环存活；无论成功失败都关闭池。"""
            checkpoints = CheckpointManager(profile, settings)
            actual_model = None
            try:
                if kind == "cleanup":

                    async def renew_cleanup():
                        """较多线程的清理按批续租，过期执行不能写成功终态。"""
                        await asyncio.to_thread(
                            store.heartbeat, "cleanup", identifier, work["lease_token"]
                        )

                    await checkpoints.cleanup(work, renew_cleanup)
                    await asyncio.to_thread(
                        store.finish_cleanup, identifier, work["lease_token"]
                    )
                else:
                    prompt = load_prompt_registry(
                        root, configuration="config/memory/prompts.yaml"
                    ).get("session_summary")
                    actual_model = model or load_summary_model(root)
                    service = SessionSummaryService(
                        store, checkpoints, actual_model, prompt
                    )
                    await service.run(work)
            finally:
                await checkpoints.close()
                if model is None and actual_model is not None:
                    try:
                        await actual_model.aclose()
                    except Exception as error:  # noqa: BLE001 -- 连接回收不能反转已提交业务终态。
                        log.warning(
                            "summary client close failed type=%s", type(error).__name__
                        )

        run_async(run())
        return "finished"
    except Exception as error:  # noqa: BLE001 -- 作业边界只保存安全码，租约和重试由 PG 决定。
        code = (
            error.code
            if isinstance(
                error,
                (MemoryStoreError, ModelCallError, MemoryRetrievalError),
            )
            else (
                "EXTRACTION_OUTPUT_INVALID"
                if kind == "extract" and isinstance(error, ValueError)
                else "EXTRACTION_EXECUTION_FAILED"
                if kind == "extract"
                else "SUMMARY_EXECUTION_FAILED"
            )
        )
        # 只记录错误类型及安全码；不输出模型原文、源消息、DSN 或 Key。
        log.warning(
            "memory job failed kind=%s type=%s code=%s",
            kind,
            type(error).__name__,
            code,
        )
        if work is not None and code not in {"JOB_LEASE_LOST", "NOT_FOUND"}:
            permanent = (
                code
                in {
                    "SUMMARY_BUDGET_EXHAUSTED",
                    "SUMMARY_SOURCE_CHANGED",
                    "SUMMARY_SOURCE_INVALID",
                    "SUMMARY_ENTITY_CHANGED",
                    "SUMMARY_OUTPUT_TOO_LARGE",
                    "CHECKPOINT_STATE_INCOMPATIBLE",
                    "EXTRACTION_BUDGET_EXHAUSTED",
                    "EXTRACTION_INDEX_UNAVAILABLE",
                }
                or (isinstance(error, ModelCallError) and not error.recoverable)
                or (isinstance(error, MemoryRetrievalError) and not error.retryable)
            )
            try:
                if isinstance(store, ExtractionJobStore) and code in {
                    "EXTRACTION_SOURCE_CHANGED",
                    "MEMORY_GENERATION_CONFLICT",
                }:
                    store.cancel_extraction(identifier, work["lease_token"], code)
                else:
                    store.fail(
                        kind, identifier, work["lease_token"], code, permanent=permanent
                    )
            except MemoryStoreError:
                pass  # 已删除或已被其他执行接管时，不抢回旧租约。
        return code
    finally:
        engine.dispose()


def scan_jobs(profile, settings, publish):
    """从 PG 发现遗漏触发和到期任务；投递失败保留原状态，下一次扫描继续。"""
    engine = engine_for(profile, settings=settings)
    try:
        store = SummaryStore(engine, settings=settings)
        if settings.index_enabled:
            with engine.connect() as connection:
                require_identity(connection, profile)
                if connection.exec_driver_sql(
                    "SELECT version_num FROM research.memory_alembic_version"
                ).scalar_one_or_none() not in (
                    {"mem0004"}
                    if settings.extraction.enabled
                    else {"mem0003", "mem0004"}
                ):
                    raise MemoryStoreError("EXTRACTION_SCHEMA_UNAVAILABLE")
        if settings.summary.enabled:
            for row in store.candidates():
                try:
                    store.enqueue(
                        MemoryUserContext(user_id=row["user_id"], memory_generation=0),
                        row["conversation_id"],
                    )
                except MemoryStoreError as error:
                    if error.code != "NOT_FOUND":
                        raise
        count = 0
        kinds = ["summary", "cleanup"]
        if settings.index_enabled:
            # 优先投递已经提交的索引事件，减少后来作业等待前一版本可见的时间。
            memories = LongTermMemoryStore(engine, settings=settings)
            for identifier in OutboxStore(memories).scan():
                publish("index", str(identifier))
                count += 1
        if settings.extraction.enabled:
            kinds.append("extract")
        for kind in kinds:
            for identifier in store.due(kind):
                publish(kind, str(identifier))
                count += 1
        return count
    finally:
        engine.dispose()


def build_worker(root: Path, profile, *, settings=None):
    """入口传入 profile；业务包不反向导入网站路由或自行决定账户身份。"""
    from urllib.parse import urlsplit

    settings = settings or load_memory_settings(root)
    environment = {**dotenv_values(root / ".env", interpolate=False), **os.environ}
    broker = environment.get(settings.jobs.broker_url_env) or ""
    ca = Path(environment.get(settings.jobs.broker_ca_env) or "")
    address = urlsplit(broker)
    if (
        address.scheme != "rediss"
        or not address.hostname
        or not address.username
        or not address.password
        or not ca.is_file()
    ):
        raise ValueError("请配置 Memory Worker 的 Redis TLS 地址、专用身份及 CA")
    app = Celery(f"chainscope_memory_{profile.name}", broker=broker)
    prefix = settings.jobs.broker_key_prefix + profile.name + ":"
    app.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        task_ignore_result=True,
        task_default_queue=f"memory-{profile.name}",
        worker_enable_remote_control=False,
        worker_send_task_events=False,
        task_send_sent_event=False,
        worker_prefetch_multiplier=1,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        task_publish_retry=False,
        broker_connection_retry_on_startup=True,
        broker_connection_max_retries=settings.jobs.broker_startup_retries,
        broker_use_ssl={
            "ssl_cert_reqs": ssl.CERT_REQUIRED,
            "ssl_ca_certs": str(ca),
            "ssl_check_hostname": True,
        },
        broker_transport_options={
            "global_keyprefix": prefix,
            "visibility_timeout": settings.jobs.lease_seconds * 2,
            "socket_connect_timeout": settings.jobs.broker_connect_timeout_seconds,
            "socket_timeout": settings.jobs.broker_socket_timeout_seconds,
        },
        beat_schedule={
            "memory-pg-scan": {
                "task": "chainscope.memory.scan",
                "schedule": settings.jobs.scan_seconds,
            }
        },
    )

    @app.task(name="chainscope.memory.execute", ignore_result=True)
    def execute(kind, identifier):
        """队列参数只允许种类和 UUID；真实范围、消息及租约从 PG 读取。"""
        if kind not in {"summary", "extract", "cleanup", "index"}:
            raise ValueError("无效 Memory 作业种类")
        return execute_job(root, profile, settings, kind, UUID(identifier))

    @app.task(name="chainscope.memory.scan", ignore_result=True)
    def scan():
        """周期任务重新发现 PG 待处理记录，无需把 Redis 当成唯一任务真相。"""
        try:
            return scan_jobs(
                profile,
                settings,
                lambda kind, identifier: execute.apply_async(
                    args=[kind, identifier], retry=False
                ),
            )
        except Exception as error:  # noqa: BLE001 -- Broker 故障不删除 PG 待处理记录，日志不含凭证。
            log.warning("memory dispatch failed type=%s", type(error).__name__)
            return 0

    return app
