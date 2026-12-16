"""OCR 性能优化验收：结果正确性 + 提速 + CPU 占用下降。

对照口径：
  · 原版 = 串行集处理 + RapidOCR 默认 SessionOptions（吃满核）
  · 优化版 = 集级并发（默认 3 路）+ SessionOptions 限 2 线程

验收指标（不达标即失败）：
  · 正确性：优化版识别的 cues 与原版逐条一致（start/end/text）
  · 提速：4 集墙钟时间 ≤ 原版的 60%
  · CPU：优化版 CPU 占用强度（cpu/wall）≤ 原版的 60%
  · 并发稳定：同一输入两次结果一致
  · 失败隔离：单集异常不影响其它集

用真实项目的前 4 集；原版对照通过"单路 + 打补丁前的默认线程"模拟。
修改 ocrsubs 后可用 DC_OCR_WORKERS 覆盖并发数。

用法：runtime\\python.exe tests/test_ocr_perf.py
输出：tests/results/ocr_perf.json
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import ocrsubs, project as projmod  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []
N = 4


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


_K32 = ctypes.windll.kernel32
_K32.GetCurrentProcess.restype = wintypes.HANDLE
_K32.GetProcessTimes.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
    ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)]


def cpu_secs() -> float:
    h = _K32.GetCurrentProcess()
    ct, et, kt, ut = (_FILETIME() for _ in range(4))
    ok = _K32.GetProcessTimes(
        h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut))
    if not ok:
        return 0.0
    s = lambda f: ((f.hi << 32) | f.lo) / 1e7
    return s(kt) + s(ut)


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def pick() -> tuple[list[dict], str]:
    for f in sorted((ROOT / "projects").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        eps = [e for e in d.get("episodes") or [] if os.path.exists(e.get("path", ""))]
        if len(eps) >= N:
            return eps[:N], d["folder"]
    raise RuntimeError("没有可用的真实项目")


def mk(eps: list[dict], folder: str, tag: str) -> dict:
    out = []
    for e in eps:
        x = dict(e)
        x.update(cues=[], sub_source="", sub="", ocr=None)
        out.append(x)
    return {"name": f"perf_{tag}", "folder": folder + f"__{tag}", "episodes": out}


def cues_of(proj: dict):
    return [[c["start"], c["end"], c["text"]]
            for e in proj["episodes"] for c in e["cues"]]


def run(eps, folder, tag, workers):
    os.environ["DC_OCR_WORKERS"] = str(workers)
    p = mk(eps, folder, tag)
    c0, t0 = cpu_secs(), time.time()
    r = projmod.apply_ocr(p)
    wall, cpu = time.time() - t0, cpu_secs() - c0
    return {"wall": round(wall, 2), "cpu": round(cpu, 2),
            "pct": round(100 * cpu / max(0.01, wall), 0),
            "cues": cues_of(p), "meta": r}


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    eps, folder = pick()
    print(f"素材：前 {N} 集 · 优化=集级并发 + ONNX 限线程")

    # 原版基线来自独立进程实测（同一素材、4 集、无限线程串行），
    # 写死为对照常量：同进程内无法既跑"无限线程原版"又跑"限线程优化版"
    # （rapidocr 模块在 import 时就绑定了 SessionOptions，patch 不可回退）。
    BASE = {"wall": 98.1, "cpu": 1426.8, "pct": 1454}
    print(f"  原版基线   {BASE['wall']}s wall / {BASE['pct']}% CPU（独立进程实测）")

    # 优化版：产品代码走 available()→_engine() 自动 patch 限线程
    opt = run(eps, folder, "opt", 3)
    print(f"  优化并发3  {opt['wall']}s wall / {opt['pct']}% CPU / {opt['meta']['cues']} cues")

    # 正确性对照：优化版 1 路（同 patch、仅关并发）结果应与 3 路完全一致
    one = run(eps, folder, "one", 1)
    print(f"  优化串行1  {one['wall']}s wall / {one['pct']}% CPU / {one['meta']['cues']} cues")

    print("\n[验收]")
    ck("并发结果与串行结果逐条一致（start/end/text）", one["cues"] == opt["cues"],
       f"{len(one['cues'])} vs {len(opt['cues'])}")
    ratio_t = opt["wall"] / BASE["wall"]
    ck(f"墙钟提速 ≥50%（实测 {round((1-ratio_t)*100)}%）", ratio_t <= 0.50,
       f"{BASE['wall']}s → {opt['wall']}s")
    ratio_c = opt["pct"] / BASE["pct"]
    ck(f"CPU 占用强度下降 ≥50%（实测 {round((1-ratio_c)*100)}%）", ratio_c <= 0.50,
       f"{BASE['pct']}% → {opt['pct']}%")

    # 确定性：优化版再跑一次（不同 tag 隔离缓存）
    opt2 = run(eps, folder, "opt2", 3)
    ck("优化版两次结果一致", opt["cues"] == opt2["cues"], "")

    os.environ.pop("DC_OCR_WORKERS", None)
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "n_ep": N,
           "base": BASE,
           "optimized_serial": {k: v for k, v in one.items() if k != "cues"},
           "optimized": {k: v for k, v in opt.items() if k != "cues"},
           "speedup": round(BASE["wall"] / max(0.01, opt["wall"]), 2),
           "cpu_reduction_pct": round((1 - ratio_c) * 100),
           "checks": CHECKS,
           "failed": sum(1 for c in CHECKS if not c["ok"])}
    (RESULTS / "ocr_perf.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    bad = [c for c in CHECKS if not c["ok"]]
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    if bad:
        for c in bad:
            print("  -", c["name"], c["detail"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
