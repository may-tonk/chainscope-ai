"""摘要来源快照、版本比较与作业登记；原文始终保留在消息表。"""

import hashlib
import json
import math
from contextlib import nullcontext
from uuid import uuid4

import sqlalchemy as sa

from chainscope_research.memory.contracts.summaries import (
    SummaryDocument,
    render_summary,
)
from chainscope_research.memory.storage.conversations import MemoryStoreError
from chainscope_research.memory.storage.jobs import JobStore


def estimated_tokens(texts):
    """按 UTF-8 字节保守估算水位；只用于预算预判，不声称为真实计费 Token。"""
    values = list(texts)
    return (
        math.ceil(sum(len(value.encode("utf-8")) for value in values) / 3)
        + len(values) * 12
    )


def snapshot_digest(snapshot):
    """摘要来源采用规范 JSON 哈希，任务恢复时不会悄悄换成另一批消息。"""
    return hashlib.sha256(
        json.dumps(
            snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


class SummaryStore(JobStore):
    """基于现有 PG 运行池提供摘要业务，不让模型选择用户或覆盖边界。"""

    def _latest(self, connection, conversation_id):
        """返回已验证的最新版本；旧格式不静默当成可信结构化摘要。"""
        row = (
            connection.execute(
                sa.text("""SELECT * FROM research.conversation_summaries
            WHERE conversation_id=:cid ORDER BY version DESC LIMIT 1"""),
                {"cid": conversation_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        result = dict(row)
        if result["document"] is None or result["schema_version"] != 1:
            raise MemoryStoreError("SUMMARY_UNSUPPORTED")
        document = SummaryDocument.model_validate_json(json.dumps(result["document"]))
        result["document"] = document.model_dump(mode="json")
        result["content"] = render_summary(document)
        if len(result["content"]) > 20000:
            raise MemoryStoreError("SUMMARY_OUTPUT_TOO_LARGE")
        return result

    def read_context(self, context, conversation_id):
        """在同一读取事务取摘要及其后的消息；多取一条用于发现上下文仍需压缩。"""
        with self._transaction() as connection:
            self._conversation(connection, context, conversation_id)
            latest = self._latest(connection, conversation_id)
            rows = list(
                connection.execute(
                    sa.text("""SELECT * FROM research.conversation_messages
                WHERE conversation_id=:cid AND sequence>:after ORDER BY sequence LIMIT :limit"""),
                    {
                        "cid": conversation_id,
                        "after": latest["covered_until_sequence"] if latest else 0,
                        "limit": self.settings.history.max_context_messages + 1,
                    },
                ).mappings()
            )
            return latest, [dict(row) for row in rows]

    def enqueue(
        self,
        context,
        conversation_id,
        *,
        force=False,
        retain_turns=None,
        connection=None,
    ):
        """按完整终态轮次登记冻结来源；同会话已有活动任务时合并触发，不重复建模。

        允许调用方传入终态事务，使消息完成和摘要任务一起提交。紧急压缩只改变选择窗口，
        不截断消息；来源批次过大时按完整轮次分批推进。
        """
        if not self.settings.summary.enabled:
            return None
        with (
            nullcontext(connection)
            if connection is not None
            else self._transaction() as conn
        ):
            self._conversation(conn, context, conversation_id, lock=True)
            existing = conn.execute(
                sa.text("""SELECT job_id FROM research.memory_jobs WHERE conversation_id=:cid
                AND kind='summarize_session' AND status IN ('pending','running','retry_wait') LIMIT 1"""),
                {"cid": conversation_id},
            ).scalar_one_or_none()
            if existing:
                return existing
            latest = self._latest(conn, conversation_id)
            after = latest["covered_until_sequence"] if latest else 0
            rows = list(
                conn.execute(
                    sa.text("""SELECT m.* FROM research.conversation_messages m
                JOIN research.conversation_turns t ON t.turn_id=m.turn_id
                WHERE m.conversation_id=:cid AND m.sequence>:after
                    AND t.status IN ('completed','stopped','failed')
                ORDER BY m.sequence LIMIT :limit"""),
                    {
                        "cid": conversation_id,
                        "after": after,
                        "limit": max(2, self.settings.history.max_page_size // 2 * 2),
                    },
                ).mappings()
            )
            groups = []
            for row in rows:
                if not groups or groups[-1][0]["turn_id"] != row["turn_id"]:
                    groups.append([])
                groups[-1].append(row)
            groups = [
                group
                for group in groups
                if len(group) == 2 and group[-1]["role"] == "assistant"
            ]
            texts = [
                row["content"]
                for group in groups
                for row in group
                if row["role"] == "user" or row["status"] == "completed"
            ]
            limits = self.settings.summary
            if (
                not force
                and len(groups) <= limits.trigger_turns
                and estimated_tokens(texts) < limits.trigger_tokens
            ):
                return None
            retain = limits.retain_turns if retain_turns is None else retain_turns
            candidates = groups[: max(0, len(groups) - retain)]
            selected, size = [], 0
            for group in candidates:
                length = sum(
                    len(row["content"])
                    for row in group
                    if row["role"] == "user" or row["status"] == "completed"
                )
                if size + length > limits.source_characters:
                    break
                selected.extend(group)
                size += length
            if not selected:
                if candidates and force:
                    raise MemoryStoreError("SUMMARY_SOURCE_TOO_LARGE")
                return None
            boundary = selected[-1]
            # 失败或停止的助手原文不作为摘要来源；用户要求仍进入输入，状态另行记录。
            source = [
                {
                    "message_id": str(row["message_id"]),
                    "role": row["role"],
                    "status": row["status"],
                    "content": row["content"],
                }
                for row in selected
                if row["role"] == "user" or row["status"] == "completed"
            ]
            snapshot = {
                "schema_version": 1,
                "previous_summary": latest["document"] if latest else None,
                "messages": source,
                "covered_from_sequence": after,
                "covered_until_sequence": boundary["sequence"],
            }
            identifier = uuid4()
            row = conn.execute(
                sa.text("""INSERT INTO research.memory_jobs
                (job_id,user_id,conversation_id,kind,based_on_version,covered_until_message_id,
                 covered_until_sequence,source_digest,source_snapshot,max_attempts,max_provider_calls)
                VALUES(:id,:uid,:cid,'summarize_session',:base,:mid,:seq,:digest,CAST(:snapshot AS jsonb),:attempts,:calls)
                ON CONFLICT(conversation_id,based_on_version,covered_until_sequence) DO NOTHING RETURNING job_id"""),
                {
                    "id": identifier,
                    "uid": context.user_id,
                    "cid": conversation_id,
                    "base": latest["version"] if latest else 0,
                    "mid": boundary["message_id"],
                    "seq": boundary["sequence"],
                    "digest": snapshot_digest(snapshot),
                    "snapshot": json.dumps(snapshot),
                    "attempts": self.settings.jobs.max_attempts,
                    "calls": self.settings.jobs.max_provider_calls,
                },
            ).scalar_one_or_none()
            return row

    def commit(self, work, document, *, model_name, prompt_version):
        """租约、基础版本和来源同时有效才提交；摘要和任务成功在一个短事务内完成。"""
        from chainscope_research.memory.contracts.common import MemoryUserContext

        context = MemoryUserContext(
            user_id=work["user_id"], memory_generation=work["memory_generation"]
        )
        with self._transaction() as connection:
            self._conversation(connection, context, work["conversation_id"], lock=True)
            current_job = self._lease(
                connection, "summary", work["job_id"], work["lease_token"]
            )
            latest = self._latest(connection, work["conversation_id"])
            if (latest["version"] if latest else 0) != work["based_on_version"]:
                connection.execute(
                    sa.text("""UPDATE research.memory_jobs SET status='cancelled',lease_token=NULL,
                    worker_id=NULL,lease_expires_at=NULL,last_error_code='SUMMARY_SUPERSEDED' WHERE job_id=:id"""),
                    {"id": work["job_id"]},
                )
                return None
            snapshot = current_job["source_snapshot"]
            # 存储入口再次执行纯来源规则，避免未来其他调用方绕过 Agent 的输出校验。
            from chainscope_research.memory.services.summary_rules import (
                validate_summary,
            )

            document = validate_summary(document.model_dump_json(), snapshot)
            if snapshot_digest(snapshot) != work["source_digest"]:
                raise MemoryStoreError("SUMMARY_SOURCE_CHANGED")
            # 来源在任务建立时已冻结；再次读取原文验证引用，不采用模型声称的来源内容。
            for source in snapshot["messages"]:
                stored = (
                    connection.execute(
                        sa.text("""SELECT role,content,status FROM research.conversation_messages
                    WHERE conversation_id=:cid AND message_id=CAST(:mid AS uuid)"""),
                        {"cid": work["conversation_id"], "mid": source["message_id"]},
                    )
                    .mappings()
                    .one_or_none()
                )
                if stored is None or any(
                    stored[field] != source[field]
                    for field in ("role", "content", "status")
                ):
                    raise MemoryStoreError("SUMMARY_SOURCE_CHANGED")
            result = document.model_dump_json()
            compact = render_summary(document)
            if len(compact) > 20000:
                raise MemoryStoreError("SUMMARY_OUTPUT_TOO_LARGE")
            identifier = uuid4()
            connection.execute(
                sa.text("""INSERT INTO research.conversation_summaries
                (summary_id,conversation_id,version,based_on_version,covered_until_message_id,
                 covered_until_sequence,content,document,prompt_version,model_name,source_digest,job_id)
                VALUES(:id,:cid,:version,:base,:mid,:seq,:content,CAST(:document AS jsonb),:prompt,:model,:digest,:job)"""),
                {
                    "id": identifier,
                    "cid": work["conversation_id"],
                    "version": work["based_on_version"] + 1,
                    "base": work["based_on_version"],
                    "mid": work["covered_until_message_id"],
                    "seq": work["covered_until_sequence"],
                    "content": compact,
                    "document": result,
                    "prompt": prompt_version,
                    "model": model_name,
                    "digest": work["source_digest"],
                    "job": work["job_id"],
                },
            )
            connection.execute(
                sa.text("""UPDATE research.memory_jobs SET status='succeeded',lease_token=NULL,
                worker_id=NULL,lease_expires_at=NULL,last_error_code=NULL,updated_at=clock_timestamp()
                WHERE job_id=:id"""),
                {"id": work["job_id"]},
            )
            return identifier

    def candidates(self):
        """周期补漏只读取有限会话范围，阈值判断和真正去重仍在 enqueue 事务内。"""
        with self._transaction() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    sa.text("""SELECT c.user_id,c.conversation_id
                FROM research.conversations c WHERE c.status='active'
                AND NOT EXISTS(SELECT 1 FROM research.memory_jobs j WHERE j.conversation_id=c.conversation_id
                    AND j.kind='summarize_session' AND j.status IN ('pending','running','retry_wait'))
                AND NOT EXISTS(SELECT 1 FROM research.memory_jobs j WHERE j.conversation_id=c.conversation_id
                    AND j.kind='summarize_session' AND j.status='failed' AND j.updated_at>=c.updated_at)
                AND EXISTS(SELECT 1 FROM research.conversation_messages m JOIN research.conversation_turns t ON t.turn_id=m.turn_id
                    WHERE m.conversation_id=c.conversation_id AND t.status IN ('completed','stopped','failed')
                    AND m.sequence>COALESCE((SELECT max(s.covered_until_sequence) FROM research.conversation_summaries s
                        WHERE s.conversation_id=c.conversation_id),0)
                    HAVING count(DISTINCT t.turn_id)>:turns OR
                        COALESCE(sum(CASE WHEN m.role='user' OR m.status='completed' THEN octet_length(m.content) ELSE 0 END),0)/3.0+count(*)*12>=:tokens)
                ORDER BY c.updated_at LIMIT :limit"""),
                    {
                        "turns": self.settings.summary.trigger_turns,
                        "tokens": self.settings.summary.trigger_tokens,
                        "limit": self.settings.jobs.dispatch_batch,
                    },
                ).mappings()
            ]
