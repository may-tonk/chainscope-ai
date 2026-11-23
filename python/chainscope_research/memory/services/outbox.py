"""将已领取的索引事件交给可替换执行器，并持续维护 PG 执行租约。

本层接受内部消费者调用，数据库事务只覆盖有限的状态变更。执行器应提供有界超时，
并在效果已经确认后才返回成功。测试使用受控替身，真实索引由后续步骤接入。
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import UUID

from pydantic import TypeAdapter

from chainscope_research.memory.contracts.common import SafeErrorCode
from chainscope_research.memory.contracts.jobs import MemoryOutboxRecord
from chainscope_research.memory.storage.outbox import OutboxStore

_ERROR_CODE = TypeAdapter(SafeErrorCode)


class IndexExecutionError(Exception):
    """索引执行器向后台上报的安全失败，包含稳定错误码和是否可重试。"""

    def __init__(self, code: str, *, retryable: bool) -> None:
        """校验安全错误码，避免持久记录外部响应、凭证或原始异常。"""
        self.code = _ERROR_CODE.validate_python(code, strict=True)
        self.retryable = retryable
        super().__init__(self.code)


class OutboxProcessor:
    """驱动单事件处理。重复通知由 PG 去重，线程只在执行索引期间续租。"""

    def __init__(
        self, store: OutboxStore, execute: Callable[[MemoryOutboxRecord], bool]
    ) -> None:
        """注入 PG 状态存储和索引执行器；执行器返回 True 表示效果已被确认。"""
        self.store = store
        self.execute = execute

    def process(self, event_id: UUID, worker_id: str) -> MemoryOutboxRecord | None:
        """领取、复核、执行并写回。没有领取资格时返回 None，旧令牌写回明确失败。"""
        claimed = self.store.claim(event_id, worker_id)
        if claimed is None or claimed.lease is None:
            return None
        token = claimed.lease.token
        work = self.store.prepare(event_id, token)
        if work.status == "obsolete":
            return work

        stop = Event()
        with ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="memory-outbox-lease"
        ) as executor:
            renewer = executor.submit(self._keep_lease, stop, event_id, token)
            try:
                failure = self._run_index(work)
            finally:
                stop.set()
            # 续租若失败，消费者退回 PG 租约恢复，不冒充有资格写回同步结果。
            renewer.result()
        if failure is not None:
            code, retryable = failure
            return self.store.fail(event_id, token, code, retryable=retryable)
        return self.store.confirm(event_id, token)

    def _keep_lease(self, stop: Event, event_id: UUID, token: UUID) -> None:
        """按设置间隔续租直至索引调用完成，每次使用独立短事务。"""
        while not stop.wait(self.store.settings.heartbeat_seconds):
            self.store.renew(event_id, token)

    def _run_index(self, work: MemoryOutboxRecord) -> tuple[str, bool] | None:
        """只接受明确成功，其他返回值和外部异常转换为稳定错误码。"""
        try:
            if self.execute(work) is True:
                return None
            return "INDEX_NOT_CONFIRMED", True
        except IndexExecutionError as error:
            return error.code, error.retryable
        except (TimeoutError, ConnectionError):
            return "INDEX_TEMPORARY_FAILURE", True
        except Exception:  # noqa: BLE001 -- 适配边界只记录安全码，未分类异常需要显式修复。
            return "INDEX_EXECUTOR_ERROR", False
