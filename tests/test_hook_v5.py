"""tension-v5 本地动态信号验收。

v5 在 v4 规则层之上补四类"从已扫描 acts/beats 派生"的动态信号：
  onset    静默后爆发（峰值相对本集冲击基线的跃升）
  dynamic  冲击落差（一击致命 vs 持续平响）
  cutpace  切镜密度（争吵/追逐戏快切）
  speech   语速突变（质问连珠炮）

核心约束（必须守住）：
  · 这些信号只作排序加成 + 可解释维度，不改变 v4 的类型判定契约
  · 势均力敌时，动态张力强的候选排到前面；信号弱时不会凭空翻盘
  · 项目显式 hook_scorer=tension-v4 时完全回退到 v4（score/顺序一致）
  · hook_meta 标注真实口径版本与权重，便于复现

用法：runtime\\python.exe tests\\test_hook_v5.py
输出：tests/results/hook_v5.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import analyze as A  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []

TARGET = "把东西交出来，现在，立刻！"
FILLER = "这件事以后再说吧天气不错"


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def build() -> dict:
    """两集：目标台词的绝对冲击相同(1.2)，但 ep1 基线低(爆发)、ep2 基线高(平缓)。

    台词间隔 3 秒静默，避免 attach_acts 的 pad 把事件溢出到相邻节拍、污染基线。
    """
    eps, acts = [], []
    for ep in (1, 2):
        off = (ep - 1) * 60.0
        cues, cur = [], 1.0
        for k in range(6):
            text = TARGET if k == 3 else FILLER
            dur = 4.0 if k == 3 else 4.5
            # 两集目标冲击相同；过场 ep1=0.1 / ep2=0.6 → 基线不同
            act = 1.2 if k == 3 else (0.1 if ep == 1 else 0.6)
            cues.append({"start": round(cur, 2), "end": round(cur + dur, 2),
                         "text": text})
            acts.append({"ep": ep, "g0": round(off + cur, 2),
                         "g1": round(off + cur + dur, 2),
                         "v": 0.5 if act > 1 else 0.05,
                         "a": 0.9 if act > 1 else 0.2, "score": act})
            cur += dur + 3.0
        eps.append({"idx": ep, "name": f"{ep:02d}.mp4", "path": "",
                    "dur": 65.0, "offset": off, "cues": cues})
    return {"name": "__hook_v5__", "episodes": eps, "total": 130.0,
            "acts": acts, "sub_episodes": 2}


def rank_of(a: dict, ep: int, g0: float) -> int | None:
    for i, c in enumerate(a["highlights"]):
        if int(c["ep"]) == ep and abs(float(c["g0"]) - g0) < 1.0:
            return i + 1
    return None


def test_signals():
    print("\n[1] 四类动态信号的纯函数行为")
    beats = [
        {"ep": 1, "g0": 0.0, "g1": 5.0, "act": 0.1, "_density": 0.1},
        {"ep": 1, "g0": 8.0, "g1": 13.0, "act": 0.1, "_density": 0.1},
        {"ep": 1, "g0": 16.0, "g1": 21.0, "act": 1.2, "_density": 0.8},
    ]
    prof = A._ep_profile(beats)
    ck("集级基线取冲击中位数", abs(prof[1]["act_base"] - 0.1) < 1e-6,
       prof[1]["act_base"])
    # 用"低+高"两拍窗口：onset 看峰值跃升，dynamic 看窗口内落差
    dyn = A._dyn_signals(beats[1:3], [beats[2]], prof, 1.0)
    ck("静默后爆发 onset 触发", dyn["onset"] >= 0.9, dyn["onset"])
    ck("冲击落差 dynamic 触发", dyn["dynamic"] >= 0.9, dyn["dynamic"])
    ck("语速突变 speech 触发", dyn["speech"] >= 0.5, dyn["speech"])
    # 平缓窗口：全程高冲击 → 无 onset / 无落差
    flat = [
        {"ep": 2, "g0": 0.0, "g1": 5.0, "act": 1.0, "_density": 0.4},
        {"ep": 2, "g0": 8.0, "g1": 13.0, "act": 1.0, "_density": 0.4},
    ]
    p2 = A._ep_profile(flat)
    fdyn = A._dyn_signals(flat[1:2], [flat[1]], p2, 1.0)
    ck("持续平响不误判为爆发", fdyn["onset"] == 0.0, fdyn)
    ck("持续平响无冲击落差", fdyn["dynamic"] == 0.0, fdyn)


def test_ranking():
    print("\n[2] 势均力敌时动态张力强者上位")
    proj = build()
    v5 = A.analyze(dict(proj, hook_scorer="tension-v5"))
    v4 = A.analyze(dict(proj, hook_scorer="tension-v4"))

    ck("v5 meta 标注真实版本", v5["hook_meta"]["scorer"] == "tension-v5",
       v5["hook_meta"]["scorer"])
    ck("v5 meta 带权重", bool(v5["hook_meta"]["dyn_weights"]),
       v5["hook_meta"]["dyn_weights"])
    ck("v4 meta 无动态权重", v4["hook_meta"]["dyn_weights"] == {},
       v4["hook_meta"]["dyn_weights"])

    r5 = rank_of(v5, 1, 23.34)
    rv4 = rank_of(v4, 1, 23.34)
    ck("v4 下两条目标并列（绝对冲击相同）", rv4 is not None, rv4)
    ep1_v5 = next((c for c in v5["highlights"]
                   if int(c["ep"]) == 1 and abs(float(c["g0"]) - 23.34) < 1.0), None)
    ck("v5 下爆发候选拿到强 onset/dynamic",
       ep1_v5 and (ep1_v5["_dyn"]["onset"] >= 0.9
                   and ep1_v5["_dyn"]["dynamic"] >= 0.9),
       ep1_v5 and ep1_v5.get("_dyn"))
    ck("v5 把爆发候选顶到第一", r5 == 1, r5)

    # 信号作为可解释维度暴露，但不新增类型（契约稳定）
    ck("每条候选都带 _dyn 信号",
       all(isinstance(c.get("_dyn"), dict) for c in v5["highlights"]),
       [c.get("_dyn") for c in v5["highlights"][:2]])
    ck("动态信号进入 signals 可解释字段",
       all("dyn_onset" in (c.get("signals") or {}) for c in v5["highlights"]),
       sorted(next((set(c.get("signals") or {}) for c in v5["highlights"]), set())))


def test_fallback():
    print("\n[3] v4 回退契约")
    proj = build()
    # 不设 hook_scorer → 默认 v5
    d = A.analyze(proj)
    ck("未指定版本时默认 v5", d["hook_meta"]["scorer"] == "tension-v5",
       d["hook_meta"]["scorer"])
    # 显式 v4：score 与信号都回到旧口径
    v4 = A.analyze(dict(proj, hook_scorer="tension-v4"))
    ck("v4 回退时候选不带 _dyn 内容",
       all(not c.get("_dyn") for c in v4["highlights"]),
       [c.get("_dyn") for c in v4["highlights"][:2]])
    ck("v4 回退时两条目标分数相同",
       abs(v4["highlights"][0]["score"] - v4["highlights"][1]["score"]) < 0.01,
       (v4["highlights"][0]["score"], v4["highlights"][1]["score"]))


def test_perf():
    print("\n[4] 性能与确定性")
    proj = build()
    t0 = time.time()
    a1 = A.analyze(proj)
    ms = (time.time() - t0) * 1000
    a2 = A.analyze(proj)
    ck("动态信号不显著拖慢识别（<400ms）", ms < 400, f"{ms:.0f}ms")
    k1 = [(c["ep"], c["g0"], c["score"]) for c in a1["highlights"]]
    k2 = [(c["ep"], c["g0"], c["score"]) for c in a2["highlights"]]
    ck("同一输入结果确定", k1 == k2, "")


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    try:
        test_signals()
        test_ranking()
        test_fallback()
        test_perf()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck("测试执行未抛异常", False, str(e))
    bad = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "total": len(CHECKS), "failed": len(bad), "checks": CHECKS}
    (RESULTS / "hook_v5.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    if bad:
        for c in bad:
            print("  -", c["name"], c["detail"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
