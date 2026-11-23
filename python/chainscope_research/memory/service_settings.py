"""读取 Memory 索引与向量服务的非秘密配置。导入时不连接服务。"""

import json
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import Field, model_validator

from chainscope_research.contracts.common import Contract
from chainscope_research.core.settings import UniqueKeyLoader

MemoryProfile = Literal["development", "test"]


class MemoryCollections(Contract):
    """环境与集合的固定映射，运行入口只接受已知 profile。"""

    development: str = Field(pattern=r"^[a-z0-9_]{1,64}$")
    test: str = Field(pattern=r"^[a-z0-9_]{1,64}$")


class QdrantSettings(Contract):
    """固定集合合同所用端点、证书材料入口及网络时限。"""

    url: Literal["https://127.0.0.1:6333"]
    connections_file: str
    server_version: str
    image_digest: str
    collection_prefix: str
    collections: MemoryCollections
    index_revision: str
    timeout_seconds: int = Field(ge=1, le=120)

    @model_validator(mode="after")
    def check_collections(self) -> Self:
        """拒绝测试和开发共享集合，也拒绝超出业务前缀的集合配置。"""
        names = (self.collections.development, self.collections.test)
        if names[0] == names[1] or any(
            not name.startswith(self.collection_prefix + "_") for name in names
        ):
            raise ValueError("Memory 集合必须区分环境并使用业务前缀")
        return self


class EmbeddingSettings(Contract):
    """保留现有 DashScope 接口和向量合同，重试由外层作业执行。"""

    provider: Literal["dashscope"]
    api_key_env: str
    base_url_env: str
    model: Literal["text-embedding-v4"]
    dimensions: Literal[1024]
    encoding_format: Literal["float"]
    timeout_seconds: int = Field(ge=1, le=120)
    sdk_max_retries: Literal[0]


class PgMemorySchemas(Contract):
    """记录由独立迁移负责的业务和 checkpoint schema。"""

    business_schema: Literal["research"]
    checkpoint_schema: Literal["research_checkpoint"]
    profiles: tuple[MemoryProfile, ...]


class RetrievalSettings(Contract):
    """限定三路候选、返回条数和 RRF 参数，避免扩大一次检索的数据范围。"""

    channel_limit: int = Field(ge=1, le=100)
    result_limit: int = Field(ge=1, le=100)
    rrf_k: int = Field(ge=1, le=200)
    max_entities: int = Field(ge=1, le=50)

    @model_validator(mode="after")
    def check_limit(self) -> Self:
        """默认返回上限须由单路候选预算覆盖。"""
        if self.result_limit > self.channel_limit:
            raise ValueError("返回上限不能大于单路候选上限")
        return self


class MemoryServiceSettings(Contract):
    """用一份校验过的配置快照装配索引和检索。"""

    qdrant: QdrantSettings
    embedding: EmbeddingSettings
    postgresql: PgMemorySchemas
    retrieval: RetrievalSettings


def load_memory_service_settings(root: Path) -> MemoryServiceSettings:
    """读取配置并拒绝未知字段、重复键和不合法组合，不读取凭证。"""
    try:
        raw = yaml.load(
            (root / "config/memory/services.yaml").read_text(encoding="utf-8"),
            Loader=UniqueKeyLoader,
        )
        return MemoryServiceSettings.model_validate_json(json.dumps(raw))
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        raise ValueError("请检查 config/memory/services.yaml 的索引配置") from None
