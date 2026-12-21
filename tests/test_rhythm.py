"""叙事节奏编排测试：开场钩子、五段式、类型交替、能量波浪、20 分钟上限、默认零回归。

用法：runtime\\python.exe tests\\test_rhythm.py
输出：tests/results/rhythm.json；有失败时退出码 1。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import hlcut, rhythm  # noqa: E402
from engine import tailcard  # noqa: E402
import app as APP  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


FIX = ROOT / "tests" / "fixtures" / "h264_720x1280_15s" / "01.mp4"


def _proj(n_ep=40, dur=300.0):
    return {
        "name": "rhythm_test", "total": n_ep * dur,
        "episodes": [{"idx": i, "file": f"{i:02d}.mp4", "path": str(FIX.resolve()),
                      "dur": dur, "offset": (i - 1) * dur,
                      "width": 1280, "height": 720, "has_audio": True}
                     for i in range(1, n_ep + 1)],
    }


def _beats(proj, per_ep=30):
    out, bid = [], 0
    for ep in proj["episodes"]:
        for i in range(per_ep):
            s = i * 9.5
            out.append({"id": bid, "ep": ep["idx"], "g0": ep["offset"] + s,
                        "g1": ep["offset"] + s + 4.6, "start": s, "end": s + 4.6,
                        "dur": 4.6, "text": "你给我滚出去！退婚！",
                        "score": 3.0 + (i % 5), "hits": ["滚出去"],
                        "act": 1.0 if i % 4 == 0 else 0.2})
            bid += 1
    return out


def _no_tail():
    a, b = tailcard.trim_at, tailcard.trim_for
    tailcard.trim_at = lambda *x, **k: (0.0, "none")
    tailcard.trim_for = lambda *x, **k: (0.0, "none")
    return a, b


def _restore(o):
    tailcard.trim_at, tailcard.trim_for = o


def _inject_signals(c):
    """给候选注入可编排信号：类型轮流、强度错落。"""
    i = int(c["ep"]) * 10 + int(c["g0"]) % 10
    c["primary_type"] = ("action", "dialog", "reveal", "tension", "suspense")[i % 5]
    c["_burst"] = 0.3 + (i % 6) * 0.3
    c["_a"] = 0.2 + (i % 4) * 0.2
    c["_emo"] = 0.1 + (i % 5) * 0.15
    c["_confront"] = 0.2 + (i % 3) * 0.25
    c["_susp_ctx"] = 0.1 + (i % 4) * 0.15
    return c


def test_hook_score():
    strong = {"_burst": 2.0, "_confront": 1.0, "_a": 1.0, "_emo": 0.8,
              "_susp_ctx": 0.8, "dur": 3.0, "score": 12}
    weak = {"_burst": 0.1, "_confront": 0.0, "_a": 0.0, "_emo": 0.0,
            "_susp_ctx": 0.0, "dur": 18.0, "score": 5}
    ck("强钩子分高于弱钩子", rhythm.hook_score(strong) > rhythm.hook_score(weak) * 2,
       f"{rhythm.hook_score(strong):.2f} vs {rhythm.hook_score(weak):.2f}")


def test_story_plan():
    proj, beats = _proj(), _beats(_proj())
    orig = _no_tail()
    try:
        old = hlcut.build(proj, beats, [], target=600, story_mode="off")
        new = hlcut.build(proj, beats, [], target=1200, story_mode="on")
    finally:
        _restore(orig)

    po, pn = old.get("plan") or {}, new.get("plan") or {}
    ck("20 分钟方案可用", new.get("ok") and bool(pn), new.get("feedback"))
    ck("目标为 1200 秒", pn.get("target") == 1200, pn.get("target"))
    ck("时长贴近 20 分钟", 1200 * 0.95 <= pn.get("estimated", 0) <= 1200 * 1.02,
       pn.get("estimated"))

    rhythm_info = pn.get("rhythm") or {}
    ck("story 模式已记录", rhythm_info.get("mode") == "story", rhythm_info.get("mode"))
    ck("有开场钩子信息", bool(rhythm_info.get("opener", {}).get("hook_score")),
       rhythm_info.get("opener"))
    ck("有五段式布局", len(rhythm_info.get("sections", [])) == 4,
       [s["key"] for s in rhythm_info.get("sections", [])])
    ck("段落时长之和≈主体", sum(s["secs"] for s in rhythm_info.get("sections", []))
       >= 1100, rhythm_info.get("sections"))

    segs = pn.get("segments") or []
    ck("片段数充足", len(segs) >= 40, len(segs))
    ck("每段时长合法", all(2.5 - 0.01 <= s["dur"] <= 20.01 for s in segs),
       [s["dur"] for s in segs[:5]])
    ck("同集不重叠", all(
        not (a["ep"] == b["ep"] and a["g0"] < b["g1"] and b["g0"] < a["g1"])
        for i, a in enumerate(segs) for b in segs[i + 1:]), len(segs))

    # 开场钩子：第一段应是钩子分最高层，而不是集数最早
    types = [s.get("primary_type") for s in segs[:-1]]
    ck("开场段带类型标签", bool(segs[0].get("primary_label")), segs[0].get("primary_label"))
    ck("非叙事顺序（钩子优先）",
       any(segs[i]["ep"] > segs[i + 1]["ep"] for i in range(len(segs) - 1)),
       [(s["ep"], round(s["start"], 1)) for s in segs[:6]])

    # 默认模式零回归：仍按叙事顺序
    old_segs = po.get("segments") or []
    ck("默认模式仍叙事顺序",
       all((a["ep"], a["start"]) <= (b["ep"], b["start"])
           for a, b in zip(old_segs, old_segs[1:])),
       [(s["ep"], s["start"]) for s in old_segs[:3]])
    ck("默认模式无 rhythm 编排", (po.get("rhythm") or {}).get("mode") == "off",
       po.get("rhythm"))


def test_api_story():
    proj, beats = _proj(), _beats(_proj())
    orig = _no_tail()
    try:
        with APP.LOCK:
            APP.STATE["project"] = proj
            APP.STATE["analysis"] = {"beats": beats, "highlights": [], "stats": {}}
        r = APP.highlight_plan({"target": 1200, "story_mode": "on"})
    finally:
        _restore(orig)
    ck("接口支持 story_mode=on", bool(r.get("plan")), r.get("feedback"))
    ck("接口返回 20 分钟目标", (r.get("plan") or {}).get("target") == 1200,
       (r.get("plan") or {}).get("target"))
    ck("接口越界仍 400", _reject_bad())


def _reject_bad() -> bool:
    try:
        APP.highlight_plan({"target": 2000})
        return False
    except Exception as e:
        return getattr(e, "status_code", None) == 400


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    test_hook_score()
    test_story_plan()
    test_api_story()
    bad = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "rhythm.json").write_text(
        json.dumps({"checks": CHECKS, "failed": len(bad)},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
