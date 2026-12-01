"""提取业务事务：冻结用户原文、筛查候选、提交作业和跨会话记忆。"""

import re
from uuid import uuid5

from chainscope_research.memory.contracts.common import MemoryUserContext
from chainscope_research.memory.contracts.memories import (
    AddDecision,
    CandidateBatch,
    DecisionBatch,
    MemorySourceTurn,
    NoopDecision,
    UpdateDecision,
)
from chainscope_research.memory.services.decision_rules import (
    validate_decision_batch,
    validate_source_evidence,
)
from chainscope_research.memory.services.long_term_memory import (
    FINGERPRINT_VERSION,
    LongTermMemoryService,
    _fingerprint,
)
from chainscope_research.memory.storage.conversations import MemoryStoreError

# 只认独立地址，交易哈希中的前 40 位不能伪装成地址证据。
_EVM_ADDRESS = re.compile(r"(?<![0-9a-z])0x[0-9a-f]{40}(?![0-9a-z])")
_CHAIN_NAMES = {
    "bsc": ("bnb smart chain", "币安智能链"),
    "ethereum": ("eth", "以太坊"),
}


def _chain_in_quotes(chain: str, quotes: str) -> bool:
    """只接受引文中的明确链名或固定别名，避免为裸地址推断所属链。"""
    names = (chain, *_CHAIN_NAMES.get(chain, ()))
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", quotes)
        for name in names
    )


class MemoryExtractionService:
    """编排可信来源和短事务；网络调用在图内执行，事务中只访问 PG。"""

    def __init__(self, jobs, memories: LongTermMemoryService, work):
        """接收已领取作业、共享连接池及长期记忆服务；身份从作业读取。"""
        self.jobs, self.memories, self.work = jobs, memories, work
        self.store = memories.store
        self.context = MemoryUserContext(
            user_id=work["user_id"], memory_generation=work["memory_generation"]
        )

    def source(self):
        """回读唯一冻结的用户消息，在接触供应商前核对账户代次。"""
        with self.store.memory_transaction(read_only=True) as connection:
            self.memories._check_scope(connection, self.context)
            return self.jobs.source(connection, self.context, self.work)

    def prepare(self, candidates: CandidateBatch, message):
        """在一致 PG 快照中核对证据、抑制和索引进度，返回待检索候选及基准序号。"""
        with self.store.memory_transaction(read_only=True) as connection:
            self.memories._check_scope(connection, self.context)
            revision = self.store.memory_revision(connection, self.context)
            skipped, stable = [], []
            for fact in candidates.facts:
                validate_source_evidence(
                    fact, (message,), latest_user_message_id=message.message_id
                )
                quotes = " ".join(item.quote for item in fact.evidence).lower()
                addresses = set(_EVM_ADDRESS.findall(quotes))
                if any(
                    entity.address not in addresses
                    or not _chain_in_quotes(entity.chain, quotes)
                    for entity in fact.content.metadata.entities
                ):
                    raise ValueError("链地址实体必须可定位到本轮证据")
                reason = (
                    fact.scope.upper()
                    if fact.scope != "stable"
                    else self._skip_fingerprint(connection, fact.content)
                )
                if reason:
                    skipped.append(
                        NoopDecision(
                            action="NOOP", candidate_id=fact.candidate_id, reason=reason
                        )
                    )
                else:
                    stable.append(fact)
            if stable:
                self.store.require_current_index(connection, self.context)
            return revision, CandidateBatch(facts=tuple(stable)), tuple(skipped)

    def _skip_fingerprint(self, connection, content, *, exclude=None):
        """返回精确重复或抑制的安全码，其他存储故障仍让整个作业失败。"""
        try:
            self.store.check_fingerprint(
                connection,
                self.context,
                _fingerprint(content),
                FINGERPRINT_VERSION,
                exclude_memory=exclude,
            )
        except MemoryStoreError as error:
            if error.code in {"MEMORY_SUPPRESSED", "MEMORY_DUPLICATE"}:
                return error.code
            raise
        return None

    def commit(
        self,
        revision,
        source,
        candidates: CandidateBatch,
        batch: DecisionBatch,
        targets,
        *,
        empty_reason,
    ):
        """按账户、代次、会话、作业、目标顺序校验，在一个事务内写入全部结果。"""
        validate_decision_batch(
            candidates, batch, context=self.context, targets=targets
        )
        facts = {fact.candidate_id: fact for fact in candidates.facts}
        with self.store.memory_transaction() as connection:
            self.memories._check_scope(connection, self.context, lock=True)
            message = self.jobs.source(connection, self.context, self.work, lock=True)
            work = self.jobs._lease(
                connection, "extract", self.work["job_id"], self.work["lease_token"]
            )
            if message != source:
                raise MemoryStoreError("EXTRACTION_SOURCE_CHANGED")
            if (
                revision is not None
                and self.store.memory_revision(connection, self.context) != revision
            ):
                raise MemoryStoreError("EXTRACTION_REVISION_CHANGED")
            # 业务更新可能影响同批后续项，先锁定全部更新目标及其来源时间。
            previous = {}
            for decision in batch.decisions:
                if isinstance(decision, UpdateDecision):
                    record = self.memories._head(
                        connection, self.context, decision.target
                    )
                    previous[decision.candidate_id] = (
                        record,
                        self.store.version_source_time(connection, record),
                    )

            outcomes = []
            for decision in batch.decisions:
                item = {"candidate_id": decision.candidate_id, "action": "NOOP"}
                if isinstance(decision, NoopDecision):
                    # 只允许固定系统原因进入作业记录，模型自由文本可能包含用户原话。
                    item["reason"] = (
                        decision.reason
                        if decision.reason
                        in {
                            "TEMPORARY",
                            "UNCERTAIN",
                            "MEMORY_SUPPRESSED",
                            "MEMORY_DUPLICATE",
                        }
                        else "MODEL_NOOP"
                    )
                else:
                    fact = facts[decision.candidate_id]
                    if decision.content != fact.content:
                        raise ValueError("裁决不得增改提取正文和元数据")
                    target = (
                        decision.target
                        if isinstance(decision, UpdateDecision)
                        else None
                    )
                    reason = self._skip_fingerprint(
                        connection,
                        fact.content,
                        exclude=target.memory_id if target else None,
                    )
                    if target and not reason:
                        current, source_time = previous[decision.candidate_id]
                        if _fingerprint(current.content) == _fingerprint(fact.content):
                            reason = "MEMORY_DUPLICATE"
                        elif message.created_at < source_time:
                            reason = "OLDER_SOURCE"
                    if reason:
                        item["reason"] = reason
                    else:
                        result = self.memories._save_in_transaction(
                            connection,
                            self.context,
                            fact.content,
                            operation_id=uuid5(work["job_id"], fact.candidate_id),
                            source=MemorySourceTurn(
                                conversation_id=work["conversation_id"],
                                turn_id=work["source_turn_id"],
                                evidence=fact.evidence,
                            ),
                            target=target,
                        )
                        item = {
                            "candidate_id": decision.candidate_id,
                            "action": "ADD"
                            if isinstance(decision, AddDecision)
                            else "UPDATE",
                            "target": result.target.model_dump(mode="json"),
                        }
                outcomes.append(item)
            self.jobs.finish(
                connection,
                work,
                outcomes or [{"action": "NOOP", "reason": empty_reason}],
            )
        return outcomes
