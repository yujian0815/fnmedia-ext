#!/usr/bin/env bash
# fnmedia-ext 安装：渲染 systemd 单元（路径自适应）并启用可逆接管。
# 用法：sudo bash deploy/install.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
SRC_IN="$ROOT/deploy/fnmedia-ext.service.in"
DST="/etc/systemd/system/fnmedia-ext.service"
ts() { date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || true; }
say() { echo "[$(ts)] [install] $*"; }
fail_with_service_notes() {
  echo "ERROR: $1" >&2
  echo "---- systemctl status fnmedia-ext.service ----" >&2
  systemctl status fnmedia-ext.service --no-pager -l 2>&1 | head -n 40 >&2 || true
  echo "---- journalctl -u fnmedia-ext -n 80 ----" >&2
  journalctl -u fnmedia-ext -n 80 --no-pager >&2 2>&1 || true
  exit 1
}
say "START install ROOT=$ROOT"

if [ ! -x "$PY" ]; then
  echo "ERROR: 未找到虚拟环境 $PY；请先：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

# 停掉可能存在的旧 transient/持久同名单元（supervise 会自动还原官方 socket）
systemctl stop fnmedia-ext 2>/dev/null || true

# 渲染绝对路径
sed -e "s#@ROOT@#$ROOT#g" "$SRC_IN" > "$DST"
chmod 0644 "$DST"
if ! systemctl daemon-reload; then
  fail_with_service_notes "systemctl daemon-reload 失败"
fi

# 按整机内存写 MemoryHigh/MemoryMax 兜底（幂等；脚本按 /proc/meminfo 分档，失败不阻断安装）。
if [ -f "$ROOT/tools/apply-mem-limits.sh" ]; then
  bash "$ROOT/tools/apply-mem-limits.sh" || echo "[WARN] 内存上限设置失败（不影响运行）" >&2
  systemctl daemon-reload
fi

systemctl enable fnmedia-ext.service || fail_with_service_notes "systemctl enable fnmedia-ext.service 失败"
systemctl restart fnmedia-ext.service || fail_with_service_notes "systemctl restart fnmedia-ext.service 失败"

sleep 6
if systemctl is-active --quiet fnmedia-ext; then
  say "OK fnmedia-ext 已安装并接管运行（ROOT=$ROOT）"
  echo "[OK] 管理页：https://<飞牛地址>/v/online-admin"
  echo "[OK] 卸载/还原：bash $ROOT/deploy/uninstall.sh"
else
  # 生命周期脚本把 stdout/stderr 重定向进 fnmedia-app.log；这里直接带上服务状态与日志，
  # 安装失败时日志文件自身就能说明原因，不必再让用户去翻 journalctl。
  fail_with_service_notes "服务未正常启动（systemctl is-active 不是 active）；完整日志：journalctl -u fnmedia-ext -n 100"
fi

# 红果原生内核随插件升级同步：只处理已经装过 hongguo-web.service 的机器，
# 保留 apikeys.json 与 data 目录；失败不阻断 fnmedia-ext 本身的安装/升级。
if [ -f "$ROOT/proxy/hongguo_native.py" ]; then
  if ! "$PY" - "$ROOT/proxy" <<'PYHG'
import sys
sys.path.insert(0, sys.argv[1])
import hongguo_native
res = hongguo_native.auto_update_if_installed()
print("[install] hongguo: " + str(res.get("message") or res))
PYHG
  then
    echo "[WARN] 红果原生内核同步失败（不影响 fnmedia-ext 启动）；可在管理页「红果短剧」点一键修复重试" >&2
  fi
fi
say "DONE install ROOT=$ROOT"
