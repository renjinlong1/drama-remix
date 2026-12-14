"""已编码片段缓存（segcache）回归测试。

覆盖：
  A 键的正确性：素材 / 区间 / 分辨率 / 裁剪方式 / 编码参数 / 淡入淡出 任一变化都换键
  B 复用等价性：命中缓存得到的片段与现编片段逐字节一致
  C 失效与生命周期：素材 mtime 变化换键、关闭开关不命中、超量按 LRU 淘汰
  D 接口：/api/segcache 统计与清理

用法：runtime\\python.exe tests\\test_segcache.py
输出：tests/results/segcache.json；有失败时退出码 1。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import segcache  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def make_video(path: Path, secs: float = 8.0) -> Path:
    ff = ROOT / "bin" / "ffmpeg.exe"
    subprocess.run([str(ff), "-y", "-f", "lavfi", "-i",
                    f"testsrc=s=320x568:r=25:d={secs}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   capture_output=True, timeout=180)
    return path


def seg(start=0.0, end=6.0, **kw) -> dict:
    d = {"ep": 1, "start": start, "end": end, "g0": start, "g1": end,
         "dur": end - start}
    d.update(kw)
    return d


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        src = make_video(tmp / "a.mp4")
        ep = {"path": str(src), "file": "a.mp4"}

        # ── A 键 ─────────────────────────────────────────────
        print("\nA 键的正确性")
        base = segcache.make_key(ep, seg(), 720, 1280, "crop", 20, "veryfast", 0, 128)
        same = segcache.make_key(ep, seg(), 720, 1280, "crop", 20, "veryfast", 0, 128)
        ck("同素材同参数 → 同键", base == same)
        variants = {
            "区间起点": segcache.make_key(ep, seg(start=0.1), 720, 1280, "crop", 20, "veryfast", 0, 128),
            "区间终点": segcache.make_key(ep, seg(end=6.1), 720, 1280, "crop", 20, "veryfast", 0, 128),
            "分辨率": segcache.make_key(ep, seg(), 1080, 1920, "crop", 20, "veryfast", 0, 128),
            "裁剪方式": segcache.make_key(ep, seg(), 720, 1280, "pad", 20, "veryfast", 0, 128),
            "CRF": segcache.make_key(ep, seg(), 720, 1280, "crop", 22, "veryfast", 0, 128),
            "预设": segcache.make_key(ep, seg(), 720, 1280, "crop", 20, "fast", 0, 128),
            "码率": segcache.make_key(ep, seg(), 720, 1280, "crop", 20, "veryfast", 1500, 128),
            "音频码率": segcache.make_key(ep, seg(), 720, 1280, "crop", 20, "veryfast", 0, 160),
            "淡入": segcache.make_key(ep, seg(fade_in=0.2), 720, 1280, "crop", 20, "veryfast", 0, 128),
        }
        ck("任一参数变化都换键", all(v != base for v in variants.values()),
           str([k for k, v in variants.items() if v == base]))

        # 素材改动（mtime 变）→ 换键
        time.sleep(0.02)
        os.utime(src, None)
        changed = segcache.make_key(ep, seg(), 720, 1280, "crop", 20, "veryfast", 0, 128)
        ck("素材 mtime 变化 → 换键", changed != base)

        # ── B 复用等价性（真实编码）─────────────────────────
        print("\nB 复用等价性")
        old_dir, old_max = segcache.CACHE_DIR, segcache.MAX_FILES
        segcache.CACHE_DIR = tmp / "cache"
        segcache.clear()
        work1, work2 = tmp / "w1", tmp / "w2"
        work1.mkdir()
        work2.mkdir()
        real_seg = seg(0.0, 6.0)
        k = segcache.make_key(ep, real_seg, 720, 1280, "crop", 20, "veryfast", 0, 128)

        os.environ["DC_SEG_CACHE"] = "0"
        p_fresh = segcache.path_of(k)
        segcache.put(k, p_fresh)          # 关闭时不写
        ck("关闭开关时不写缓存", not p_fresh.exists())

        os.environ["DC_SEG_CACHE"] = "1"
        # 造一个"现编产物"，直接用同一素材裁一段当替身：只验证复用链路是逐字节搬运
        subprocess.run([str(ROOT / "bin" / "ffmpeg.exe"), "-y", "-v", "error",
                        "-ss", "0", "-t", "6", "-i", str(src),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", str(work1 / "s000.mp4")],
                       capture_output=True, timeout=180)
        fresh = work1 / "s000.mp4"
        segcache.put(k, fresh)
        ck("写入缓存成功", p_fresh.exists() and p_fresh.stat().st_size > 1024)

        placed = segcache.place(k, work2 / "s000.mp4")
        ck("命中后能放进中间目录", placed and (work2 / "s000.mp4").exists())
        h = lambda p: hashlib.sha1(Path(p).read_bytes()).hexdigest()
        ck("复用产物与原片段逐字节一致", h(fresh) == h(work2 / "s000.mp4"))

        # 缓存文件被删后，硬链接仍可读（不影响正在跑的导出）
        (work2 / "s000.mp4").unlink()
        segcache.place(k, work2 / "s000.mp4")
        p_fresh.unlink()
        ck("缓存被清掉不影响已经链接出去的片段",
           (work2 / "s000.mp4").exists() and (work2 / "s000.mp4").stat().st_size > 1024)

        # 未命中返回 False
        ck("未命中返回 False", segcache.place("nope", tmp / "x.mp4") is False)

        # ── C 生命周期 ──────────────────────────────────────
        print("\nC 失效与 LRU")
        segcache.clear()
        for i in range(6):
            f = tmp / f"c{i}.mp4"
            f.write_bytes(b"x" * 4096 + bytes([i]) * 64)
            segcache.put(f"key{i}", f)
        segcache.MAX_FILES = 3
        r = segcache.prune()
        ck("超过个数上限会淘汰", r["files"] <= 3, str(r))
        ck("淘汰后总量随之下降", r["bytes"] < 6 * 4160, str(r["bytes"]))
        st = segcache.stats()
        ck("统计接口字段齐全",
           {"files", "bytes", "enabled", "max_bytes", "max_files"} <= set(st))
        segcache.clear()
        ck("清空后为 0", segcache.stats()["files"] == 0)
        segcache.MAX_FILES = old_max
        segcache.CACHE_DIR = old_dir
        os.environ["DC_SEG_CACHE"] = "1"

        # ── D 接口 ──────────────────────────────────────────
        print("\nD 接口")
        import app as appmod
        st = appmod.segcache_state()
        ck("GET /api/segcache 可用", st.get("ok") and "files" in st)
        cl = appmod.segcache_clear()
        ck("POST /api/segcache/clear 可用", cl.get("ok") and "removed" in cl)

    failed = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "segcache.json").write_text(json.dumps(
        {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "total": len(CHECKS),
         "failed": len(failed), "checks": CHECKS}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
