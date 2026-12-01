"""为前台回答选择本轮长期记忆。外部检索只接收当前问题，不上传对话历史。"""

import asyncio
import json
import logging
import re

from chainscope_research.memory.contracts.memories import EvmEntity
from chainscope_research.memory.errors import MemoryRetrievalError
from chainscope_research.memory.storage.conversations import MemoryStoreError

log = logging.getLogger("chainscope.memory.turn")
# 仅识别明确配对的链地址；避免把一段多链提问中的裸地址绑定给错误链。
_ADDRESS = r"(0x[0-9a-f]{40})(?![0-9a-f])"
_CHAIN = r"(?<![a-z0-9_-])(bsc|bnb|ethereum|eth|base|polygon|arbitrum|optimism|avalanche)(?![a-z0-9_-])"
_CHAIN_NAME = re.compile(_CHAIN, re.I)
_NAMED_PAIR = re.compile(
    _CHAIN
    + r"\s*(?:链上|链)?\s*(?:合约地址|合约|地址|address)?\s*[:：/]?\s*"
    + _ADDRESS,
    re.I,
)
_EXPLICIT_PAIR = re.compile(
    r"(?<![a-z0-9_-])([a-z][a-z0-9_-]{0,63})[:：]\s*" + _ADDRESS, re.I
)
# 网页选择器的正文格式为“链 56，合约 ...”；仅映射已知链 ID。
_COMPOSER_PAIR = re.compile(r"链\s*(56|1)\s*[,，]\s*合约\s*" + _ADDRESS, re.I)
_ALIASES = {"bnb": "bsc", "eth": "ethereum", "56": "bsc", "1": "ethereum"}


def query_entities(question):
    """解析明确的链地址配对，支持网页合约选择器；裸地址没有确定链。"""
    pairs = []
    for pattern in (_NAMED_PAIR, _EXPLICIT_PAIR, _COMPOSER_PAIR):
        for chain, address in pattern.findall(question):
            chain = chain.lower()
            if chain not in {"address", "contract", "wallet"}:
                pairs.append(
                    EvmEntity(chain=_ALIASES.get(chain, chain), address=address.lower())
                )
    return tuple(dict.fromkeys(pairs))


class TurnMemory:
    """每个网站实例共享并发额度；超时的线程实际退出后才归还名额。"""

    def __init__(self, memories, opener, settings):
        """注入连接工厂、可信 PG 服务和独立前台预算。"""
        self.memories, self.opener, self.settings = memories, opener, settings
        self.active = set()

    def select(self, owner, question, budget):
        """核对代次和当前版本，按相关性与字符预算选择完整事实。"""
        context = self.memories.context(owner)
        query = question.strip()[:2000]
        pairs = query_entities(question)
        chains = {pair.chain for pair in pairs}
        chains.update(
            _ALIASES.get(name.lower(), name.lower())
            for name in _CHAIN_NAME.findall(query)
        )
        with self.opener() as retriever:
            hits = retriever.search(
                context,
                query,
                entities=pairs[: retriever.settings.max_entities],
                min_semantic_score=self.settings.min_semantic_score,
            )
        entries = []
        result = ""
        for hit in hits:
            # 关键词单独命中可能只是通用词；确切链地址或达到向量门槛才进入上下文。
            if not {"entity", "semantic"}.intersection(hit.channels):
                continue
            item = hit.record.content.model_dump(mode="json")
            if (
                chains
                and item["metadata"]["chains"]
                and chains.isdisjoint(item["metadata"]["chains"])
            ):
                continue
            if pairs and item["metadata"]["entities"] and "entity" not in hit.channels:
                continue
            candidate = json.dumps(
                {"context_type": "long_term_memory", "entries": [*entries, item]},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if len(candidate) <= budget:
                entries.append(item)
                result = candidate
            if len(entries) >= self.settings.max_entries:
                break
        return result

    async def load(self, owner, question, remaining):
        """有界等待；超时、容量或下游服务问题标注不可用，权限和代次异常向上抛出。"""
        budget = min(remaining, self.settings.max_characters)
        unavailable = '{"context_type":"long_term_memory","status":"unavailable"}'
        if budget < len(unavailable):
            return ""
        if len(self.active) >= self.settings.parallelism:
            return unavailable
        task = asyncio.create_task(
            asyncio.to_thread(self.select, owner, question, budget)
        )
        self.active.add(task)

        def finished(done):
            """超时或断连的线程结束后释放名额，消费迟到的异常。"""
            self.active.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        try:
            return await asyncio.wait_for(
                asyncio.shield(task), self.settings.timeout_seconds
            )
        except MemoryStoreError as error:
            if error.code != "DATABASE_FAILURE":
                raise
        except (TimeoutError, MemoryRetrievalError):
            pass
        log.warning("turn memory lookup unavailable")
        return unavailable
