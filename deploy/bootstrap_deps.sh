#!/usr/bin/env bash
# fnmedia-ext 运行时依赖引导（被 install_callback / upgrade_callback 复用）。
#
# 目标：在“干净、可能无法直连 PyPI”的飞牛 NAS 上高成功率地准备 .venv。
#   1) 创建独立 venv（系统 python3-venv 缺失时尝试 virtualenv / 自带 ensurepip 兜底）；
#   2) 优先用随包内置的【离线 wheelhouse】安装（含 x86_64/aarch64 原生 wheel，
#      无需联网、无需编译）；
#   3) 离线不全时，按国内镜像 → 官方源顺序在线兜底；
#   4) 安装后做真实 import 自检；核心服务依赖不齐全才判定失败。
#
# 安装任务可能只有约 2~3 分钟窗口（应用中心任务记录回收，见 #168），因此：
#   - 核心依赖在线兜底有总预算（默认 60s）；
#   - Pillow/wasmtime 等可选依赖在线兜底共用总预算（默认 20s），超时只降级不阻断；
#   - 所有网络等待都通过 timeout 有界执行，并逐阶段写入 fnmedia-app.log。
#
# 环境变量：
#   FNMEDIA_REQUIRE_NET=1              跳过离线、强制在线（排障用）
#   FNMEDIA_PIP_INDEX=URL              追加自定义 pip 源
#   FNMEDIA_LOG=路径                   日志文件（由 _common 提供默认值）
#   FNMEDIA_CORE_NET_BUDGET_SEC=N      核心依赖在线兜底总预算秒数（默认 60，0=禁用在线）
#   FNMEDIA_OPTIONAL_NET_BUDGET_SEC=N  可选依赖在线兜底总预算秒数（默认 20，0=禁用在线）
set -uo pipefail

LOG="${FNMEDIA_LOG:-${TRIM_PKGVAR:-/tmp}/fnmedia-app.log}"
export FNMEDIA_LOG="${LOG}"
mkdir -p "$(dirname "${LOG}")" 2>/dev/null || true
log(){ printf '[%s] [deps] %s\n' "$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || true)" "$*" >> "$LOG" 2>&1 || true; }
now_s(){ date +%s 2>/dev/null || echo 0; }
# 有界执行：单个 pip/镜像在离线或网络受限时不会长时间挂起，把安装任务拖过平台保留窗口。
# 超时由 timeout 返回 124（TERM）/137（KILL），由调用方记录到日志。
run_limited() {
  local secs="$1"; shift
  case "${secs}" in ''|*[!0-9]*) secs=30 ;; esac
  [ "${secs}" -lt 1 ] && secs=1
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 3 "${secs}" "$@"
  else
    "$@"
  fi
}
norm_budget() {
  case "$1" in ''|*[!0-9]*) echo "$2" ;; *) echo "$1" ;; esac
}
CORE_NET_BUDGET="$(norm_budget "${FNMEDIA_CORE_NET_BUDGET_SEC:-60}" 60)"
OPTIONAL_NET_BUDGET="$(norm_budget "${FNMEDIA_OPTIONAL_NET_BUDGET_SEC:-20}" 20)"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || { echo "无法进入应用目录" >&2; exit 1; }
VENV="$ROOT/.venv"
PYBIN="$VENV/bin/python"
PIP="$VENV/bin/pip"

log "BEGIN bootstrap_deps root=$ROOT python3=$(command -v python3 2>/dev/null || echo missing) ($(python3 -V 2>&1 || true)) core_budget=${CORE_NET_BUDGET}s optional_budget=${OPTIONAL_NET_BUDGET}s log=$LOG"

# 核心服务启动【强依赖】。wasmtime 等可选重依赖不在此列（dduo WASM 源惰性导入，
# 缺失时相关功能优雅降级，绝不拖垮主服务）。
CORE_PKGS=(fastapi uvicorn httpx)

PIP_MIRRORS=(
  "https://pypi.tuna.tsinghua.edu.cn/simple"
  "https://mirrors.aliyun.com/pypi/simple"
  "https://mirror.nju.edu.cn/pypi/web/simple"
  "https://pypi.mirrors.ustc.edu.cn/simple"
  "https://pypi.org/simple"
)
[ -n "${FNMEDIA_PIP_INDEX:-}" ] && PIP_MIRRORS=("$FNMEDIA_PIP_INDEX" "${PIP_MIRRORS[@]}")

# pip 基础参数：安静、超时收紧；在线尝试外层再用 timeout 限制总时长。
PIP_BASE=(--disable-pip-version-check --retries 1 --timeout 12)
PIP_OPT_BASE=(--disable-pip-version-check --retries 0 --timeout 6)
WHEELHOUSE="$ROOT/wheelhouse"
OPTIONAL_DEADLINE=0

# 可选依赖的在线兜底共用总预算，超时就放弃（只降级，不阻断基础安装）。
optional_online_install() {
  local pkg="$1" label="$2"
  if [ "${OPTIONAL_NET_BUDGET}" -le 0 ]; then
    log "可选依赖 ${label} 在线安装预算为 0，跳过（不影响基础安装）"
    return 1
  fi
  local now; now=$(now_s)
  if [ "${OPTIONAL_DEADLINE}" -eq 0 ]; then
    OPTIONAL_DEADLINE=$((now + OPTIONAL_NET_BUDGET))
    log "可选依赖在线安装总预算：${OPTIONAL_NET_BUDGET}s（FNMEDIA_OPTIONAL_NET_BUDGET_SEC 可调）"
  fi
  local remain secs idx rc
  for idx in "${PIP_MIRRORS[@]}"; do
    now=$(now_s); remain=$((OPTIONAL_DEADLINE - now))
    if [ "${remain}" -le 0 ]; then
      log "可选依赖 ${label} 在线安装超预算（${OPTIONAL_NET_BUDGET}s），跳过（不影响基础安装与播放）"
      return 1
    fi
    secs=${remain}; [ "${secs}" -gt 10 ] && secs=10
    log "可选依赖 ${label} 在线安装尝试：$idx（最多 ${secs}s）"
    run_limited "${secs}" "$PIP" install "${PIP_OPT_BASE[@]}" \
      --index-url "$idx" --trusted-host "$(echo "$idx" | awk -F/ '{print $3}')" \
      "$pkg" >> "$LOG" 2>&1
    rc=$?
    if [ "${rc}" -eq 0 ]; then
      log "可选依赖 ${label} 在线安装成功（$idx）"; return 0
    fi
    log "可选依赖 ${label} 安装失败：$idx（exit=${rc}）"
  done
  log "可选依赖 ${label} 在线安装失败（已尝试 ${#PIP_MIRRORS[@]} 个源）"
  return 1
}

# ---------- 0. 可选依赖（缺失只降级、绝不阻断） ----------
# Pillow：播放历史 16:9 横幅裁切 / 海报角标，缺失回退竖幅。
# wasmtime：私有全功能版的 WASM 解码源（xsrc）运行库，缺失时相关线路会被
# 隐藏——否则起播只会 302 到占位分片，播放器黑屏循环（#153）。
ensure_optional() {
  if ! "$PYBIN" -c 'import PIL' >/dev/null 2>&1; then
    log "Pillow 未安装，尝试可选安装（失败不阻断）"
    _pillow_ok=0
    if [ "${FNMEDIA_REQUIRE_NET:-0}" != "1" ] && [ -d "$WHEELHOUSE" ] && ls "$WHEELHOUSE"/*illow*.whl >/dev/null 2>&1; then
      if "$PIP" install "${PIP_BASE[@]}" --no-index --find-links "$WHEELHOUSE" pillow >> "$LOG" 2>&1; then
        _pillow_ok=1; log "Pillow 离线安装成功"
      else
        log "Pillow 离线 wheelhouse 安装失败，转在线预算兜底"
      fi
    fi
    if [ "$_pillow_ok" != "1" ]; then
      if optional_online_install pillow Pillow; then _pillow_ok=1; fi
    fi
    [ "$_pillow_ok" = "1" ] || log "Pillow 安装失败，海报横幅/角标降级（不影响播放）"
  fi
  if ! "$PYBIN" -c 'import wasmtime' >/dev/null 2>&1; then
    log "wasmtime 未安装，尝试可选安装（失败只隐藏相关线路）"
    _wasm_ok=0
    if [ "${FNMEDIA_REQUIRE_NET:-0}" != "1" ] && [ -d "$WHEELHOUSE" ] && ls "$WHEELHOUSE"/*wasmtime*.whl >/dev/null 2>&1; then
      if "$PIP" install "${PIP_BASE[@]}" --no-index --find-links "$WHEELHOUSE" wasmtime >> "$LOG" 2>&1; then
        _wasm_ok=1; log "wasmtime 离线安装成功"
      else
        log "wasmtime 离线 wheelhouse 安装失败，转在线预算兜底"
      fi
    fi
    if [ "$_wasm_ok" != "1" ]; then
      if optional_online_install wasmtime wasmtime; then _wasm_ok=1; fi
    fi
    [ "$_wasm_ok" = "1" ] || log "wasmtime 安装失败，WASM 解码线路将隐藏（不影响其它源）"
  fi
}

# ---------- 1. venv ----------
# 已有可用 venv 且核心包齐全：补可选依赖后直接通过（升级场景秒级完成）。
if [ -x "$PYBIN" ] && "$PYBIN" -c 'import fastapi,uvicorn,httpx' >/dev/null 2>&1; then
  log "核心依赖已就绪，检查可选依赖"
  ensure_optional
  log "DONE bootstrap_deps 依赖就绪（已有 venv）"
  exit 0
fi

if [ ! -x "$PYBIN" ]; then
  log "创建虚拟环境 $VENV (python3 -> $(command -v python3) $(python3 -V 2>&1))"
  if python3 -m venv "$VENV" >> "$LOG" 2>&1; then
    log "venv 创建成功"
  else
    log "python3 -m venv 失败，尝试 ensurepip / virtualenv 兜底"
    python3 -m ensurepip --upgrade >> "$LOG" 2>&1 || true
    if python3 -m venv "$VENV" >> "$LOG" 2>&1; then
      log "ensurepip 后 venv 创建成功"
    elif command -v virtualenv >/dev/null 2>&1; then
      if virtualenv -p python3 "$VENV" >> "$LOG" 2>&1; then
        log "virtualenv 创建 venv 成功"
      else
        log "virtualenv 创建 venv 失败"
      fi
    else
      log "尝试安装 virtualenv（最多 45s）"
      run_limited 45 python3 -m pip install --user --disable-pip-version-check --retries 1 --timeout 10 virtualenv >> "$LOG" 2>&1 || true
      if python3 -m virtualenv -p python3 "$VENV" >> "$LOG" 2>&1; then
        log "python3 -m virtualenv 创建 venv 成功"
      else
        log "FAIL: 创建 venv 失败（缺少 python3-venv/python3-pip 或网络不可用）"
        echo "创建 venv 失败：请在应用中心或终端安装 python3-venv / python3-pip" >&2
        exit 2
      fi
    fi
  fi
fi
[ -x "$PYBIN" ] || { log "FAIL: 虚拟环境 python 不可用：$PYBIN"; echo "虚拟环境 python 不可用" >&2; exit 2; }

# ---------- 2. 离线 wheelhouse 优先 ----------
offline_ok=0
if [ "${FNMEDIA_REQUIRE_NET:-0}" != "1" ] && [ -d "$WHEELHOUSE" ]; then
  if ls "$WHEELHOUSE"/*.whl >/dev/null 2>&1; then
    log "尝试离线安装（内置 wheelhouse：$(ls "$WHEELHOUSE"/*.whl | wc -l | tr -d ' ') 个 wheel）"
    # --no-index 强制只用本地 wheel；平台不符时 pip 会报“无匹配发行版”而非乱装
    if "$PIP" install "${PIP_BASE[@]}" --no-index --find-links "$WHEELHOUSE" \
         "${CORE_PKGS[@]}" >> "$LOG" 2>&1; then
      offline_ok=1
      log "离线安装成功"
    else
      log "离线 wheelhouse 未覆盖当前平台/Python 版本，转在线兜底"
    fi
  fi
fi

# ---------- 3. 在线多镜像兜底（有总预算） ----------
if [ "$offline_ok" != "1" ]; then
  installed=0
  if [ "${CORE_NET_BUDGET}" -le 0 ]; then
    log "核心依赖在线安装预算为 0（FNMEDIA_CORE_NET_BUDGET_SEC=0），跳过在线兜底"
  else
    _core_deadline=$(( $(now_s) + CORE_NET_BUDGET ))
    log "核心依赖在线安装总预算：${CORE_NET_BUDGET}s（FNMEDIA_CORE_NET_BUDGET_SEC 可调）"
    for idx in "${PIP_MIRRORS[@]}"; do
      now=$(now_s); remain=$((_core_deadline - now))
      if [ "${remain}" -le 0 ]; then
        log "核心依赖在线安装超预算（${CORE_NET_BUDGET}s），停止尝试"
        break
      fi
      secs=${remain}; [ "${secs}" -gt 25 ] && secs=25
      log "在线安装尝试：$idx（最多 ${secs}s）"
      run_limited "${secs}" "$PIP" install "${PIP_BASE[@]}" \
        --index-url "$idx" --trusted-host "$(echo "$idx" | awk -F/ '{print $3}')" \
        "${CORE_PKGS[@]}" >> "$LOG" 2>&1
      rc=$?
      if [ "${rc}" -eq 0 ]; then
        installed=1; log "在线安装成功（$idx）"; break
      fi
      if [ "${rc}" -eq 124 ] || [ "${rc}" -eq 137 ]; then
        log "源超时：$idx（${secs}s）"
      else
        log "源失败：$idx（exit=${rc}）"
      fi
    done
  fi
  [ "${installed}" = "1" ] || {
    log "FAIL: 依赖在线安装全部失败（已尝试内置离线包与多个镜像；预算 ${CORE_NET_BUDGET}s）"
    echo "依赖在线安装全部失败（已尝试内置离线包与多个镜像）" >&2
    exit 3
  }
fi

# ---------- 4. 真实 import 自检 ----------
if ! "$PYBIN" - <<'PY' >> "$LOG" 2>&1
import fastapi, uvicorn, httpx, starlette, pydantic
print("[deps] import OK:",
      "fastapi", fastapi.__version__,
      "uvicorn", uvicorn.__version__,
      "httpx", httpx.__version__)
PY
then
  log "FAIL: 依赖已安装但自检 import 失败（平台/Python 版本不兼容）"
  echo "依赖已安装但自检 import 失败（平台/Python 版本不兼容）" >&2
  exit 4
fi

# ---------- 5. 可选依赖（Pillow / wasmtime） ----------
ensure_optional

log "DONE bootstrap_deps 依赖就绪"
exit 0
