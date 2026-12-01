"""登录用户的长期记忆管理 API。身份与代次从服务端建立，写入复用 PG 版本事务。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BeforeValidator
from pydantic_core import to_json

from chainscope_research.contracts.common import Contract, PositiveInt
from chainscope_research.memory.contracts.common import MemoryVersionReference
from chainscope_research.memory.contracts.memories import MemoryCategory, MemoryContent
from chainscope_research.memory.storage.conversations import MemoryStoreError

from ..dependencies import require_user, require_user_csrf

router = APIRouter(prefix="/api/memory/entries", tags=["memory"])


class Mutation(Contract):
    """操作编号用于网络重放，预期版本用于识别用户编辑期间的并发更新。"""

    operation_id: UUID
    expected_version: PositiveInt


class Correction(Mutation):
    """一并更正正文、类别与实体，避免带入旧地址。"""

    content: MemoryContent


async def scope(request, session):
    """由已认证会话建立用户和代次；在业务事务内仍会复核归属。"""
    chat = request.app.state.memory_chat
    if chat.memories is None:
        raise MemoryStoreError("MEMORY_DISABLED")
    await chat.ready()
    context = await chat.db(chat.memories.context, session.user_id)
    return chat, context


def public_entry(row):
    """仅向网页提供当前展示字段，排除内部代次、操作及存储信息。"""
    return row.model_dump(
        mode="json",
        include={
            "memory_id",
            "version",
            "content",
            "origin",
            "created_at",
            "source_detached",
        },
    )


@router.get("")
async def entries(
    request: Request,
    after: UUID | None = None,
    category: MemoryCategory | None = None,
    limit: int = 20,
    session=Depends(require_user),
):
    """按当前用户和可选类别从 PG 翻页，独立于向量库可用性。"""
    chat, context = await scope(request, session)
    rows, cursor = await chat.db(
        chat.memories.page, context, after=after, category=category, limit=limit
    )
    return {"entries": [public_entry(row) for row in rows], "next_cursor": cursor}


@router.get("/{memory_id}")
async def detail(request: Request, memory_id: UUID, session=Depends(require_user)):
    """返回当前有效版本与仍可核对的原话。"""
    chat, context = await scope(request, session)
    row, sources = await chat.db(chat.memories.detail, context, memory_id)
    return {"entry": public_entry(row), "sources": [dict(source) for source in sources]}


@router.post("/{memory_id}/correct")
async def correct(
    request: Request,
    memory_id: UUID,
    payload: Annotated[
        Correction,
        BeforeValidator(lambda v: Correction.model_validate_json(to_json(v))),
    ],
    session=Depends(require_user_csrf),
):
    """保存人工更正；同一次请求的重放返回原版本编号。"""
    chat, context = await scope(request, session)
    ref = MemoryVersionReference(memory_id=memory_id, version=payload.expected_version)
    return await chat.db(
        chat.memories.update,
        context,
        ref,
        payload.content,
        operation_id=payload.operation_id,
    )


@router.post("/{memory_id}/delete")
async def delete(
    request: Request,
    memory_id: UUID,
    payload: Annotated[
        Mutation, BeforeValidator(lambda v: Mutation.model_validate_json(to_json(v)))
    ],
    session=Depends(require_user_csrf),
):
    """逻辑删除与索引墓碑在同一事务提交，独立保留历史会话。"""
    chat, context = await scope(request, session)
    ref = MemoryVersionReference(memory_id=memory_id, version=payload.expected_version)
    return await chat.db(
        chat.memories.delete, context, ref, operation_id=payload.operation_id
    )
