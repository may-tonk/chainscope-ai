"""可选第九步浏览器闭环。使用随机测试账号、短期 HTTPS 和隔离 Qdrant 集合。"""

import base64
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dotenv import dotenv_values
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from chainscope_research.memory.retrieval import hybrid
from chainscope_research.memory.services.async_runtime import run_async
from chainscope_research.memory.storage.qdrant_index import (
    open_qdrant,
    prepare_collection,
)
from chainscope_research.memory.tasks import index
from chainscope_research.memory.tasks.summary import execute_job
from webapp.app import create_app
from webapp.core.app_config import AppConfig
from webapp.core.keys import AuthKeys
from webapp.core.settings import ROOT, load_profile
from webapp.services.sessions import issue


def certificate(folder):
    """一次性回环证书，浏览器只对本例签发的公钥放行。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            False,
        )
        .sign(key, hashes.SHA256())
    )
    pub, priv = folder / "cert.pem", folder / "key.pem"
    pub.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    priv.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    digest = hashlib.sha256(
        key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    ).digest()
    return pub, priv, base64.b64encode(digest).decode()


def test_memory_browser_roundtrip(memory_store, tmp_path, monkeypatch):
    """真实网页 A 创建→B 回答→人工更正→C 回答→删除→D 回答；索引滞后时额外验 PG。"""
    if os.environ.get("CHAINSCOPE_TEST_MEMORY_BROWSER") != "1":
        pytest.skip("requires explicit browser, live models and isolated Qdrant opt-in")
    base, owner, _, _ = memory_store
    profile = load_profile("test")
    settings = base.settings.model_copy(
        update={
            "turn_memory": base.settings.turn_memory.model_copy(
                update={"enabled": True}
            ),
            "extraction": base.settings.extraction.model_copy(update={"enabled": True}),
        }
    )
    keys = AuthKeys(*(secrets.token_bytes(32) for _ in range(4)))
    with base.engine.begin() as conn:
        version = conn.scalar(
            sa.text("SELECT auth_version FROM public.app_users WHERE user_id=:u"),
            {"u": owner.user_id},
        )
        cookie = issue(conn, keys, "user", owner.user_id, version).token
    service = hybrid.load_memory_service_settings(ROOT)
    name = service.qdrant.collection_prefix + "_m9_" + uuid4().hex
    isolated = service.model_copy(
        update={
            "qdrant": service.qdrant.model_copy(
                update={
                    "collections": service.qdrant.collections.model_copy(
                        update={"test": name}
                    )
                }
            )
        }
    )
    monkeypatch.setattr(hybrid, "load_memory_service_settings", lambda root: isolated)
    monkeypatch.setattr(index, "load_memory_service_settings", lambda root: isolated)
    private = dotenv_values(ROOT / ".env", interpolate=False)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        if private.get(key) and not os.environ.get(key):
            monkeypatch.setenv(key, private[key])

    def pending(sql):
        """仅选择本次随机用户的编号，绝不扫描执行共享测试库的其他作业。"""
        with base.engine.connect() as conn:
            return conn.scalars(sa.text(sql), {"u": owner.user_id}).all()

    def sync_index(*, manual=False):
        """调用真正的 Worker 执行入口，逐个核对索引回执。"""
        # 人工更正及删除应在关闭自动提取的 Worker 中也能同步。
        worker = (
            settings.model_copy(update={"extraction": base.settings.extraction})
            if manual
            else settings
        )
        for identifier in pending(
            "SELECT event_id FROM research.memory_index_outbox WHERE user_id=:u AND status='pending' ORDER BY created_at"
        ):
            assert execute_job(ROOT, profile, worker, "index", identifier) == "synced"

    with open_qdrant(isolated.qdrant, write=True) as writer, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            engine=base.engine,
            keys=keys,
            config=AppConfig("development", (origin,), ("127.0.0.1",), "console"),
            memory_settings=settings,
            memory_profile=profile,
        )
        dist = ROOT / "frontend/dist"
        app.mount("/assets", StaticFiles(directory=dist / "assets"))

        @app.get("/{page:path}")
        def frontend(page: str):
            """只返回已构建的 SPA 入口，不从 URL 读取任意文件。"""
            return FileResponse(dist / "index.html")

        pub, priv, pin = certificate(tmp_path)
        server = uvicorn.Server(
            uvicorn.Config(
                app, ssl_certfile=str(pub), ssl_keyfile=str(priv), log_level="error"
            )
        )
        thread = threading.Thread(
            target=lambda: run_async(server.serve(sockets=[sock])), daemon=True
        )

        def browser(phase):
            """独立 Chromium 上下文使用同一临时登录身份；凭证仅经标准输入传递。"""
            proc = subprocess.run(
                ["node", str(ROOT / "frontend/tests/memory-browser.mjs")],
                input=json.dumps(
                    {"origin": origin, "cookie": cookie, "pin": pin, "phase": phase}
                ),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=160,
                check=False,
            )
            assert proc.returncode == 0, (
                phase,
                proc.stderr.replace(cookie, "[redacted]")[:220],
            )

        # 同时记录传入两个主模型阶段的合成背景，排除仅凭回答文字猜测命中。
        from chainscope_research import application
        from chainscope_research.agent import main_graph

        observed = {"decision": [], "response": []}

        def observe(stage, original):
            """保留真实模型和消息装配，只在这个测试中检查注入数据。"""

            def wrap(system, request, memory=""):
                observed[stage].append(memory)
                return original(system, request, memory)

            return wrap

        monkeypatch.setattr(
            main_graph,
            "decision_messages",
            observe("decision", main_graph.decision_messages),
        )
        monkeypatch.setattr(
            application,
            "model_messages",
            observe("response", application.model_messages),
        )
        assert not writer.collection_exists(name)
        try:
            prepare_collection(writer, name, service.embedding.dimensions)
            thread.start()
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            browser("add")
            (job,) = pending(
                "SELECT job_id FROM research.memory_jobs WHERE user_id=:u AND kind='extract_memory'"
            )
            # 真实供应商偶发超时时遵循 PG 的下次领取时间和有限次数，避免放大请求量。
            for _ in range(settings.jobs.max_attempts):
                outcome = execute_job(ROOT, profile, settings, "extract", job)
                if outcome == "finished":
                    break
                with base.engine.connect() as conn:
                    status, delay = conn.execute(
                        sa.text("""
                        SELECT status, extract(epoch FROM next_retry_at - clock_timestamp())
                        FROM research.memory_jobs WHERE user_id=:owner AND job_id=:job
                    """),
                        {"owner": owner.user_id, "job": job},
                    ).one()
                assert status == "retry_wait", (status, outcome)
                time.sleep(max(0, float(delay)) + 0.1)
            assert outcome == "finished", outcome
            sync_index()
            assert (
                app.state.memory_chat.turn_memory.select(
                    owner.user_id, "烤面包需要预热烤箱吗？", 2000
                )
                == ""
            )
            browser("first")
            browser("edit")
            assert (
                app.state.memory_chat.turn_memory.select(
                    owner.user_id, "BSC 地址研究默认回看几天？", 2000
                )
                == ""
            )
            sync_index(manual=True)
            browser("updated")
            browser("delete")
            # 刻意保留索引中的旧点，PG 应立即挡住被删除的记忆。
            browser("deleted")
            sync_index(manual=True)
            assert observed["decision"] == observed["response"]
            first, seven, fourteen, deleted = observed["response"]
            assert first == deleted == "" and "7" in seven and "14" in fourteen
            # 删除操作保留原版本墓碑点；当前有效点必须为零，旧版 purge 已移除。
            points, _ = writer.scroll(
                name, limit=3, with_vectors=False, with_payload=["status"]
            )
            assert [point.payload["status"] for point in points] == ["deleted_by_user"]
        finally:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(20)
            if writer.collection_exists(name):
                writer.delete_collection(name)
            priv.unlink(missing_ok=True)
