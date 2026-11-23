"""会话摘要的结构化合同；覆盖边界由服务端保存，不由模型输出决定。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from chainscope_research.contracts.common import Contract


class SummaryItem(Contract):
    """一条带来源和确定性标记的压缩信息；不赋予数据权限。"""

    text: Annotated[str, Field(min_length=1, max_length=1200)]
    source_message_ids: Annotated[tuple[UUID, ...], Field(min_length=1, max_length=16)]
    certainty: Literal["user_confirmed", "assistant_suggestion", "unverified"]


class ExactReference(Contract):
    """必须在来源原文或上一摘要中逐字出现的实体、时间或数值。"""

    value: Annotated[str, Field(min_length=1, max_length=256)]
    source_message_id: UUID


class SummaryDocument(Contract):
    """模型唯一允许输出的摘要结构；服务端另外检查来源范围和原文引用。"""

    goals: Annotated[tuple[SummaryItem, ...], Field(max_length=6)]
    constraints: Annotated[tuple[SummaryItem, ...], Field(max_length=6)]
    discussed: Annotated[tuple[SummaryItem, ...], Field(max_length=6)]
    open_questions: Annotated[tuple[SummaryItem, ...], Field(max_length=6)]
    exact_references: Annotated[tuple[ExactReference, ...], Field(max_length=16)]

    def items(self):
        """依次返回所有摘要项，供来源校验和原文补查复用，不改变快照。"""
        return (*self.goals, *self.constraints, *self.discussed, *self.open_questions)


def render_summary(document):
    """把已校验结构投影为紧凑模型背景；来源 UUID 留在 PG，避免追溯元数据抵消压缩收益。"""
    certainty = {
        "user_confirmed": "用户确认",
        "assistant_suggestion": "助手建议",
        "unverified": "未核实",
    }
    lines = []
    for label, items in (
        ("目标", document.goals),
        ("条件", document.constraints),
        ("已讨论", document.discussed),
        ("待解决", document.open_questions),
    ):
        for item in items:
            lines.append(f"{label}（{certainty[item.certainty]}）：{item.text}")
    for reference in document.exact_references:
        if not any(reference.value in line for line in lines):
            lines.append(f"原文标识：{reference.value}")
    return "\n".join(lines)
