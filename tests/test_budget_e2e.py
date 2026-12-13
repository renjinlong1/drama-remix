"""真实出片时长复核的端到端测试（第 1 批 C3）。

链路：ffmpeg 合成素材 → plan.build（带硬上限）→ render 真实编码 → ffprobe 读最终 MP4。
覆盖：
  A 渲染后用实测时长复核，合规才记为完成
  B 实测超硬上限 → 判失败、删文件、不返回成片（不靠裁掉最后几帧掩盖）
  C 编码 / 封装造成的边界误差：方案阶段留的余量确实覆盖得住
  D 接口层：/api/render 走完整个任务，成功时带 duration_check；失败时任务标 error
  E 未设硬上限 → 旧行为不变

用法：runtime\\python.exe tests\\test_budget_e2e.py
输出：tests/results/budget_e2e.json；有失败时退出码 1。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import budget as B  # noqa: E402
from engine import ffmpegx  # noqa: E402
from engine import plan as P  # noqa: E402
from engine import render as R  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def make_video(path: Path, secs: float, w: int = 360, h: int = 640) -> Path:
    ff = ROOT / "bin" / "ffmpeg.exe"
    subprocess.run([str(ff), "-y", "-f", "lavfi", "-i",
                    f"testsrc=s={w}x{h}:r=25:d={secs}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   capture_output=True, timeout=300)
    return path


def tiny_png(path: Path) -> Path:
    """真实可解码的 png（渲染时会用 PIL 打开它）。"""
    from PIL import Image
    Image.new("RGB", (64, 64), (20, 20, 20)).save(path)
    return path


def project(path: Path, dur: float) -> dict:
    return {"name": "e2e", "folder": str(path.parent),
            "episodes": [{"idx": 1, "file": path.name, "path": str(path),
                          "dur": dur, "offset": 0.0, "width": 360, "height": 640,
                          "sub": "", "cues": []}],
            "total": dur}


def beats(dur: float, step: float = 3.0, bdur: float = 2.5) -> list[dict]:
    out = []
    i = 0
    g0 = 0.0
    while g0 + bdur <= dur - 0.5:
        out.append({"ep": 1, "g0": g0, "g1": g0 + bdur, "start": g0, "end": g0 + bdur,
                    "dur": bdur, "text": "我们继续处理这件事。", "cues": 1,
                    "score": 2.0, "hits": [], "act": 0.0, "aud": 0.0, "vis": 0.0,
                    "id": i})
        i += 1
        g0 += step
    return out


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        src = make_video(tmp / "src.mp4", 60.0)
        info = ffmpegx.probe(src)
        dur = float(info["duration"])
        ck("合成素材可用", dur > 50 and info["has_video"], f"{dur:.2f}s")

        proj = project(src, dur)
        bs = beats(dur)
        png = tiny_png(tmp / "ef.png")

        # ── A 合规出片 ────────────────────────────────────────────────
        cap = 14.0
        pl = P.build(proj, bs, target=12.0, max_dur=cap, pack_extra=2.0)
        ck("方案在硬上限内", pl["budget"]["within"] and pl["estimated"] + 2.0 <= cap)
        out = tmp / "ok.mp4"
        r = R.render(proj, pl, str(out), {"max_duration": cap,
                                          "end_frame": str(png), "end_frame_dur": 2.0})
        measured = float(ffmpegx.probe(out, use_cache=False)["duration"])
        ck("成片文件存在", out.exists())
        ck("渲染后复核通过", r["duration_check"]["ok"], str(r["duration_check"]))
        ck("实测时长 ≤ 硬上限（含 20ms 容器读数容差）",
           measured <= cap + B.FILE_TOL, f"实测 {measured:.3f}s / 上限 {cap}s")
        ck("返回的时长与 ffprobe 一致",
           abs(r["duration"] - measured) < 0.01, f"{r['duration']} vs {measured:.3f}")
        ck("实测时长与「剧情 + 包装」接近（编码余量没失控）",
           abs(measured - (pl["estimated"] + 2.0)) <= 0.6,
           f"预计 {pl['estimated'] + 2.0:.2f}s，实测 {measured:.3f}s")

        # ── B 超限必须失败 ────────────────────────────────────────────
        out2 = tmp / "over.mp4"
        try:
            R.render(proj, pl, str(out2), {"max_duration": 5.0})
            ck("实测超限 → 判失败", False, "没有报错")
        except RuntimeError as e:
            ck("实测超限 → 判失败", "超过硬上限" in str(e), str(e))
        ck("超限文件已删除（不留在完成列表里）", not out2.exists())

        # ── C 边界误差：方案阶段留的编码余量覆盖得住真实误差 ──────────
        n_pieces = len(pl["segments"]) + 1          # 片段 + 引导尾帧
        real_over = measured - (pl["estimated"] + 2.0)
        ck("真实编码误差 ≤ 方案阶段预留的余量",
           real_over <= B.enc_slack(n_pieces) + B.FILE_TOL,
           f"实际多出 {real_over:.3f}s，预留 {B.enc_slack(n_pieces):.3f}s")
        ck("余量不是靠四舍五入凑的（预留值本身 > 0）", B.enc_slack(n_pieces) > 0)

        # ── D 接口层整条任务 ──────────────────────────────────────────
        import app as appmod
        saved = (appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"])
        appmod.STATE["project"] = proj
        appmod.STATE["analysis"] = {"beats": bs, "highlights": [], "stats": {}}
        appmod.STATE["plan"] = pl
        appmod.STATE["job"] = None
        try:
            od = tmp / "api_out"
            appmod.render({"title": "e2e", "max_duration": cap,
                           "end_frame": str(png), "end_frame_dur": 2.0,
                           "outdir": str(od)})
            res, state = None, ""
            for _ in range(600):
                j = appmod.STATE.get("job") or {}
                state = j.get("state") or ""
                if state in ("done", "error"):
                    res = j.get("result")
                    break
                time.sleep(0.1)
            ck("接口任务完成", state == "done" and res is not None, state)
            if res:
                ck("接口返回实测复核结果", res["duration_check"]["ok"])
                ck("接口返回预算明细", res["budget"]["max_duration"] == cap)
                f = Path(res["video"])
                m = float(ffmpegx.probe(f, use_cache=False)["duration"])
                ck("接口成片实测 ≤ 硬上限", m <= cap + B.FILE_TOL, f"{m:.3f}s")

            # 包装变长（换成 6 秒视频尾帧）→ 渲染前就拦下，不出片
            vid = make_video(tmp / "ef.mp4", 6.0)
            appmod.STATE["job"] = None
            try:
                appmod.render({"title": "e2e2", "max_duration": cap,
                               "end_frame": str(vid), "end_frame_dur": 2.0,
                               "outdir": str(tmp / "api_out2")})
                ck("先出方案再换长尾帧 → 渲染前拦截", False, "没有拦截")
            except Exception as e:
                ck("先出方案再换长尾帧 → 渲染前拦截",
                   getattr(e, "status_code", None) == 409, str(e))
        finally:
            (appmod.STATE["project"], appmod.STATE["analysis"],
             appmod.STATE["plan"]) = saved
            appmod.STATE["job"] = None

        # ── E 未设上限：旧行为 ────────────────────────────────────────
        old = P.build(proj, bs, target=40.0)
        out5 = tmp / "old.mp4"
        r5 = R.render(proj, old, str(out5), {})
        ck("未设硬上限 → 正常出片", out5.exists() and r5["duration_check"]["ok"]
           and r5["duration_check"]["max_duration"] is None)

    failed = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "budget_e2e.json").write_text(json.dumps(
        {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "total": len(CHECKS),
         "failed": len(failed), "checks": CHECKS}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
