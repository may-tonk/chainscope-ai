"""Memory 外部检索服务的错误合同，基础 Worker 可在没有索引 SDK 时加载。"""


class MemoryRetrievalError(Exception):
    """向作业层传递安全错误码和可重试性，原始响应与凭证留在适配器边界内。"""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        """记录适配器产生的内部错误码，供 Worker 决定有限退避或结束作业。"""
        super().__init__(code)
        self.code = code
        self.retryable = retryable
