"""把网站主 Agent 的事件决策接到共享只读数据集和研究工具服务。"""

import asyncio
import hmac
from datetime import UTC, datetime, timedelta

from pydantic import SecretStr

from chainscope_research.bootstrap import build_analysis_application
from chainscope_research.contracts.access import ToolGrant
from chainscope_research.contracts.main_agent import (
    BlockEventSelector,
    EventSelector,
    LatestTransferSelector,
    MainTurnContext,
    TransactionEventSelector,
)
from chainscope_research.contracts.requests import ExecutionContext
from chainscope_research.contracts.results import ToolResult
from chainscope_research.contracts.tools import (
    LookupBlockEventsInput,
    LookupTransactionEventsInput,
    RecentTransferEventsInput,
)
from chainscope_research.core.errors import ResearchRuntimeError

from ..core.settings import ROOT


class WebEventQueries:
    """沿用已登录网站会话的身份，权限仅覆盖明确配置的共享事件数据集。"""

    def __init__(self, shared_jobs, session_key, *, engine=None):
        """保存共享任务范围和隔离的分页密钥；测试可直接注入自管的数据库池。"""
        self.shared_jobs = tuple(dict.fromkeys(shared_jobs))
        self._cursor_key = SecretStr(
            hmac.digest(
                session_key, b"chainscope:research-event-cursor:v1", "sha256"
            ).hex()
        )
        self._engine = engine
        self._service = None
        self._lock = asyncio.Lock()

    async def resolve(self, context: ExecutionContext) -> ToolGrant:
        """网站调用方已验证会话；每次工具执行前后都读取该用户的共享查询范围。"""
        return ToolGrant(
            user_id=context.user_id,
            allowed_job_ids=self.shared_jobs,
            allowed_tools=(
                "list_transfer_events",
                "lookup_transaction_events",
                "lookup_block_events",
            ),
        )

    async def __call__(
        self, query: EventSelector, main_context: MainTurnContext, deadline: float
    ) -> ToolResult:
        """把已校验决策转成受控工具输入，并在整轮截止前返回结构化结果。"""
        if not self.shared_jobs:
            raise ResearchRuntimeError(
                "permission_denied", "当前账号没有可查询的采集任务。"
            )
        async with self._lock:
            if self._service is None:
                # 这里只读取本地配置并创建连接池；首次连接数据库仍在线程中的工具执行阶段。
                self._service = build_analysis_application(
                    ROOT,
                    self,
                    self._cursor_key,
                    engine=self._engine,
                    web_reader=True,
                )
        now = datetime.now(UTC)
        context = ExecutionContext(
            user_id=main_context.user_id,
            session_id=main_context.session_id,
            research_id=main_context.session_id,
            request_revision=main_context.request_revision,
            task_id=main_context.turn_id,
            attempt_id=main_context.turn_id,
            call_id=main_context.turn_id,
            deadline_at=now
            + timedelta(seconds=deadline - asyncio.get_running_loop().time()),
            data_cutoff_time=now,
        )
        arguments = query.model_dump(exclude={"selector"})
        if isinstance(query, LatestTransferSelector):
            return await self._service.execute(
                "list_transfer_events",
                RecentTransferEventsInput.model_validate(arguments),
                context,
            )
        if isinstance(query, TransactionEventSelector):
            return await self._service.execute(
                "lookup_transaction_events",
                LookupTransactionEventsInput.model_validate(arguments),
                context,
            )
        if isinstance(query, BlockEventSelector):
            return await self._service.execute(
                "lookup_block_events",
                LookupBlockEventsInput.model_validate(arguments),
                context,
            )
        raise ResearchRuntimeError("invalid_input", "当前网站不支持这种事件查询。")

    async def aclose(self):
        """等待工具线程收尾，再释放本网站拥有的查询连接池。"""
        async with self._lock:
            if self._service is not None:
                await self._service.aclose()
