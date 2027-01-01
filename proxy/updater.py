"""应用自更新：后台检查 GitHub Release、下载 fpk 校验后热替换升级。

设计要点（安全/可逆优先）：
- 只读 GitHub 官方 API（releases/latest 与 releases/tags），不接受第三方地址；
- 资产仅在本仓库自己的 Release 附件中按文件名规则挑选（轻量版/全功能版）；
- 下载后强制 sha256 校验（Release 必须带同名 .sha256 附件），不符则拒绝安装；
- 安装走 systemd-run 瞬态系统单元做自包含热替换（独立于本服务 cgroup，
  停 fnmedia-ext 不会杀掉它）：停服→备份 state→解包 rsync 覆盖代码（保留 .venv）
  →恢复 state→install.sh 渲染单元并重启；与 fpk 的 upgrade 生命周期等价；
- 升级是覆盖安装而非先卸载（保留 state/.venv）；不依赖应用中心 wizard RPC。
- 全程只在管理页显式点击“立即更新”时触发；后台只做只读检查与提示，绝不自动安装。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx

try:
    import config as _config
except Exception:  # pragma: no cover
    _config = None

try:
    import features
except Exception:  # pragma: no cover
    features = None

REPO_SLUG = "yujian0815/fnmedia-ext"
API_BASE = f"https://api.github.com/repos/{REPO_SLUG}/releases"
# 检查结果缓存时长（秒）：避免频繁打 GitHub，也让管理页打开即时。
CHECK_TTL = 30 * 60
# 后台启动后首次检查延迟 + 周期间隔。
BOOT_DELAY = 20
PERIOD = 6 * 3600
# 下载总时长上限（秒）。
DOWNLOAD_TIMEOUT = 180

_LOCK = threading.Lock()
_STATE: dict = {
    "last_check": 0.0,
    "last_error": "",
    "info": None,          # 最近一次 release 信息
    "status": "idle",      # idle | checking | downloading | installing | done | error
    "progress": "",        # 人类可读的当前步骤
    "installed_path": "",  # 已落盘待/正在安装的 fpk
    "updated_version": "",
    "finished_at": 0.0,
    "apply_result_path": "",
    "install_started": 0.0,
    "work_dir": "",
    "update_unit": "",
}

_ROOT = Path(__file__).resolve().parent.parent
_STATE_FILE = Path("/tmp/fnmedia-update/state.json")
_APPLY_RESULT_FILE = Path("/tmp/fnmedia-update/apply-result")
_BASE_DIR = Path("/tmp/fnmedia-update")
_SAFE_UPDATE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
# installing 看门狗：脚本启动后超过该秒数仍无结果且瞬态单元已不在 → 判失败。
_INSTALL_WATCHDOG_SEC = 600
# “安装完成”只作为短暂提示；过期后回到 idle，避免管理页永久显示“正在重启”。
_DONE_TTL = 180
# 本进程启动时刻；用于判断 installing 状态是否已经历过一次服务重启（新进程启动会晚于脚本 install_started）。
_PROCESS_STARTED_AT = time.time()


def _check_update_name(name: str, kind: str) -> str:
    """version/asset 名白名单校验：杜绝把任意字符串带进 bash/路径。"""
    name = str(name or "")
    if not _SAFE_UPDATE_NAME.fullmatch(name):
        raise ValueError(f"非法{kind}名（仅允许 A-Za-z0-9._-）：{name!r}")
    return name


def _current_euid() -> int | None:
    """当前有效用户 id；Windows 无 geteuid，返回 None 以跳过属主校验。"""
    getter = getattr(os, "geteuid", None)
    return getter() if getter is not None else None


def _chmod_private(path: Path) -> None:
    """尽力收紧权限到 0700；Windows 上 chmod 语义有限，失败不阻断落盘。"""
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _ensure_base_dir() -> Path:
    """安全创建/校验持久进度目录：本进程属主、0700、拒绝符号链接。"""
    if _BASE_DIR.is_symlink():
        raise RuntimeError(f"{_BASE_DIR} 是符号链接，拒绝使用")
    _BASE_DIR.mkdir(parents=True, exist_ok=True)
    st = _BASE_DIR.lstat()
    uid = _current_euid()
    if uid is not None and st.st_uid != uid:
        raise RuntimeError(f"{_BASE_DIR} 属主非本进程，拒绝使用")
    _chmod_private(_BASE_DIR)
    return _BASE_DIR


def _new_work_dir() -> Path:
    """每次更新一个私有随机工作目录（0700、属主校验），防校验-执行竞态替换。"""
    base = _ensure_base_dir()
    work = Path(tempfile.mkdtemp(prefix="run-", dir=str(base)))
    st = work.lstat()
    uid = _current_euid()
    if work.is_symlink() or (uid is not None and st.st_uid != uid):
        raise RuntimeError("更新工作目录属主/类型异常，已中止")
    _chmod_private(work)
    return work


def _unit_active(unit: str) -> bool:
    if not unit or not shutil.which("systemctl"):
        return False
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", unit],
                           timeout=5)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _persist() -> None:
    """把进度落盘：安装会重启服务，重启后管理页仍能读到“已完成/失败”。"""
    try:
        _ensure_base_dir()
        snap = {k: _STATE.get(k) for k in (
            "last_check", "last_error", "info", "status", "progress",
            "installed_path", "updated_version", "finished_at",
            "apply_result_path", "install_started", "work_dir", "update_unit")}
        fd, tmp = tempfile.mkstemp(dir=str(_STATE_FILE.parent),
                                   prefix=".state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(snap, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, str(_STATE_FILE))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001
        pass


def _apply_result_text() -> str:
    try:
        p = _STATE.get("apply_result_path") or str(_APPLY_RESULT_FILE)
        return Path(p).read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _state_file_mtime() -> float:
    """落盘进度文件的最后修改时间；用于旧状态缺少 install_started 时的兜底计时。"""
    try:
        return _STATE_FILE.stat().st_mtime
    except Exception:  # noqa: BLE001
        return 0.0


def _matched_release_version(snap: dict) -> str:
    """当前运行版本是否已是本次更新目标（返回匹配到的目标版本，否则空串）。"""
    cur = current_version()
    if not cur:
        return ""
    cands = [snap.get("updated_version")]
    info = snap.get("info")
    if isinstance(info, dict):
        cands.append(info.get("version"))
    for v in cands:
        v = str(v or "").strip()
        if v and _vtuple(v) == _vtuple(cur):
            return v
    return ""


def _restarted_into_target(snap: dict) -> str:
    """服务已在升级脚本启动后重启，且当前运行版本已是目标版本 → 安装实际完成。

    有些环境（旧状态残留、结果文件被清理、脚本结果路径丢失）下 apply-result
    可能不存在；此时只要新版本进程已经跑起来，就不该再让用户等 600s 看门狗。
    只认本进程启动晚于 install_started 的情况，避免旧进程在停服前误判完成。
    """
    try:
        started = float(snap.get("install_started") or 0)
    except Exception:  # noqa: BLE001
        started = 0.0
    if not started or started > _PROCESS_STARTED_AT:
        return ""
    return _matched_release_version(snap)



def _watchdog_timeout(snap: dict) -> tuple[str, str] | None:
    """安装阶段看门狗：脚本无结果且（单元已退出 / 超时过久）时判定失败。

    issue #156：脚本被 kill/OOM 时不会写 apply-result，若不在这里兜底，
    installing 会永久卡住，管理页只能一直显示「等待执行结果确认…」。
    issue #160：旧版本在升级脚本停服前可能只落盘了 status=installing 而没写
    install_started/apply_result_path，此时不能返回 None 永久卡死，应以
    state.json 的 mtime 兜底计时。
    """
    started = float(snap.get("install_started") or 0)
    if not started:
        started = _state_file_mtime()
    if not started:
        return None
    elapsed = time.time() - started
    if elapsed <= _INSTALL_WATCHDOG_SEC:
        return None
    active = _unit_active(snap.get("update_unit") or "")
    if active and elapsed <= _INSTALL_WATCHDOG_SEC * 2:
        return None
    if active:
        err = "安装看门狗超时（脚本仍在运行但长时间无结果）"
    else:
        err = "安装看门狗超时（脚本无结果且已退出）"
    return err, f"更新失败：{err}"

def _restore() -> None:
    try:
        if _STATE_FILE.exists():
            snap = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            status = snap.get("status")
            result = _apply_result_text()
            # 下载阶段尚未启动独立升级脚本，服务重启只能重试，不能伪装完成。
            if status == "downloading":
                snap.update(status="error",
                            progress="下载阶段被重启中断，请重新发起更新",
                            last_error="更新在下载阶段被重启中断",
                            finished_at=time.time())
            elif status in ("installing", "done"):
                # 只有独立升级脚本的明确结果才能进入终态；脚本尚无结果时保持安装中。
                if result.startswith("OK "):
                    snap.update(status="done", progress="安装完成，服务已重启并确认",
                                updated_version=result[3:].strip()
                                or snap.get("updated_version", ""),
                                finished_at=time.time(), last_error="")
                elif result.startswith("FAIL"):
                    err = result[4:].strip() or "独立升级脚本执行失败"
                    snap.update(status="error", progress=f"更新失败：{err}",
                                last_error=err, finished_at=time.time())
                else:
                    # 看门狗：脚本无结果时校验瞬态单元是否仍活跃 + 是否超时，
                    # 避免 installing 永久卡死（脚本被杀 / systemd-run 失败）。
                    snap["progress"] = "正在应用更新，等待脚本结果确认…"
                    ver = _restarted_into_target(snap)
                    hit = None
                    if not ver:
                        hit = _watchdog_timeout(snap)
                        if hit:
                            # 旧版本状态可能缺少 install_started；超时后仍按版本判定。
                            ver = _matched_release_version(snap)
                    if ver:
                        snap.update(status="done",
                                    progress="安装完成，服务已重启并确认",
                                    updated_version=snap.get("updated_version") or ver,
                                    finished_at=time.time(), last_error="")
                    elif hit:
                        snap.update(status="error", last_error=hit[0],
                                    progress=hit[1], finished_at=time.time())
            _STATE.update(snap)
    except Exception:  # noqa: BLE001
        pass


_restore()



# --------------------------------------------------------------- 版本

def _known_installed_version() -> str:
    """VERSION 文件短暂缺失（热替换窗口）时的兜底版本。

    绝不能在这段时间返回 0.0.0：旧逻辑会让管理页误判“有更新”，用户反复
    下载同一个包，形成 100% 后仍提示更新的死循环。
    """
    for key in ("updated_version",):
        v = str(_STATE.get(key) or "").strip()
        if v and v != "0.0.0":
            return v
    info = _STATE.get("info")
    if isinstance(info, dict):
        v = str(info.get("current_version") or "").strip()
        if v and v != "0.0.0":
            return v
    return ""


def current_version() -> str:
    """读取打包/仓库根目录 VERSION；文件暂缺时回退到已知安装版本。"""
    for cand in (_ROOT / "VERSION", Path(__file__).resolve().parent / "VERSION"):
        try:
            v = cand.read_text(encoding="utf-8").strip()
            if v:
                return v
        except OSError:
            continue
    return _known_installed_version() or "0.0.0"


def _vtuple(v: str) -> tuple:
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(x) for x in (nums + [0, 0, 0])[:3])


def is_newer(latest: str, current: str | None = None) -> bool:
    return _version_key(latest) > _version_key(current or current_version())


def _reconcile_info(info: dict | None, current: str | None = None) -> bool:
    """让缓存里的 update_available 与当前真实版本保持一致。

    检查结果有 30 分钟缓存；安装完成后 VERSION 已经变成新版本，但缓存仍可能
    带着旧的 update_available=True，导致页面继续提示更新。每次读取状态都按
    当前版本重算，返回是否有变化（调用方负责持久化）。
    """
    if not isinstance(info, dict):
        return False
    cur = str(current or current_version())
    changed = False
    if str(info.get("current_version") or "") != cur:
        info["current_version"] = cur
        changed = True
    available = is_newer(info.get("version") or "", cur)
    if bool(info.get("update_available")) != available:
        info["update_available"] = available
        changed = True
    return changed



def edition_full() -> bool:
    """旧安装副本类型，仅用于兼容历史 full/lite Release 的资产选择。"""
    try:
        return bool(getattr(features, "DDUO", False) or getattr(features, "GUARD", False))
    except Exception:
        return False


# --------------------------------------------------------------- GitHub

def _pick_asset(assets: list[dict], full: bool) -> dict | None:
    """选择统一安装包，同时兼容 1.0 及更早的 full/lite 双资产。

    1.1 起 Release 只有一个裸名 fpk，旧 full 与 lite 用户都迁移到它；旧 Release
    仍优先选择与旧副本类型一致的资产，避免跨类型降级。
    """
    lite_plain = lite_named = public_named = full_pkg = None
    for a in assets:
        name = a.get("name") or ""
        if not name.endswith(".fpk"):
            continue
        if re.search(r"-full\.fpk$", name):
            full_pkg = a
        elif re.search(r"-lite\.fpk$", name):
            lite_named = a
        elif re.search(r"-public\.fpk$", name):
            public_named = a
        elif re.match(r"^fnmedia-ext-.+\.fpk$", name):
            lite_plain = a
    if full:
        return full_pkg or lite_plain
    return lite_plain or lite_named or public_named


def _version_key(tag: str) -> tuple:
    """Release tag → 可比较版本元组（兼容 1.0.1-beta.1 这类预发布号）。

    正式版 > 同基础版本的任何预发布（beta 切回正式通道时能检测到正式版更新）；
    预发布之间按 alpha<beta<rc 及序号比较。元组第 4 位 1=正式/0=预发布。"""
    t = str(tag or "").lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", t)
    major = int(m.group(1)) if m else 0
    minor = int(m.group(2)) if m and m.group(2) is not None else 0
    patch = int(m.group(3)) if m and m.group(3) is not None else 0
    pre = re.search(r"(alpha|beta|rc)[.\-]?(\d*)", t, re.I)
    if pre:
        rank = {"alpha": 0, "beta": 1, "rc": 2}.get(pre.group(1).lower(), 1)
        num = int(pre.group(2)) if pre.group(2) else 0
        return (major, minor, patch, 0, rank, num)
    return (major, minor, patch, 1, 0, 0)


def _get_channel() -> str:
    """更新通道：stable=仅正式版；beta=正式+预发布。默认 stable。"""
    try:
        ch = str(_config.config.peek().get("update_channel", "stable")
                 or "stable").strip().lower()
        return ch if ch in ("stable", "beta") else "stable"
    except Exception:
        return "stable"


def _fetch_release_sync() -> dict | None:
    """拉取最新 Release（同步，固定在工作线程执行，绝不阻塞事件循环）。

    注意不能只用 /releases/latest：GitHub 的 latest 端点会跳过 prerelease，
    导致公开测试版（如 1.0.1-beta.1）永远检测不到。这里拉 Release 列表，
    取非草稿中版本号最高的一个（含预发布）。同时复用预留的更新/订阅代理通道，
    国内直连 api.github.com 不稳定时可经代理获取。
    """
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "fnmedia-ext-updater"}
    channel = _get_channel()
    last_err = ""
    no_release = ""
    for proxy in _proxy_candidates():
        try:
            kwargs = dict(timeout=httpx.Timeout(20, connect=12),
                          follow_redirects=True, trust_env=False,
                          headers=headers)
            if proxy:
                kwargs["proxy"] = proxy
            with httpx.Client(**kwargs) as client:
                if channel == "stable":
                    # The release list is paginated newest-first. After many
                    # beta releases the last stable v2.0.0 falls off the first
                    # 20 entries, so a list-based stable check falsely said
                    # "no stable Release" (issue #200). /releases/latest is
                    # GitHub's stable-only endpoint and avoids pagination.
                    r = client.get(f"{API_BASE}/latest")
                    if r.status_code == 404:
                        no_release = (
                            "当前更新通道（stable）暂无可用正式版 Release；"
                            "可在管理台切换到 Beta 通道查看预发布")
                        break
                    if r.status_code != 200:
                        raise RuntimeError(f"GitHub 返回 {r.status_code}")
                    release = r.json()
                    if not isinstance(release, dict) or release.get("draft") \
                            or release.get("prerelease"):
                        no_release = "当前更新通道（stable）暂无可用正式版 Release"
                        break
                    return release
                # beta 通道：拉一页 100 条，正式版+预发布都参与比较。
                r = client.get(f"{API_BASE}?per_page=100")
                if r.status_code != 200:
                    raise RuntimeError(f"GitHub 返回 {r.status_code}")
                releases = r.json()
            candidates = [x for x in releases
                          if isinstance(x, dict) and not x.get("draft")]
            if not candidates:
                no_release = f"当前更新通道（{channel}）无可用 Release"
                break
            candidates.sort(
                key=lambda x: _version_key(x.get("tag_name", "")),
                reverse=True)
            return candidates[0]
        except Exception as exc:  # noqa: BLE001
            last_err = f"{'代理' if proxy else '直连'}：" \
                       f"{type(exc).__name__} {str(exc)[:80]}"
            continue
    if no_release:
        raise RuntimeError(no_release)
    raise RuntimeError("检查更新的所有网络通道均失败：" + last_err)


def _normalize(release: dict, full: bool) -> dict:
    tag = (release.get("tag_name") or "").lstrip("v")
    assets = release.get("assets") or []
    pkg = _pick_asset(assets, full)
    sum_url = ""
    if pkg:
        want = pkg.get("name") + ".sha256"
        for a in assets:
            if a.get("name") == want:
                sum_url = a.get("browser_download_url") or ""
                break
    return {
        "version": tag,
        "name": release.get("name") or tag,
        "notes": (release.get("body") or "").strip(),
        "published_at": release.get("published_at") or "",
        "html_url": release.get("html_url") or "",
        "edition": "standard",
        "asset": (pkg.get("browser_download_url") if pkg else ""),
        "asset_name": (pkg.get("name") if pkg else ""),
        "asset_size": (pkg.get("size") if pkg else 0),
        "sum_url": sum_url,
        "has_package": bool(pkg),
    }


def check_sync(force: bool = False) -> dict:
    """检查更新（同步、带缓存）。仅在工作线程执行，避免网络阻塞事件循环。"""
    now = time.time()
    cached = False
    busy = False
    with _LOCK:
        if (not force and _STATE["info"]
                and now - _STATE["last_check"] < CHECK_TTL):
            cached = True
        elif _STATE["status"] in ("checking", "downloading", "installing"):
            busy = True
        else:
            _STATE["status"] = "checking"
            _STATE["progress"] = "正在检查 GitHub 更新…"
    if cached or busy:
        # issue #169：管理页重新检测走的是 /update/check，而不是 /update/status。
        # 这里必须像 status() 一样核对 apply-result / 看门狗 / 版本完成状态，
        # 否则升级完成后重新检测会永远回显旧的 installing。
        return _view()

    full = edition_full()
    try:
        release = _fetch_release_sync()
        if not release or release.get("draft"):
            raise RuntimeError("未获取到有效 Release")
        info = _normalize(release, full)
        cur = current_version()
        info["current_version"] = cur
        info["update_available"] = is_newer(info["version"], cur)
        with _LOCK:
            _STATE.update(info=info, last_check=now, last_error="",
                          status="idle", progress="")
        _persist()
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _STATE.update(last_check=now, last_error=str(exc),
                          status="error", progress="检查更新失败")
        _persist()
    return _view()


async def check(force: bool = False) -> dict:
    """异步入口：把同步网络检查丢到工作线程，绝不占用事件循环。"""
    return await asyncio.to_thread(check_sync, force)


def _snapshot() -> dict:
    """组装状态视图（不加锁；调用方需自行确保不在写竞争中或已持锁）。"""
    cur = current_version()
    info = dict(_STATE["info"]) if _STATE["info"] else None
    # 只修正返回给页面的副本；需要持久化的调用方会显式 _reconcile_info。
    _reconcile_info(info, cur)
    return {
        "code": 0,
        "current_version": cur,
        "edition": "standard",
        "channel": _get_channel(),
        "status": _STATE["status"],
        "progress": _STATE["progress"],
        "last_check": _STATE["last_check"],
        "last_error": _STATE["last_error"],
        "update": info,
        "updated_version": _STATE["updated_version"],
        "finished_at": _STATE["finished_at"],
    }


def _view() -> dict:
    with _LOCK:
        # 安装由独立脚本执行；每次读状态时核对其真实结果，绝不提前报成功。
        result = _apply_result_text()
        changed = _reconcile_info(_STATE.get("info"), current_version())
        # “安装完成”只短暂展示；否则管理页会永远停在“服务正在重启”。
        if _STATE["status"] == "done":
            finished = float(_STATE.get("finished_at") or 0.0)
            if not finished or time.time() - finished > _DONE_TTL:
                _STATE.update(status="idle", progress="")
                changed = True
        if _STATE["status"] in ("installing", "done"):
            if result.startswith("OK "):
                ver = result[3:].strip()
                if _STATE["status"] != "done" or (
                        ver and _STATE.get("updated_version") != ver):
                    _STATE.update(status="done",
                                  progress="安装完成，服务已重启并确认",
                                  updated_version=ver
                                  or _STATE.get("updated_version", ""),
                                  finished_at=time.time(), last_error="")
                    changed = True
            elif result.startswith("FAIL"):
                err = result[4:].strip() or "独立升级脚本执行失败"
                if _STATE["status"] != "error" or _STATE.get("last_error") != err:
                    _STATE.update(status="error", progress=f"更新失败：{err}",
                                  last_error=err, finished_at=time.time())
                    changed = True
            else:
                # issue #156：轮询期间同样要跑看门狗，否则脚本被杀后永久卡在 installing。
                ver = _restarted_into_target(_STATE)
                hit = None
                if not ver:
                    hit = _watchdog_timeout(_STATE)
                    if hit:
                        ver = _matched_release_version(_STATE)
                if ver:
                    _STATE.update(status="done",
                                  progress="安装完成，服务已重启并确认",
                                  updated_version=_STATE.get("updated_version") or ver,
                                  finished_at=time.time(), last_error="")
                    changed = True
                elif hit:
                    _STATE.update(status="error", last_error=hit[0],
                                  progress=hit[1], finished_at=time.time())
                    changed = True
        if changed:
            _persist()
        return _snapshot()


def status() -> dict:
    return _view()


# --------------------------------------------------------------- 下载 / 安装

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


async def start_update() -> dict:
    """触发一次“下载校验 → 系统安装覆盖”的升级（仅管理页显式调用）。"""
    with _LOCK:
        if _STATE["status"] in ("checking", "downloading", "installing"):
            return {"code": 409, "msg": "已有更新任务在进行中", "data": _snapshot()}
        info = dict(_STATE["info"]) if _STATE["info"] else None
        if info and _reconcile_info(info, current_version()):
            _STATE["info"] = info
            _persist()
        if not info or not info.get("update_available"):
            return {"code": 400, "msg": "当前已是最新版本，无需更新", "data": _snapshot()}
        # 双保险：即使缓存标记异常，目标版本也必须严格新于当前版本。
        if not is_newer(info.get("version") or "", current_version()):
            info["update_available"] = False
            _STATE["info"] = info
            _persist()
            return {"code": 400, "msg": "当前已是最新版本，无需更新", "data": _snapshot()}
        if not info.get("asset"):
            return {"code": 400, "msg": "该版本未提供对应安装包", "data": _snapshot()}
        # 自更新走 systemd-run 瞬态单元热替换，无需应用中心 CLI。
        euid = _current_euid()
        if euid is not None and euid != 0:
            return {"code": 500, "msg": "自更新需要以 root 运行（应用特权未就绪）",
                    "data": _snapshot()}
        _STATE["status"] = "downloading"
        _STATE["progress"] = "正在下载安装包…"
    _persist()

    asyncio.get_event_loop().run_in_executor(
        None, lambda: _blocking_install(info, None))
    return {"code": 0, "msg": "已开始下载并安装更新", "data": _view()}


def _proxy_candidates() -> list[str | None]:
    """更新下载的通道候选，按优先级：update_proxy、subscription_proxy、直连。

    服务以干净 systemd 环境运行（无 *_proxy），国内直连 GitHub Release 附件
    CDN 常握手超时，因此允许用户在管理页为“更新”单独配置代理。
    """
    cands: list[str | None] = []
    if _config is not None:
        try:
            cfg = _config.config.peek()
            for key in ("update_proxy", "subscription_proxy"):
                v = (cfg.get(key) or "").strip()
                if v and v not in cands:
                    cands.append(v)
        except Exception:  # noqa: BLE001
            pass
    cands.append(None)  # 直连兜底
    return cands


def _download_with_fallbacks(url: str, dest: Path, total_hint: int = 0) -> None:
    """依次尝试各代理通道流式下载到 dest；任一通道完整成功即返回。"""
    last_err = ""
    for i, proxy in enumerate(_proxy_candidates()):
        tag = "代理" if proxy else "直连"
        try:
            kwargs = dict(timeout=httpx.Timeout(DOWNLOAD_TIMEOUT, connect=15),
                          follow_redirects=True, trust_env=False,
                          headers={"User-Agent": "fnmedia-ext-updater"})
            if proxy:
                kwargs["proxy"] = proxy
            with httpx.Client(**kwargs) as cli:
                with cli.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    total = int(resp.headers.get("content-length") or total_hint or 0)
                    got = 0
                    tmp = dest.with_suffix(dest.suffix + ".part")
                    with tmp.open("wb") as f:
                        for chunk in resp.iter_bytes(1 << 20):
                            f.write(chunk)
                            got += len(chunk)
                            if total:
                                pct = got * 100 // total
                                with _LOCK:
                                    _STATE["progress"] = f"下载中 {pct}%（{tag}）"
                    # 大小校验（有 content-length 时）
                    if total and got != total:
                        raise RuntimeError(f"下载不完整 {got}/{total}")
                    tmp.replace(dest)
            return
        except Exception as exc:  # noqa: BLE001
            last_err = f"{tag}：{type(exc).__name__} {str(exc)[:80]}"
            try:
                dest.with_suffix(dest.suffix + ".part").unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            continue
    raise RuntimeError("所有下载通道均失败：" + last_err)


def _get_text_with_fallbacks(url: str) -> str:
    last_err = ""
    for proxy in _proxy_candidates():
        try:
            kwargs = dict(timeout=httpx.Timeout(30, connect=12),
                          follow_redirects=True, trust_env=False,
                          headers={"User-Agent": "fnmedia-ext-updater"})
            if proxy:
                kwargs["proxy"] = proxy
            with httpx.Client(**kwargs) as cli:
                r = cli.get(url)
                r.raise_for_status()
                return r.text
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
    raise RuntimeError("下载校验文件失败：" + last_err)


def _live_root() -> Path:
    """当前运行的应用根目录（repo/）。"""
    return Path(__file__).resolve().parent.parent


def _write_upgrade_script(pkg: Path, target_version: str, work: Path) -> Path:
    """生成独立热替换脚本。由 systemd-run 瞬态单元以 root 执行。
    所有路径经 shlex.quote；version 先过白名单；工作目录为私有随机目录。"""
    _check_update_name(target_version, "version")
    root = _live_root()
    script = work / "apply-update.sh"
    marker = work / "apply-result"
    extract = work / ("extract-" + target_version.replace(".", "_"))
    work_q = shlex.quote(str(work))
    pkg_q = shlex.quote(str(pkg))
    extract_q = shlex.quote(str(extract))
    root_q = shlex.quote(str(root))
    marker_q = shlex.quote(str(marker))
    body = f"""#!/usr/bin/env bash
# fnmedia-ext 自更新热替换（瞬态系统单元执行，与 fpk upgrade 生命周期等价）。
set -uo pipefail
WORK={work_q}
exec >"$WORK/apply.log" 2>&1
echo "[upd] start $(date -Is) target={target_version}"
PKG={pkg_q}; EXTRACT={extract_q}; ROOT={root_q}; MARK={marker_q}
fail(){{ echo "[upd] FAIL: $*"; echo "FAIL $*" > "$MARK"; exit 1; }}
# 任何退出路径都要留下结果标记：被杀（SIGTERM）/set -u 报错/中途 return 时
# 也写 FAIL，避免管理页永远停在「等待执行结果确认」（issue #156）。
cleanup(){{ rc=$?; if [ ! -s "$MARK" ]; then echo "[upd] FAIL: 异常退出 rc=$rc（见本目录 apply.log）"; echo "FAIL 升级脚本异常退出（rc=$rc）" > "$MARK"; fi }}
trap cleanup EXIT
rm -rf "$EXTRACT"; mkdir -p "$EXTRACT"
# fpk 外层为 tar.gz，内层 app.tgz 内是 repo/
tar xzf "$PKG" -C "$EXTRACT" app.tgz || fail "解开 fpk 失败"
tar xzf "$EXTRACT/app.tgz" -C "$EXTRACT" || fail "解开 app.tgz 失败"
[ -f "$EXTRACT/repo/deploy/install.sh" ] || fail "包内缺少 repo/deploy/install.sh"
[ -f "$EXTRACT/repo/VERSION" ] || fail "包内缺少 VERSION"
NEWVER="$(cat "$EXTRACT/repo/VERSION" 2>/dev/null | tr -d '[:space:]')"
echo "[upd] new version=$NEWVER"
# 备份运行态：state + 用户自行导入/产生的本地资产（guard 源、spider jar、
# 本地配置等）。这些不随安装包分发，但热替换必须原样保留。
BK="$WORK/state-backup.tar.gz"
rm -f "$BK" "$WORK/localjson-backup.tar.gz"
TARARGS=()
[ -d "$ROOT/state" ] && TARARGS+=(state)
[ -d "$ROOT/proxy/assets/guard" ] && TARARGS+=(proxy/assets/guard)
[ -d "$ROOT/proxy/assets/spiders" ] && TARARGS+=(proxy/assets/spiders)
[ -d "$ROOT/proxy/assets/catvod" ] && TARARGS+=(proxy/assets/catvod)
[ -d "$ROOT/proxy/assets/drpy" ] && TARARGS+=(proxy/assets/drpy)
if [ "${{#TARARGS[@]}}" -gt 0 ]; then
  tar --ignore-failed-read -czf "$BK" -C "$ROOT" "${{TARARGS[@]}}" || true
fi
( cd "$ROOT" 2>/dev/null && find proxy -name '*local.json' -type f 2>/dev/null \
  | tar --ignore-failed-read -czf /tmp/fnmedia-update/localjson-backup.tar.gz -T - ) || true
# 停服（supervise 自动还原官方 socket）
systemctl stop fnmedia-ext.service || true
sleep 2
# 覆盖代码：绝不使用 --delete（避免删掉用户自导入源/jar）。仅把包内文件叠加
# 覆盖到 ROOT，并显式排除全部用户运行数据；这些目录 live 上有用户文件、包里
# 只有 .gitkeep 占位，叠加不会触碰它们。
RSYNC_EX=(
  --exclude='.venv/' --exclude='state/' --exclude='__pycache__/'
  --exclude='*.pyc' --exclude='proxy/assets/guard/'
  --exclude='proxy/assets/spiders/' --exclude='proxy/assets/catvod/'
  --exclude='proxy/assets/drpy/' --exclude='*local.json'
)
if command -v rsync >/dev/null 2>&1; then
  rsync -a "${{RSYNC_EX[@]}}" "$EXTRACT/repo/" "$ROOT/" || fail "rsync 覆盖代码失败"
else
  ( cd "$EXTRACT/repo" && tar --exclude='.venv' --exclude='state' \
      --exclude='__pycache__' --exclude='*.pyc' \
      --exclude='proxy/assets/guard' --exclude='proxy/assets/spiders' \
      --exclude='proxy/assets/catvod' --exclude='proxy/assets/drpy' \
      --exclude='*local.json' -cf - . ) | ( cd "$ROOT" && tar -xf - ) \
      || fail "tar 覆盖代码失败"
fi
# 恢复运行态（state / 本地资产 / local.json）
[ -f "$BK" ] && tar xzf "$BK" -C "$ROOT" || true
[ -f "$WORK/localjson-backup.tar.gz" ] && tar xzf "$WORK/localjson-backup.tar.gz" -C "$ROOT" || true
# 仅清理字节码缓存（不碰任何数据文件）
find "$ROOT/proxy" -name '__pycache__' -type d -prune -exec rm -rf {{}} + 2>/dev/null || true
echo "[upd] code replaced; installed VERSION=$(cat "$ROOT/VERSION" 2>/dev/null)"
# 渲染 systemd 单元并重启（install.sh 内部会 daemon-reload/enable/restart）
bash "$ROOT/deploy/install.sh" || fail "install.sh 启动失败"
sleep 3
if systemctl is-active --quiet fnmedia-ext.service; then
  echo "[upd] OK service active; VERSION=$(cat "$ROOT/VERSION")"
  # 自更新绕过了应用中心：install.sh 只做 systemctl，应用中心记录仍停在未启用，
  # 页面会显示「启用」按钮（issue #176）。服务 active 后通知应用中心 start
  # 刷新其状态；命令缺失或失败不阻断本次升级（旧版 fnOS/离线环境）。
  AC="$(command -v appcenter-cli 2>/dev/null || true)"
  [ -n "$AC" ] || AC=/usr/trim/bin/appcenter-cli
  if [ -x "$AC" ]; then
    "$AC" start fnmedia-ext >/dev/null 2>&1 || echo "[upd] WARN appcenter start 失败（不影响服务）"
  else
    echo "[upd] WARN 未找到 appcenter-cli，跳过应用中心启用"
  fi
  echo "OK $NEWVER" > "$MARK"
else
  fail "服务未正常启动"
fi
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _launch_transient_updater(pkg: Path, target_version: str) -> dict:
    """用 systemd-run 启动独立瞬态单元执行热替换；单元独立于本服务 cgroup。

    返回本次升级的落盘元信息（work_dir/apply_result_path/install_started/
    update_unit），由调用方写入进度状态。历史实现在这里漏传 work 参数，
    _write_upgrade_script(pkg, target_version) 直接 TypeError 被外层 except
    吞掉，用户看到「下载完成后版本不变」（#136）。
    """
    work = _new_work_dir()
    script = _write_upgrade_script(pkg, target_version, work)
    # 先清结果标记
    try:
        (Path("/tmp/fnmedia-update") / "apply-result").unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    unit = "fnmedia-ext-auto-update.service"
    meta = {"work_dir": str(work),
            "apply_result_path": str(work / "apply-result"),
            "install_started": time.time(),
            "update_unit": unit if shutil.which("systemd-run") else ""}
    # issue #160：脚本可能在本函数返回前就停服（解包很快时），必须先把结果
    # 路径/起始时间落盘，否则重启后的新进程读不到 apply-result_path，永久卡在
    # 「等待脚本结果确认」。
    with _LOCK:
        _STATE.update(status="installing",
                      progress="升级脚本已启动，等待执行结果确认…",
                      updated_version=target_version, **meta)
    _persist()
    if shutil.which("systemd-run"):
        cmd = ["systemd-run", "--unit", unit, "--collect",
               "--description", "fnmedia-ext self update",
               "/bin/bash", str(script)]
    else:
        # 兜底：setsid 完全脱离（无 systemd-run 的环境）
        cmd = ["setsid", "/bin/bash", str(script)]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    # 给瞬态单元一点启动时间
    time.sleep(1.5)
    return meta


def _blocking_install(info: dict, binp: str) -> None:
    tmp_dir = Path("/tmp/fnmedia-update")
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        pkg_name = info["asset_name"] or "fnmedia-ext.fpk"
        pkg_path = tmp_dir / pkg_name

        with _LOCK:
            _STATE["status"] = "downloading"
            _STATE["progress"] = "正在下载安装包…"
        _persist()

        # 多通道下载（更新代理 → 订阅代理 → 直连），自动回退。
        _download_with_fallbacks(
            info["asset"], pkg_path, int(info.get("asset_size") or 0))

        # sha256 强制校验：Release 必须带 .sha256 附件。
        if info.get("sum_url"):
            expect = _get_text_with_fallbacks(info["sum_url"]).strip().split()[0].lower()
            actual = _sha256(pkg_path)
            if not expect or not re.fullmatch(r"[0-9a-f]{64}", expect):
                raise RuntimeError("校验文件格式异常，已中止")
            if expect != actual:
                raise RuntimeError("sha256 校验不一致，已中止安装")
        else:
            raise RuntimeError("Release 缺少 sha256 校验附件，已中止")

        with _LOCK:
            _STATE["status"] = "installing"
            _STATE["progress"] = "正在应用更新（服务将短暂重启）…"
            _STATE["installed_path"] = str(pkg_path)
        _persist()

        # 走自包含的瞬态系统单元完成热替换（systemd-run，独立于本服务的 cgroup，
        # 停 fnmedia-ext 不会连带杀掉它）。它与 fpk 的 upgrade_init/callback 等价：
        # 停服→备份 state→解包校验→rsync 覆盖 repo 代码（保留 .venv/state）→
        # 恢复 state→install.sh 渲染并重启服务。不依赖应用中心 wizard RPC。
        launch = _launch_transient_updater(pkg_path, info["version"])

        with _LOCK:
            # 脚本刚启动不代表成功；status() 必须等 apply-result=OK 才能进入 done。
            _STATE.update(status="installing",
                          progress="升级脚本已启动，等待执行结果确认…",
                          updated_version=info["version"])
            if isinstance(launch, dict):
                _STATE.update(launch)
        _persist()
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _STATE.update(status="error",
                          progress=f"更新失败：{exc}",
                          last_error=str(exc))
        _persist()


# --------------------------------------------------------------- 后台周期检查

async def periodic_loop(stop_event: asyncio.Event) -> None:
    """启动后延迟首检，之后每 PERIOD 秒只读检查一次（绝不自动安装）。"""
    try:
        await asyncio.wait_for(
            asyncio.shield(stop_event.wait()), timeout=BOOT_DELAY)
        return
    except asyncio.TimeoutError:
        pass
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(check_sync, False)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(
                asyncio.shield(stop_event.wait()), timeout=PERIOD)
        except asyncio.TimeoutError:
            continue
