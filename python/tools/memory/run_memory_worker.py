"""Memory 独立运行入口：Linux worker/beat，以及显式单作业执行和只读状态检查。

只在入口加载现有数据库 profile，业务服务保持与网站路由分离；默认不执行迁移。
worker 和 beat 分开运行，证书与凭证来自本机私有 .env，不通过命令行传递。
"""

import argparse
import json
import os
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from dotenv import dotenv_values
from sqlalchemy.exc import SQLAlchemyError

from chainscope_research.memory.services.async_runtime import run_async
from chainscope_research.memory.settings import load_memory_settings
from chainscope_research.memory.storage.checkpoints import CheckpointManager
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.database import engine_for, require_identity
from chainscope_research.memory.storage.jobs import JobStore
from chainscope_research.memory.storage.memories import LongTermMemoryStore
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.tasks.summary import build_worker, execute_job
from webapp.core.settings import load_profile

ROOT = Path(__file__).resolve().parents[3]


def main():
    """按显式动作装配依赖；status 只返回聚合状态，不打印凭证或原始消息。"""
    parser = argparse.ArgumentParser(
        description="Memory 摘要、提取与 checkpoint 清理 Worker"
    )
    parser.add_argument("action", choices=("worker", "beat", "status", "once", "retry"))
    parser.add_argument(
        "--profile", choices=("development", "test"), default="development"
    )
    parser.add_argument(
        "--kind", choices=("summary", "extract", "cleanup", "index"), default="summary"
    )
    parser.add_argument("--id", type=UUID)
    parser.add_argument(
        "--schedule", type=Path, help="仅 beat：本实例专用的调度状态文件路径"
    )
    parser.add_argument(
        "--restart-checkpoint",
        action="store_true",
        help="仅 retry：明确丢弃失败摘要的执行快照，原始消息和有效摘要保留",
    )
    args = parser.parse_args()
    if args.schedule is not None and args.action != "beat":
        parser.error("--schedule 只用于 beat")
    # 开发代理只在入口显式导入环境；不把 .env 当 shell 执行，密码中的特殊字符保持原样。
    environment = dotenv_values(ROOT / ".env", interpolate=False)
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        if environment.get(name):
            os.environ.setdefault(name, environment[name])
    profile, settings = load_profile(args.profile), load_memory_settings(ROOT)
    if args.action == "status":
        engine = engine_for(profile, settings=settings)
        try:
            with engine.connect() as connection:
                require_identity(connection, profile)
                print(
                    json.dumps(
                        {
                            table: dict(
                                connection.execute(
                                    sa.text(
                                        f"SELECT status,count(*) FROM research.{table} GROUP BY status"
                                    )
                                ).all()
                            )
                            for table in ("memory_jobs", "checkpoint_cleanup")
                        }
                    )
                )
        finally:
            engine.dispose()
    elif args.action == "retry":
        if args.id is None:
            parser.error("retry 需要显式 --id")
        if args.kind != "summary" and args.restart_checkpoint:
            parser.error("只有摘要作业可以重建执行快照")
        engine = engine_for(profile, settings=settings)
        try:
            with engine.connect() as connection:
                require_identity(connection, profile)
            if args.kind == "index":
                # 索引修复保留累计计数，由独立 Outbox 状态机确认事件仍适用。
                outbox = OutboxStore(LongTermMemoryStore(engine, settings=settings))
                result = outbox.repair_failed(args.id)
                print(
                    json.dumps(
                        {"status": result.status, "attempts": result.attempt_count}
                    )
                )
                return
            store = JobStore(engine, settings=settings)
            work = store.inspect_job(args.kind, args.id)
            if work["status"] != "failed":
                parser.error("仅允许修复 failed 作业")
            if args.restart_checkpoint:

                async def restart():
                    """明确运维动作只删除该失败作业的图快照，后续从冻结来源重新生成。"""
                    manager = CheckpointManager(profile, settings)
                    try:
                        saver = manager.bind(
                            user_id=work["user_id"],
                            conversation_id=work["conversation_id"],
                            kind="summary",
                            target_id=args.id,
                        )
                        config = {"configurable": {"thread_id": saver.thread_id}}
                        async with saver.gate(config) as official:
                            await official.adelete_thread(saver.thread_id)
                    finally:
                        await manager.close()

                run_async(restart())
            print(json.dumps(store.retry_failed(args.kind, args.id)))
        finally:
            engine.dispose()
    elif args.action == "once":
        if args.id is None:
            parser.error("once 需要显式 --id")
        print(execute_job(ROOT, profile, settings, args.kind, args.id))
    else:
        app = build_worker(ROOT, profile)
        if args.action == "worker":
            app.worker_main(
                [
                    "worker",
                    "--loglevel=WARNING",
                    f"--concurrency={settings.jobs.concurrency}",
                    "--without-gossip",
                    "--without-mingle",
                    "--without-heartbeat",
                ]
            )
        else:
            # 保留开发服务已有调度状态；测试 Beat 用独立文件，避免争用同一把文件锁。
            name = (
                "celerybeat-schedule"
                if args.profile == "development"
                else "celerybeat-schedule-test"
            )
            schedule = (
                args.schedule or Path("/home/hadoop/chainscope-services/worker") / name
            )
            app.start(
                [
                    "beat",
                    "--loglevel=WARNING",
                    f"--schedule={schedule}",
                ]
            )


if __name__ == "__main__":
    try:
        main()
    except (SQLAlchemyError, MemoryStoreError, ValueError) as error:
        # 运维终端只给安全码，不输出驱动 traceback、DSN 或配置原文。
        print(
            json.dumps(
                {
                    "error_type": type(error).__name__,
                    "code": getattr(error, "code", "MEMORY_RUNTIME_FAILED"),
                }
            )
        )
        raise SystemExit(1) from None
