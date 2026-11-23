"""真实主决策图的官方 PostgreSQL checkpoint、用户边界与删除后禁止重建验证。"""

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from chainscope_research.application import MainAgentApplication
from chainscope_research.contracts.main_agent import (
    ConversationMessage,
    MainTurnContext,
    MainTurnRequest,
)
from chainscope_research.core.prompt_loader import load_prompt_registry
from chainscope_research.memory.contracts.conversations import SendMessageInput
from chainscope_research.memory.services.async_runtime import run_async
from chainscope_research.memory.storage.checkpoints import CheckpointManager
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.tasks.summary import execute_job
from webapp.core.settings import load_profile

ROOT = Path(__file__).resolve().parents[4]


class LocalMainModel:
    """本地决策及正文替身，图与 saver 为真实实现，不调用供应商。"""

    async def decide(self, messages):
        """返回合法主决策，包含的消息仍走真实提示词组装。"""
        return '{"action":{"kind":"reply","response_goal":"验证图状态"}}'

    async def stream(self, messages):
        """输出一段确定文本用于核对控制器没有进入序列化状态。"""
        yield "图状态验收"


def test_uvicorn_custom_loop_is_an_event_loop():
    """检查真实 Uvicorn 工厂协议，避免将返回工厂的函数误当成事件循环实例。"""
    import uvicorn

    factory = uvicorn.Config(
        "webapp.app:create_app",
        loop="chainscope_research.memory.services.async_runtime:create_loop",
    ).get_loop_factory()
    loop = factory()
    try:
        assert isinstance(loop, asyncio.AbstractEventLoop)
    finally:
        loop.close()


def test_real_main_checkpoint_reopen_scope_and_delete(memory_store):
    """实际决策图落盘，连接重建后读取，再由删除触发器驱动官方清理。"""
    store, user, other, migrator = memory_store
    row = store.create_conversation(user, "checkpoint 样例")
    accepted = store.accept_message(
        user,
        SendMessageInput(
            conversation_id=row.conversation_id,
            client_request_id=uuid4(),
            expected_revision=1,
            content="解释 checkpoint",
        ),
    )
    args = (
        user,
        row.conversation_id,
        accepted.turn.turn_id,
        accepted.turn.request_revision,
    )
    store.mark_running(*args)
    profile = load_profile("test")

    async def run():
        """同一事件循环内先关闭旧池再新建池，检查真正的跨连接恢复。"""
        registry = load_prompt_registry(ROOT)
        app = MainAgentApplication(
            LocalMainModel(),
            registry.get("main_decision"),
            registry.get("main_response"),
            turn_timeout_seconds=10,
            max_input_characters=32000,
        )
        manager = CheckpointManager(profile, store.settings)
        saver = manager.bind(
            user_id=user.user_id,
            conversation_id=row.conversation_id,
            kind="main",
            target_id=accepted.turn.turn_id,
            revision=accepted.turn.request_revision,
        )
        context = MainTurnContext(
            user_id=str(user.user_id),
            session_id=str(row.conversation_id),
            turn_id=str(accepted.turn.turn_id),
            request_revision=accepted.turn.request_revision,
        )
        try:
            events = [
                event
                async for event in app.astream_turn(
                    MainTurnRequest(
                        messages=(
                            ConversationMessage(role="user", content="解释 checkpoint"),
                        )
                    ),
                    context,
                    checkpointer=saver,
                )
            ]
            assert events[-1].payload.type == "turn.completed"
        finally:
            await manager.close()
        manager = CheckpointManager(profile, store.settings)
        try:
            saver = manager.bind(
                user_id=user.user_id,
                conversation_id=row.conversation_id,
                kind="main",
                target_id=accepted.turn.turn_id,
            )
            saved = await saver.aget_tuple(
                {"configurable": {"thread_id": saver.thread_id}}
            )
            assert (
                saved.checkpoint["channel_values"]["decision"]["action"]["kind"]
                == "reply"
            )
            assert "control" not in saved.checkpoint["channel_values"]
            foreign = manager.bind(
                user_id=other.user_id,
                conversation_id=row.conversation_id,
                kind="main",
                target_id=accepted.turn.turn_id,
            )
            with pytest.raises(MemoryStoreError, match="NOT_FOUND"):
                await foreign.aget_tuple(
                    {"configurable": {"thread_id": foreign.thread_id}}
                )
            identifier = saver.thread_id
            store.finish_turn(*args, status="stopped", stop_reason="user_stop")
            store.delete_conversation(
                user,
                row.conversation_id,
                expected_revision=accepted.turn.request_revision,
            )
            with pytest.raises(MemoryStoreError, match="NOT_FOUND"):
                await saver.aget_tuple({"configurable": {"thread_id": identifier}})
            return identifier
        finally:
            await manager.close()

    identifier = run_async(run())
    with migrator.connect() as connection:
        cleanup = connection.execute(
            sa.text(
                "SELECT cleanup_id FROM research.checkpoint_cleanup WHERE conversation_id=:cid"
            ),
            {"cid": row.conversation_id},
        ).scalar_one()
    assert execute_job(ROOT, profile, store.settings, "cleanup", cleanup) == "finished"

    async def confirm_clean():
        """清理后直接核对官方表，避免把业务 404 错当作快照已物理删除。"""
        manager = CheckpointManager(profile, store.settings)
        try:
            await manager.open()
            assert (
                await manager.saver.aget_tuple(
                    {"configurable": {"thread_id": identifier}}
                )
                is None
            )
        finally:
            await manager.close()

    run_async(confirm_clean())
