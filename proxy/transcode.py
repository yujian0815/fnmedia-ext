"""服务端转码：把浏览器无法解码的源（MKV / HEVC / DV / 10bit / E-AC3 等）
实时转成 H.264 + AAC 的 HLS，供网页播放器直接播放。

设计要点：
- 单文件一个 job：同源同参数复用同一个 ffmpeg 进程，避免拖动进度条时反复起进程。
- 优先 GPU（NVDEC 解码 + NVENC 编码），不可用回退纯 CPU（libx264）；启动失败自动降级。
- 输出到本插件 state/transcode/<key>/，index.m3u8 用 event 类型边转边播。
- 空闲 45s 无分片请求即杀进程并清目录；ffmpeg 用 -readrate 限速，不会一次把
  整部片全速转完占满 GPU。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

_log = logging.getLogger("fnmedia.transcode")

_ROOT = Path(__file__).resolve().parent / "state" / "transcode"
_IDLE_TIMEOUT = 45.0
_START_TIMEOUT = 35.0
_MAX_JOBS = 4

JOBS: dict[str, dict] = {}
_LOCKS: dict[str, asyncio.Lock] = {}
_ENCODER: str | None = None
_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


# ------------------------------------------------------------------ 编码器探测

def _run_quiet(cmd: list[str], timeout: float = 20.0) -> bool:
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def encoder() -> str:
    """返回可用编码器：h264_nvenc（GPU）优先，否则 libx264（CPU）。"""
    global _ENCODER
    if _ENCODER:
        return _ENCODER
    probe = ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
             "color=c=black:s=256x144:r=25:d=0.3", "-frames:v", "3",
             "-c:v", "h264_nvenc", "-preset", "p4", "-f", "null", "-"]
    if shutil.which("ffmpeg") and _run_quiet(probe):
        _ENCODER = "h264_nvenc"
    else:
        _ENCODER = "libx264"
    _log.info("服务端转码编码器: %s", _ENCODER)
    return _ENCODER


def available() -> bool:
    return bool(shutil.which("ffmpeg"))


# ------------------------------------------------------------------ 命令构造

def _hdr_args(src: str, headers: dict | None) -> list[str]:
    """ffmpeg/ffprobe 共用的 http 输入选项（UA、重连、鉴权头）。"""
    headers = headers or {}
    if not src.lower().startswith(("http://", "https://")):
        return []
    ua = headers.get("User-Agent") or "Mozilla/5.0 fnmedia-ext"
    args = ["-user_agent", ua, "-reconnect", "1", "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5"]
    extra = {k: v for k, v in headers.items()
             if k.lower() not in ("user-agent", "range", "host",
                                  "accept-encoding", "connection")}
    if extra:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in extra.items())]
    return args


def _base_cmd(src: str, headers: dict | None) -> list[str]:
    headers = headers or {}
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y"]
    return cmd + _hdr_args(src, headers)


# 只转封装（视频轨直接 copy）的判定：H.264 + 8bit SDR + AAC。
# 这类片（绝大多数 1080p MKV）浏览器只是不认 MKV 容器，重编码纯属浪费，
# copy 后 1~2 秒即可起播，也不占显卡。
_COPY_V = {"h264"}
_COPY_PIX = {"yuv420p", "yuvj420p"}


def probe_codecs(src: str, headers: dict | None) -> dict:
    """ffprobe 读首条视频/音频编码，判断能否只换容器不重编码。失败返回 {}。"""
    exe = shutil.which("ffprobe")
    if not exe:
        return {}
    cmd = [exe, "-v", "error"] + _hdr_args(src, headers) + [
        "-show_entries",
        "stream=codec_type,codec_name,pix_fmt,color_transfer,color_primaries",
        "-of", "json", src]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=12)
        j = json.loads(r.stdout.decode("utf-8", "ignore") or "{}")
    except Exception:  # noqa: BLE001
        return {}
    streams = j.get("streams") if isinstance(j, dict) else None
    if not isinstance(streams, list):
        return {}
    vid = next((x for x in streams if x.get("codec_type") == "video"), {})
    aud = next((x for x in streams if x.get("codec_type") == "audio"), {})
    return {"v": vid.get("codec_name", ""), "pix": vid.get("pix_fmt", ""),
            "transfer": vid.get("color_transfer", ""),
            "audio": aud.get("codec_name", "")}


def probe_duration(src: str, headers: dict | None) -> float:
    """ffprobe 读容器时长（秒）。失败返回 0.0。"""
    exe = shutil.which("ffprobe")
    if not exe:
        return 0.0
    cmd = [exe, "-v", "error"] + _hdr_args(src, headers) + [
        "-show_entries", "format=duration", "-of",
        "default=nw=1:nk=1", src]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=15)
        return float(r.stdout.decode("utf-8", "ignore").strip() or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _vf(hwdec: bool) -> str:
    # 不做 HDR tonemap：优先保证一定能出流，避免滤镜链在异常色域上整体失败。
    # 1080p 上限，避免 4K 原盘把浏览器端解码压垮。
    chain = "hwdownload,format=p010le," if hwdec else ""
    return chain + "scale=-2:min(1080\\,ih),format=yuv420p"


def _cmd(src: str, out_dir: Path, headers: dict | None, hwdec: bool,
         enc: str, copy_v: bool = False) -> list[str]:
    cmd = _base_cmd(src, headers)
    if copy_v:
        # 只换容器：视频原样 copy，音频统一转 AAC（TS 里 AAC 必须 ADTS）。
        cmd += ["-readrate", "6", "-i", src, "-map", "0:v:0",
                "-map", "0:a:0?", "-sn", "-dn", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2",
                "-ar", "48000", "-f", "hls", "-hls_time", "4",
                "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_flags", "temp_file",
                "-hls_segment_filename", str(out_dir / "seg%05d.ts"),
                str(out_dir / "index.m3u8")]
        return cmd
    if hwdec:
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    cmd += ["-readrate", "1.5", "-i", src, "-map", "0:v:0",
            "-map", "0:a:0?", "-sn", "-dn"]
    cmd += ["-vf", _vf(hwdec)]
    if enc == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq",
                "-rc", "vbr", "-cq", "23", "-b:v", "0",
                "-maxrate", "12M", "-bufsize", "24M", "-profile:v", "high",
                "-pix_fmt", "yuv420p", "-g", "48", "-keyint_min", "48"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-maxrate", "12M", "-bufsize", "24M", "-pix_fmt", "yuv420p",
                "-g", "48", "-keyint_min", "48", "-sc_threshold", "0"]
    cmd += ["-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000"]
    cmd += ["-f", "hls", "-hls_time", "4", "-hls_list_size", "0",
            "-hls_playlist_type", "event",
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", str(out_dir / "seg%05d.ts"),
            str(out_dir / "index.m3u8")]
    return cmd


# ------------------------------------------------------------------ job 生命周期

def _key(src: str, tag: str = "") -> str:
    return hashlib.sha1(f"{tag}|{src}".encode("utf-8", "ignore")).hexdigest()[:20]


def _alive(job: dict) -> bool:
    p = job.get("proc")
    return p is not None and p.poll() is None


def _stop(job: dict, remove_dir: bool = True) -> None:
    p = job.get("proc")
    if p is not None and p.poll() is None:
        try:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        except Exception:  # noqa: BLE001
            pass
    if remove_dir:
        try:
            shutil.rmtree(job["dir"], ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass


async def _wait_ready(out_dir: Path, proc: subprocess.Popen,
                      timeout: float) -> bool:
    """等到首个分片落盘且清单里已有可用分片。"""
    deadline = time.time() + timeout
    m3u8 = out_dir / "index.m3u8"
    while time.time() < deadline:
        # 先看清单：短片（readrate 限速下 1~2 秒即转完）进程会在首轮轮询前退出，
        # 若先判 poll() 会把"已产出分片的成功作业"误判为失败。
        try:
            if m3u8.exists():
                txt = m3u8.read_text(encoding="utf-8", errors="ignore")
                if re.search(r"^seg\d{5}\.ts", txt, re.M):
                    return True
        except Exception:  # noqa: BLE001
            pass
        if proc.poll() is not None:
            return False
        await asyncio.sleep(0.3)
    return False


def _spawn(key: str, src: str, headers: dict | None, copy_v: bool = False) -> dict:
    out_dir = _ROOT / key
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    enc = encoder()
    # 先试 GPU 解码 + 编码；失败由调用方降级为软解/CPU
    attempts = []
    if copy_v:
        attempts.append((False, "copy"))
    elif enc == "h264_nvenc":
        attempts.append((True, "h264_nvenc"))
        attempts.append((False, "h264_nvenc"))
    if not copy_v:
        attempts.append((False, "libx264"))
    return {"key": key, "dir": out_dir, "src": src, "headers": headers or {},
            "enc": enc, "attempts": attempts, "proc": None, "ready": False,
            "copy_v": copy_v, "started": time.time(), "last": time.time(),
            "error": ""}


async def ensure(src: str, headers: dict | None = None, tag: str = "") -> str | None:
    """确保该源有正在运行的转码 job，返回 job key；失败返回 None。"""
    if not available() or not src:
        return None
    key = _key(src, tag)
    lock = _LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        job = JOBS.get(key)
        if job and job.get("ready") and _alive(job):
            job["last"] = time.time()
            return key
        if job:
            _stop(job)
            JOBS.pop(key, None)
        # 能只换容器就直接 copy，起播最快；否则才走重编码
        pk, dur = await asyncio.gather(
            asyncio.to_thread(probe_codecs, src, headers),
            asyncio.to_thread(probe_duration, src, headers))
        copy_v = (pk.get("v") in _COPY_V and pk.get("pix") in _COPY_PIX
                  and pk.get("transfer") not in ("smpte2084", "arib-std-b67"))
        if copy_v:
            _log.info("源可直接转封装 key=%s v=%s a=%s", key, pk.get("v"),
                      pk.get("audio"))
        job = _spawn(key, src, headers, copy_v)
        job["duration"] = int(round(dur))
        JOBS[key] = job
        timeout = 60.0 if copy_v else _START_TIMEOUT
        for hwdec, enc in job["attempts"]:
            cmd = _cmd(src, job["dir"], headers, hwdec, enc,
                       copy_v=job.get("copy_v", False))
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
            except Exception as exc:  # noqa: BLE001
                job["error"] = str(exc)[:120]
                continue
            job["proc"] = proc
            job["hwdec"] = hwdec
            job["encoder"] = enc
            if await _wait_ready(job["dir"], proc, timeout):
                job["ready"] = True
                job["last"] = time.time()
                _log.info("转码就绪 key=%s enc=%s hwdec=%s", key, enc, hwdec)
                _prune()
                return key
            _log.info("转码启动失败 key=%s enc=%s hwdec=%s，降级重试",
                      key, enc, hwdec)
            _stop({"proc": proc, "dir": job["dir"]}, remove_dir=False)
            try:
                for f in job["dir"].iterdir():
                    f.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
        _stop(job)
        JOBS.pop(key, None)
        return None


def _prune() -> None:
    """job 数超限时淘汰最久未访问的。"""
    if len(JOBS) <= _MAX_JOBS:
        return
    for k, j in sorted(JOBS.items(), key=lambda kv: kv[1].get("last", 0)):
        if len(JOBS) <= _MAX_JOBS:
            break
        _stop(j)
        JOBS.pop(k, None)


def touch(key: str) -> dict | None:
    job = JOBS.get(key)
    if not job:
        return None
    job["last"] = time.time()
    return job


def duration_of(key: str) -> int:
    """该转码会话探测到的源总时长（秒），未知返回 0。"""
    job = JOBS.get(key)
    try:
        return int((job or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0


def master_m3u8(key: str) -> str:
    return ("#EXTM3U\n#EXT-X-VERSION:3\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=8000000,PROGRAM-ID=1,"
            'CODECS="avc1.640029,mp4a.40.2",NAME="服务端转码 1080p"\n'
            f"index.m3u8\n")


def file_path(key: str, name: str) -> Path | None:
    if not _NAME_RE.match(name or "") or ".." in name:
        return None
    job = JOBS.get(key)
    if not job:
        return None
    if not (name == "index.m3u8" or re.match(r"^seg\d{5}\.ts$", name)):
        return None
    p = job["dir"] / name
    if not p.exists():
        return None
    return p


async def reaper() -> None:
    """后台清理：空闲超时或进程已退出的 job 全部回收。"""
    while True:
        await asyncio.sleep(10)
        now = time.time()
        for k, j in list(JOBS.items()):
            idle = now - j.get("last", 0) > _IDLE_TIMEOUT
            if idle or not _alive(j):
                _stop(j)
                JOBS.pop(k, None)
                _LOCKS.pop(k, None)


def mark_need(src: str, tag: str = "") -> str:
    """供诊断使用：返回该源会生成的 job key。"""
    return _key(src, tag)
