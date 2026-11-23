#!/usr/bin/env bash
# 安装当前用户的 systemd 服务，不修改其他服务；无人登录时启动需要管理员启用 linger。
set -euo pipefail
umask 077
worker_home=/home/hadoop/chainscope-services/worker
source_home="$worker_home/project/deploy/memory/worker"
launcher="$source_home/run-linux.sh"
test -x "$worker_home/project/.venv/bin/python"
test -f "$worker_home/project/.env"
chmod 700 "$launcher"
mkdir -p "$HOME/.config/systemd/user"
install -m 600 "$source_home/chainscope-memory-worker.service" "$HOME/.config/systemd/user/"
install -m 600 "$source_home/chainscope-memory-beat.service" "$HOME/.config/systemd/user/"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
systemctl --user enable --now chainscope-memory-worker.service chainscope-memory-beat.service
systemctl --user is-active chainscope-memory-worker.service chainscope-memory-beat.service
loginctl show-user "$(id -un)" -p Linger
