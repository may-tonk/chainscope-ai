"""按完成轮次登记提取、冻结来源定位，并在调用方事务内提交执行结果。"""

import json
from hashlib import sha256
from uuid import uuid4

import sqlalchemy as sa

from chainscope_research.memory.contracts.conversations import MessageRecord
from chainscope_research.memory.storage.conversations import MemoryStoreError, _record
from chainscope_research.memory.storage.jobs import JobStore
from chainscope_research.memory.storage.tables import messages


def _digest(content: str) -> str:
    """返回原文的 SHA-256，持久作业只保存定位和校验值。"""
    return sha256(content.encode("utf-8")).hexdigest()


class ExtractionJobStore(JobStore):
    """使用现有会话池与租约规则，Redis 无法指定待提取的消息。"""

    def enqueue(self, connection, context, conversation_id, turn_id):
        """加入已经持有会话锁的终态事务；用当时的真实记忆代次绑定作业。"""
        message = self._source_message(connection, conversation_id, turn_id)
        snapshot = {"message_id": str(message.message_id), "sequence": message.sequence}
        connection.execute(
            sa.text("""INSERT INTO research.memory_jobs
                (job_id,user_id,conversation_id,kind,memory_generation,source_turn_id,
                 source_snapshot,source_digest,max_attempts,max_provider_calls)
                VALUES(:id,:uid,:cid,'extract_memory',COALESCE((
                    SELECT memory_generation FROM research.memory_user_state WHERE user_id=:uid
                ),0),:turn,CAST(:snapshot AS jsonb),:digest,:attempts,:calls)
                ON CONFLICT (conversation_id,source_turn_id,user_id,memory_generation)
                WHERE kind='extract_memory' DO NOTHING"""),
            {
                "id": uuid4(),
                "uid": context.user_id,
                "cid": conversation_id,
                "turn": turn_id,
                "snapshot": json.dumps(snapshot),
                "digest": _digest(message.content),
                "attempts": self.settings.jobs.max_attempts,
                "calls": self.settings.extraction.max_provider_calls,
            },
        )

    def _source_message(self, connection, conversation_id, turn_id) -> MessageRecord:
        """按会话、轮次和固定 user 角色读取唯一可信消息。"""
        row = (
            connection.execute(
                sa.select(messages).where(
                    messages.c.conversation_id == conversation_id,
                    messages.c.turn_id == turn_id,
                    messages.c.role == "user",
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise MemoryStoreError("EXTRACTION_SOURCE_CHANGED")
        return _record(MessageRecord, row)

    def source(self, connection, context, work, *, lock=False) -> MessageRecord:
        """重查会话权限、轮次终态和内容摘要，提取和提交共用同一规则。"""
        self._conversation(connection, context, work["conversation_id"], lock=lock)
        turn = self._turn(connection, work["conversation_id"], work["source_turn_id"])
        message = self._source_message(
            connection, work["conversation_id"], turn["turn_id"]
        )
        if (
            turn["status"] != "completed"
            or work["source_snapshot"]
            != {
                "message_id": str(message.message_id),
                "sequence": message.sequence,
            }
            or work["source_digest"] != _digest(message.content)
        ):
            raise MemoryStoreError("EXTRACTION_SOURCE_CHANGED")
        return message

    def finish(self, connection, work, outcomes: list[dict]) -> None:
        """业务版本、索引事件和脱敏结果共用调用方事务，避免重复执行已提交写入。"""
        connection.execute(
            sa.text("""UPDATE research.memory_jobs SET status='succeeded',
                extraction_result=CAST(:outcomes AS jsonb),lease_token=NULL,worker_id=NULL,
                lease_expires_at=NULL,last_error_code=NULL,updated_at=clock_timestamp()
                WHERE job_id=:id"""),
            {"id": work["job_id"], "outcomes": json.dumps(outcomes)},
        )

    def cancel_extraction(self, identifier, token, code) -> None:
        """来源或代次失效时终止当前资格；级联删除和旧租约由通用校验处理。"""
        with self._transaction() as connection:
            self._lease(connection, "extract", identifier, token)
            connection.execute(
                sa.text("""UPDATE research.memory_jobs SET status='cancelled',
                    lease_token=NULL,worker_id=NULL,lease_expires_at=NULL,
                    last_error_code=:code,updated_at=clock_timestamp() WHERE job_id=:id"""),
                {"id": identifier, "code": code},
            )
