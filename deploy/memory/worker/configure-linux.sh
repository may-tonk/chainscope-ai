#!/usr/bin/env bash
# Worker 运行材料装配：只读取本机受保护材料，不输出 Key、密码或数据库 URL。
set -euo pipefail
umask 077
worker_home=/home/hadoop/chainscope-services/worker
cd "$worker_home"
python3 - <<'PY'
import json
import os
from pathlib import Path
from urllib.parse import quote

# 不 source 凭证文件：JSON/dotenv 解析保留所有字面字符，不执行其中的 shell 内容。
base = Path('/home/hadoop/chainscope-services/worker')
values = json.loads((base/'private/worker-runtime.json').read_text())
# Worker 与 PG 同机，使用已实测通过 verify-full 的回环入口，避免外网卡的来源防火墙。
values['WEBAPP_DB_HOST'] = '127.0.0.1'
password = Path('/home/hadoop/chainscope-services/redis/secrets/coordination.app.password').read_text().strip()
# coordination 实例只开放 DB 0；环境隔离依赖队列名及 ACL 内的 profile 键前缀。
values['MEMORY_BROKER_URL'] = 'rediss://coordination_app:' + quote(password, safe='') + '@127.0.0.1:6380/0'
values['MEMORY_BROKER_CA'] = '/home/hadoop/chainscope-services/redis/certificates/ca.crt'
values['NO_PROXY'] = 'localhost,127.0.0.1,192.168.229.10'
# 开发环境复用既有 SSH 回环代理；只影响 HTTP(S) 模型调用，不改变 PG/Redis 的 TLS。
values['HTTPS_PROXY'] = 'http://127.0.0.1:17890'
values['HTTP_PROXY'] = 'http://127.0.0.1:17890'
target = base/'project/.env'
target.write_text('\n'.join(key+'='+json.dumps(value,ensure_ascii=False) for key,value in values.items())+'\n')
target.chmod(0o600)
(base/'private/worker-pg-ca.crt').replace(base/'private/pg-ca.crt')
(base/'private/worker-runtime.json').unlink()
print('Worker runtime configured without printing secrets')
PY
