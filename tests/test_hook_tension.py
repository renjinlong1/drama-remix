"""戏点张力 / 情感张力 / 悬念的识别准确率与可解释性验收。

为什么要单独一套：这三类钩子以前没有正向证据，`stillness` 规则会把任何
"安静 + 有环境声"的段落判成张力——实测 100 集项目里 16 条 tension 有 15 条
台词为空，过场对话置信度 0.82（比真高光还高），6 条诱饵（否定 / 转述 /
寒暄问句 / 叙述）全部误判。这里用带标注的小样本把口径钉住。

验收指标（不达标即失败）：
  · 召回 100%：13 个标注高光全部进候选
  · 类型准确 ≥ 90%：主类型与标注一致
  · 诱饵 0 误判：不得被判成张力/对峙/悬念，置信度必须 < 0.5
  · 起点对齐 ≥ 85%：候选起点与标注起点相差不超过 1.7 秒
  · 可解释 100%：每条候选都有 type_scores / evidence / priority / confidence
  · 确定性：同一输入两次结果完全一致
  · 耗时：20 集语料 < 400ms

用法：runtime\\python.exe tests\\test_hook_tension.py
输出：tests/results/hook_tension.json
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

FILLER = [
    "我们走吧，今天先到这里",
    "你先坐下，我慢慢跟你说",
    "这件事以后再说吧",
    "天气不错，出去走走",
    "我明白了，你别担心",
    "好，那就这样定了",
]

TARGETS: list[tuple[str, str]] = [
    # 情感张力：哀求、口是心非、崩溃、爱恨交织
    ("tension", "我求你……别走，我真的什么都没有了。"),
    ("tension", "你走吧。……不，你别走，我求你。"),
    ("tension", "我跪下来求你还不行吗？你到底要怎样才肯放过我！"),
    ("tension", "我恨你……可我更恨我自己还爱你。"),
    # 情感张力的两类"关系状态"写法：承诺被打破、被抛下
    ("tension", "你答应过我的，你说过不会丢下我一个人。"),
    ("tension", "You promised me. You said you'd never leave me."),
    # 戏点张力：摊牌 / 逼问，靠来回压迫而不是骂词
    ("performance", "你敢看着我的眼睛，把刚才的话再说一遍吗？"),
    ("performance", "我给你最后一次机会，说实话，孩子到底是谁的？"),
    # 戏点张力的两类"压迫"写法：权力动作 + 当众施压；题材式驱逐
    ("performance", "跪下。当着所有人的面，把刚才的话再说一遍。"),
    ("performance", "I, Alpha Logan, reject you as my mate. Get out."),
    # 悬念留扣：特指追问 + 信息缺口
    ("suspense", "你根本不知道，那天晚上站在门外的人是谁。"),
    ("suspense", "如果我说，这一切都是你父亲安排的，你信吗？"),
    # 对照组：冲突与身份不能因为新规则被带偏
    ("dialog", "你算什么东西，滚出去！"),
    ("reveal", "我就是集团继承人，董事长的女儿。"),
    # 英文短剧：同一套规则必须双语可用
    ("tension", "I beg you, please don't leave me."),
    ("tension", "I hate you... but I still love you."),
    ("performance", "How dare you talk to me like that? Tell me the truth."),
]

DECOYS = [
    "我没打你，也没骂你，你冷静一点。",
    "我不恨你，从来都没有恨过。",
    "你吃了吗？要不要一起吃点东西。",
    "三年前我一个人来到这座城市，什么都不懂。",
    "他当时说了一句「滚出去」，我就走了。",
    "别打了吧，这事就算过去了。",
    "Are you okay? Do you need some water?",
    "I don't hate you, I never did.",
    "You promised to call me, right?",
]


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def _episode(ep: int, text: str, target: str | None) -> tuple[dict, list[dict]]:
    """一集 6 句：第 4 句是标注目标（或诱饵），其余是过场。"""
    offset = (ep - 1) * 60.0
    cues, acts = [], []
    cursor = 0.5
    for k in range(6):
        t = text if k == 3 else FILLER[(ep + k) % len(FILLER)]
        dur = 6.0 if k == 3 else 4.5
        cues.append({"start": round(cursor, 2), "end": round(cursor + dur, 2), "text": t})
        # 安静环境声：逼算法只能靠台词与结构判断，不能靠"声音大"蒙
        acts.append({"ep": ep, "g0": round(offset + cursor, 2),
                     "g1": round(offset + cursor + dur, 2),
                     "v": 0.02, "a": 0.30, "score": 0.6})
        cursor += dur + 0.7
    return ({"idx": ep, "name": f"{ep:02d}.mp4", "path": "", "dur": 60.0,
             "offset": offset, "cues": cues}, acts, cues[3])


def build() -> tuple[dict, list[dict], list[dict]]:
    episodes, acts, gt, decoys = [], [], [], []
    ep = 1
    for family, text in TARGETS:
        e, a, cue = _episode(ep, text, family)
        episodes.append(e)
        acts += a
        gt.append({"ep": ep, "g0": round(e["offset"] + cue["start"], 2),
                   "g1": round(e["offset"] + cue["end"], 2),
                   "family": family, "text": text})
        ep += 1
    for text in DECOYS:
        e, a, cue = _episode(ep, text, None)
        episodes.append(e)
        acts += a
        decoys.append({"ep": ep, "g0": round(e["offset"] + cue["start"], 2),
                       "g1": round(e["offset"] + cue["end"], 2), "text": text})
        ep += 1
    proj = {"name": "__hook_tension__", "episodes": episodes,
            "total": len(episodes) * 60.0, "acts": acts,
            "sub_episodes": len(episodes)}
    return proj, gt, decoys


def cover(c: dict, g: dict) -> float:
    if int(c["ep"]) != int(g["ep"]):
        return 0.0
    ov = min(float(c["g1"]), g["g1"]) - max(float(c["g0"]), g["g0"])
    return max(0.0, ov) / max(0.1, g["g1"] - g["g0"])


def test_rules() -> None:
    print("\n[1] 规则单元：否定 / 转述 / 情绪 / 转向 / 对峙 / 悬念")
    flags = A._hit_flags("我没打你，也没骂你", ["打你", "骂"])
    ck("否定的冲突词标记为 negated", flags.get("打你") == "negated", flags)
    flags = A._hit_flags("他当时说了一句「滚出去」，我就走了", ["滚出去"])
    ck("转述台词标记为 quoted", flags.get("滚出去") == "quoted", flags)
    flags = A._hit_flags("滚出去", ["滚出去"])
    ck("直接对话标记为 ok", flags.get("滚出去") == "ok", flags)

    emo, hits = A._emotion_score("我求你……别走，我真的什么都没有了。")
    ck("哀求句情绪浓度 ≥0.85", emo >= 0.85, emo)
    ck("情绪证据可解释", "求你" in hits or "别走" in hits, hits)
    ck("英文哀求同样识别",
       A._emotion_score("I beg you, please don't leave me.")[0] >= 0.85,
       A._emotion_score("I beg you, please don't leave me.")[0])
    ck("否定句不算高情绪（我不恨你）", A._emotion_score("我不恨你，从来都没有恨过。")[0] < 0.45,
       A._emotion_score("我不恨你，从来都没有恨过。")[0])

    turn, sig = A._emotion_turn("我求你，别走", "你给我滚出去")
    ck("命令转恳求 = 情绪转向 ≥0.8", turn >= 0.8, (turn, sig))
    turn2, _ = A._emotion_turn("你给我滚出去", "你先坐下")
    ck("陈述转命令不算情绪反转", turn2 < 0.8, turn2)

    emo3, hits3 = A._emotion_score("你答应过我的，你说过不会丢下我一个人。")
    ck("承诺被打破 + 被抛下 ≥0.6", emo3 >= 0.6, (emo3, hits3))
    ck("语义线索写进证据", ("承诺被打破" in hits3) or ("被抛下" in hits3), hits3)
    t3, s3 = A._emotion_turn("我没事，我早就习惯了", "你给我滚出去")
    ck("上一拍在骂、这一拍硬撑 = 压着不说", t3 >= 0.45 and "压着不说" in s3, (t3, s3))
    ck("权力动作可识别", bool(A._POWER_MOVE.search("你给我跪下")), "")
    ck("当众施压可识别", bool(A._PUBLIC.search("当着所有人的面")), "")
    ck("最后通牒可识别", bool(A._THREAT.search("这是最后一次机会")), "")

    cf, _ = A._confront_score("你敢再说一遍？", [], 0)
    ck("质问结构 ≥0.5", cf >= 0.5, cf)
    cf2, _ = A._confront_score("Are you okay? Do you need some water?", [], 0)
    ck("关心式问句不算对峙", cf2 < 0.5, cf2)

    sp, _ = A.suspense_of("你吃了吗？")
    s1, _ = A._suspense_ctx(sp, "你吃了吗？", conflict=False, reveal=False, emo=0.0)
    ck("寒暄问句悬念 <0.34", s1 < 0.34, s1)
    sp2, _ = A.suspense_of("你根本不知道，那天晚上站在门外的人是谁")
    s2, _ = A._suspense_ctx(sp2, "你根本不知道，那天晚上站在门外的人是谁",
                            conflict=False, reveal=False, emo=0.0)
    ck("信息缺口型悬念 ≥0.7", s2 >= 0.7, s2)

    c = {"g0": 0.0, "g1": 6.0, "dur": 6.0, "ep": 1, "text": "", "hits": [],
         "score": 5.0, "act": 0.6, "susp": 0.0, "intim": 0.0,
         "_a": 0.3, "_burst": 0.5, "_v": 0.1}
    A.classify_candidate(c, conflict_words=A.LEX_CONFLICT,
                         reveal_words=A.LEX_REVEAL, ep_count=10)
    ck("无台词无冲击的空白段不会判成情感张力", c["primary_type"] != "tension",
       c["primary_type"])
    ck("空白段被标为过场且置信度 <0.3", c.get("generic") and c["confidence"] < 0.3,
       (c.get("generic"), c["confidence"]))


def test_accuracy() -> tuple[dict, dict]:
    print("\n[2] 标注语料：召回 / 类型 / 诱饵")
    proj, gt, decoys = build()
    t0 = time.time()
    a = A.analyze(proj)
    ms = (time.time() - t0) * 1000
    hl = a["highlights"]
    print(f"  {len(proj['episodes'])} 集 / {len(gt)} 个标注 / 候选 {len(hl)} 条 / {ms:.0f}ms")

    covered, type_ok, aligned, ranks = 0, 0, 0, []
    for g in gt:
        best = next(((i, c) for i, c in enumerate(hl) if cover(c, g) >= 0.5), None)
        if not best:
            continue
        i, c = best
        covered += 1
        ranks.append(i + 1)
        if c.get("primary_type") == g["family"]:
            type_ok += 1
        elif g["family"] in ("tension", "performance"):
            print(f"    类型不符：期望 {g['family']}，实际 {c.get('primary_type')}"
                  f" | {g['text'][:26]}")
        if -1.7 <= float(c["g0"]) - g["g0"] <= 1.2:
            aligned += 1

    recall = covered / max(1, len(gt))
    type_acc = type_ok / max(1, covered)
    aligned_r = aligned / max(1, covered)
    ck("召回 100%", recall >= 0.999, f"{covered}/{len(gt)}")
    ck("类型准确 ≥90%", type_acc >= 0.90, f"{type_ok}/{covered}")
    ck("起点对齐 ≥85%", aligned_r >= 0.85, f"{aligned}/{covered}")

    specific = {"tension", "performance", "suspense", "reveal", "energy", "action"}
    bad_type, bad_conf = [], []
    for c in hl:
        for d in decoys:
            if cover(c, d) >= 0.5:
                if c.get("primary_type") in specific and not c.get("generic"):
                    bad_type.append((d["text"][:16], c.get("primary_type")))
                if c.get("confidence", 0) >= 0.5:
                    bad_conf.append((d["text"][:16], c.get("confidence")))
                break
    ck("诱饵不被判成具体钩子类型", not bad_type, bad_type)
    ck("诱饵置信度 <0.5", not bad_conf, bad_conf)

    ck("张力类确实存在（不是被挤没）",
       sum(1 for c in hl if c.get("primary_type") == "tension") >= 3,
       sum(1 for c in hl if c.get("primary_type") == "tension"))
    ck("戏点类确实存在",
       sum(1 for c in hl if c.get("primary_type") == "performance") >= 2,
       sum(1 for c in hl if c.get("primary_type") == "performance"))
    ck("耗时 < 400ms", ms < 400, f"{ms:.0f}ms")

    metrics = {"recall": round(recall, 3), "type_acc": round(type_acc, 3),
               "aligned": round(aligned_r, 3), "candidates": len(hl),
               "gt": len(gt), "median_rank": sorted(ranks)[len(ranks) // 2] if ranks else None,
               "ms": round(ms)}
    return metrics, {"proj": proj, "a": a}


def test_contract(ctx: dict) -> None:
    print("\n[3] 输出契约：字段 / 优先级 / 可解释")
    hl = ctx["a"]["highlights"]
    need_sig = {"dialog", "reveal", "suspense", "intimacy", "motion", "audio",
                "intensity", "stillness", "position", "emotion", "turn",
                "confront", "suspctx"}
    need_type = set(A.TYPE_ORDER)
    ck("每条候选都有 13 个信号维度",
       all(need_sig <= set(c.get("signals") or {}) for c in hl),
       sorted(next((set(c.get("signals") or {}) for c in hl), set())))
    ck("每条候选都有 8 类强度",
       all(set(c.get("type_scores") or {}) == need_type for c in hl), "")
    ck("优先级从 1 连续递增",
       [c.get("priority") for c in hl] == list(range(1, len(hl) + 1)),
       [c.get("priority") for c in hl[:5]])
    ck("置信度都在 0~1", all(0.0 <= c.get("confidence", -1) <= 1.0 for c in hl), "")
    ck("每条候选都有判定证据", all(c.get("evidence") for c in hl), "")
    gen = [bool(c.get("generic")) for c in hl]
    first = gen.index(True) if True in gen else len(gen)
    ck("过场候选统一排在真钩子之后", all(gen[first:]), gen[:20])
    ck("排序理由写清了依据",
       all(("·" in (c.get("rank_reason") or "")) and "第" in (c.get("rank_reason") or "")
           for c in hl), "")
    ck("旧 kind 仍落在五类里",
       all(c.get("kind") in {"动作冲突", "爆发点", "台词冲突", "身份反转",
                             "悬念留扣", "剧情节点"} for c in hl), "")
    ck("hook_meta 带识别口径版本",
       ctx["a"].get("hook_meta", {}).get("scorer") == A.HOOK_SCORER,
       ctx["a"].get("hook_meta"))

    # 张力/戏点的证据必须能说清"为什么"，不能只有类型标签
    for c in hl:
        if c.get("primary_type") in ("tension", "performance"):
            kinds = {e.get("kind") for e in c.get("evidence") or []}
            ck(f"第{c['ep']}集 {c['primary_type']} 有情绪/结构证据",
               bool(kinds & {"emotion", "turn", "structure"}), sorted(kinds))
            break


def test_stability(ctx: dict) -> None:
    print("\n[4] 稳定与可复现")
    proj = ctx["proj"]
    a1 = A.analyze(proj)
    a2 = A.analyze(proj)
    key = [(c["ep"], c["g0"], c["primary_type"], c["confidence"])
           for c in a1["highlights"]]
    ck("同一输入两次结果完全一致",
       key == [(c["ep"], c["g0"], c["primary_type"], c["confidence"])
               for c in a2["highlights"]], "")

    b = A.analyze(proj, seed=12345)
    k1 = {(c["ep"], round(c["g0"], 1)) for c in a1["highlights"]}
    k2 = {(c["ep"], round(c["g0"], 1)) for c in b["highlights"]}
    overlap = len(k1 & k2) / max(1, len(k1))
    ck("换种子后仍有 ≥60% 重合（抖动不改变基本判断）", overlap >= 0.60, round(overlap, 2))


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    try:
        test_rules()
        metrics, ctx = test_accuracy()
        test_contract(ctx)
        test_stability(ctx)
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck("测试执行未抛异常", False, str(e))
        metrics = {}
    bad = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "metrics": metrics,
           "total": len(CHECKS), "failed": len(bad), "checks": CHECKS}
    (RESULTS / "hook_tension.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    if bad:
        for c in bad:
            print("  -", c["name"], c["detail"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
