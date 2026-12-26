#!/usr/bin/env bash
# fnmedia-ext FPK 打包：组装骨架 + 项目主体 → fnpack build → dist/*.fpk
# 用法：packaging/fpk/build.sh [--public] [--stage-only DIR] [--fnpack /path] [--out dist]
#   默认构建统一无安卓正式包；--public 仅用于公开源码审计，不是独立产品版本。
set -euo pipefail

FPK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${FPK_DIR}/../.." && pwd)"
VERSION="$(head -n1 "${REPO_ROOT}/VERSION" | tr -d '[:space:]')"
[ -n "${VERSION}" ] || { echo "ERROR: 无法读取 VERSION" >&2; exit 1; }

# 私有源码副本/临时文件：排除项来自单一事实源，别在脚本里另抄一份。
JUNK_ARGS=()
if [ -f "${REPO_ROOT}/tools/junk-patterns.txt" ]; then
  while IFS= read -r _pat || [ -n "$_pat" ]; do
    case "$_pat" in ''|'#'*) continue ;; esac
    JUNK_ARGS+=(--exclude="$_pat")
  done < "${REPO_ROOT}/tools/junk-patterns.txt"
fi
if [ "${#JUNK_ARGS[@]}" -eq 0 ]; then
  # 公开克隆不含 tools/junk-patterns.txt（发布门禁文件）：回退到通用
  # 编辑器临时文件模式，让公开源码可构建；完整版仍以该文件为单一事实源。
  echo "[fpk] tools/junk-patterns.txt 缺失或为空，使用内置通用排除模式" >&2
  for _pat in '*.bak' '*.bak-*' '*~' '*.orig' '*.rej'; do
    JUNK_ARGS+=(--exclude="$_pat")
  done
fi

FNPACK_BIN="${FNPACK:-}"; STAGE=""; STAGE_ONLY=0; OUT_DIR="${REPO_ROOT}/dist"; PUBLIC=0
while [ $# -gt 0 ]; do
  case "$1" in
    --stage-only) STAGE_ONLY=1; STAGE="$2"; shift 2 ;;
    --fnpack) FNPACK_BIN="$2"; shift 2 ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --public) PUBLIC=1; shift ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done
[ -n "${STAGE}" ] || STAGE="${FPK_DIR}/.build/fpk"
command -v rsync >/dev/null 2>&1 || { echo "ERROR: 需要 rsync" >&2; exit 1; }

rm -rf "${STAGE}"
mkdir -p "${STAGE}/app/repo" "${STAGE}/app/ui"

rsync -a --delete \
  --exclude='.venv/' --exclude='__pycache__/' --exclude='*.pyc' \
  --exclude='.git' --exclude='dist/' --exclude='logs/' \
  --exclude='state/' --exclude='packaging/fpk/.build/' \
  --exclude='.release/' --exclude='.agents/' --exclude='*.fpk' \
  --exclude='.DS_Store' --exclude='.work/' --exclude='.botharness/' \
  --exclude='.gate-logs/' --exclude='.pytest_cache/' --exclude='.plan-mode/' \
  --exclude='/memory/' \
  --exclude='/spider-runner/' \
  "${JUNK_ARGS[@]}" \
  --exclude='/spider-runner/android/' \
  --exclude='/spider-runner/no_android/' \
  --exclude='/proxy/no_android_router.py' \
  --exclude='/proxy/assets/guard/' \
  --exclude='/proxy/assets/spiders/' \
  --exclude='/proxy/assets/guard-engine/' \
  --exclude='/proxy/assets/guard/guard.jar' \
  --exclude='/proxy/assets/guard/sites.json' \
  --exclude='/proxy/assets/guard/imported.json' \
  --exclude='/proxy/assets/spiders/jars/' \
  --exclude='/proxy/assets/spiders/jars.json' \
  --exclude='/proxy/assets/spiders/spider_sites.json' \
  --exclude='/proxy/assets/spiders/vendor/' \
  --exclude='/jar/' \
  --exclude='/FORUM_POST.md' \
  --exclude='/FORUM_POST_CHANGELOG.md' \
  --exclude='/FORUM_RELEASE_*.md' \
  --exclude='/RELEASING.md' \
  --exclude='*.apk' \
  "${REPO_ROOT}/" "${STAGE}/app/repo/"

# 引擎属自研闭源运行时，仅允许从远程清单安装；分发包内出现即中止。
if [ -e "${STAGE}/app/repo/proxy/assets/guard-engine" ]; then
  echo "[fpk] 禁止把 Guard 引擎打入分发包（仅允许远程拉取）" >&2
  exit 1
fi

# Guard 仅保留 Linux x86_64/aarch64 与引擎使用的 ARM64/sdk23 来宾库；分析 CLI 不进包。
# 仅裁剪暂存副本，厂商原始 lib 与工作树不变。
if [ -f "${REPO_ROOT}/tools/prune_guard_assets.py" ] && [ -d "${STAGE}/app/repo/proxy/assets/guard-engine/lib" ]; then
  "${PYTHON:-python3}" "${REPO_ROOT}/tools/prune_guard_assets.py" \
    "${STAGE}/app/repo/proxy/assets/guard-engine/lib" > "${STAGE}.guard-prune.json"
  "${PYTHON:-python3}" -c 'import json,sys; j=json.load(open(sys.argv[1])); print("[fpk] Guard 原生冗余裁剪:", j["saved_bytes"], "bytes")' \
    "${STAGE}.guard-prune.json"
fi

# 不再创建 Android/redroid、Guard/SPIDER 或 no_android 资产目录，也不播种
# 任何 bridge APK/JAR；这些运行时及其管理入口已从分发包移除。
# 维护者个人本地配置（含网盘账号）不进任何分发包。
LOCAL_CFG="local.json"
rm -f "${STAGE}/app/repo/proxy/"*"${LOCAL_CFG}"

# 清洗【分发包内】CHANGELOG：去除维护者私源名、内置 jar 路径、限制级能力描述。
# 仅改暂存副本，源码 CHANGELOG.md 保留完整开发记录。
if [ -f "${STAGE}/app/repo/tools/sanitize_changelog.py" ]; then
  "${PYTHON:-python3}" "${STAGE}/app/repo/tools/sanitize_changelog.py" \
    "${STAGE}/app/repo/CHANGELOG.md"
fi

# 公开源码审计：从暂存副本移除可选特性（非标准源适配 / 扩展分类）。
# 仅 --public 显式调用；正式统一包从不执行此步骤。若工作树已是公开树
# （剥离器已不存在），则内容本就干净，直接跳过。
if [ "${PUBLIC}" -eq 1 ] && [ -f "${STAGE}/app/repo/tools/public_strip.py" ]; then
  PY3="${PYTHON:-python3}"
  "${PY3}" "${STAGE}/app/repo/tools/public_strip.py" "${STAGE}/app/repo"
  # 构建工具与维护者临时目录不进包；剥空的 assets 目录也清掉
  rm -rf "${STAGE}/app/repo/tools" "${STAGE}/app/repo/.work"
  rmdir "${STAGE}/app/repo/proxy/assets" 2>/dev/null || true
fi

MANIFEST_VER="$(echo "${VERSION}" | sed -E 's/([0-9]+\.[0-9]+\.[0-9]+).*/\1/')"
sed "s/@VERSION@/${MANIFEST_VER}/" "${FPK_DIR}/manifest.in" > "${STAGE}/manifest"
cp "${FPK_DIR}/ICON.PNG" "${FPK_DIR}/ICON_256.PNG" "${STAGE}/" 2>/dev/null || true
cp -a "${FPK_DIR}/app/ui/." "${STAGE}/app/ui/"
cp -a "${FPK_DIR}/cmd" "${STAGE}/cmd"
cp -a "${FPK_DIR}/config" "${STAGE}/config"
# 安装向导（安装时展示免责声明，需用户同意）
if [ -d "${FPK_DIR}/wizard" ]; then
  mkdir -p "${STAGE}/wizard"
  cp -a "${FPK_DIR}/wizard/." "${STAGE}/wizard/"
fi
chmod +x "${STAGE}"/cmd/*

echo "[fpk] 组装完成: ${STAGE} (version=${VERSION})"
[ "${STAGE_ONLY}" -eq 1 ] && exit 0

if [ -z "${FNPACK_BIN}" ]; then
  # 开发者证书签名需要 fnpack 1.3.3+（1.2.3 没有 cert 命令，会静默产出未签名包）。
  fnpack_has_cert() { "$1" --help 2>&1 | grep -qE '^[[:space:]]+cert[[:space:]]'; }
  if command -v fnpack >/dev/null 2>&1 && fnpack_has_cert "$(command -v fnpack)"; then
    FNPACK_BIN="$(command -v fnpack)"
  else
    case "$(uname -m)" in x86_64) A=amd64;; aarch64|arm64) A=arm64;; *) echo "不支持的架构" >&2; exit 1;; esac
    FNPACK_BIN="${REPO_ROOT}/.tools/fnpack"; mkdir -p "$(dirname "${FNPACK_BIN}")"
    if [ ! -x "${FNPACK_BIN}" ] || ! fnpack_has_cert "${FNPACK_BIN}"; then
      echo "[fpk] 下载支持开发者证书签名的 fnpack 1.3.3 …" >&2
      curl -fsSL -o "${FNPACK_BIN}" "https://static2.fnnas.com/fnpack/fnpack-1.3.3-linux-${A}"
      chmod +x "${FNPACK_BIN}"
    fi
  fi
fi
if ! "${FNPACK_BIN}" --help 2>&1 | grep -qE '^[[:space:]]+cert[[:space:]]'; then
  echo "ERROR: 需要 fnpack 1.3.3+（当前 ${FNPACK_BIN} 不支持开发者证书签名）" >&2
  exit 1
fi
SIGN_ARGS=()
 # fnpack cert status 未配置证书时退出码仍为 0；证书目录权限过宽等异常时
 # 退出码非 0。必须按输出显式分流：ready → 签名；not configured → --nosign；
 # 其它任何状态都中止，避免“以为已签名，实际产出未签名包”。
CERT_STATUS="$("${FNPACK_BIN}" cert status 2>&1 || true)"
 if printf '%s' "${CERT_STATUS}" | grep -qF 'Developer certificate is ready'; then
  echo "[fpk] 检测到已导入开发者证书，将签名安装包"
 elif printf '%s' "${CERT_STATUS}" | grep -qiE 'not configured|missing'; then
  echo "[fpk] 未导入可用开发者证书，产出未签名包（仅本地调试）" >&2
  SIGN_ARGS+=(--nosign)
 else
   echo "ERROR: 无法确认开发者证书状态，拒绝继续（fnpack cert status 异常）" >&2
   printf '%s\n' "${CERT_STATUS}" | head -8 >&2
   echo "提示：~/.config/fnpack/certificates 目录应为 0700、文件 0600；可重新 fnpack cert import" >&2
   exit 1
fi
WORK_TMP="${FNM_TMPDIR:-${REPO_ROOT}/.work/tmp}"
mkdir -p "${WORK_TMP}"
export TMPDIR="${WORK_TMP}"
WORK="$(mktemp -d -p "${WORK_TMP}" fnpack.XXXXXX)"; trap 'rm -rf "${WORK}"' EXIT
( cd "${WORK}" && "${FNPACK_BIN}" build --directory "${STAGE}" "${SIGN_ARGS[@]}" )
BUILT="$(find "${WORK}" "${STAGE}" -maxdepth 2 -name '*.fpk' -print -quit 2>/dev/null || true)"
[ -n "${BUILT}" ] || { echo "ERROR: fnpack 未产出 .fpk" >&2; exit 1; }
if [ "${#SIGN_ARGS[@]}" -eq 0 ]; then
  tar -tf "${BUILT}" > "${WORK}/fpk-toc.txt"
  for _sig in signature.json checksums.json developer.crt; do
    if ! grep -qx "META-INF/${_sig}" "${WORK}/fpk-toc.txt"; then
      echo "ERROR: 已导入开发者证书但安装包缺少 META-INF/${_sig}，拒绝产出未签名包" >&2
      rm -f "${BUILT}"
      exit 1
    fi
  done
  VERIFIER="${FPK_DIR}/verify-signature.py"
  if [ ! -f "${VERIFIER}" ]; then
    echo "ERROR: 缺少签名验证器 ${VERIFIER}，拒绝产出未验证的签名包" >&2
    rm -f "${BUILT}"
    exit 1
  fi
  if ! "${PYTHON:-python3}" "${VERIFIER}" "${BUILT}"; then
    echo "ERROR: 开发者证书签名验证失败，拒绝产出" >&2
    rm -f "${BUILT}"
    exit 1
  fi
  echo "[fpk] 开发者证书签名校验通过"
fi
mkdir -p "${OUT_DIR}"
SUFFIX=""; [ "${PUBLIC}" -eq 1 ] && SUFFIX="-public"
FINAL="${OUT_DIR}/fnmedia-ext-${VERSION}${SUFFIX}.fpk"
mv "${BUILT}" "${FINAL}"
( cd "$(dirname "${FINAL}")" && sha256sum "$(basename "${FINAL}")" > "$(basename "${FINAL}").sha256" )
echo "[fpk] 打包完成: ${FINAL}"
