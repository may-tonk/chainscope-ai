"""验证 mem0003 的 PostgreSQL 约束、级联和清理登记。

使用真实运行账号和随机用户，所有新增业务行留在外层事务，测试结束回滚。
这些用例只验证结构，不调用长期记忆服务、模型或索引。
"""

from hashlib import sha256
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from chainscope_research.memory.contracts.common import MemoryVersionReference


@pytest.fixture
def migration_rows(memory_engines):
    """在 mem0003 中构造一条来源完整的记忆和另一账号的消息，返回连接及随机编号。"""
    _, runtime = memory_engines
    with runtime.connect() as connection, connection.begin() as transaction:
        if (
            connection.exec_driver_sql(
                "SELECT version_num FROM research.memory_alembic_version"
            ).scalar_one()
            != "mem0003"
        ):
            pytest.skip("requires the mem0003 test schema")
        try:
            ids = {
                name: uuid4()
                for name in (
                    "user",
                    "other",
                    "memory",
                    "operation",
                    "conversation",
                    "message",
                )
            }
            ids["point"] = MemoryVersionReference(
                memory_id=ids["memory"], version=1
            ).point_id
            ids["digest"] = sha256(b"mem0003 fixture").digest()
            ids["other_conversation"], ids["other_message"] = _source(
                connection, ids["other"]
            )
            _source(connection, ids["user"], ids["conversation"], ids["message"])
            _sql(
                connection,
                "INSERT INTO research.memory_user_state (user_id) VALUES (:user)",
                ids,
            )
            _sql(
                connection,
                """INSERT INTO research.memories
                (memory_id,user_id,memory_generation,current_version) VALUES (:memory,:user,0,1)""",
                ids,
            )
            _sql(
                connection,
                """INSERT INTO research.memory_versions
                (memory_id,version,user_id,memory_generation,status,content,category,
                 origin,content_fingerprint,operation_id,operation_digest,point_id)
                VALUES (:memory,1,:user,0,'active','mem0003 fixture','preference',
                        'automatic',:digest,:operation,:digest,:point)""",
                ids,
            )
            yield connection, ids
        finally:
            transaction.rollback()


def _sql(connection, statement, values):
    """执行本用例内的固定 SQL，UUID 和数据按参数绑定，返回语句结果。"""
    return connection.execute(sa.text(statement), values)


def _source(connection, owner, conversation=None, message=None):
    """为指定的虚构用户插入一条旧结构的用户消息，返回会话和消息的正式编号。"""
    values = {
        "user": owner,
        "email": f"mem0003-constraints-{owner.hex}@example.invalid",
        "conversation": conversation or uuid4(),
        "message": message or uuid4(),
        "turn": uuid4(),
        "request": uuid4(),
    }
    for statement in (
        """INSERT INTO public.app_users (user_id,email,email_key,password_hash,email_verified_at,password_changed_at)
            VALUES (:user,:email,:email,'fixture-not-a-login-hash',now(),now())""",
        """INSERT INTO research.conversations (conversation_id,user_id,title)
            VALUES (:conversation,:user,'mem0003 fixture')""",
        """INSERT INTO research.conversation_turns
            (turn_id,conversation_id,client_request_id,base_revision,request_revision,status)
            VALUES (:turn,:conversation,:request,1,2,'queued')""",
        """INSERT INTO research.conversation_messages
            (message_id,conversation_id,turn_id,sequence,role,status,content)
            VALUES (:message,:conversation,:turn,1,'user','completed','mem0003 fixture')""",
    ):
        _sql(connection, statement, values)
    return values["conversation"], values["message"]


def _insert_source(connection, ids, ordinal, conversation, message):
    """绑定一个消息引用。延迟外键可在提交前强制检查来源的会话归属。"""
    _sql(
        connection,
        """INSERT INTO research.memory_sources
        (memory_id,version,user_id,memory_generation,source_ordinal,source_conversation_id,
         source_message_id,source_sequence,quote_start,quote_end)
        VALUES (:memory,1,:user,0,:ordinal,:conversation,:message,1,0,7)""",
        {**ids, "ordinal": ordinal, "conversation": conversation, "message": message},
    )


def test_mem0003_source_ownership_and_conversation_deletion(migration_rows):
    """跨账户原文引用触发外键错误。删除本会话仅清空来源定位，记忆版本仍在。"""
    connection, ids = migration_rows
    _insert_source(connection, ids, 1, ids["conversation"], ids["message"])
    with pytest.raises(IntegrityError), connection.begin_nested():
        _insert_source(
            connection, ids, 2, ids["other_conversation"], ids["other_message"]
        )
        connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")

    _sql(
        connection,
        "DELETE FROM research.conversations WHERE conversation_id=:conversation",
        ids,
    )
    connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
    assert _sql(
        connection,
        """SELECT source_conversation_id,source_message_id,source_sequence
        FROM research.memory_sources WHERE memory_id=:memory""",
        ids,
    ).one() == (None, None, None)
    assert _sql(
        connection,
        """SELECT version,status FROM research.memory_versions
        WHERE memory_id=:memory""",
        ids,
    ).one() == (1, "active")


def test_mem0003_version_and_outbox_constraints(migration_rows):
    """拒绝缺失当前版本、第二个有效版本、错代次、非法地址及不完整租约。"""
    connection, ids = migration_rows
    for statement in (
        "UPDATE research.memories SET current_version=2 WHERE memory_id=:memory",
        """INSERT INTO research.memory_versions
            (memory_id,version,user_id,memory_generation,supersedes_version,status,content,category,
             origin,content_fingerprint,operation_id,operation_digest,point_id)
            VALUES (:memory,2,:user,0,1,'active','a second active version','preference',
                    'manual',:digest,gen_random_uuid(),:digest,gen_random_uuid())""",
        """INSERT INTO research.memory_entities (memory_id,version,user_id,memory_generation,chain,address)
            VALUES (:memory,1,:user,1,'bsc','0x' || repeat('0',40))""",
        """INSERT INTO research.memory_entities (memory_id,version,user_id,memory_generation,chain,address)
            VALUES (:memory,1,:user,0,'bsc','0x' || repeat('A',40))""",
        """INSERT INTO research.memory_index_outbox
            (user_id,memory_generation,memory_id,version,point_id,operation,status,attempt_count,lease_token)
            VALUES (:user,0,:memory,1,:point,'upsert','processing',1,gen_random_uuid())""",
    ):
        with pytest.raises(IntegrityError), connection.begin_nested():
            _sql(connection, statement, ids)
            connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
    connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
    assert (
        _sql(
            connection,
            "SELECT current_version FROM research.memories WHERE memory_id=:memory",
            ids,
        ).scalar_one()
        == 1
    )


def test_mem0003_account_deletion_keeps_purge_target(migration_rows):
    """账户级联清除私人业务数据，索引待办留下准确的旧版本 Point ID。"""
    connection, ids = migration_rows
    _insert_source(connection, ids, 1, ids["conversation"], ids["message"])
    for statement in (
        """INSERT INTO research.memory_entities (memory_id,version,user_id,memory_generation,chain,address)
            VALUES (:memory,1,:user,0,'bsc','0x' || repeat('0',40))""",
        "UPDATE research.memory_versions SET status='deleted_by_user' WHERE memory_id=:memory",
        """INSERT INTO research.memory_tombstones
            (memory_id,deleted_version,user_id,memory_generation,operation_id,operation_digest)
            VALUES (:memory,1,:user,0,gen_random_uuid(),:digest)""",
        """INSERT INTO research.memory_suppressions
            (memory_id,deleted_version,user_id,memory_generation,content_fingerprint)
            VALUES (:memory,1,:user,0,:digest)""",
        """INSERT INTO research.memory_index_outbox (user_id,memory_generation,memory_id,version,point_id,operation)
            VALUES (:user,0,:memory,1,:point,'tombstone')""",
        "DELETE FROM public.app_users WHERE user_id=:user",
    ):
        _sql(connection, statement, ids)
    connection.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
    for table in (
        "memory_user_state",
        "memories",
        "memory_versions",
        "memory_sources",
        "memory_entities",
        "memory_tombstones",
        "memory_suppressions",
    ):
        assert not _sql(
            connection,
            f"SELECT EXISTS (SELECT 1 FROM research.{table} WHERE user_id=:user)",
            ids,
        ).scalar_one()
    assert _sql(
        connection,
        """SELECT operation, status, point_id FROM research.memory_index_outbox
        WHERE user_id=:user AND memory_id=:memory""",
        ids,
    ).one() == ("purge", "pending", ids["point"])
