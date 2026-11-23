"""准备 Linux Worker 的源码包及最小运行配置，输出固定私有目录，不自动传输或启动。

运行配置只导出开发 PG 的运行账号和摘要模型 Key，不包含迁移密码、网站 AUTH 密钥、
原始数据或浏览器会话。材料含凭证，必须留在既有受保护的 ChainScope 私有目录。
"""

import json
import os
import shutil
import tarfile
from pathlib import Path

from dotenv import dotenv_values

from webapp.core.settings import load_profile

ROOT = Path(__file__).resolve().parents[3]


def main():
    """生成可重复上传的源码归档和最小 JSON；只打印文件大小及字段名，不打印值。"""
    private = Path(os.environ["LOCALAPPDATA"]) / "ChainScope/memory"
    if not private.is_dir():
        raise ValueError("请先准备已有受保护的 Memory 私有目录")
    profile = load_profile("development")
    archive = private / "worker-source.tar.gz"
    with tarfile.open(archive, "w:gz") as package:
        for name in ("pyproject.toml", "uv.lock", "README.md"):
            package.add(ROOT / name, arcname=name)
        for folder in (
            "python/chainscope",
            "python/chainscope_research",
            "python/webapp",
            "python/tools/memory",
        ):
            for path in (ROOT / folder).rglob("*.py"):
                if "__pycache__" not in path.parts:
                    package.add(path, arcname=path.relative_to(ROOT).as_posix())
        for folder, pattern in (
            ("config", "*.yaml"),
            ("prompts", "*.txt"),
            ("deploy/memory/worker", "*.sh"),
            ("deploy/memory/worker", "*.service"),
        ):
            for path in (ROOT / folder).rglob(pattern):
                package.add(path, arcname=path.relative_to(ROOT).as_posix())
    values = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
    payload = {
        "WEBAPP_DB_HOST": profile.host,
        "WEBAPP_DB_PORT": str(profile.port),
        "WEBAPP_DB_NAME": profile.database,
        "WEBAPP_DB_USER": profile.runtime.user,
        "WEBAPP_DB_PASSWORD": profile.runtime.password,
        "WEBAPP_DB_MIGRATOR_USER": profile.migrator.user,
        "WEBAPP_DB_SSLROOTCERT": "/home/hadoop/chainscope-services/worker/private/pg-ca.crt",
        "DEEPSEEK_API_KEY": values.get("DEEPSEEK_API_KEY") or "",
    }
    if not payload["DEEPSEEK_API_KEY"]:
        raise ValueError("缺少摘要模型凭证")
    (private / "worker-runtime.json").write_text(json.dumps(payload), encoding="utf-8")
    shutil.copyfile(profile.sslrootcert, private / "worker-pg-ca.crt")
    print(
        json.dumps(
            {
                "archive_bytes": archive.stat().st_size,
                "runtime_fields": list(payload),
                "secrets_printed": False,
            }
        )
    )


if __name__ == "__main__":
    main()
