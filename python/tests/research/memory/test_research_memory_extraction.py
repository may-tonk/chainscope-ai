"""第八步验收：真实测试 PG、可控模型和索引，验证后台提取与原子提交。"""

import json
import os
import runpy
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from chainscope_research.memory.contracts.common import MemoryVersionReference
from chainscope_research.memory.contracts.conversations import SendMessageInput
from chainscope_research.memory.retrieval.hybrid import HybridMemoryRetriever
from chainscope_research.memory.service_settings import load_memory_service_settings
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.memory_index import MemoryIndexExecutor
from chainscope_research.memory.services.outbox import OutboxProcessor
from chainscope_research.memory.storage.conversations import (
    ConversationStore,
    MemoryStoreError,
)
from chainscope_research.memory.storage.extraction_jobs import ExtractionJobStore
from chainscope_research.memory.storage.memories import LongTermMemoryStore
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.tasks.summary import (
    build_worker,
    execute_job,
    scan_jobs,
)
from webapp.core.settings import load_profile

ROOT = Path(__file__).resolve().parents[4]


def test_summary_worker_entry_without_qdrant():
    """模拟旧摘要环境，仅加载真实 CLI，确认尚未启用提取时不需要索引 SDK。"""
    entry = ROOT / "python/tools/memory/run_memory_worker.py"
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import runpy, sys; sys.modules['qdrant_client'] = None; runpy.run_path(sys.argv[1])",
            str(entry),
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ("profile", "custom", "filename"),
    [
        ("development", False, "celerybeat-schedule"),
        ("test", False, "celerybeat-schedule-test"),
        ("test", True, "session-schedule"),
    ],
)
def test_beat_schedule_isolated(profile, custom, filename, tmp_path, monkeypatch):
    """检查传给 Beat 的实际参数，用空启动器观察路径，避免创建服务或打开调度文件。"""
    from unittest.mock import Mock

    main = runpy.run_path(str(ROOT / "python/tools/memory/run_memory_worker.py"))[
        "main"
    ]
    app = Mock()
    monkeypatch.setitem(main.__globals__, "build_worker", lambda *args: app)
    monkeypatch.setitem(main.__globals__, "load_profile", lambda name: name)
    monkeypatch.setitem(main.__globals__, "dotenv_values", lambda *args, **kwargs: {})
    path = (
        tmp_path if custom else Path("/home/hadoop/chainscope-services/worker")
    ) / filename
    argv = ["run_memory_worker.py", "beat", "--profile", profile]
    if custom:
        argv.extend(["--schedule", str(path)])
    monkeypatch.setattr(sys, "argv", argv)
    main()
    app.start.assert_called_once_with(
        ["beat", "--loglevel=WARNING", f"--schedule={path}"]
    )


class ScriptedModel:
    """只解析此次实际输入并返回可控 JSON，验证接线而非真实模型效果。"""

    def __init__(self, texts, action="ADD", *, forged=False):
        """设置提炼内容、裁决动作、证据故障及调用计数。"""
        self.texts, self.action, self.forged = texts, action, forged
        self.calls = 0

    async def generate(self, messages):
        """使用真实来源编号，并从每条裁决收到的核验目标选择版本。"""
        self.calls += 1
        payload = json.loads(messages[-1].content)
        if "user_message" in payload:
            return json.dumps(
                {
                    "facts": [
                        {
                            "candidate_id": f"f{index}",
                            "content": {"text": text, "category": "preference"},
                            "scope": "stable",
                            "evidence": [
                                {
                                    "message_id": str(uuid4())
                                    if self.forged
                                    else payload["message_id"],
                                    "quote": payload["user_message"],
                                }
                            ],
                        }
                        for index, text in enumerate(self.texts)
                    ]
                }
            )
        decisions = []
        for fact in payload["candidates"]:
            item = {
                "candidate_id": fact["candidate_id"],
                "action": self.action,
                "reason": "测试",
            }
            if self.action != "NOOP":
                item["content"] = fact["content"]
            if self.action == "UPDATE":
                target = fact["targets"][0]
                item["target"] = {
                    name: target[name] for name in ("memory_id", "version")
                }
            decisions.append(item)
        return json.dumps({"decisions": decisions})


class LocalIndex:
    """按版本保留最小索引状态，真实 PG 仍核验版本和用户。"""

    def __init__(self):
        """为每个用例独立维护索引版本。"""
        self.records = {}

    def upsert(self, record, vector):
        """记候选版本，可供模拟语义路返回。"""
        self.records[record.point_id] = record

    def purge(self, target):
        """按稳定点 ID 移除测试版本。"""
        self.records.pop(target.point_id, None)

    tombstone = purge

    def candidates(self, context, query, vector, entities, *, limit):
        """从同用户生成候选，融合和最终核验仍走生产实现。"""
        refs = tuple(
            MemoryVersionReference(memory_id=record.memory_id, version=record.version)
            for record in self.records.values()
            if record.user_id == context.user_id
        )
        return {"semantic": refs, "bm25": (), "entity": ()}


def embed(_text):
    """返回固定向量，让离线用例专注业务时序。"""
    return [1.0]


@pytest.fixture
def extraction(memory_store):
    """启用专用测试配置，沿用真实数据库中的随机用户和清理夹具。"""
    base, user, other, migrator = memory_store
    with base.engine.connect() as connection:
        if (
            connection.exec_driver_sql(
                "SELECT version_num FROM research.memory_alembic_version"
            ).scalar_one()
            != "mem0004"
        ):
            pytest.skip("requires mem0004 test schema")
    settings = base.settings.model_copy(
        update={
            "extraction": base.settings.extraction.model_copy(update={"enabled": True}),
        }
    )
    conversations = ConversationStore(base.engine, settings=settings)
    jobs = ExtractionJobStore(base.engine, settings=settings)
    service = LongTermMemoryService(LongTermMemoryStore(base.engine, settings=settings))
    return conversations, jobs, service, user, other, migrator


def turn(extraction, text, *, status="completed"):
    """从会话业务入口完成或停止一轮，不直接插入提取记录。"""
    store, jobs, _, user, _, _ = extraction
    conversation = store.create_conversation(user, "提取合成样例")
    accepted = store.accept_message(
        user,
        SendMessageInput(
            conversation_id=conversation.conversation_id,
            client_request_id=uuid4(),
            expected_revision=conversation.revision,
            content=text,
        ),
    )
    args = (
        user,
        conversation.conversation_id,
        accepted.turn.turn_id,
        accepted.turn.request_revision,
    )
    store.mark_running(*args)
    store.append_reply(*args, expected_length=0, text="合成助手回复")
    terminal = (
        {"status": status}
        if status == "completed"
        else {"status": status, "stop_reason": "user_stop"}
    )
    store.finish_turn(*args, **terminal)
    # 重放终态不得登记同一提取两次。
    store.finish_turn(*args, **terminal)
    with jobs.engine.connect() as connection:
        identifier = connection.scalar(
            sa.text("""
            SELECT job_id FROM research.memory_jobs
            WHERE kind='extract_memory' AND source_turn_id=:turn
        """),
            {"turn": accepted.turn.turn_id},
        )
    return identifier, conversation


def run(extraction, job, model, index, *, search=None):
    """通过实际 Worker 执行一个编号，可注入检索故障或真实检索器。"""
    _, jobs, service, _, _, _ = extraction
    search = search or HybridMemoryRetriever(
        service, index, embed, load_memory_service_settings(ROOT).retrieval
    )
    return execute_job(
        ROOT,
        load_profile("test"),
        jobs.settings,
        "extract",
        job,
        model=model,
        retriever=search,
    )


def outbox_ids(extraction):
    """只取当前测试用户的事件，避免处理其他账号的数据。"""
    _, jobs, _, user, _, _ = extraction
    with jobs.engine.connect() as connection:
        return tuple(
            connection.execute(
                sa.text("""
            SELECT event_id FROM research.memory_index_outbox
            WHERE user_id=:user ORDER BY created_at, operation
        """),
                {"user": user.user_id},
            ).scalars()
        )


def sync(extraction, index, *, vectorizer=embed):
    """用同一个生产 Outbox 执行器同步本例的独立索引。"""
    _, _, service, _, _, _ = extraction
    outbox = OutboxStore(service.store)
    processor = OutboxProcessor(
        outbox, MemoryIndexExecutor(service, outbox, index, vectorizer)
    )
    for identifier in outbox_ids(extraction):
        work = processor.process(identifier, "test-extraction-outbox")
        assert work is None or work.status in {"synced", "obsolete"}


def retry_now(extraction, job):
    """仅推进本例退避时间，无需真实等待 30 秒。"""
    *_, migrator = extraction
    with migrator.begin() as connection:
        connection.execute(
            sa.text("""
            UPDATE research.memory_jobs SET next_retry_at=clock_timestamp() - interval '1 second'
            WHERE job_id=:id AND status='retry_wait'
        """),
            {"id": job},
        )


def test_write_noop_update_suppression_and_index_lag(extraction):
    """跨会话新增、同义跳过、更正、限时等索引和删除指纹均可回查。"""
    _, jobs, service, user, _, _ = extraction
    index = LocalIndex()
    first, _ = turn(extraction, "以后研究 BSC 地址，默认看最近 7 天。")
    old, _ = turn(extraction, "以后研究 BSC 地址，默认看最近 14 天。")
    assert (
        run(extraction, first, ScriptedModel(("BSC 研究默认看近 7 天",)), index)
        == "finished"
    )
    initial = jobs.inspect_job("extract", first)
    ref = MemoryVersionReference.model_validate_json(
        json.dumps(initial["extraction_result"][0]["target"])
    )
    assert initial["provider_calls"] == 3 and ref.version == 1
    assert initial["source_snapshot"].keys() == {"message_id", "sequence"}

    same, _ = turn(extraction, "BSC 地址研究还是默认看最近一周。")
    model = ScriptedModel(("BSC 研究默认回看一周",), "NOOP")
    assert run(extraction, same, model, index) == "EXTRACTION_INDEX_PENDING"
    assert model.calls == 1
    assert jobs.inspect_job("extract", same)["status"] == "retry_wait"
    assert len(outbox_ids(extraction)) == 1
    sync(extraction, index)
    retry_now(extraction, same)
    assert run(extraction, same, model, index) == "finished"
    assert jobs.inspect_job("extract", same)["extraction_result"][0]["action"] == "NOOP"
    assert service.get_current(user, ref.memory_id).version == 1

    corrected, _ = turn(extraction, "把 BSC 地址研究的默认窗口改成 30 天。")
    assert (
        run(
            extraction,
            corrected,
            ScriptedModel(("BSC 研究默认看近 30 天",), "UPDATE"),
            index,
        )
        == "finished"
    )
    current = service.get_current(user, ref.memory_id)
    assert current.version == 2 and current.source_message_ids
    assert len(outbox_ids(extraction)) == 3
    assert run(extraction, corrected, ScriptedModel((), "NOOP"), index) == "not_claimed"
    sync(extraction, index)

    assert (
        run(
            extraction, old, ScriptedModel(("BSC 研究默认看近 14 天",), "UPDATE"), index
        )
        == "finished"
    )
    assert (
        jobs.inspect_job("extract", old)["extraction_result"][0]["reason"]
        == "OLDER_SOURCE"
    )
    assert service.get_current(user, ref.memory_id).version == 2

    service.delete(user, current, operation_id=uuid4())
    after_delete = outbox_ids(extraction)
    repeated, _ = turn(extraction, "以后 BSC 仍然默认查 30 天。")
    suppress = ScriptedModel(("BSC 研究默认看近 30 天",))
    assert run(extraction, repeated, suppress, index) == "finished"
    assert suppress.calls == 1
    assert (
        jobs.inspect_job("extract", repeated)["extraction_result"][0]["reason"]
        == "MEMORY_SUPPRESSED"
    )
    assert outbox_ids(extraction) == after_delete


def test_dispatch_leases_and_deleted_session(extraction):
    """复用扫描，摘要和提取种类隔离，两个领取者中只有一个获胜。"""
    store, jobs, _, user, _, _ = extraction
    assert turn(extraction, "本轮停止", status="stopped")[0] is None
    identifier, conversation = turn(extraction, "以后用表格显示结果")
    published = []
    scan_jobs(load_profile("test"), jobs.settings, lambda *work: published.append(work))
    assert ("extract", str(identifier)) in published
    assert ("summary", str(identifier)) not in published
    assert jobs.claim("summary", identifier, "wrong-type") is None

    def claim(name):
        """两个独立 PG 事务争用同一个作业。"""
        return jobs.claim("extract", identifier, name)

    with ThreadPoolExecutor(max_workers=2) as workers:
        claimed = [work for work in workers.map(claim, ("first", "second")) if work]
    (work,) = claimed
    current = store.get_conversation(user, conversation.conversation_id)
    store.delete_conversation(
        user, conversation.conversation_id, expected_revision=current.revision
    )
    with pytest.raises(MemoryStoreError, match="^JOB_LEASE_LOST$"):
        jobs.heartbeat("extract", identifier, work["lease_token"])
    with jobs.engine.connect() as connection:
        threads = connection.scalar(
            sa.text("""
            SELECT thread_ids FROM research.checkpoint_cleanup WHERE conversation_id=:cid
        """),
            {"cid": conversation.conversation_id},
        )
    assert len(threads) == 1 and threads[0].startswith("main:")


def test_invalid_model_and_batch_rollback(extraction, monkeypatch):
    """假来源由规则拒绝，第二条写入失败时前一版本和事件一起回滚。"""
    _, jobs, _, _, _, _ = extraction
    index = LocalIndex()
    bad, _ = turn(extraction, "以后用表格")
    assert (
        run(extraction, bad, ScriptedModel(("展示用表格",), forged=True), index)
        == "EXTRACTION_OUTPUT_INVALID"
    )
    assert jobs.inspect_job("extract", bad)["status"] == "retry_wait"

    identifier, _ = turn(extraction, "以后用表格，用中文")
    insert = LongTermMemoryStore.insert_version
    written = 0

    def break_second(self, *args, **kwargs):
        """第一项实际写入后，让同一事务下一项失败。"""
        nonlocal written
        written += 1
        if written == 2:
            raise MemoryStoreError("DATABASE_FAILURE")
        return insert(self, *args, **kwargs)

    monkeypatch.setattr(LongTermMemoryStore, "insert_version", break_second)
    assert (
        run(extraction, identifier, ScriptedModel(("展示用表格", "报告用中文")), index)
        == "DATABASE_FAILURE"
    )
    assert written == 2 and not outbox_ids(extraction)
    assert jobs.inspect_job("extract", identifier)["status"] == "retry_wait"


def test_revision_change_and_retrieval_timeout_never_add(extraction):
    """查询阶段出现写入或网络超时均推迟判断，从已冻结来源重跑。"""
    _, jobs, service, user, _, _ = extraction
    index = LocalIndex()
    identifier, _ = turn(extraction, "我的输出长期用表格")

    class LateChange:
        """把另一条受信记忆写入插在搜索和提交之间。"""

        def search(self, context, query, *, entities):
            """模拟未召回新提交的并发记录。"""
            from chainscope_research.memory.contracts.memories import MemoryContent

            service.add(
                user,
                MemoryContent(text="另一个明确偏好", category="preference"),
                operation_id=uuid4(),
            )
            return ()

    assert (
        run(
            extraction,
            identifier,
            ScriptedModel(("展示用表格",)),
            index,
            search=LateChange(),
        )
        == "EXTRACTION_REVISION_CHANGED"
    )
    assert len(outbox_ids(extraction)) == 1
    assert jobs.inspect_job("extract", identifier)["status"] == "retry_wait"

    class FailedSearch:
        """模拟真实检索端的可重试连接故障。"""

        def search(self, context, query, *, entities):
            """返回明确定义的服务错误，不构造空召回。"""
            from chainscope_research.memory.storage.qdrant_index import QdrantIndexError

            raise QdrantIndexError("QDRANT_UNAVAILABLE", retryable=True)

    sync(extraction, index)
    retry_now(extraction, identifier)
    assert (
        run(
            extraction,
            identifier,
            ScriptedModel(("展示用表格",)),
            index,
            search=FailedSearch(),
        )
        == "QDRANT_UNAVAILABLE"
    )
    assert jobs.inspect_job("extract", identifier)["status"] == "retry_wait"
    assert len(outbox_ids(extraction)) == 1


def test_budget_exhaustion_cancellation_and_empty_outcomes(extraction):
    """验证最后租约收尾、旧代次取消和空提取的独立状态。"""
    _, jobs, _, user, _, migrator = extraction
    index = LocalIndex()
    empty, _ = turn(extraction, "这次看看最近一小时")
    assert run(extraction, empty, ScriptedModel(()), index) == "finished"
    assert jobs.inspect_job("extract", empty)["extraction_result"] == [
        {"action": "NOOP", "reason": "NO_CANDIDATES"},
    ]

    expired, _ = turn(extraction, "以后研究用表格")
    work = jobs.claim("extract", expired, "last-worker")
    with migrator.begin() as connection:
        connection.execute(
            sa.text("""
            UPDATE research.memory_jobs SET attempt_count=max_attempts,
              lease_expires_at=clock_timestamp() - interval '1 second' WHERE job_id=:id
        """),
            {"id": expired},
        )
    assert expired not in jobs.due("extract")
    assert jobs.inspect_job("extract", expired)["last_error_code"] == "LEASE_EXHAUSTED"
    with pytest.raises(MemoryStoreError, match="^JOB_LEASE_LOST$"):
        jobs.heartbeat("extract", expired, work["lease_token"])
    assert jobs.retry_failed("extract", expired)["previous_attempts"] == 3

    stale, _ = turn(extraction, "以后研究用中文")
    with migrator.begin() as connection:
        connection.execute(
            sa.text("""
            UPDATE research.memory_user_state SET memory_generation=1 WHERE user_id=:uid
        """),
            {"uid": user.user_id},
        )
    model = ScriptedModel(("报告使用中文",))
    assert run(extraction, stale, model, index) == "MEMORY_GENERATION_CONFLICT"
    assert (
        jobs.inspect_job("extract", stale)["status"] == "cancelled" and model.calls == 0
    )
    assert not outbox_ids(extraction)


def test_live_worker_models_and_index(extraction, monkeypatch):
    """仅在显式联调时用合成历史连接 TLS Redis、DeepSeek、DashScope 和隔离 Qdrant。"""
    if os.environ.get("CHAINSCOPE_TEST_MEMORY_LIVE") != "1":
        pytest.skip("requires explicit live Memory integration opt-in")

    from celery.contrib.testing.worker import start_worker
    from dotenv import dotenv_values

    from chainscope_research.memory.retrieval import hybrid
    from chainscope_research.memory.storage.qdrant_index import (
        open_qdrant,
        prepare_collection,
    )
    from chainscope_research.memory.tasks import index as index_task

    _, jobs, service, user, _, _ = extraction
    profile = load_profile("test")
    settings = load_memory_service_settings(ROOT)
    name = f"{settings.qdrant.collection_prefix}_m8_{uuid4().hex}"
    qdrant = settings.qdrant.model_copy(
        update={
            "collections": settings.qdrant.collections.model_copy(
                update={"test": name}
            ),
        }
    )
    isolated = settings.model_copy(update={"qdrant": qdrant})
    private = dotenv_values(ROOT / ".env", interpolate=False)
    for env_key in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        if private.get(env_key) and env_key not in os.environ:
            monkeypatch.setenv(env_key, private[env_key])
    monkeypatch.setattr(hybrid, "load_memory_service_settings", lambda _root: isolated)
    monkeypatch.setattr(
        index_task, "load_memory_service_settings", lambda _root: isolated
    )
    app = build_worker(ROOT, profile, settings=jobs.settings)
    # 不消费长期测试或开发队列；该 Worker 仅接收本例明示投递的编号。
    queue = f"memory-test-m8-{uuid4().hex}"
    app.conf.task_default_queue = queue
    execute = app.tasks["chainscope.memory.execute"]
    outbox = OutboxStore(service.store)

    def wait_for(read, terminal):
        """有界等待 Redis Worker 回写 PG，断言只展示安全业务状态。"""
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            state = read()
            if terminal(state):
                return state
            time.sleep(0.3)
        pytest.fail(f"live worker timed out: {type(state).__name__}")

    def process(text, expected):
        """提交一轮合成聊天，实际使用 Redis 投递和 Worker，再回读结果及索引。"""
        identifier, _ = turn(extraction, text)
        execute.apply_async(args=["extract", str(identifier)], queue=queue, retry=False)
        job = wait_for(
            lambda: jobs.inspect_job("extract", identifier),
            lambda work: (
                work["status"] in {"succeeded", "failed", "cancelled", "retry_wait"}
            ),
        )
        assert job["status"] == "succeeded", (job["status"], job["last_error_code"])
        outcomes = job["extraction_result"]
        assert [item["action"] for item in outcomes] == [expected]
        for event_id in outbox_ids(extraction):
            if outbox.inspect(event_id).status == "pending":
                execute.apply_async(
                    args=["index", str(event_id)], queue=queue, retry=False
                )
                event = wait_for(
                    lambda: outbox.inspect(event_id),
                    lambda work: (
                        work.status
                        in {"synced", "obsolete", "failed_sync", "retry_wait"}
                    ),
                )
                assert event.status == "synced", (event.status, event.last_error_code)
        return outcomes[0].get("target")

    with open_qdrant(qdrant, write=True) as writer:
        assert not writer.collection_exists(name)
        try:
            prepare_collection(writer, name, settings.embedding.dimensions)
            with start_worker(
                app,
                perform_ping_check=False,
                pool="solo",
                queues=[queue],
                shutdown_timeout=30,
            ):
                first = process(
                    "以后做 BSC 地址研究，默认查询最近 7 天。这是我的长期研究偏好。",
                    "ADD",
                )
                process("请保持我原来的偏好：BSC 地址研究仍默认回看最近一周。", "NOOP")
                second = process(
                    "请把我 BSC 地址研究的默认窗口从最近 7 天改为最近 30 天。", "UPDATE"
                )
                assert (
                    second["memory_id"] == first["memory_id"] and second["version"] == 2
                )
                with hybrid.open_hybrid_retriever(
                    ROOT, profile.name, service
                ) as reader:
                    hit = reader.search(user, "BSC 地址研究的默认回看时间")[0]
                    assert (
                        str(hit.record.memory_id) == first["memory_id"]
                        and hit.record.version == 2
                    )
        finally:
            if writer.collection_exists(name):
                assert writer.delete_collection(name)
            # 队列名称随机且只用于本例，删除时不会触及已部署的 Celery 队列。
            with app.connection_for_write() as connection:
                channel = connection.channel()
                channel.queue_delete(queue=queue)
                channel.close()
