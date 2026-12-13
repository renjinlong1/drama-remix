"""旧版 / 新版对照用的基线快照：固定素材、种子、选点，记录方案与真实导出时长。

用法：
  runtime\\python.exe tests\\baseline_dump.py --tag v2026.12.08        # 改代码前先存一份
  runtime\\python.exe tests\\baseline_dump.py --tag after --no-render  # 改完再跑一遍对照

输出：tests/results/baseline_<tag>.json；真实导出落在 tests/results/_baseline_<tag>/。

合成用例只走纯规划层（不依赖磁盘素材）：
  S1 边界内没有结尾时的全局回退
  S2 批量替代结尾（vary = 0 / 1 / 2）
  S3 指定结尾离目标太远、未被采用
  S4 开头太靠后、剧情不够（shortage）
真实用例（--no-render 可跳过）：同一开头、同一目标时长，
  分别不包装 / 图片尾帧 2 秒 / 视频尾帧，记录预计时长与解码得到的实际时长。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import analyze as az  # noqa: E402
from engine import ffmpegx, plan as P, project as pj  # noqa: E402
from engine import render as R  # noqa: E402

RESULTS = ROOT / "tests" / "results"


def project(n_eps: int = 1, dur: float = 120.0) -> dict:
    eps = [{"idx": i, "file": f"{i:02d}.mp4", "path": f"x{i}.mp4", "dur": dur,
            "offset": (i - 1) * dur, "width": 720, "height": 1280, "sub": "", "cues": []}
           for i in range(1, n_eps + 1)]
    return {"name": "基线", "episodes": eps, "total": n_eps * dur}


def beat(ep: int, start: float, text: str, score: float = 2.0, dur: float = 5.5) -> dict:
    off = (ep - 1) * 60.0
    return {"ep": ep, "g0": off + start, "g1": off + start + dur, "start": start,
            "end": start + dur, "dur": dur, "text": text, "cues": 1, "score": score,
            "hits": [], "act": 0.0, "aud": 0.0, "vis": 0.0}


def tidy(raw: list[dict]) -> list[dict]:
    raw.sort(key=lambda b: b["g0"])
    for i, b in enumerate(raw):
        b["id"] = i
    return raw


def neutral(n: int = 10) -> list[dict]:
    return [beat(1, i * 6.0, "我们继续处理这件事。") for i in range(n)]


def slim(pl: dict) -> dict:
    return {"estimated": pl.get("estimated"), "target": pl.get("target"),
            "end_g1": pl["end"]["g1"], "end_reason": pl.get("end_reason"),
            "end_style": pl.get("end_style"), "end_forced": pl.get("end_forced"),
            "end_note": pl.get("end_note"), "shortage": pl.get("shortage"),
            "segments": [(s["ep"], s["g0"], s["g1"]) for s in pl["segments"]],
            "duration_note": pl.get("duration_note")}


def plan_cases() -> dict:
    out = {}
    # S1：台词只到 80 秒，目标 100 秒 → 边界内没有任何点，只能全局回退
    b = tidy(neutral(14))          # 到 83.5
    try:
        out["S1_global_fallback"] = slim(P.build(project(), b, target=100.0))
    except RuntimeError as e:
        out["S1_global_fallback"] = {"error": str(e)}

    # S2：两处未答问题，批量出 3 条
    b = neutral(14)
    b[8] = beat(1, 48.0, "难道你一直都在骗我？", score=3.5)
    b[12] = beat(1, 72.0, "那份合同到底是谁签的？", score=3.5)
    b = tidy(b)
    for v in (0, 1, 2):
        try:
            out[f"S2_vary{v}"] = slim(P.build(project(), b, target=54.0, vary=v,
                                              seed=7, jitter=0.12))
        except RuntimeError as e:
            out[f"S2_vary{v}"] = {"error": str(e)}

    # S3：指定结尾在 100 秒，目标 54 秒
    out["S3_point_far"] = slim(P.build(project(), b, target=54.0, end_mode="point",
                                       end_hook={"g0": 95.0, "g1": 100.0}))
    out["S3_point_near"] = slim(P.build(project(), b, target=54.0, end_mode="point",
                                        end_hook={"g0": 72.0, "g1": 77.5}))

    # S4：开头在 100 秒，目标 60 秒 → 后面只剩 20 秒
    try:
        out["S4_shortage"] = slim(P.build(project(), b, target=60.0,
                                          hook={"g0": 100.0, "g1": 105.0}))
    except RuntimeError as e:
        out["S4_shortage"] = {"error": str(e)}
    return out


_TIME = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")


def decoded_duration(path: Path) -> float:
    """独立于 ffmpegx.probe 的实测：把成片完整解码一遍，取解码器报的 time。"""
    r = subprocess.run([ffmpegx.ffmpeg(), "-hide_banner", "-nostdin", "-i", str(path),
                        "-f", "null", "-"], capture_output=True, timeout=600)
    txt = r.stderr.decode("utf-8", "replace")
    m = _TIME.findall(txt)
    if not m:
        return -1.0
    h, mi, s = m[-1]
    return int(h) * 3600 + int(mi) * 60 + float(s)


def real_cases(tag: str) -> dict:
    items = [x for x in pj.recent(12) if not x.get("missing")]
    if not items:
        return {"skipped": "本机没有可用的真实项目"}
    it = items[0]
    p = pj.load(Path(it["path"]))
    a = az.analyze(p)
    hl = a.get("highlights") or []
    if not hl:
        return {"skipped": "真实项目没有候选"}
    hook = hl[0]
    hk = {"g0": hook["g0"], "g1": hook["g1"]}
    out = {"project": p["name"], "episodes": len(p["episodes"]),
           "hook_key": az.hook_key(hook), "hook": hk,
           "candidates_top20": [az.hook_key(c) for c in hl[:20]],
           "candidates_total": len(hl)}
    d = RESULTS / f"_baseline_{tag}"
    d.mkdir(parents=True, exist_ok=True)
    pl = P.build(p, a["beats"], target=60.0, hook=hk)
    out["plan"] = slim(pl)
    # 图片尾帧：直接从原片抽一帧
    png = d / "endframe.png"
    if not png.exists():
        ep = p["episodes"][0]
        ffmpegx.run(["-y", "-ss", "1", "-i", ep["path"], "-frames:v", "1",
                     "-vf", "scale=360:-2", str(png)], timeout=60, check=False)
    # 视频尾帧：取原片第 2 集前 5 秒
    vid = d / "endframe.mp4"
    if not vid.exists():
        ep = p["episodes"][1] if len(p["episodes"]) > 1 else p["episodes"][0]
        ffmpegx.run(["-y", "-ss", "0", "-t", "5", "-i", ep["path"], "-an",
                     "-vf", "scale=180:-2", "-c:v", "libx264", "-preset", "veryfast",
                     "-crf", "30", str(vid)], timeout=120, check=False)
    for name, opts in (("plain", {}), ("png_2s", {"end_frame": str(png), "end_frame_dur": 2.0}),
                       ("video", {"end_frame": str(vid)})):
        o = d / f"{tag}_{name}.mp4"
        t0 = time.time()
        try:
            r = R.render(p, pl, str(o), dict(opts), None)
            out[name] = {"estimated": pl["estimated"], "reported": r.get("duration"),
                         "decoded": round(decoded_duration(o), 3),
                         "secs": round(time.time() - t0, 1), "opts": opts}
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": str(e)}
        print(f"  {name}: {out[name]}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--no-plan", action="store_true")
    a = ap.parse_args()
    res = {"tag": a.tag, "hook_scorer": getattr(az, "HOOK_SCORER", "?"),
           "end_bounds": [getattr(P, "END_MAX_OVER", None), getattr(P, "END_MIN_UNDER", None)]}
    if not a.no_plan:
        res["plan"] = plan_cases()
    if not a.no_render:
        res["real"] = real_cases(a.tag)
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"baseline_{a.tag}.json"
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
