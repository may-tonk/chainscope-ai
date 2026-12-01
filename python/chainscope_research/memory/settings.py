"""读取 Memory 非秘密运行设置，返回不可变快照；不读取消息或创建服务连接。

YAML 是默认参数的唯一来源；重复键、未知字段和不合法组合均拒绝。
数据库凭证仍由装配方传入的 profile 提供，不与本文件混合或回显。
"""

from pathlib import Path
from typing import Self

import yaml
from pydantic import Field, model_validator

from chainscope_research.contracts.common import Contract
from chainscope_research.core.settings import UniqueKeyLoader


class DatabaseSettings(Contract):
    """单连接池与 SQL 等待参数，不表示跨实例的全站容量。"""

    pool_size: int = Field(ge=1, le=100)
    max_overflow: int = Field(ge=0, le=100)
    pool_timeout_seconds: int = Field(ge=1, le=120)
    connect_timeout_seconds: int = Field(ge=1, le=120)
    statement_timeout_ms: int = Field(ge=100, le=120000)
    lock_timeout_ms: int = Field(ge=100, le=120000)

    @model_validator(mode="after")
    def check_timeouts(self) -> Self:
        """锁等待应在语句截止前结束，防止配置含义互相冲突。"""
        if self.lock_timeout_ms > self.statement_timeout_ms:
            raise ValueError("锁等待不能超过语句执行上限")
        return self


class HistorySettings(Contract):
    """消息分页与摘要接入前的上下文水位；结构上限仍由数据合同保证。"""

    title_characters: int = Field(ge=1, le=160)
    poll_seconds: int = Field(ge=1, le=30)
    page_size: int = Field(ge=1, le=500)
    max_page_size: int = Field(ge=1, le=500)
    max_context_messages: int = Field(ge=2, le=500)

    @model_validator(mode="after")
    def check_page_size(self) -> Self:
        """默认分页不能超过最大分页值。"""
        if self.page_size > self.max_page_size:
            raise ValueError("默认分页不能超过最大分页大小")
        if self.max_context_messages > self.max_page_size:
            raise ValueError("上下文消息上限不能超过单次内部读取上限")
        return self


class StreamSettings(Contract):
    """正文提交与取消收尾设置；线程槽位在实际操作结束后释放。"""

    flush_characters: int = Field(ge=1, le=10000)
    flush_interval_seconds: float = Field(gt=0, le=5)
    cleanup_timeout_seconds: int = Field(ge=1, le=30)
    database_parallelism: int = Field(ge=1, le=100)


class RecoverySettings(Contract):
    """运行轮次的心跳与过期恢复水位。"""

    heartbeat_seconds: int = Field(ge=1, le=60)
    stale_after_seconds: int = Field(ge=10, le=3600)

    @model_validator(mode="after")
    def check_lease(self) -> Self:
        """预留至少三次心跳间隔，减少网络短暂抖动造成的误判。"""
        if self.stale_after_seconds < 3 * self.heartbeat_seconds:
            raise ValueError("过期水位至少应为心跳间隔的三倍")
        return self


class TurnMemorySettings(Contract):
    """网页长期记忆的独立开关和前台检索预算。"""

    enabled: bool
    max_entries: int = Field(ge=1, le=8)
    max_characters: int = Field(ge=128, le=8000)
    timeout_seconds: float = Field(gt=0, le=15)
    parallelism: int = Field(ge=1, le=16)
    min_semantic_score: float = Field(ge=0, le=1)


class MemorySettings(Contract):
    """按进程装配并注入的完整 Memory 设置，不在模块全局保存可变用户状态。"""

    database: DatabaseSettings
    history: HistorySettings
    stream: StreamSettings
    recovery: RecoverySettings
    summary: "SummarySettings"
    checkpoint: "CheckpointSettings"
    jobs: "JobSettings"
    outbox: "OutboxSettings"
    extraction: "ExtractionSettings"
    turn_memory: TurnMemorySettings

    @property
    def index_enabled(self) -> bool:
        """自动写入和网页人工更正都需要消费 Outbox。"""
        return self.extraction.enabled or self.turn_memory.enabled

    @model_validator(mode="after")
    def check_durable_summary(self) -> Self:
        """自动摘要依赖持久图状态，禁止配置声称关闭 saver 却仍暗中启用。"""
        if self.summary.enabled and not self.checkpoint.enabled:
            raise ValueError(
                "自动摘要需要启用 checkpoint；如需关闭图持久化请同时关闭自动摘要"
            )
        return self


class SummarySettings(Contract):
    """摘要水位及有界分块；近期窗口不表示删除原始消息。"""

    enabled: bool
    trigger_turns: int = Field(ge=1, le=100)
    trigger_tokens: int = Field(ge=100, le=100000)
    retain_turns: int = Field(ge=1, le=50)
    source_characters: int = Field(ge=1000, le=200000)
    chunk_characters: int = Field(ge=1000, le=30000)
    wait_seconds: float = Field(ge=0, le=60)
    poll_seconds: float = Field(gt=0, le=5)

    @model_validator(mode="after")
    def check_window(self) -> Self:
        """拒绝无法推进覆盖位置的默认窗口，以及大于来源批次的分块。"""
        if self.retain_turns >= self.trigger_turns:
            raise ValueError("摘要保留窗口必须小于轮数水位")
        if self.chunk_characters > self.source_characters:
            raise ValueError("摘要分块不能超过来源批次")
        return self


class ExtractionSettings(Contract):
    """提取开关和独立上限，外部调用与摘要预算分别记账。"""

    enabled: bool
    max_source_characters: int = Field(ge=1, le=100000)
    max_candidates: int = Field(ge=1, le=12)
    max_provider_calls: int = Field(ge=1, le=100)


class CheckpointSettings(Contract):
    """图状态异步连接池；运行进程只读写已初始化的官方表。"""

    enabled: bool
    pool_size: int = Field(ge=1, le=50)
    pool_timeout_seconds: int = Field(ge=1, le=60)


class JobSettings(Contract):
    """PG 租约是真实执行资格，Redis 仅投递编号，不包含对话原文。"""

    concurrency: int = Field(ge=1, le=16)
    lease_seconds: int = Field(ge=30, le=1800)
    heartbeat_seconds: int = Field(ge=1, le=120)
    max_attempts: int = Field(ge=1, le=10)
    max_provider_calls: int = Field(ge=1, le=100)
    retry_delays_seconds: tuple[int, ...]
    scan_seconds: int = Field(ge=1, le=300)
    dispatch_batch: int = Field(ge=1, le=100)
    broker_url_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    broker_ca_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    broker_key_prefix: str = Field(pattern=r"^[a-z0-9:_-]+:$", max_length=100)
    broker_connect_timeout_seconds: int = Field(ge=1, le=60)
    broker_socket_timeout_seconds: int = Field(ge=1, le=120)
    broker_startup_retries: int = Field(ge=0, le=10)

    @model_validator(mode="after")
    def check_retry(self) -> Self:
        """退避项与实际可重试次数一致；续租至少留三个间隔。"""
        if len(self.retry_delays_seconds) != self.max_attempts - 1 or any(
            delay < 1 or delay > 86400 for delay in self.retry_delays_seconds
        ):
            raise ValueError("作业退避必须覆盖每次允许的重试")
        if self.lease_seconds < self.heartbeat_seconds * 3:
            raise ValueError("租约至少应为心跳间隔的三倍")
        return self


class OutboxSettings(Contract):
    """索引投递的批量、租约与有限重试预算，与摘要模型作业独立。"""

    lease_seconds: int = Field(ge=3, le=1800)
    heartbeat_seconds: int = Field(ge=1, le=120)
    max_attempts: int = Field(ge=1, le=10)
    retry_delays_seconds: tuple[int, ...] = Field(min_length=1, max_length=9)
    dispatch_batch: int = Field(ge=1, le=100)

    @model_validator(mode="after")
    def check_lease_and_delays(self) -> Self:
        """校验续租与退避时间；旧事件保留已登记的次数上限。"""
        if self.lease_seconds < self.heartbeat_seconds * 3:
            raise ValueError("Outbox 租约至少应为心跳间隔的三倍")
        if any(delay < 1 or delay > 86400 for delay in self.retry_delays_seconds):
            raise ValueError("Outbox 退避秒数超出范围")
        return self


MemorySettings.model_rebuild()


def load_memory_settings(root: Path | None = None) -> MemorySettings:
    """读取项目 config/memory/runtime.yaml，成功返回快照，失败只给安全提示。"""
    root = root or Path(__file__).resolve().parents[3]
    try:
        raw = yaml.load(
            (root / "config/memory/runtime.yaml").read_text(encoding="utf-8"),
            Loader=UniqueKeyLoader,
        )
        # YAML 数组按合同转换为元组；其余字段继续严格校验。
        import json

        return MemorySettings.model_validate_json(json.dumps(raw))
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        raise ValueError(
            "请检查 config/memory/runtime.yaml 的 Memory 运行设置"
        ) from None
