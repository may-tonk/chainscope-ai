"""第九步验收：真实测试 PG 的本人管理接口、可控检索、取消和故障降级。"""

import asyncio
import json
import secrets
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from chainscope_research.memory.contracts.memories import MemoryContent
from chainscope_research.memory.services.turn_memory import TurnMemory, query_entities
from chainscope_research.memory.settings import load_memory_settings
from chainscope_research.memory.storage.conversations import MemoryStoreError
from webapp.api.cookies import COOKIE_NAME
from webapp.app import create_app
from webapp.core.app_config import AppConfig
from webapp.core.keys import AuthKeys
from webapp.core.settings import load_profile
from webapp.services.sessions import issue


def test_entries_api(memory_store):
    """只开网页功能，实际登录 Cookie 和 CSRF 下检验翻页、越权、重放和并发旧版。"""
    store, owner, other, _ = memory_store
    keys = AuthKeys(*(secrets.token_bytes(32) for _ in range(4)))
    origin = "https://testserver"
    settings = store.settings.model_copy(
        update={
            "turn_memory": store.settings.turn_memory.model_copy(
                update={"enabled": True}
            ),
            "summary": store.settings.summary.model_copy(update={"enabled": False}),
            "checkpoint": store.settings.checkpoint.model_copy(
                update={"enabled": False}
            ),
        }
    )
    app = create_app(
        engine=store.engine,
        keys=keys,
        config=AppConfig("development", (origin,), ("testserver",), "console"),
        memory_settings=settings,
        memory_profile=load_profile("test"),
    )
    service = app.state.memory_chat.memories

    def add(ctx, text, category="preference"):
        """只使用本例账号预置记忆；验证网页功能与自动提取开关独立。"""
        return service.add(
            ctx, MemoryContent(text=text, category=category), operation_id=uuid4()
        ).target.memory_id

    target = add(owner, "偏好一")
    add(owner, "偏好二")
    add(owner, "背景", "research_background")
    foreign = add(other, "其他人的记忆")
    path = "/api/memory/entries"
    with store.engine.begin() as conn:
        session = issue(conn, keys, "user", owner.user_id, 1)
    headers = {"Origin": origin, "X-CSRF-Token": session.csrf_token}
    with TestClient(app, base_url=origin) as client:
        assert client.get(path).status_code == 401
        client.cookies.set(COOKIE_NAME, session.token)
        first = client.get(path, params={"limit": 1, "category": "preference"}).json()
        last = client.get(
            path,
            params={
                "limit": 1,
                "category": "preference",
                "after": first["next_cursor"],
            },
        ).json()
        assert last["next_cursor"] is None and first["entries"][0] != last["entries"][0]
        assert len(client.get(path).json()["entries"]) == 3
        url = f"{path}/{target}"
        assert client.get(f"{path}/{foreign}").status_code == 404
        data = {
            "expected_version": 1,
            "operation_id": str(uuid4()),
            "content": {"category": "focus", "text": "更正内容"},
        }
        assert client.post(url + "/correct", json=data).status_code == 403
        assert (
            client.post(
                f"{path}/{foreign}/correct", headers=headers, json=data
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"{path}/{foreign}/delete",
                headers=headers,
                json={k: v for k, v in data.items() if k != "content"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                url + "/correct",
                headers=headers,
                json={**data, "user_id": str(other.user_id)},
            ).status_code
            == 400
        )
        assert (
            client.post(url + "/correct", headers=headers, json=data).json()["target"][
                "version"
            ]
            == 2
        )
        assert client.post(url + "/correct", headers=headers, json=data).json()[
            "replayed"
        ]
        assert (
            client.post(
                url + "/correct",
                headers=headers,
                json={**data, "content": {"category": "focus", "text": "新请求"}},
            ).status_code
            == 409
        )
        detail = client.get(url).json()
        assert detail["sources"] == [] and detail["entry"]["origin"] == "manual"
        delete = {"operation_id": str(uuid4()), "expected_version": 1}
        assert (
            client.post(url + "/delete", headers=headers, json=delete).status_code
            == 409
        )
        delete["expected_version"] = 2
        assert (
            client.post(url + "/delete", headers=headers, json=delete).status_code
            == 200
        )
        assert client.post(url + "/delete", headers=headers, json=delete).json()[
            "replayed"
        ]
        assert client.get(url).status_code == 404
        assert len(client.get(path).json()["entries"]) == 2


def test_query_selection_and_limits():
    """显式配对、长问题、单通道弱命中与正文预算；不会把裸地址猜成 BSC。"""
    address = "0x" + "fa" * 20
    assert not query_entities("address: " + address)
    assert query_entities("链 56，合约 " + address) == query_entities(
        "BSC 地址 " + address
    )
    assert query_entities("ethereum:" + address) != query_entities("BSC地址" + address)
    hits = []

    class Reader:
        settings = SimpleNamespace(max_entities=4)

        def search(self, ctx, query, **options):
            """检查送入检索端的数据界限。"""
            assert (
                ctx == "owner"
                and len(query) <= 2000
                and options["min_semantic_score"] > 0
            )
            return hits

    loader = TurnMemory(
        SimpleNamespace(context=lambda x: x),
        lambda: nullcontext(Reader()),
        load_memory_settings().turn_memory,
    )
    for channel in ["bm25", "semantic"]:
        content = MemoryContent(text=channel, category="preference")
        hits.append(
            SimpleNamespace(
                channels=(channel,), record=SimpleNamespace(content=content)
            )
        )
    result = json.loads(loader.select("owner", "测试" * 2000, 2000))
    assert [item["text"] for item in result["entries"]] == ["semantic"]
    assert loader.select("owner", "短问题", 2) == ""


@pytest.mark.asyncio
async def test_timeout_and_scope_failure(monkeypatch):
    """超时后线程继续占槽，后续请求不排队；失效身份不能静默降级。"""
    done = Event()
    cfg = load_memory_settings().turn_memory.model_copy(
        update={"timeout_seconds": 0.05, "parallelism": 1}
    )
    loader = TurnMemory(None, None, cfg)
    monkeypatch.setattr(loader, "select", lambda *args: done.wait(1))
    try:
        for _ in range(2):
            assert "unavailable" in await loader.load(uuid4(), "测试", 2000)
        assert len(loader.active) == 1
    finally:
        done.set()
        await asyncio.gather(*loader.active)

    def denied(*args):
        """模拟 PG 对失效代次的拒绝。"""
        raise MemoryStoreError("MEMORY_GENERATION_CONFLICT")

    monkeypatch.setattr(loader, "select", denied)
    with pytest.raises(MemoryStoreError, match="MEMORY_GENERATION_CONFLICT"):
        await loader.load(uuid4(), "测试", 2000)
