"""已编码片段的复用缓存。

同一段素材 + 同一组编码参数，编出来的文件是完全一样的。但它在**重复导出**
（改包装 / 改标题 / 再出一遍）和**批量多投**（同一开头、不同结尾，正文大段重合）
里会被反复重编，纯属浪费 CPU。

做法：
  · 键 = 素材指纹（绝对路径 + 大小 + mtime）+ 片段源时间区间 + 全部编码参数；
  · 命中后把缓存文件**硬链接**进本次中间目录（同卷瞬时完成、不占额外空间），
    失败退回复制；
  · 未命中的片段编完顺手写入缓存，按总量 / 个数 LRU 淘汰；
  · 素材改过、参数不同、缓存损坏一律不命中，等价于旧行为。

开关：环境变量 DC_SEG_CACHE=0 关闭（对照测试用）。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
from pathlib import Path

from . import project as proj_mod

CACHE_DIR = proj_mod.PROJ / "_segcache"
MAX_BYTES = 4 * 1024 ** 3          # 缓存总量上限
MAX_FILES = 600                    # 缓存文件数上限
_EXT = ".mp4"
_LOCK = threading.Lock()
_OPS = [0]                         # 每 N 次写入清理一次

# 编码链版本：切片滤镜 / 封装口径 / 键维度发生不兼容变化时手动 bump，
# 旧键的缓存一次性不再命中（不主动删文件，交给 LRU / 存储面板清理）。
CHAIN_VERSION = "seg-v2"
# ffmpeg 版本标记缓存；None = 尚未探测。探测失败固定为 "unknown"，不反复起进程。
_FF_TAG: str | None = None


def enabled() -> bool:
    return os.environ.get("DC_SEG_CACHE", "1") not in ("0", "false", "off")


def _sig(path: str) -> str:
    """素材指纹：路径 + 大小 + mtime；素材被替换或改动就自动失效。"""
    try:
        st = os.stat(path)
    except OSError:
        return "missing"
    # 用纳秒级 mtime：同一秒内替换素材也能失效（整秒精度会误命中）
    raw = f"{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _ff_tag() -> str:
    """ffmpeg 版本标记，进键以防换 ffmpeg 后旧片段被误复用。

    优先取 ``ffmpeg version`` 后的完整构建 token（含补丁 / 构建后缀）；
    取不到再退化为 ``主.次[.补丁]``；任何异常都是 ``unknown``，绝不影响出片。
    ffmpegx.version() 自身已缓存子进程结果，这里再缓存一层。
    """
    global _FF_TAG
    if _FF_TAG is not None:
        return _FF_TAG
    tag = "unknown"
    try:
        from . import ffmpegx  # 惰性导入，避免模块加载期循环依赖 / 起子进程
        line = ffmpegx.version() or ""
        m = re.search(r"ffmpeg version\s+(\S+)", line)
        if m:
            tag = m.group(1)
        else:
            m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", line)
            if m:
                tag = ".".join(g for g in m.groups() if g)
    except Exception:  # noqa: BLE001  版本探测只是缓存维度，失败必须兜底
        tag = "unknown"
    _FF_TAG = tag
    return tag


def make_key(ep: dict, seg: dict, w: int, h: int, fit: str, crf: int,
             preset: str, vbitrate: int, audio_kbps: int,
             audio_tag: str = "film", encoder: str = "libx264") -> str:
    """片段键。任何影响画面 / 声音的入参都必须进来，否则会串片。

    audio_tag：音频口径（film = 源音频最后由整片归一出片；ep:<key> = 按集归一缓存），
    不同口径切出来的音频不一样，必须分键。
    encoder：视频编码器（当前正式路径固定 libx264；预留 h264_nvenc 等硬编维度，
    不同编码器产物不得共用缓存键）。
    """
    parts = [
        _sig(ep.get("path") or ""),
        f"{float(seg.get('start') or 0):.3f}",
        f"{float(seg.get('end') or 0):.3f}",
        f"{int(w)}x{int(h)}|{fit}",
        f"crf{int(crf)}|{preset}",
        f"vb{int(vbitrate)}|ab{int(audio_kbps)}",
        f"fi{float(seg.get('fade_in') or 0):.3f}|fo{float(seg.get('fade_out') or 0):.3f}",
        f"an:{audio_tag}",
        f"enc:{encoder}",
        f"chain:{CHAIN_VERSION}",
        f"ff:{_ff_tag()}",
    ]
    return hashlib.sha1("|".join(parts).encode("utf-8", "ignore")).hexdigest()


def path_of(key: str) -> Path:
    return CACHE_DIR / (key + _EXT)


def get(key: str) -> Path | None:
    """命中返回缓存文件；顺手 touch mtime 供 LRU 使用。"""
    if not enabled() or not key:
        return None
    p = path_of(key)
    try:
        if p.is_file() and p.stat().st_size > 1024:
            os.utime(p, None)
            return p
    except OSError:
        return None
    return None


def place(key: str, dest: Path) -> bool:
    """把缓存文件放到 dest（优先硬链接，失败复制）。成功返回 True。"""
    src = get(key)
    if not src:
        return False
    try:
        os.link(src, dest)
        return True
    except OSError:
        pass
    try:
        shutil.copy2(src, dest)
        return True
    except OSError:
        return False


def put(key: str, src: Path) -> None:
    """把刚编好的片段写入缓存（原子替换；任何失败都只当没缓存过）。"""
    if not enabled() or not key:
        return
    try:
        if not src.is_file() or src.stat().st_size <= 1024:
            return
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        dst = path_of(key)
        tmp = dst.with_name(dst.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        return
    with _LOCK:
        _OPS[0] += 1
        due = _OPS[0] % 20 == 0
    if due:
        prune()


def prune() -> dict:
    """按总量 / 个数淘汰最久未用的缓存。返回 {files, bytes, removed}。"""
    try:
        files = [p for p in CACHE_DIR.glob("*" + _EXT) if p.is_file()]
    except OSError:
        return {"files": 0, "bytes": 0, "removed": 0}
    info = []
    total = 0
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        info.append((st.st_mtime, st.st_size, p))
        total += st.st_size
    info.sort()                       # 最久未用在前
    removed = 0
    while info and (len(info) > MAX_FILES or total > MAX_BYTES):
        _mt, size, p = info.pop(0)
        try:
            p.unlink()
            total -= size
            removed += 1
        except OSError:
            pass
    return {"files": len(info), "bytes": total, "removed": removed}


def stats() -> dict:
    try:
        files = [p for p in CACHE_DIR.glob("*" + _EXT) if p.is_file()]
    except OSError:
        return {"files": 0, "bytes": 0}
    total = 0
    for p in files:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return {"files": len(files), "bytes": total,
            "enabled": enabled(), "max_bytes": MAX_BYTES, "max_files": MAX_FILES}


def clear() -> int:
    n = 0
    try:
        for p in CACHE_DIR.glob("*" + _EXT):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n
