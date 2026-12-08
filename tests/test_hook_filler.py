"""空镜抑制与张力保送的回归口径。

两个真实问题：
  · 无台词空镜（配乐响、画面没冲击）会按排序分挤进候选池前排，
    实测 100 条候选里占 10~21 条；
  · 强情绪 / 强对峙的拍在候选生成阶段被时长、每集条数、去重挤掉，
    实测 emo=0.9 的「I can't find you」整部剧一条候选都没生成。

用法：runtime\\python.exe tests/test_hook_filler.py
输出：tests/results/hook_filler.json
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


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def _cand(ep: int, g0: float, *, rank: float, visual: bool = False, text: str = "台词") -> dict:
    return {"ep": ep, "g0": g0, "g1": g0 + 5.0, "dur": 5.0, "text": "" if visual else text,
            "rank_score": rank, "score": rank, "primary_type": "action",
            "visual_only": visual, "generic": False, "confidence": 0.6}


def test_cap_visual() -> None:
    print("─ 无台词候选上限")
    cands = ([_cand(1, i * 10.0, rank=30.0 - i * 0.1, visual=True) for i in range(30)]
             + [_cand(2, i * 10.0, rank=20.0 - i * 0.1) for i in range(80)])
    picked = [c for c in cands if not c["visual_only"]][:20] + [c for c in cands if c["visual_only"]][:20]
    goal, reserve = 40, 8
    out = A.cap_visual(list(picked), cands, goal, reserve)
    vis = sum(1 for c in out if c.get("visual_only"))
    cap = max(reserve, int(goal * 0.18))
    ck("无台词候选不超过上限", vis <= cap, (vis, cap))
    ck("仍然保留保底条数", vis >= min(reserve, sum(1 for c in out if c.get("visual_only"))),
       vis)
    ck("总条数不变", len(out) == len(picked), (len(out), len(picked)))


def test_no_dialog_rank() -> None:
    print("─ 无台词候选排序让位")
    base = {"g0": 0.0, "g1": 5.0, "dur": 5.0, "ep": 1, "hits": [], "score": 10.0,
            "act": 2.0, "susp": 0.0, "intim": 0.0, "_a": 0.9, "_burst": 1.4, "_v": 0.8}
    a = dict(base, text="你给我滚出去", hits=["滚出去"])
    b = dict(base, text="")
    A.classify_candidate(a, conflict_words=A.LEX_CONFLICT, reveal_words=A.LEX_REVEAL, ep_count=10)
    A.classify_candidate(b, conflict_words=A.LEX_CONFLICT, reveal_words=A.LEX_REVEAL, ep_count=10)
    ck("同分下无台词候选排序更低", b["rank_score"] < a["rank_score"],
       (b["rank_score"], a["rank_score"]))
    ck("差距约 15%", 0.8 <= b["rank_score"] / max(1e-6, a["rank_score"]) <= 0.95,
       round(b["rank_score"] / max(1e-6, a["rank_score"]), 3))


def test_ensure_tension() -> None:
    print("─ 强情绪 / 强对峙保送")
    beats = [
        {"ep": 1, "g0": 0.0, "g1": 5.0, "text": "今天天气不错，我们出去走走吧"},
        {"ep": 44, "g0": 100.0, "g1": 109.0, "text": "I can't find you. I can't find you."},
        {"ep": 45, "g0": 200.0, "g1": 205.0, "text": "我们走吧，今天先到这里"},
    ]
    strong = next(b for b in beats if b["ep"] == 44)
    ck("该拍确实被判为强情绪", A._emotion_score(strong["text"])[0] >= 0.8,
       A._emotion_score(strong["text"]))

    cands = [_cand(44, 100.0, rank=9.0)] + [_cand(1, i * 10.0, rank=12.0) for i in range(10)]
    picked = [_cand(1, i * 10.0, rank=12.0) for i in range(10)]
    out = A._ensure_tension(list(picked), cands, beats, 10)
    ck("没被覆盖的强情绪拍被保送", any(c["ep"] == 44 for c in out), [c["ep"] for c in out])
    ck("总条数不增加（替换最低分）", len(out) == len(picked), (len(out), len(picked)))

    # 已经覆盖到就不该再塞
    covered = [_cand(44, 100.0, rank=9.0)] + [_cand(1, i * 10.0, rank=12.0) for i in range(10)]
    out2 = A._ensure_tension(list(covered), cands, beats, 10)
    ck("已覆盖时不再重复保送", sum(1 for c in out2 if c["ep"] == 44) == 1,
       sum(1 for c in out2 if c["ep"] == 44))

    # 新候选明显更弱时不值得换掉别人
    weak = [_cand(44, 100.0, rank=1.0)] + [_cand(1, i * 10.0, rank=12.0) for i in range(10)]
    out3 = A._ensure_tension([_cand(1, i * 10.0, rank=12.0) for i in range(10)], weak, beats, 10)
    ck("过弱的候选不挤掉现有钩子", not any(c["ep"] == 44 for c in out3),
       [c["ep"] for c in out3])


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    try:
        test_cap_visual()
        test_no_dialog_rank()
        test_ensure_tension()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck("测试执行未抛异常", False, str(e))
    bad = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "total": len(CHECKS), "failed": len(bad), "checks": CHECKS}
    (RESULTS / "hook_filler.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
