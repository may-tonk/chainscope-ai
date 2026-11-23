"""Qdrant 记忆索引的 TLS 装配、集合合同和三路候选查询。

索引只保存可重建的正文和过滤元数据。每个版本由 PG 提供或复核，
外部地址、证书和 Key 不能由用户查询或模型输出指定。
"""

import json
import os
import ssl
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import httpx
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from chainscope_research.memory.contracts.common import (
    MemoryUserContext,
    MemoryVersionReference,
)
from chainscope_research.memory.contracts.memories import EvmEntity, MemoryVersionRecord
from chainscope_research.memory.service_settings import MemoryProfile, QdrantSettings

_CANDIDATE_FIELDS = ["memory_id", "memory_version"]


class QdrantIndexError(Exception):
    """安全的索引错误，供调用者决定返回失败还是退避。"""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        """仅传递内部错误码和重试属性。"""
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@contextmanager
def _request() -> Iterator[None]:
    """把 SDK 和 HTTP 异常转为安全错误，不暴露配置、正文或下游响应。"""
    try:
        yield
    except (UnexpectedResponse, httpx.HTTPStatusError) as error:
        status = (
            error.status_code
            if isinstance(error, UnexpectedResponse)
            else error.response.status_code
        )
        retryable = status is None or status in (408, 429) or status >= 500
        raise QdrantIndexError(
            "QDRANT_UNAVAILABLE" if retryable else "QDRANT_REQUEST_REJECTED",
            retryable=retryable,
        ) from None
    except (ResponseHandlingException, httpx.RequestError):
        raise QdrantIndexError("QDRANT_TRANSPORT_FAILURE", retryable=True) from None


@contextmanager
def open_qdrant(
    settings: QdrantSettings, *, write: bool = False
) -> Iterator[QdrantClient]:
    """读取仓库外材料、验证 TLS 与固定服务版本，然后交付读或写客户端。"""
    try:
        placeholder = "$" + "{LOCALAPPDATA}"
        if placeholder in settings.connections_file and not os.environ.get(
            "LOCALAPPDATA"
        ):
            raise ValueError
        path = Path(
            settings.connections_file.replace(
                placeholder, os.environ.get("LOCALAPPDATA", "")
            )
        )
        if not path.is_absolute():
            raise ValueError
        material = json.loads(path.read_text(encoding="utf-8"))
        if material["qdrant_url"] != settings.url:
            raise ValueError
        context = ssl.create_default_context(cafile=material["qdrant_ca_file"])
        key = material["qdrant_write_key" if write else "qdrant_read_key"]
        if not isinstance(key, str) or not key:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise QdrantIndexError("QDRANT_NOT_CONFIGURED") from None

    # SDK 的自动探测不继承私有 CA；在这里用一致的 TLS、认证和超时显式核对版本。
    with (
        _request(),
        httpx.Client(
            verify=context, trust_env=False, timeout=settings.timeout_seconds
        ) as transport,
    ):
        response = transport.get(settings.url + "/", headers={"api-key": key})
        response.raise_for_status()
        try:
            version = response.json()["version"]
        except (ValueError, KeyError, TypeError):
            raise QdrantIndexError("QDRANT_INVALID_RESPONSE") from None
        if version != settings.server_version:
            raise QdrantIndexError("QDRANT_VERSION_MISMATCH")
    client = QdrantClient(
        url=settings.url,
        api_key=key,
        verify=context,
        timeout=settings.timeout_seconds,
        trust_env=False,
        check_compatibility=False,
    )
    try:
        yield client
    finally:
        client.close()


def _payload_indexes() -> dict:
    """列出业务过滤和 BM25 所需的索引，部署和运行校验共用。"""
    return {
        "user_id": models.KeywordIndexParams(
            type=models.KeywordIndexType.KEYWORD, is_tenant=True
        ),
        "memory_generation": models.PayloadSchemaType.INTEGER,
        "memory_id": models.PayloadSchemaType.KEYWORD,
        "memory_version": models.PayloadSchemaType.INTEGER,
        "status": models.PayloadSchemaType.KEYWORD,
        "chains": models.PayloadSchemaType.KEYWORD,
        "addresses": models.PayloadSchemaType.KEYWORD,
        "entity_keys": models.PayloadSchemaType.KEYWORD,
        "entity_tags": models.PayloadSchemaType.KEYWORD,
        "index_revision": models.PayloadSchemaType.KEYWORD,
        "memory_text": models.TextIndexParams(
            type=models.TextIndexType.TEXT,
            tokenizer=models.TokenizerType.MULTILINGUAL,
            lowercase=True,
            scoring=True,
        ),
    }


def _collection_info(client: QdrantClient, collection: str, dimensions: int):
    """读实际集合向量结构，拒绝写入维度或距离合同不匹配的集合。"""
    with _request():
        info = client.get_collection(collection)
    vectors = info.config.params.vectors
    dense = vectors.get("dense") if isinstance(vectors, dict) else None
    if (
        dense is None
        or dense.size != dimensions
        or dense.distance != models.Distance.COSINE
    ):
        raise QdrantIndexError("QDRANT_COLLECTION_MISMATCH")
    return info


def _validate_payload(info, *, allow_missing: bool = False) -> None:
    """确保业务索引类型正确，关键词路径具备实际的 BM25 打分。"""
    for name, schema in _payload_indexes().items():
        actual = info.payload_schema.get(name)
        if actual is None and allow_missing:
            continue
        expected = (
            schema.value
            if isinstance(schema, models.PayloadSchemaType)
            else schema.type.value
        )
        if actual is None or actual.data_type.value != expected:
            raise QdrantIndexError("QDRANT_COLLECTION_MISMATCH")
    if "memory_text" not in info.payload_schema:
        return
    text = info.payload_schema["memory_text"].params
    if (
        not isinstance(text, models.TextIndexParams)
        or text.tokenizer != models.TokenizerType.MULTILINGUAL
        or not text.lowercase
        or not text.scoring
    ):
        raise QdrantIndexError("QDRANT_COLLECTION_MISMATCH")


def prepare_collection(client: QdrantClient, collection: str, dimensions: int) -> None:
    """只在显式准备时创建集合或补缺失索引。已有冲突时停止，不覆盖或删除。"""
    with _request():
        if not client.collection_exists(collection):
            client.create_collection(
                collection_name=collection,
                vectors_config={
                    "dense": models.VectorParams(
                        size=dimensions,
                        distance=models.Distance.COSINE,
                        on_disk=True,
                    )
                },
                hnsw_config=models.HnswConfigDiff(on_disk=True),
            )
    info = _collection_info(client, collection, dimensions)
    _validate_payload(info, allow_missing=True)
    for name, schema in _payload_indexes().items():
        if name not in info.payload_schema:
            with _request():
                result = client.create_payload_index(
                    collection, field_name=name, field_schema=schema, wait=True
                )
            _acknowledged(result)
    _validate_payload(_collection_info(client, collection, dimensions))


def _scope(context: MemoryUserContext, revision: str) -> list[models.Condition]:
    """每路候选先按可信用户、代次、有效状态和索引版本过滤。"""
    return [
        models.FieldCondition(key=key, match=models.MatchValue(value=value))
        for key, value in (
            ("user_id", str(context.user_id)),
            ("memory_generation", context.memory_generation),
            ("status", "active"),
            ("index_revision", revision),
        )
    ]


def _refs(points) -> tuple[MemoryVersionReference, ...]:
    """只解码版本引用，拒绝错误 Point ID，再交给 PG 做真实归属复核。"""
    refs = []
    for point in points:
        payload = point.payload or {}
        try:
            ref = MemoryVersionReference(
                memory_id=UUID(payload["memory_id"]),
                version=payload["memory_version"],
            )
            if UUID(str(point.id)) == ref.point_id:
                refs.append(ref)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return tuple(dict.fromkeys(refs))


def _acknowledged(result: models.UpdateResult) -> None:
    """只有等待后确认完成的结果，才可由消费者写入 synced。"""
    if result.status != models.UpdateStatus.COMPLETED:
        raise QdrantIndexError("QDRANT_NOT_CONFIRMED", retryable=True)


class QdrantMemoryIndex:
    """单个已选择的业务集合，客户端由注入它的调用方关闭。"""

    def __init__(
        self,
        client: QdrantClient,
        collection: str,
        revision: str,
        dimensions: int,
    ) -> None:
        """校验实际集合，构造过程仅读结构，不隐式建集合。"""
        _validate_payload(_collection_info(client, collection, dimensions))
        self.client, self.collection, self.revision = client, collection, revision

    def upsert(self, version: MemoryVersionRecord, vector: list[float]) -> None:
        """生成单个版本快照，按稳定 Point ID 幂等写入完整 payload。"""
        metadata = version.content.metadata
        point = models.PointStruct(
            id=str(version.point_id),
            vector={"dense": vector},
            payload={
                "user_id": str(version.user_id),
                "memory_generation": version.memory_generation,
                "memory_id": str(version.memory_id),
                "memory_version": version.version,
                "index_revision": self.revision,
                "status": version.status,
                "memory_text": version.content.text,
                "chains": list(metadata.chains),
                "addresses": list(metadata.addresses),
                "entity_keys": list(metadata.entity_keys),
                "entity_tags": list(metadata.entity_tags),
            },
        )
        with _request():
            result = self.client.upsert(self.collection, points=[point], wait=True)
        _acknowledged(result)

    def tombstone(self, target: MemoryVersionReference) -> None:
        """按旧版本 Point ID 标记删除，不创建点也不修改后来恢复的版本。"""
        with _request():
            result = self.client.set_payload(
                self.collection,
                payload={"status": "deleted_by_user"},
                points=[str(target.point_id)],
                wait=True,
            )
        _acknowledged(result)

    def purge(self, target: MemoryVersionReference) -> None:
        """按精确版本删除索引点，对已经不存在的点也可安全重试。"""
        with _request():
            result = self.client.delete(
                self.collection,
                points_selector=models.PointIdsList(points=[str(target.point_id)]),
                wait=True,
            )
        _acknowledged(result)

    def candidates(
        self,
        context: MemoryUserContext,
        text: str,
        vector: list[float],
        entities: Sequence[EvmEntity],
        *,
        limit: int,
    ) -> dict[str, tuple[MemoryVersionReference, ...]]:
        """分别取得稠密、真实 BM25 和链地址候选，返回原始每路排名。"""
        scope = _scope(context, self.revision)
        with _request():
            semantic, keyword = self.client.query_batch_points(
                self.collection,
                requests=[
                    models.QueryRequest(
                        query=vector,
                        using="dense",
                        filter=models.Filter(must=scope),
                        with_payload=_CANDIDATE_FIELDS,
                        with_vector=False,
                        limit=limit,
                    ),
                    models.QueryRequest(
                        query=models.TextQuery(text=text),
                        using="memory_text",
                        filter=models.Filter(must=scope),
                        # 用户代次和索引状态同时限定 BM25 统计语料。
                        params=models.SearchParams(
                            idf=models.IdfCorpusParams(corpus=models.Filter(must=scope))
                        ),
                        with_payload=_CANDIDATE_FIELDS,
                        with_vector=False,
                        limit=limit,
                    ),
                ],
            )
            entity_points: list[models.Record] = []
            if entities:
                entity_points, _ = self.client.scroll(
                    self.collection,
                    scroll_filter=models.Filter(
                        must=[
                            *scope,
                            models.FieldCondition(
                                key="entity_keys",
                                match=models.MatchAny(
                                    any=[
                                        f"{item.chain}:{item.address}"
                                        for item in entities
                                    ],
                                ),
                            ),
                        ]
                    ),
                    with_payload=_CANDIDATE_FIELDS,
                    with_vectors=False,
                    limit=limit,
                )
        return {
            "semantic": _refs(semantic.points),
            "bm25": _refs(keyword.points),
            "entity": _refs(entity_points),
        }


def profile_collection(settings: QdrantSettings, profile: MemoryProfile) -> str:
    """从可信环境枚举取得登记集合，不能透传任意集合名。"""
    return settings.collections.model_dump()[profile]
