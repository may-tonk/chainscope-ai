"""DashScope 兼容接口的有界向量请求，错误不返回正文或服务凭证。"""

import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from chainscope_research.memory.service_settings import EmbeddingSettings


class EmbeddingError(Exception):
    """可传给索引作业和检索调用方的稳定错误码与重试属性。"""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        """只接收业务定义的安全错误码，避免外部 HTTP 详细信息进入索引事件。"""
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def embedding_endpoint(value: str) -> str:
    """校验官方 HTTPS 兼容接口，禁止向其他主机发送认证头。"""
    value = value.strip().rstrip("/")
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not (
            host.endswith(".maas.aliyuncs.com")
            or host
            in {
                "dashscope.aliyuncs.com",
                "dashscope-intl.aliyuncs.com",
                "dashscope-us.aliyuncs.com",
            }
        )
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
        or parsed.path not in ("", "/compatible-mode/v1")
    ):
        raise ValueError("Memory Embedding 接口须为官方 HTTPS 兼容地址")
    return value if parsed.path else value + "/compatible-mode/v1"


class DashScopeEmbedding:
    """单条正文或查询转为固定维度向量，无隐式重试。"""

    def __init__(
        self,
        client: httpx.Client,
        endpoint: str,
        key: str,
        settings: EmbeddingSettings,
    ) -> None:
        """保存已校验端点和客户端，客户端的生命周期由调用方管理。"""
        self.client = client
        self.endpoint = embedding_endpoint(endpoint)
        self.key = key
        self.settings = settings

    def embed(self, text: str) -> list[float]:
        """调用已配置的向量模型，严格检查数量、位置、维度和有限数值。"""
        try:
            response = self.client.post(
                self.endpoint + "/embeddings",
                headers={"Authorization": "Bearer " + self.key},
                json={
                    "model": self.settings.model,
                    "input": [text],
                    "dimensions": self.settings.dimensions,
                    "encoding_format": self.settings.encoding_format,
                },
            )
        except httpx.RequestError:
            raise EmbeddingError("EMBEDDING_UNAVAILABLE", retryable=True) from None
        if response.status_code != 200:
            transient = (
                response.status_code in (408, 429) or response.status_code >= 500
            )
            raise EmbeddingError(
                "EMBEDDING_UNAVAILABLE" if transient else "EMBEDDING_REJECTED",
                retryable=transient,
            )
        try:
            (item,) = response.json()["data"]
            vector = item["embedding"]
            if (
                item["index"] != 0
                or not isinstance(vector, list)
                or len(vector) != self.settings.dimensions
                or not all(
                    type(value) in (int, float) and math.isfinite(value)
                    for value in vector
                )
                or not any(vector)
            ):
                raise ValueError
            return [float(value) for value in vector]
        except (ValueError, KeyError, TypeError, OverflowError):
            raise EmbeddingError("EMBEDDING_INVALID_RESPONSE") from None


@contextmanager
def open_embedding(
    root: Path, settings: EmbeddingSettings
) -> Iterator[DashScopeEmbedding]:
    """从现有 .env 或环境变量装配模型，退出时关闭连接，不打印配置和密钥。"""
    values = {**dotenv_values(root / ".env", interpolate=False), **os.environ}
    key = (values.get(settings.api_key_env) or "").strip()
    endpoint = values.get(settings.base_url_env)
    if not key or not endpoint:
        raise EmbeddingError("EMBEDDING_NOT_CONFIGURED")
    with httpx.Client(timeout=settings.timeout_seconds, trust_env=False) as client:
        yield DashScopeEmbedding(client, endpoint, key, settings)
