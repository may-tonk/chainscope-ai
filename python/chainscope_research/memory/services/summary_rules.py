"""摘要的纯来源规则：Agent 生成与存储提交共用，合法 JSON 不代表来源可信。"""

import json
import re

from pydantic import ValidationError

from chainscope_research.memory.contracts.summaries import SummaryDocument
from chainscope_research.memory.storage.conversations import MemoryStoreError


def validate_summary(raw, snapshot):
    """验证结构、来源范围、用户确认来源及实体逐字引用，不读写数据库。"""
    try:
        document = SummaryDocument.model_validate_json(raw)
    except ValidationError:
        raise MemoryStoreError("SUMMARY_OUTPUT_INVALID") from None
    previous = snapshot["previous_summary"]
    old = (
        SummaryDocument.model_validate_json(json.dumps(previous)) if previous else None
    )
    originals = {row["message_id"]: row["content"] for row in snapshot["messages"]}
    allowed = set(originals)
    confirmed = {
        row["message_id"] for row in snapshot["messages"] if row["role"] == "user"
    }
    if old:
        for item in old.items():
            allowed.update(str(value) for value in item.source_message_ids)
            if item.certainty == "user_confirmed":
                confirmed.update(str(value) for value in item.source_message_ids)
    if not document.items() and not document.exact_references:
        raise MemoryStoreError("SUMMARY_OUTPUT_EMPTY")
    for item in document.items():
        sources = {str(value) for value in item.source_message_ids}
        if not sources <= allowed or (
            item.certainty == "user_confirmed" and not sources <= confirmed
        ):
            raise MemoryStoreError("SUMMARY_SOURCE_INVALID")
        evidence = "\n".join(originals.get(value, "") for value in sources)
        if old:
            evidence += "\n" + "\n".join(
                entry.text
                for entry in old.items()
                if sources.intersection(
                    str(value) for value in entry.source_message_ids
                )
            )
        # 身份样式的十六进制字符串必须出现在相应来源，不能悄悄改换链上对象。
        if any(
            value not in evidence
            for value in re.findall(r"0x[0-9a-fA-F]{40,64}\b", item.text)
        ):
            raise MemoryStoreError("SUMMARY_ENTITY_CHANGED")
    previous_refs = (
        {(str(ref.source_message_id), ref.value) for ref in old.exact_references}
        if old
        else set()
    )
    for ref in document.exact_references:
        identity = str(ref.source_message_id)
        if (
            ref.value not in originals.get(identity, "")
            and (identity, ref.value) not in previous_refs
        ):
            raise MemoryStoreError("SUMMARY_ENTITY_CHANGED")
    return document
