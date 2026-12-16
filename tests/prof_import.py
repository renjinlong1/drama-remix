"""导入链路分段性能剖析（零依赖，Windows 用 GetProcessTimes 采 CPU）。

量四段的墙钟耗时与进程 CPU 时间（用户+内核），据此算 CPU 占用强度：
  1. probe    分集 + ffprobe 并发探测
  2. ocr      画面硬字幕识别（冷跑，临时目录，不写项目缓存）
  3. acts     画面/声音冲击扫描（冷跑，临时缓存）
  4. analyze  节拍切分 + 高光打分

CPU 占用口径：cpu_secs / wall_secs × 100%（单核=100%，8 路并发可到 800%）。
这是"本进程消耗的 CPU 总量"，不含 ffmpeg 子进程；ffmpeg 是独立进程，
脚本另外在末尾用 PowerShell 采一次整进程的 CPU（含子进程）作为对照。

用法：
    runtime\\python.exe tests/prof_import.py [--full]
      --full 跑满 8 集 acts / 2 集 OCR（默认 4 集 acts / 1 集 OCR，快一点）
输出：tests/results/import_perf.json
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import analyze as analyzemod  # noqa: E402
from engine import ffmpegx, ocrsubs, project as projmod, vision  # noqa: E402

RESULTS = ROOT / "tests" / "results"
FULL = "--full" in sys.argv
N_ACTS = 8 if FULL else 4
N_OCR = 2 if FULL else 1


# ── 进程 CPU 时间（Windows GetProcessTimes，100ns 单位）────────────────
class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


_K32 = ctypes.windll.kernel32
_K32.GetCurrentProcess.restype = wintypes.HANDLE
_K32.GetProcessTimes.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
    ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)]


def cpu_secs() -> float:
    try:
        h = _K32.GetCurrentProcess()
        ct, et, kt, ut = (_FILETIME() for _ in range(4))
        ok = _K32.GetProcessTimes(
            h, ctypes.byref(ct), ctypes.byref(et),
            ctypes.byref(kt), ctypes.byref(ut))
        if not ok:
            return 0.0
        def to_s(ft):
            return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7
        return to_s(kt) + to_s(ut)
    except Exception:  # noqa: BLE001
        return 0.0


def measure(label: str, fn):
    c0, w0 = cpu_secs(), time.time()
    result = fn()
    wall = time.time() - w0
    cpu = cpu_secs() - c0
    row = {"wall": round(wall, 3), "cpu": round(cpu, 3),
           "cpu_pct": round(100 * cpu / max(0.001, wall), 1)}
    print(f"  {label:<12} {wall:7.3f}s wall  {cpu:7.3f}s cpu  {row['cpu_pct']:6.1f}%")
    return result, row


def pick_project() -> dict:
    for f in sorted((ROOT / "projects").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        eps = [e for e in d.get("episodes") or [] if Path(e.get("path", "")).exists()]
        if len(eps) >= N_ACTS + 2:
            return d, eps
    raise RuntimeError("没有可用的真实项目")


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    d, eps = pick_project()
    print(f"素材：{d.get('name')} · 用前 {N_ACTS} 集 acts / 前 {N_OCR} 集 OCR")
    out: dict = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "project": d.get("name"), "n_acts": N_ACTS, "n_ocr": N_OCR,
                 "cpu_note": "本进程 CPU 时间/墙钟时间；ffmpeg 子进程另计"}

    # 1) probe：复用真实项目的文件夹路径，重新扫描目录探测
    folder = d["folder"]

    def do_probe():
        return projmod.scan(folder, d["name"] + "__prof")
    p, out["probe"] = measure("probe/scan", do_probe)
    print(f"    探测到 {len(p['episodes'])} 集")

    # 2) OCR 冷跑：直接对视频跑 ocr_video，不写缓存
    def do_ocr():
        total = 0
        for e in eps[:N_OCR]:
            r = ocrsubs.ocr_video(e["path"], progress=None)
            total += len(r["cues"])
        return total
    cues, out["ocr"] = measure("ocr", do_ocr)
    print(f"    识别 {cues} 句")

    # 3) acts 冷扫：临时缓存目录，8 路
    cache = Path(tempfile.gettempdir()) / "dc_import_perf"
    shutil.rmtree(cache, ignore_errors=True)
    cache.mkdir(parents=True, exist_ok=True)
    sub = {"name": "__prof__", "folder": folder,
           "episodes": [{k: e[k] for k in ("idx", "file", "path", "dur", "has_audio", "offset")}
                        for e in eps[:N_ACTS]], "total": 1}
    try:
        def do_acts():
            return vision.scan_project(sub, cache, force=True)
        v, out["acts"] = measure("acts", do_acts)
        print(f"    扫 {v['scanned']} 集 / {len(v['events'])} 事件")
    finally:
        shutil.rmtree(cache, ignore_errors=True)

    # 4) analyze：对真实项目的分析
    def do_analyze():
        return analyzemod.analyze(d)
    a, out["analyze"] = measure("analyze", do_analyze)
    print(f"    {len(a['highlights'])} 个钩子候选")

    (RESULTS / "import_perf.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("结果已写入 tests/results/import_perf.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
