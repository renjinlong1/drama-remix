"""多方案批量混剪：参数校验 / 逐条独立 / 失败隔离 / 结果可追溯。

为什么要单独一套：批量任务最容易出的问题不是"跑不动"，而是
  · 一条方案写错，整批被拒或整批中断；
  · 第 3 条渲染失败，前面两条的结果也一起丢了；
  · 成片全叫同一个名字，事后分不清是哪套参数产出的。
这里把这三条用桩函数钉死，不依赖真实 ffmpeg，几秒跑完。

用法：runtime\\python.exe tests/test_autocut_batch.py
输出：tests/results/autocut_batch.json
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as APP  # noqa: E402
from engine import autocut as AC  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def _wait_job(limit: float = 20.0) -> dict:
    t0 = time.time()
    while time.time() - t0 < limit:
        with APP.LOCK:
            j = dict(APP.STATE.get("job") or {})
        if j.get("state") in ("done", "error"):
            return j
        time.sleep(0.02)
    return dict(APP.STATE.get("job") or {})


def _fake_plan(target: float) -> dict:
    return {"mode": "auto_remix", "segments": [{"ep": 1, "start": 0.0, "end": target}],
            "target": target, "estimated": target, "kept": 1}


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dc_ac_batch_"))

    # 隔离运行环境：假项目 + 假融合结果 + 假渲染，只验证编排逻辑
    old = {"project": APP.STATE.get("project"), "analysis": APP.STATE.get("analysis"),
           "job": APP.STATE.get("job"), "multimodal": APP.STATE.get("multimodal")}
    orig_build, orig_render = AC.build, APP.rendermod.render
    orig_fused = APP._mm_fused
    made: list[str] = []

    def fake_build(proj, units, *, topic="", target=180.0, style="steady",
                   transition="auto", relax=False):
        if target == 45:                      # 故意让第 2 条炸掉
            raise RuntimeError("模拟渲染前失败：素材不足")
        return {"ok": True, "plan": _fake_plan(target),
                "metrics": {"segments": 3}, "feedback": {"ok": True}}

    def fake_render(proj, plan, out, opts, emit=None, ctl=None):
        if emit:
            emit(30, "剪辑片段 1/3")
            emit(90, "叠加模板角标与音量归一")
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake-mp4")
        made.append(p.name)
        return {"video": str(p), "duration": float(plan["estimated"]),
                "size_mb": 1.0, "width": 720, "height": 1280, "segments": 3}

    try:
        APP.STATE["project"] = {"name": "__ac_batch__", "folder": str(tmp),
                                "episodes": [], "total": 100.0}
        APP.STATE["analysis"] = {"beats": []}
        APP.STATE["multimodal"] = None
        APP.STATE["job"] = None
        APP._mm_fused = lambda p, a: {"units": [{"ep": 1}], "deep": False,
                                      "stats": {"topics": []}}
        AC.build = fake_build
        APP.rendermod.render = fake_render

        print("─ 参数校验")
        for body, why in (
            ({"plans": []}, "空方案列表"),
            ({"plans": [{"name": "A", "style": "nope"}]}, "风格非法"),
            ({"plans": [{"name": "A", "target": 5}]}, "时长越界"),
            ({"plans": [{"name": "A", "transition": "wipe"}]}, "转场非法"),
            ({"plans": [{"name": "A"}] * 10}, "超过 9 条"),
        ):
            try:
                APP.autocut_batch(body)
                ck(f"{why} → 400", False, "没有抛异常")
            except Exception as e:  # HTTPException
                ck(f"{why} → 400", getattr(e, "status_code", 0) == 400,
                   getattr(e, "status_code", type(e).__name__))

        print("─ 三条方案：第 2 条失败，其余照常")
        r = APP.autocut_batch({
            "plans": [
                {"name": "甜宠", "target": 60, "style": "tight"},
                {"name": "炸掉", "target": 45, "style": "calm"},
                {"name": "舒缓", "target": 90, "style": "calm", "transition": "soft"},
            ],
            "title": "批量测试", "outdir": str(tmp),
        })
        ck("接口立即受理并返回方案数", r.get("ok") and r.get("total") == 3, r)
        j = _wait_job()
        res = j.get("result") or {}
        ck("任务整体不因单条失败而 error", j.get("state") == "done", j.get("state"))
        ck("成功 2 条 / 失败 1 条", res.get("done") == 2 and res.get("failed") == 1,
           (res.get("done"), res.get("failed")))
        ck("失败条目带方案名与原因",
           any("炸掉" in (e.get("name") or "") and "素材不足" in (e.get("error") or "")
               for e in (res.get("errors") or [])), res.get("errors"))

        items = {i["index"]: i for i in (j.get("items") or [])}
        ck("逐条状态可读", items.get(1, {}).get("state") == "done"
           and items.get(2, {}).get("state") == "error"
           and items.get(3, {}).get("state") == "done",
           {k: v.get("state") for k, v in items.items()})
        ck("失败条目写了错误文案", "素材不足" in (items.get(2, {}).get("error") or ""),
           items.get(2, {}).get("error"))

        print("─ 结果可追溯")
        names = [x["file"] for x in (res.get("results") or [])]
        ck("文件名含序号 + 方案名", all(("_01_甜宠" in n) or ("_03_舒缓" in n) for n in names),
           names)
        ck("每条结果回带自己的参数",
           all(("target" in x and "style" in x and "topic" in x)
               for x in (res.get("results") or [])), names)
        ck("落盘文件与结果一致", sorted(made) == sorted(names), (made, names))

        print("─ 单方案流程保持兼容")
        AC.build = lambda *a, **kw: {"ok": True, "plan": _fake_plan(60),
                                     "metrics": {"segments": 3},
                                     "feedback": {"ok": True, "title": "方案已生成"}}
        single = APP.autocut_plan({"target": 60, "style": "tight"})
        ck("旧 /api/autocut/plan 仍可用", single.get("ok") and single.get("plan"),
           single.get("feedback", {}).get("title"))
        with APP.LOCK:
            ck("单方案结果仍写 STATE['autoplan']", bool(APP.STATE.get("autoplan")))
    finally:
        AC.build, APP.rendermod.render = orig_build, orig_render
        APP._mm_fused = orig_fused
        APP.STATE.update(old)

    bad = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "total": len(CHECKS), "failed": len(bad), "checks": CHECKS}
    (RESULTS / "autocut_batch.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
