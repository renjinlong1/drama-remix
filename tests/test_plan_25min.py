"""顺剪 25 分钟扩展测试：时长达成、顺序单调、前缀一致、素材边界、API 上限。

用法：runtime\\python.exe tests\\test_plan_25min.py
输出：tests/results/plan_25min.json；有失败时退出码 1。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import plan, tailcard  # noqa: E402
import app as APP  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def _proj(n_ep: int = 8, dur: float = 300.0) -> dict:
    """8 集 × 300 秒 = 2400 秒素材，足够覆盖 25 分钟目标。"""
    return {
        "name": "plan25", "folder": "",
        "episodes": [{"idx": i, "file": f"{i:02d}.mp4", "path": f"{i:02d}.mp4",
                      "dur": dur, "offset": (i - 1) * dur,
                      "width": 360, "height": 640, "sub": "", "cues": []}
                     for i in range(1, n_ep + 1)],
        "total": n_ep * dur,
    }


def _beats(proj: dict, step: float = 6.0, bdur: float = 4.0) -> list[dict]:
    out, bid = [], 0
    for ep in proj["episodes"]:
        g0 = 0.0
        while g0 + bdur <= ep["dur"] - 1.0:
            out.append({
                "id": bid, "ep": ep["idx"],
                "g0": round(ep["offset"] + g0, 3),
                "g1": round(ep["offset"] + g0 + bdur, 3),
                "start": round(g0, 3), "end": round(g0 + bdur, 3),
                "dur": bdur, "text": "你到底想说什么，把话说清楚。",
                "cues": 1, "score": 2.0, "hits": [], "act": 0.0,
                "aud": 0.0, "vis": 0.0,
            })
            bid += 1
            g0 += step
    return out


def _key(s: dict):
    return (s["ep"], round(s["g0"], 2), round(s["g1"], 2))


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    # 关掉尾帧抽帧，纯验证规划逻辑
    tailcard.trim_at = lambda *a, **k: (0.0, "none")
    tailcard.trim_for = lambda *a, **k: (0.0, "none")

    proj = _proj()
    beats = _beats(proj)

    plans = {}
    for target in (900.0, 1200.0, 1500.0):
        pl = plan.build(proj, beats, target=target)
        plans[target] = pl

    # 1) 时长达成：25 分钟方案估计时长应落在目标 ±3% 内
    p25 = plans[1500.0]
    dev = abs(p25["estimated"] - 1500.0) / 1500.0
    ck("25 分钟时长达成（±3%）", dev <= 0.03,
       f"estimated={p25['estimated']}s dev={dev*100:.1f}%")

    # 2) 顺序单调：所有段 g0 递增（保持原有顺序）
    g0s = [s["g0"] for s in p25["segments"]]
    mono = all(g0s[i] <= g0s[i + 1] + 1e-6 for i in range(len(g0s) - 1))
    ck("25 分钟方案顺序单调", mono, f"段数={len(g0s)}")

    # 3) 前缀一致：15 分钟方案除结尾段外，与 25 分钟方案前缀逐段相同
    a15, a25 = plans[900.0]["segments"], p25["segments"]
    # 15 分钟方案的最后一段是结尾卡点（end_hook），不参与前缀比对
    prefix15 = a15[:-1]
    n = min(len(prefix15), len(a25))
    same = sum(1 for i in range(n) if _key(prefix15[i]) == _key(a25[i]))
    ck("15/25 分钟前缀完全一致（顺序与核心内容不变）",
       n > 0 and same == n, f"{same}/{n} 段相同")
    ck("更长方案覆盖更多集",
       p25["ep_span"][1] > plans[900.0]["ep_span"][1],
       f"15min={plans[900.0]['ep_span']} 25min={p25['ep_span']}")

    # 4) 素材不足边界：靠后开头凑不满 25 分钟时标记 shortage（如实提示，不静默拉长）
    late_hook = {"g0": proj["episodes"][-1]["offset"] + 10.0,
                 "g1": proj["episodes"][-1]["offset"] + 40.0}
    late_pl = plan.build(proj, beats, target=1500.0, hook=late_hook)
    ck("靠后开头素材不足时标记 shortage", bool(late_pl.get("shortage")),
       f"estimated={late_pl['estimated']}s")

    # 5) API 上限：源码校验放开到 1500，错误文案为 1-25 分钟
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    ck("API 顺剪上限 1500 秒", src.count("target > 1500") == 3,
       f"count={src.count('target > 1500')}")
    ck("API 错误文案 1-25 分钟", "目标时长请填 1-25 分钟" in src)
    ck("混剪方案上限保持 900 秒（独立功能未改）",
       "target < 30 or target > 900" in src)

    out = {"when": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
           "targets": {
               str(t): {"estimated": pl["estimated"], "clips": len(pl["segments"])}
               for t, pl in plans.items()
           },
           "checks": CHECKS, "failed": sum(1 for c in CHECKS if not c["ok"])}
    (RESULTS / "plan_25min.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果：{len(CHECKS) - out['failed']}/{len(CHECKS)} 通过")
    return 1 if out["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
