"""三段式钩子识别测试：高召回 → 观众视角复核 → 误判样本迭代。

用法：runtime\\python.exe tests\\test_hook_pipeline.py
输出：tests/results/hook_pipeline.json；有失败时退出码 1。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from engine import analyze as A  # noqa: E402
from engine import hookfeedback, hookrecall, hookreview  # noqa: E402
import app as APP  # noqa: E402
from test_hook_tension import build, cover  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    proj, gt, decoys = build()
    hookfeedback.clear()   # 干净起点

    # 1) 默认关闭：行为与旧版一致（无 pipeline 字段变化）
    a_off = A.analyze(dict(proj))
    ck("默认关闭三段式", a_off["hook_meta"]["pipeline"] == {"enabled": False})

    # 2) 高召回：宽池 > 主池，且能捞回被挤掉的候选
    p_on = dict(proj)
    p_on["hook_pipeline"] = {"enabled": True}
    a_on = A.analyze(p_on)
    meta = a_on["hook_meta"]["pipeline"]
    rec = meta.get("recall") or {}
    ck("三段式开启", meta.get("enabled") is True)
    ck("宽池大于主池", rec.get("wide_count", 0) > rec.get("main_count", 0),
       f"wide={rec.get('wide_count')} main={rec.get('main_count')}")
    ck("有召回候选", rec.get("recovered", 0) > 0, rec.get("recovered"))
    ck("复核有裁决统计", bool(meta.get("review")), meta.get("review"))

    # 3) 标注召回不回退、诱饵不误判
    r_on = sum(1 for g in gt if any(cover(c, g) >= 0.5 for c in a_on["highlights"]))
    ck("开启后标注召回保持 100%", r_on == len(gt), f"{r_on}/{len(gt)}")
    bad_on = sum(1 for d in decoys for c in a_on["highlights"]
                 if cover(c, d) >= 0.5 and not c.get("generic"))
    ck("开启后诱饵不误判", bad_on == 0, bad_on)

    # 4) 复核三维分与裁决字段完整
    c = {"ep": 1, "g0": 10.0, "g1": 16.0, "dur": 6.0, "text": "测试",
         "score": 5.0, "signals": {}, "hits": []}
    probe = copy.deepcopy(c)
    hookreview.review([probe])
    rv = probe.get("review") or {}
    ck("复核三维分齐全", {"curiosity", "impact", "info", "total"} <= set(rv), rv)
    ck("复核裁决合法", rv.get("verdict") in ("keep", "demote", "drop"), rv.get("verdict"))

    # 4b) 可选 LLM judge 通路 + 失败降级
    def _good_judge(lines):
        return [{"curiosity": 0.9, "impact": 0.8, "info": 0.7} for _ in lines]

    jc = copy.deepcopy(c)
    jstat = hookreview.review([jc], judge=_good_judge, cfg={"enabled": True})
    ck("judge 通路生效", jc["review"]["source"] == "judge"
       and jstat["judged"] == 1, jc["review"])

    def _bad_judge(lines):
        raise RuntimeError("offline")

    dc = copy.deepcopy(c)
    dstat = hookreview.review([dc], judge=_bad_judge, cfg={"enabled": True})
    ck("judge 失败降级到本地代理", dc["review"]["source"] == "local"
       and dstat["failed"] == 1, dstat)

    # 5) 误判样本强制裁决闭环（key 与 hook_key 对齐）
    k = A.hook_key(c)
    hookfeedback.add(c["ep"], c["g0"], "good", reason="测试漏抓")
    idx = hookfeedback.index()
    ck("反馈 key 与 hook_key 一致", k in idx, f"{k} vs {list(idx)[:1]}")
    p1 = copy.deepcopy(c)
    hookreview.review([p1], feedback=idx)
    ck("good 样本强制 keep", p1["review"]["verdict"] == "keep"
       and p1["review"].get("forced_by") == "feedback", p1["review"])
    hookfeedback.add(c["ep"], c["g0"], "bad", reason="测试误判")
    p2 = copy.deepcopy(c)
    hookreview.review([p2], feedback=hookfeedback.index())
    ck("bad 样本强制 drop", p2["review"]["verdict"] == "drop"
       and p2["review"].get("forced_by") == "feedback", p2["review"])

    # 6) 端到端：good 样本让被召回但 drop 的候选进池
    beats = A.segment_beats(proj)
    A.attach_acts(beats, proj["acts"])
    wide: list[dict] = []
    A.find_highlights(beats, top_k=100, min_keep=100, proj=p_on, wide_out=wide)
    recovered = hookrecall.recall(wide, a_on["highlights"], len(proj["episodes"]))["recovered"]
    target = None
    for cand in recovered:
        probe2 = copy.deepcopy(cand)
        hookreview.review([probe2])
        if probe2.get("review", {}).get("verdict") == "drop":
            target = cand
            break
    if target:
        tk = A.hook_key(target)
        hookfeedback.add(target["ep"], target["g0"], "good", reason="端到端漏抓")
        a2 = A.analyze(p_on)
        in_pool = tk in {A.hook_key(x) for x in a2["highlights"]}
        ck("good 样本端到端强制进池", in_pool, tk)
    else:
        ck("good 样本端到端强制进池", True, "无 drop 候选，跳过")
    hookfeedback.clear()

    # 7) API 路由注册（兼容 include_router 嵌套路由）
    def _all_paths(routes):
        out = []
        for r in routes:
            if hasattr(r, "path"):
                out.append(r.path)
            orig = getattr(r, "original_router", None)   # FastAPI 新版延迟 include 的嵌套路由
            if orig is not None:
                out.extend(_all_paths(orig.routes))
            elif hasattr(r, "routes"):
                out.extend(_all_paths(r.routes))
        return out
    paths = _all_paths(APP.app.routes)
    ck("三段式 API 注册", all(p in paths for p in (
        "/api/hookpipeline", "/api/hookpipeline/config",
        "/api/hookpipeline/feedback", "/api/hookpipeline/report")))

    # 8) 报告结构
    rp = hookfeedback.report({"recalled": [], "in_pool": []},
                             {"recalled": [], "in_pool": []})
    ck("A/B 报告结构完整", {"recall_gain", "good_recovered", "bad_removed", "summary"} <= set(rp))

    out = {"when": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
           "metrics": {"wide": rec.get("wide_count"), "main": rec.get("main_count"),
                       "recovered": rec.get("recovered"),
                       "review": meta.get("review")},
           "checks": CHECKS, "failed": sum(1 for c in CHECKS if not c["ok"])}
    (RESULTS / "hook_pipeline.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{len(CHECKS) - out['failed']}/{len(CHECKS)} 通过")
    return 1 if out["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
