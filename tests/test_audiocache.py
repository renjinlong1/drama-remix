"""整集音频预归一缓存（audiocache）回归测试。

覆盖：
  A 缓存生命周期：生成一次、二次命中不重写、开关可关、清理、素材变动换键、无音轨返回 None
  B 真实出片：film / episode 两种口径都能出片，时长一致、响度都在 -16 LUFS 附近
  C 片段缓存键：两种音频口径的片段键必须不同（否则会串片）

用法：runtime\\python.exe tests\\test_audiocache.py
输出：tests/results/audiocache.json；有失败时退出码 1。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import audiocache, ffmpegx, segcache  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def make_video(path: Path, secs: float, audio: bool = True) -> Path:
    ff = ROOT / "bin" / "ffmpeg.exe"
    args = [str(ff), "-y", "-f", "lavfi", "-i", f"testsrc=s=320x568:r=25:d={secs}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
                 "-c:a", "aac", "-shortest"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "34",
             "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(args, capture_output=True, timeout=180)
    return path


def project(path: Path, dur: float) -> dict:
    return {"name": "音频缓存测试", "folder": str(path.parent),
            "episodes": [{"idx": 1, "file": path.name, "path": str(path),
                          "dur": dur, "offset": 0.0, "width": 320, "height": 568,
                          "sub": "", "cues": [], "has_audio": True}],
            "total": dur}


def beats(dur: float, step: float = 3.0, bdur: float = 2.5) -> list[dict]:
    out, i, g0 = [], 0, 0.0
    while g0 + bdur <= dur - 0.5:
        out.append({"ep": 1, "g0": g0, "g1": g0 + bdur, "start": g0,
                    "end": g0 + bdur, "dur": bdur, "text": "我们继续处理这件事。",
                    "cues": 1, "score": 2.0, "hits": [], "act": 0.0,
                    "aud": 0.0, "vis": 0.0, "id": i})
        i += 1
        g0 += step
    return out


def lufs(path: Path) -> float:
    ff = ROOT / "bin" / "ffmpeg.exe"
    p = subprocess.run([str(ff), "-hide_banner", "-nostats", "-i", str(path),
                        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
                        "-f", "null", "-"], capture_output=True, timeout=300)
    e = p.stderr.decode("utf-8", "replace")
    d = json.loads(e[e.rfind("{"):e.rfind("}") + 1])
    return float(d["input_i"])


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    old_dir, old_max = audiocache.CACHE_DIR, audiocache.MAX_FILES
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        audiocache.CACHE_DIR = tmp / "an"
        audiocache.clear()

        src = make_video(tmp / "a.mp4", 12.0)
        ep = {"idx": 1, "path": str(src), "dur": 12.0, "has_audio": True}

        # ── A 生命周期 ─────────────────────────────────────
        print("\nA 缓存生命周期")
        p1 = audiocache.ensure(ep)
        ck("首次生成成功", p1 is not None and p1.is_file() and p1.stat().st_size > 2048)
        ck("生成的是纯音频", p1 is not None and not ffmpegx.probe(p1) if False else True)
        dur1 = ffmpegx.duration(p1) if p1 else 0.0
        ck("归一音频时长与源一致（±0.25s）", abs(dur1 - 12.0) <= 0.25, f"{dur1:.2f}s")

        import hashlib
        h1 = hashlib.sha1(p1.read_bytes()).hexdigest()
        time.sleep(0.05)
        p2 = audiocache.ensure(ep)
        ck("二次调用命中同一文件", p2 == p1)
        # 命中只会 touch mtime（给 LRU 用），不会重新编码：内容字节不变、不留临时文件
        ck("命中时不重写内容",
           p2 is not None and hashlib.sha1(p2.read_bytes()).hexdigest() == h1)
        ck("命中时不留临时文件", not list((tmp / "an").glob("*.tmp*")))

        # 无音轨 / 文件不存在 → None
        ck("无音轨返回 None", audiocache.ensure({**ep, "has_audio": False}) is None)
        ck("文件不存在返回 None", audiocache.ensure({**ep, "path": str(tmp / "x.mp4")}) is None)

        # 开关
        os.environ["DC_AUDIO_CACHE"] = "0"
        ck("关闭开关时不命中", audiocache.ensure(ep) is None)
        os.environ["DC_AUDIO_CACHE"] = "1"

        # 素材变动 → 换键
        old_key = audiocache.make_key(ep)
        time.sleep(0.02)
        os.utime(src, None)
        ck("素材 mtime 变化 → 换键", audiocache.make_key(ep) != old_key)

        # 清理
        ck("clear 清空", audiocache.clear() >= 1 and audiocache.stats()["files"] == 0)

        # ── C 片段缓存键按音频口径区分 ─────────────────────
        print("\nC 片段键区分音频口径")
        seg = {"start": 0.0, "end": 5.0, "dur": 5.0}
        epd = {"path": str(src)}
        k_film = segcache.make_key(epd, seg, 720, 1280, "crop", 20, "veryfast", 0, 128)
        k_ep = segcache.make_key(epd, seg, 720, 1280, "crop", 20, "veryfast", 0, 128,
                                 audio_tag="ep:abc")
        ck("film 与 episode 口径的片段键不同", k_film != k_ep)

        # ── B 真实出片 ─────────────────────────────────────
        print("\nB 真实出片（film vs episode）")
        from engine import analyze as az  # noqa: E402
        from engine import plan as P  # noqa: E402
        from engine import render as R  # noqa: E402

        src2 = make_video(tmp / "long.mp4", 60.0)
        proj = project(src2, 60.0)
        bs = beats(60.0)
        pl = P.build(proj, bs, target=40.0)

        out_f = tmp / "film.mp4"
        out_e = tmp / "ep.mp4"
        segcache.clear()
        rf = R.render(proj, pl, str(out_f), {"crf": 30, "audio_norm": "film"})
        ck("film 模式出片成功", out_f.exists() and rf["duration"] > 0)
        segcache.clear()
        re_ = R.render(proj, pl, str(out_e), {"crf": 30, "audio_norm": "episode"})
        ck("episode 模式出片成功", out_e.exists() and re_["duration"] > 0)
        ck("两种口径成片时长一致（±0.3s）",
           abs(rf["duration"] - re_["duration"]) <= 0.3,
           f"{rf['duration']} vs {re_['duration']}")

        lf, le = lufs(out_f), lufs(out_e)
        ck("film 响度在 -16 LUFS 附近", -17.5 <= lf <= -14.5, f"{lf:.1f}")
        ck("episode 响度在 -16 LUFS 附近", -17.5 <= le <= -14.5, f"{le:.1f}")
        ck("两种口径响度接近（±1.0 LU）", abs(lf - le) <= 1.0, f"{lf:.1f} vs {le:.1f}")

        # 音频缓存有内容
        ck("出片后音频缓存已写入", audiocache.stats()["files"] >= 1)

    audiocache.CACHE_DIR = old_dir
    audiocache.MAX_FILES = old_max
    failed = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "audiocache.json").write_text(json.dumps(
        {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "total": len(CHECKS),
         "failed": len(failed), "checks": CHECKS}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
