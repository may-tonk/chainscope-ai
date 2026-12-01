"""Memory 单次 JSON 模型装配；摘要和提取各自选择配置并独立累计调用预算。"""

import json
import os
from pathlib import Path

import yaml
from dotenv import dotenv_values
from openai import APIError
from pydantic import SecretStr

from chainscope_research.core.config_schema import ModelProfile
from chainscope_research.core.settings import UniqueKeyLoader
from chainscope_research.model.factory import (
    ModelCallError,
    build_client,
    classify_provider_error,
)


class SummaryModel:
    """一个异步 JSON 调用；无 SDK 重试、主决策校验或隐式备用调用。"""

    def __init__(self, profile, key, *, kind="summary"):
        """保存模型标识并创建客户端；构造不请求供应商。"""
        self.name = profile.model
        self.kind = kind
        self.client = build_client(profile, profile.decision, key)

    async def generate(self, messages):
        """返回完整 JSON 正文；思考内容不入摘要，截断结果拒绝提交。"""
        try:
            result = await self.client.ainvoke(
                messages, response_format={"type": "json_object"}
            )
        except APIError as error:
            raise classify_provider_error(error) from None
        if (
            not isinstance(result.content, str)
            or not result.content.strip()
            or result.response_metadata.get("finish_reason") == "length"
        ):
            raise ModelCallError(
                f"{self.kind.upper()}_MODEL_INVALID",
                "Memory 模型未返回完整有效内容。",
                True,
            )
        return result.content

    async def aclose(self):
        """每次作业结束回收 SDK 的同步/异步客户端，避免长期 Worker 累积连接。"""
        asynchronous = getattr(self.client, "root_async_client", None)
        synchronous = getattr(self.client, "root_client", None)
        if asynchronous is not None:
            await asynchronous.close()
        if synchronous is not None:
            synchronous.close()


def load_summary_model(root: Path):
    """按既有入口装配独立摘要模型。"""
    return load_memory_json_model(root, "summary")


def load_memory_json_model(root: Path, kind: str):
    """按任务装配模型，来源为已校验的模型配置和本地凭证。"""
    if kind not in {"summary", "extraction"}:
        raise ValueError("未知 Memory 模型类型")
    try:
        raw = yaml.load(
            (root / "config/memory/models.yaml").read_text(encoding="utf-8"),
            Loader=UniqueKeyLoader,
        )
        if not isinstance(raw, dict) or set(raw) != {"summary", "extraction"}:
            raise ValueError("无效模型登记")
        values = dict(raw[kind])
        if values.get("sdk_max_retries") != 0:
            raise ValueError("持久作业已负责重试")
        generation = values.pop("generation")
        profile = ModelProfile.model_validate_json(
            json.dumps({**values, "decision": generation, "response": generation})
        )
        environment = {**dotenv_values(root / ".env", interpolate=False), **os.environ}
        key = (environment.get(profile.api_key_env) or "").strip()
        if not key:
            raise ValueError("缺少 Memory 模型 Key")
        return SummaryModel(profile, SecretStr(key), kind=kind)
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
        raise ValueError(
            "请检查 config/memory/models.yaml 及其引用的模型凭证"
        ) from None
