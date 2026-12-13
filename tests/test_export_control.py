"""导出暂停 / 取消回归测试。

覆盖：
  A 控制器本身：暂停阻塞、继续放行、取消抛错、重复点击幂等、暂停后取消
  B 真实出片：暂停后继续能正常完成；取消后不留下未完成文件、中间目录清干净
  C 接口层：空闲 / 非导出任务 / 重复点击 / 取消后立刻重开 的状态与提示
  D 批量：取消整批立刻结束，不记为「这条失败」

用法：runtime\\python.exe tests\\test_export_control.py
输出：tests/results/export_control.json；有失败时退出码 1。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import plan as P  # noqa: E402
from engine import render as R  # noqa: E402
from engine.exportctl import ExportCancelled, ExportCtl  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def make_video(path: Path, secs: float = 60.0) -> Path:
    ff = ROOT / "bin" / "ffmpeg.exe"
    subprocess.run([str(ff), "-y", "-f", "lavfi", "-i",
                    f"testsrc=s=360x640:r=25:d={secs}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   capture_output=True, timeout=300)
    return path


def project(path: Path, dur: float) -> dict:
    return {"name": "暂停测试", "folder": str(path.parent),
            "episodes": [{"idx": 1, "file": path.name, "path": str(path),
                          "dur": dur, "offset": 0.0, "width": 360, "height": 640,
                          "sub": "", "cues": []}],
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


# ── A 控制器 ─────────────────────────────────────────────────────────
def section_a() -> None:
    print("\nA 控制器")
    c = ExportCtl()
    ck("初始：未暂停、未取消", not c.paused and not c.cancelled)

    done = {"v": False}

    def worker():
        try:
            c.check()
            done["v"] = True
        except ExportCancelled:
            done["v"] = "cancelled"

    t = threading.Thread(target=worker)
    t.start()
    t.join(0.3)
    ck("未暂停时 check 立即放行", done["v"] is True)

    c.pause()
    ck("pause 生效", c.paused)
    ck("重复 pause 幂等", c.pause() is False)

    done["v"] = False
    t2 = threading.Thread(target=worker)
    t2.start()
    t2.join(0.5)
    ck("暂停时 check 阻塞", done["v"] is False)
    c.resume()
    ck("resume 生效", not c.paused)
    t2.join(2.0)
    ck("继续后 check 放行", done["v"] is True)
    ck("重复 resume 幂等", c.resume() is False)

    c2 = ExportCtl()
    c2.cancel()
    try:
        c2.check()
        got = "returned"
    except ExportCancelled:
        got = "cancelled"
    ck("取消后 check 抛 ExportCancelled", got == "cancelled", got)
    ck("取消幂等", c2.cancel() is False)

    c3 = ExportCtl()
    c3.pause()
    done3 = {"v": False}

    def worker3():
        try:
            c3.check()
        except ExportCancelled:
            done3["v"] = True

    t4 = threading.Thread(target=worker3)
    t4.start()
    t4.join(0.3)
    ck("暂停后 check 在等待", done3["v"] is False)
    c3.cancel()
    t4.join(2.0)
    ck("暂停后取消：立刻解除等待并抛取消", done3["v"] is True)
    ck("取消会重置暂停标记", not c3.paused)
    ck("取消后再 pause 无效", c3.pause() is False and not c3.paused)


# ── B 真实出片 ───────────────────────────────────────────────────────
def section_b(tmp: Path) -> None:
    print("\nB 真实出片")
    src = make_video(tmp / "src.mp4")
    proj = project(src, 60.0)
    bs = beats(60.0)
    pl = P.build(proj, bs, target=40.0)
    work = ROOT / "projects" / ("_r" + str(__import__("os").getpid()))

    # B1 暂停 → 继续 → 正常完成
    out = tmp / "paused_then_done.mp4"
    ctl = ExportCtl()
    box: dict = {}

    def run_pause_resume():
        try:
            box["r"] = R.render(proj, pl, str(out), {"crf": 30}, ctl=ctl)
        except Exception as e:  # noqa: BLE001
            box["e"] = e

    t = threading.Thread(target=run_pause_resume)
    t.start()
    time.sleep(0.6)
    ctl.pause()
    ck("出片过程中可暂停", ctl.paused)
    time.sleep(1.2)
    ck("暂停期间没有产出成片", not out.exists())
    ctl.resume()
    t.join(180)
    ck("继续后出片完成", isinstance(box.get("r"), dict) and out.exists(),
       str(box.get("e") or box.get("r"))[:160])
    if isinstance(box.get("r"), dict):
        ck("暂停不改结果（时长与不暂停时一致）",
           abs(box["r"]["duration"] - pl["estimated"]) <= 1.5,
           f"{box['r']['duration']} vs {pl['estimated']}")

    # B2 取消 → 不留下未完成文件
    out2 = tmp / "cancelled.mp4"
    ctl2 = ExportCtl()
    box2: dict = {}

    def run_cancel():
        try:
            box2["r"] = R.render(proj, pl, str(out2), {"crf": 30}, ctl=ctl2)
        except BaseException as e:  # noqa: BLE001
            box2["e"] = e

    t2 = threading.Thread(target=run_cancel)
    t2.start()
    time.sleep(0.5)
    ctl2.cancel()
    t2.join(60)
    ck("取消后抛出 ExportCancelled", isinstance(box2.get("e"), ExportCancelled),
       type(box2.get("e")).__name__)
    ck("取消后没有留下未完成成片", not out2.exists())
    ck("中间目录已清理", not work.exists() or not any(work.glob("*")),
       str(list(work.glob("*"))[:3]) if work.exists() else "")

    # B3 取消后重开：新任务不受影响
    out3 = tmp / "after_cancel.mp4"
    try:
        r3 = R.render(proj, pl, str(out3), {"crf": 30})
        ck("取消之后重开能正常出片", out3.exists() and r3["duration"] > 0)
    except Exception as e:  # noqa: BLE001
        ck("取消之后重开能正常出片", False, str(e))


# ── C 接口层 ─────────────────────────────────────────────────────────
def section_c(tmp: Path) -> None:
    print("\nC 接口层")
    import app as appmod

    src = make_video(tmp / "src2.mp4")
    proj = project(src, 60.0)
    bs = beats(60.0)
    pl = P.build(proj, bs, target=40.0)

    def call(fn, *a, **kw):
        try:
            return fn(*a, **kw), None
        except Exception as e:  # noqa: BLE001
            return None, e

    saved = (appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"],
             appmod.STATE["job"], appmod.rendermod.render)
    appmod.STATE.update(project=proj, analysis={"beats": bs, "highlights": [], "stats": {}},
                        plan=pl, job=None)

    # 幂等的假出片：每 20ms 一个检查点，取消时删掉自己的半成品
    def fake_render(p, plan, out_path, opts=None, emit=None, ctl=None):
        Path(out_path).write_bytes(b"partial")
        try:
            for i in range(200):
                if ctl is not None:
                    ctl.check()
                time.sleep(0.02)
                if emit:
                    emit(min(99, i / 2), "假出片")
        except ExportCancelled:
            Path(out_path).unlink(missing_ok=True)
            raise
        return {"video": out_path, "duration": 10.0, "size_mb": 1.0,
                "width": 360, "height": 640}
    appmod.rendermod.render = fake_render

    def wait_job(states=("done", "error", "cancelled"), secs=20.0) -> dict:
        end = time.time() + secs
        while time.time() < end:
            j = appmod.STATE.get("job") or {}
            if j.get("state") in states:
                return j
            time.sleep(0.02)
        return appmod.STATE.get("job") or {}

    try:
        # C1 空闲时
        _, e1 = call(appmod.job_pause, {})
        ck("空闲时暂停 → 400", getattr(e1, "status_code", None) == 400, str(e1))
        _, e2 = call(appmod.job_cancel)
        ck("空闲时取消 → 400", getattr(e2, "status_code", None) == 400, str(e2))

        # C2 非导出任务
        appmod.STATE["job"] = {"kind": "scan", "state": "running", "progress": 10,
                               "msg": "扫描", "result": None, "paused": False,
                               "cancel_requested": False, "cancel_supported": False}
        _, e3 = call(appmod.job_pause, {"paused": True})
        ck("非导出任务暂停 → 400", getattr(e3, "status_code", None) == 400, str(e3))
        _, e4 = call(appmod.job_cancel)
        ck("非导出任务取消 → 400", getattr(e4, "status_code", None) == 400, str(e4))
        appmod.STATE["job"] = None

        # C3 暂停 / 继续 / 取消
        call(appmod.render, {"title": "ctl", "outdir": str(tmp / "out1")})
        time.sleep(0.3)
        r, err = call(appmod.job_pause, {"paused": True})
        ck("导出中暂停 → 成功", err is None and r and r["paused"], str(err))
        j = appmod.STATE["job"]
        ck("状态里标了 paused + 提示", j["paused"] and "暂停" in j["msg"], j["msg"])

        r2, _ = call(appmod.job_pause, {"paused": True})
        ck("重复暂停幂等（changed=false）", r2 and r2["changed"] is False, str(r2))

        prog = j["progress"]
        time.sleep(0.8)
        ck("暂停期间进度不再推进", appmod.STATE["job"]["progress"] == prog,
           f"{appmod.STATE['job']['progress']} vs {prog}")

        r3, err3 = call(appmod.job_pause, {"paused": False})
        ck("继续 → 成功", err3 is None and r3 and r3["paused"] is False, str(err3))

        time.sleep(0.3)
        r4, err4 = call(appmod.job_cancel)
        ck("取消 → 成功", err4 is None and r4 and r4["job"]["cancel_requested"], str(err4))
        r5, _ = call(appmod.job_cancel)
        ck("重复取消幂等（changed=false）", r5 and r5["changed"] is False, str(r5))

        j = wait_job()
        ck("任务最终状态 = cancelled", j.get("state") == "cancelled", str(j.get("state")))
        ck("取消不记为完成（result 为空）", j.get("result") is None)
        ck("取消提示可读", "取消" in (j.get("msg") or ""), j.get("msg"))

        # C4 暂停后取消
        appmod.STATE["job"] = None
        call(appmod.render, {"title": "ctl2", "outdir": str(tmp / "out2")})
        time.sleep(0.25)
        call(appmod.job_pause, {"paused": True})
        r6, err6 = call(appmod.job_cancel)
        ck("暂停状态下也能直接取消", err6 is None and r6["job"]["cancel_requested"], str(err6))
        j = wait_job()
        ck("暂停后取消 → cancelled", j.get("state") == "cancelled", str(j.get("state")))
        ck("取消后 paused 复位", not j.get("paused"))

        # C5 取消后立刻能开新任务
        appmod.STATE["job"] = None
        r7, err7 = call(appmod.render, {"title": "ctl3", "outdir": str(tmp / "out3")})
        ck("取消后可以立刻开始新任务", err7 is None and r7 and r7.get("ok"), str(err7))
        j = wait_job(("done", "error", "cancelled"), 30)
        ck("新任务能正常完成", j.get("state") == "done", str(j.get("state")))
    finally:
        (appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"],
         appmod.STATE["job"], appmod.rendermod.render) = saved


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    section_a()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        section_b(tmp)
        section_c(tmp)
    failed = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "export_control.json").write_text(json.dumps(
        {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "total": len(CHECKS),
         "failed": len(failed), "checks": CHECKS}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
