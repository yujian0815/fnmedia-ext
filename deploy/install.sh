#!/usr/bin/env bash
# fnmedia-ext 安装：渲染 systemd 单元（路径自适应）并启用可逆接管。
# 用法：sudo bash deploy/install.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
SRC_IN="$ROOT/deploy/fnmedia-ext.service.in"
DST="/etc/systemd/system/fnmedia-ext.service"

if [ ! -x "$PY" ]; then
  echo "ERROR: 未找到虚拟环境 $PY；请先：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

# 停掉可能存在的旧 transient/持久同名单元（supervise 会自动还原官方 socket）
systemctl stop fnmedia-ext 2>/dev/null || true

# 渲染绝对路径
sed -e "s#@ROOT@#$ROOT#g" "$SRC_IN" > "$DST"
chmod 0644 "$DST"
systemctl daemon-reload

# 按整机内存写 MemoryHigh/MemoryMax 兜底（幂等；脚本按 /proc/meminfo 分档，失败不阻断安装）。
if [ -f "$ROOT/tools/apply-mem-limits.sh" ]; then
  bash "$ROOT/tools/apply-mem-limits.sh" || echo "[WARN] 内存上限设置失败（不影响运行）" >&2
  systemctl daemon-reload
fi

systemctl enable fnmedia-ext.service
systemctl restart fnmedia-ext.service

sleep 6
if systemctl is-active --quiet fnmedia-ext; then
  echo "[OK] fnmedia-ext 已安装并接管运行（ROOT=$ROOT）"
  echo "[OK] 管理页：https://<飞牛地址>/v/online-admin"
  echo "[OK] 卸载/还原：bash $ROOT/deploy/uninstall.sh"
else
  echo "ERROR: 服务未正常启动；下面是最近的服务日志（完整：journalctl -u fnmedia-ext -n 100）" >&2
  # 生命周期脚本把 stdout/stderr 重定向进 fnmedia-app.log；这里直接带上服务日志，
  # 安装失败时日志文件自身就能说明原因，不必再让用户去翻 journalctl。
  journalctl -u fnmedia-ext -n 60 --no-pager >&2 2>/dev/null || true
  exit 1
fi
