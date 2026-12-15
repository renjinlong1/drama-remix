"""整集音频预归一缓存（导出提速：省掉"整片再走一遍 loudnorm"）。

现状：每一条成片在最后都要把整段音频重新做一遍 loudnorm + AAC 编码
（305 秒成片实测 10.7 秒，占出片总时长的四成）。而 loudnorm 的作用对象
是"素材的音频"——同一集素材的归一结果不会随方案变化。

做法：按集把 loudnorm 结果缓存成 48 kHz / 立体声 AAC（`data/audionorm/`），
切片时直接用这份已归一音频，最终混流改为 `-c:a copy`，整片音频就不再重算。
首次用到某一集时生成一次（约每集 1~2 秒），之后所有方案复用。

口径说明（重要）：整片归一是"对整条成片做动态归一"，按集归一是"对每一集
各自做动态归一到同一目标 -16 LUFS"。两者目标一致，但动态曲线不同，属于
听感口径变化 —— 所以这是**可选项**（`audio_norm: "episode"`），默认仍是
整片归一（`"film"`）。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "data" / "audionorm"

LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"
TARGET_ARGS = ["-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "160k"]
MAX_BYTES = 2 * 1024 ** 3
MAX_FILES = 400
_EXT = ".m4a"

_LOCK = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}
_OPS = [0]


def enabled() -> bool:
    return os.environ.get("DC_AUDIO_CACHE", "1") not in ("0", "false", "off")


def _sig(path: str) -> str:
    try:
        st = os.stat(path)
    except OSError:
        return "missing"
    raw = f"{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def make_key(ep: dict) -> str:
    return hashlib.sha1(
        f"{_sig(ep.get('path') or '')}|{LOUDNORM}|{'|'.join(TARGET_ARGS)}".encode()
    ).hexdigest()


def path_of(key: str) -> Path:
    return CACHE_DIR / (key + _EXT)


def _key_lock(key: str) -> threading.Lock:
    with _LOCK:
        lk = _KEY_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _KEY_LOCKS[key] = lk
        return lk


def _valid(path: Path, dur: float | None) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 2048:
            return False
        if dur is None:
            return True
        from . import ffmpegx
        # 归一音频只有音轨：用 duration()，不能用要求视频流的 probe()
        got = float(ffmpegx.duration(path) or 0.0)
        return abs(got - float(dur)) <= 0.25
    except Exception:  # noqa: BLE001
        return False


def ensure(ep: dict, progress=None) -> Path | None:
    """返回这一集的归一音频缓存；没有音轨 / 生成失败返回 None。"""
    if not enabled():
        return None
    if not ep.get("has_audio") or not ep.get("path") or not Path(ep["path"]).exists():
        return None
    key = make_key(ep)
    dst = path_of(key)
    dur = float(ep.get("dur") or 0.0) or None
    if _valid(dst, dur):
        try:
            os.utime(dst, None)      # 供 LRU
        except OSError:
            pass
        return dst
    lk = _key_lock(key)
    tmp: Path | None = None
    with lk:
        if _valid(dst, dur):          # 等锁期间别人已经生成
            return dst
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f"{key}.{os.getpid()}.{threading.get_ident()}.tmp{_EXT}")
            from . import ffmpegx
            if progress:
                progress(f"音频归一：第 {ep.get('idx')} 集")
            ffmpegx.run(["-y", "-i", ep["path"], "-vn", "-af", LOUDNORM,
                         *TARGET_ARGS, str(tmp)], timeout=1800)
            os.replace(tmp, dst)
        except Exception:  # noqa: BLE001
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return None
    # 刚生成成功：计数，写满 20 次做一次 LRU
    with _LOCK:
        _OPS[0] += 1
        due = _OPS[0] % 20 == 0
    if due:
        prune()
    return dst


def prune() -> dict:
    try:
        files = [p for p in CACHE_DIR.glob("*" + _EXT) if p.is_file()]
    except OSError:
        return {"files": 0, "bytes": 0, "removed": 0}
    info, total = [], 0
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        info.append((st.st_mtime, st.st_size, p))
        total += st.st_size
    info.sort()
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
        files = []
    total = 0
    for p in files:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return {"files": len(files), "bytes": total, "enabled": enabled(),
            "max_bytes": MAX_BYTES, "max_files": MAX_FILES}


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
