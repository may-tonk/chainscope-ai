"""显式准备索引结构或处理一批已到期的长期记忆 Outbox 事件。"""

import argparse
import json
import os
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID

from chainscope_research.memory.model.embedding import (
    DashScopeEmbedding,
    EmbeddingError,
    open_embedding,
)
from chainscope_research.memory.service_settings import load_memory_service_settings
from chainscope_research.memory.services.long_term_memory import LongTermMemoryService
from chainscope_research.memory.services.memory_index import MemoryIndexExecutor
from chainscope_research.memory.services.outbox import OutboxProcessor
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.database import engine_for, require_identity
from chainscope_research.memory.storage.memories import LongTermMemoryStore
from chainscope_research.memory.storage.outbox import OutboxStore
from chainscope_research.memory.storage.qdrant_index import (
    QdrantIndexError,
    QdrantMemoryIndex,
    open_qdrant,
    prepare_collection,
    profile_collection,
)
from webapp.core.settings import load_profile

ROOT = Path(__file__).resolve().parents[3]


def sync_pending(profile_name, services, client, collection, *, event_id: UUID | None):
    """使用运行账号处理一批持久事件，输出仅包含状态计数。"""
    profile = load_profile(profile_name)
    engine = engine_for(profile)
    try:
        with engine.connect() as connection:
            require_identity(connection, profile)
        memories = LongTermMemoryStore(engine)
        store = OutboxStore(memories)
        result: Counter[str] = Counter()
        event_ids = (event_id,) if event_id else store.scan()
        if not event_ids:
            return result
        index = QdrantMemoryIndex(
            client,
            collection,
            services.qdrant.index_revision,
            services.embedding.dimensions,
        )
        with ExitStack() as resources:
            embedding: DashScopeEmbedding | None = None

            def embed(text: str) -> list[float]:
                """首次 upsert 才装配模型；清理不依赖向量服务配置或可用性。"""
                nonlocal embedding
                if embedding is None:
                    embedding = resources.enter_context(
                        open_embedding(ROOT, services.embedding)
                    )
                return embedding.embed(text)

            execute = MemoryIndexExecutor(
                LongTermMemoryService(memories), store, index, embed
            )
            processor = OutboxProcessor(store, execute)
            for identifier in event_ids:
                try:
                    event = processor.process(identifier, f"memory-index-{os.getpid()}")
                except MemoryStoreError as error:
                    if error.code != "OUTBOX_LEASE_LOST":
                        raise
                    result["lease_lost"] += 1
                else:
                    result[event.status if event else "not_claimed"] += 1
        return result
    finally:
        engine.dispose()


def main() -> None:
    """限定环境与操作。正常同步只访问已初始化的集合，结构准备单独执行。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("development", "test"), required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare", help="显式准备已配置的集合或缺失索引")
    sync = commands.add_parser("sync", help="处理指定事件或一批已到期事件")
    sync.add_argument("--event-id", type=UUID)
    args = parser.parse_args()
    try:
        settings = load_memory_service_settings(ROOT)
        collection = profile_collection(settings.qdrant, args.profile)
        with open_qdrant(settings.qdrant, write=True) as client:
            if args.action == "prepare":
                prepare_collection(client, collection, settings.embedding.dimensions)
                print(json.dumps({"profile": args.profile, "prepared": True}))
            else:
                results = sync_pending(
                    args.profile, settings, client, collection, event_id=args.event_id
                )
                print(json.dumps({"profile": args.profile, "outcomes": results}))
    except (QdrantIndexError, EmbeddingError, MemoryStoreError) as error:
        print(json.dumps({"profile": args.profile, "error": error.code}))
        raise SystemExit(1) from None
    except Exception as error:  # noqa: BLE001 -- 工具边界只输出类型，避免账户和驱动参数外泄。
        print(json.dumps({"profile": args.profile, "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
