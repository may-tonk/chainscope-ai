#!/usr/bin/env bash
# Linux 非 root 启动入口；flock 保证每个角色只运行一个实例，日志和锁在仓库外。
set -euo pipefail
umask 077
worker_home=/home/hadoop/chainscope-services/worker
role=${1:-}
case "$role" in worker|beat) ;; *) echo 'Usage: run-linux.sh worker|beat' >&2; exit 2;; esac
cd "$worker_home/project"
exec flock --nonblock "$worker_home/$role.lock" \
  "$worker_home/project/.venv/bin/python" python/tools/memory/run_memory_worker.py "$role"
