"""弹幕烧录（预生成）：把弹幕画进画面，产出可直接播放的 HLS。

为什么需要它：iOS 端的官方影视 App 用系统播放器，既没有弹幕渲染层，也不能像
Android 那样靠 libass 吃 ASS 字幕轨；悬浮窗、注入、重打包在 iOS 上都走不通。
唯一全端可见的做法是在服务端把弹幕烧进视频帧，客户端只当普通 HLS 播放。

设计要点：
- **默认关闭、按需生成**：只有用户在管理台点「生成弹幕版」才会跑，不参与现有
  秒播链路；生成结果以独立线路 ``danmaku-burn::<series_key>`` 出现在该片线路墙，
  用户点它才播烧录版。
- 单并发后台任务：同一时间只跑一个 ffmpeg，避免抢播放入口/海报的 CPU。
- 优先 VAAPI（实测 1080p 约 2.7× 实时、0.1 核），不可用时回退 libx264。
- 输出目录：``<state>/danmaku-burn/<series_key>/<index>/{index.m3u8,segNNNN.ts}``，
  只有 meta 里 ``state == "done"`` 才对外提供，避免播到半成品。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

import danmaku
from state_paths import data_dir

_log = logging.getLogger("fnmedia.danmakuburn")

LINE_PREFIX = "danmaku-burn::"
VAAPI_DEV = "/dev/dri/renderD128"
_KEEP_SERIES = 8          # 最多保留多少部片的烧录产物
_HLS_TIME = 4

_JOBS: dict[str, dict] = {}      # job_key -> job
_QUEUE: asyncio.Queue | None = None
_WORKER: asyncio.Task | None = None
_RUNNING: str = ""


def _root() -> Path:
    p = Path(data_dir("danmaku-burn"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def series_key(og: str, season: int) -> str:
    raw = f"{og}|{int(season or 0)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def line_name(skey: str) -> str:
    return LINE_PREFIX + skey


def is_line(line: object) -> bool:
    return isinstance(line, str) and line.startswith(LINE_PREFIX)


def key_of_line(line: str) -> str:
    return line[len(LINE_PREFIX):] if is_line(line) else ""


def ep_dir(skey: str, index: int) -> Path:
    return _root() / skey / f"ep{int(index)}"


def playlist_rel(skey: str, index: int) -> str:
    return f"/v/danmaku/burn/{skey}/{int(index)}/index.m3u8"


def file_path(skey: str, index: int, name: str) -> Path | None:
    """只允许取该集目录下的普通文件名，杜绝路径穿越。"""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", name or ""):
        return None
    p = ep_dir(skey, index) / name
    try:
        if not p.is_file():
            return None
    except OSError:
        return None
    return p


def read_playlist(skey: str, index: int) -> str | None:
    """读取已生成的烧录清单；不存在或为空返回 None。"""
    p = ep_dir(skey, index) / "index.m3u8"
    try:
        text = p.read_text("utf-8")
    except OSError:
        return None
    return text if "#EXTM3U" in text[:64] else None


def seg_path(skey: str, index: int, name: str) -> Path | None:
    """分片/允许文件名 → 磁盘路径（白名单校验，防目录穿越）。"""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", name or ""):
        return None
    if not (name.endswith(".ts") or name.endswith(".m4s") or name.endswith(".mp4")
            or name.endswith(".aac")):
        return None
    p = ep_dir(skey, index) / name
    return p if p.is_file() else None


def read_meta(skey: str, index: int) -> dict:
    try:
        return json.loads((ep_dir(skey, index) / "meta.json").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _write_meta(skey: str, index: int, meta: dict) -> None:
    d = ep_dir(skey, index)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False), "utf-8")
    os.replace(tmp, d / "meta.json")


def episodes(skey: str) -> dict[int, dict]:
    """该片已生成完成的集：{index: meta}。"""
    out: dict[int, dict] = {}
    base = _root() / skey
    if not base.is_dir():
        return out
    for d in base.iterdir():
        m = re.fullmatch(r"ep(\d+)", d.name)
        if not m:
            continue
        meta = read_meta(skey, int(m.group(1)))
        if meta.get("state") == "done" and (d / "index.m3u8").is_file():
            out[int(m.group(1))] = meta
    return out


def series_for(og: str) -> list[dict]:
    """该影片所有已完成的烧录线（按季分组），供线路墙出卡。"""
    found: list[dict] = []
    base = _root()
    if not base.is_dir():
        return found
    for d in base.iterdir():
        ms = None
        for sub in (d.iterdir() if d.is_dir() else []):
            if re.fullmatch(r"ep(\d+)", sub.name):
                ms = read_meta(d.name, int(sub.name[2:]))
                break
        if not ms or ms.get("og") != og:
            continue
        eps = episodes(d.name)
        if not eps:
            continue
        found.append({
            "series_key": d.name,
            "season": int(ms.get("season") or 0),
            "title": ms.get("title") or "",
            "episodes": eps,
            "first_index": min(eps),
        })
    return found


def episodes_count(skey: str) -> int:
    eps = episodes(skey)
    return (max(eps) + 1) if eps else 0


def _vaapi_ok() -> bool:
    try:
        return os.path.exists(VAAPI_DEV)
    except OSError:
        return False


def jobs() -> list[dict]:
    rows = [dict(j) for j in _JOBS.values()]
    for j in rows:
        j.pop("ass_path", None)
    rows.sort(key=lambda j: float(j.get("started") or 0), reverse=True)
    return rows


def _job_key(skey: str, index: int) -> str:
    return f"{skey}:{int(index)}"


async def start(*, og: str, title: str, season: int, episode: int, index: int,
                src_url: str, duration: float = 0.0) -> dict:
    """入队一集烧录任务；同一集重复点击只返回已有任务。"""
    skey = series_key(og, season)
    jk = _job_key(skey, index)
    cur = _JOBS.get(jk)
    if cur and cur.get("state") in ("queued", "running"):
        return dict(cur)
    done = read_meta(skey, index)
    if done.get("state") == "done" and done.get("src") == src_url:
        return dict(done, state="done", reused=True)
    job = {
        "key": jk, "series_key": skey, "index": int(index),
        "og": og, "title": title, "season": int(season or 0),
        "episode": int(episode or 0), "src": src_url,
        "state": "queued", "progress": 0.0, "seconds": 0.0,
        "started": time.time(), "finished": 0.0, "error": "", "log": "",
        "encoder": "", "duration": float(duration or 0.0),
    }
    _JOBS[jk] = job
    _log.info("burn queued key=%s title=%s ep=%s", jk, title, episode)
    await _ensure_worker()
    await _QUEUE.put(jk)
    return dict(job)


async def _ensure_worker() -> None:
    global _QUEUE, _WORKER
    if _QUEUE is None:
        _QUEUE = asyncio.Queue()
    if _WORKER is None or _WORKER.done():
        _WORKER = asyncio.create_task(_worker_loop())


async def _worker_loop() -> None:
    global _RUNNING
    while True:
        jk = await _QUEUE.get()
        job = _JOBS.get(jk)
        if not job or job.get("state") != "queued":
            continue
        _RUNNING = jk
        try:
            await _run_job(job)
        except Exception as exc:  # noqa: BLE001
            _log.warning("burn failed key=%s err=%s", jk, exc)
            job.update(state="error", error=str(exc), finished=time.time())
            _write_meta(job["series_key"], job["index"],
                        {**job, "state": "error", "ass_path": ""})
        finally:
            _RUNNING = ""
            try:
                _prune()
            except Exception:  # noqa: BLE001
                pass


def _dir_bytes(path: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.stat(os.path.join(base, name), follow_symlinks=False).st_size
            except OSError:
                pass
    return total


def cache_stats() -> dict:
    """烧录缓存体积与集数；只读目录，不加载分片。"""
    base = _root()
    series = episodes = total = 0
    for d in base.iterdir():
        if d.is_symlink() or not d.is_dir():
            continue
        series += 1
        for ep in d.iterdir():
            if ep.is_symlink() or not ep.is_dir() or not ep.name.startswith("ep"):
                continue
            episodes += 1
            total += _dir_bytes(ep)
    return {"series": series, "episodes": episodes, "bytes": total}


def active_keys() -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for job in _JOBS.values():
        if job.get("state") in ("queued", "running"):
            keys.add((str(job.get("series_key") or ""), int(job.get("index") or 0)))
    return keys


def clean_cache(keep_active: bool = True) -> dict:
    """删除所有已生成的烧录产物；默认保留正在生成/排队的集。"""
    base = _root()
    active = active_keys() if keep_active else set()
    removed_series = removed_bytes = kept_active = 0
    for d in list(base.iterdir()):
        if d.is_symlink() or not d.is_dir():
            continue
        if any(skey == d.name for skey, _idx in active):
            kept_active += 1
            continue
        size = _dir_bytes(d)
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            removed_series += 1
            removed_bytes += size
    _log.info("burn cache cleaned series=%s bytes=%s kept_active=%s",
              removed_series, removed_bytes, kept_active)
    return {"removed_series": removed_series, "bytes": removed_bytes,
            "kept_active": kept_active}


def _prune() -> None:
    base = _root()
    dirs = [d for d in base.iterdir() if d.is_dir()]
    if len(dirs) <= _KEEP_SERIES:
        return
    dirs.sort(key=lambda d: d.stat().st_mtime)
    for d in dirs[:len(dirs) - _KEEP_SERIES]:
        shutil.rmtree(d, ignore_errors=True)
        _log.info("burn pruned %s", d.name)


async def _run_job(job: dict) -> None:
    skey, index = job["series_key"], job["index"]
    d = ep_dir(skey, index)
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob("seg*.ts"):
        old.unlink(missing_ok=True)
    (d / "index.m3u8").unlink(missing_ok=True)

    job["state"] = "running"
    items = await danmaku.for_title(job.get("title") or "", job.get("season") or 0,
                                    job.get("episode") or 0)
    lines = items.get("items") or []
    if not lines:
        raise RuntimeError("没有取到弹幕（匹配失败或该集无评论）")
    ass_text = danmaku.ass_for(lines, title=job.get("title") or "")
    ass_path = d / "danmaku.ass"
    ass_path.write_text(ass_text, "utf-8")
    job["comments"] = len(lines)

    encoders = ["vaapi", "libx264"] if _vaapi_ok() else ["libx264"]
    last = ""
    for enc in encoders:
        job["encoder"] = enc
        rc, err = await _ffmpeg(job, d, ass_path, enc)
        if rc == 0 and (d / "index.m3u8").is_file():
            meta = {**job, "state": "done", "ass_path": "", "finished": time.time(),
                    "error": "", "segments": len(list(d.glob("seg*.ts")))}
            _write_meta(skey, index, meta)
            job.update(state="done", finished=meta["finished"],
                       segments=meta["segments"], progress=1.0)
            _log.info("burn done key=%s enc=%s segs=%s secs=%.0f",
                      job["key"], enc, meta["segments"], job["seconds"])
            return
        last = err[-400:]
    raise RuntimeError(f"ffmpeg 失败: {last}")


async def _ffmpeg(job: dict, d: Path, ass_path: Path, enc: str) -> tuple[int, str]:
    ass = str(ass_path).replace("\\", "\\\\").replace(":", "\\:")
    common = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
              "-allowed_extensions", "ALL", "-allowed_segment_extensions", "ALL",
              "-extension_picky", "false",
              "-protocol_whitelist", "file,http,https,tcp,tls,crypto,data",
              "-progress", "pipe:1", "-nostats"]
    if enc == "vaapi":
        cmd = common + [
            "-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEV,
            "-hwaccel_output_format", "vaapi", "-i", job["src"],
            "-vf", f"hwdownload,format=nv12,ass=filename={ass},hwupload",
            "-c:v", "h264_vaapi", "-qp", "24", "-c:a", "copy",
        ]
    else:
        cmd = common + [
            "-i", job["src"],
            "-vf", f"ass=filename={ass}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "copy",
        ]
    cmd += ["-f", "hls", "-hls_time", str(_HLS_TIME), "-hls_playlist_type", "vod",
            "-hls_segment_filename", str(d / "seg%04d.ts"),
            str(d / "index.m3u8")]
    _log.info("burn ffmpeg enc=%s key=%s", enc, job["key"])
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    err_chunks: list[str] = []

    async def _drain_err() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.readline()
            if not chunk:
                return
            err_chunks.append(chunk.decode("utf-8", "replace"))
            del err_chunks[:-40]

    err_task = asyncio.create_task(_drain_err())
    assert proc.stdout is not None
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            break
        txt = raw.decode("utf-8", "replace").strip()
        if txt.startswith("out_time_us=") or txt.startswith("out_time_ms="):
            try:
                v = int(txt.split("=", 1)[1])
                job["seconds"] = round(v / 1_000_000, 1)
                dur = float(job.get("duration") or 0)
                if dur > 0:
                    job["progress"] = round(min(0.99, job["seconds"] / dur), 3)
            except ValueError:
                pass
    rc = await proc.wait()
    await err_task
    job["log"] = "".join(err_chunks)[-1500:]
    return rc, job["log"]
