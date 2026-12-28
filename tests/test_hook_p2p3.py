"""P2 / P3 升级自动化验收：选择层、类型升级、独立候选源与真实标注门禁。"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "eval"))

from engine import analyze as A  # noqa: E402
from engine import hookfeedback as FB  # noqa: E402
from engine import hooksem as H  # noqa: E402
from test_hook_tension import FILLER, build, cover  # noqa: E402
import hook_gate as G  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="dc_test_p2p3_"))
CHECKS: list[dict] = []
OLD = (H.CACHE_DIR, H.CACHE_FILE, FB.SAMPLES_FILE)


def ck(name: str, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def isolate() -> None:
    H.CACHE_DIR, H.CACHE_FILE = TMP, TMP / "scores.json"
    FB.SAMPLES_FILE = TMP / "samples.json"


def short_corpus(texts: list[str], decoy_texts: list[str]):
    """目标集只有 1 个 2.2s 短拍，规则层 short_strong=False → 生成层硬损失。"""
    eps, acts, marks, decoys = [], [], [], []
    ep = 1
    for group, target in ((texts, True), (decoy_texts, False)):
        for text in group:
            offset = (ep - 1) * 60.0
            cues = [{"start": 0.5, "end": 2.7, "text": text}]
            acts.append({"ep": ep, "g0": offset + 0.5, "g1": offset + 2.7,
                         "v": 0.02, "a": 0.30, "score": 0.6})
            eps.append({"idx": ep, "name": f"{ep:02d}.mp4", "path": "", "dur": 60.0,
                        "offset": offset, "cues": cues})
            m = {"ep": ep, "g0": offset + 0.5, "g1": offset + 2.7, "text": text}
            (marks if target else decoys).append(m)
            ep += 1
    return ({"name": "__short__", "episodes": eps, "total": len(eps) * 60.0,
             "acts": acts, "sub_episodes": len(eps)}, marks, decoys)


def blind_corpus(texts: list[str]):
    """6 句规则盲区，放在 6.0s 的第 4 拍，宇宙内但选择层有缺口。"""
    eps, acts, marks = [], [], []
    for ep, text in enumerate(texts, 1):
        offset = (ep - 1) * 60.0
        cues, a = [], []
        cursor = 0.5
        for k in range(6):
            t = text if k == 3 else FILLER[(ep + k) % len(FILLER)]
            dur = 6.0 if k == 3 else 4.5
            cues.append({"start": round(cursor, 2), "end": round(cursor + dur, 2), "text": t})
            a.append({"ep": ep, "g0": round(offset + cursor, 2),
                      "g1": round(offset + cursor + dur, 2),
                      "v": 0.02, "a": 0.30, "score": 0.6})
            cursor += dur + 0.7
        eps.append({"idx": ep, "name": f"{ep:02d}.mp4", "path": "", "dur": 60.0,
                    "offset": offset, "cues": cues})
        acts += a
        c = cues[3]
        marks.append({"ep": ep, "g0": round(offset + c["start"], 2),
                      "g1": round(offset + c["end"], 2), "text": text})
    return ({"name": "__blind__", "episodes": eps, "total": len(eps) * 60.0,
             "acts": acts, "sub_episodes": len(eps)}, marks)


def recall_of(hl: list[dict], marks: list[dict]) -> int:
    return sum(1 for m in marks if any(cover(c, m) >= 0.5 for c in hl))


def main() -> int:
    isolate()
    try:
        print("\n[1] P2-1 语义分进入选择层（盲区缺口）")
        blind_p, blind_marks = blind_corpus([
            "你可真厉害啊，我真是谢谢你了。",
            "王总，茶我给您续上了，您慢慢喝。",
            "没事，我早就习惯了。",
            "门开了，站在那儿的人……竟然是。",
            "你走吧，我一点都不在乎。",
            "How thoughtful of you to remember.",
        ])
        strong = [m["text"] for m in blind_marks]
        def judge(lines):
            return [{"score": 0.95 if any(t in str(x) for t in strong) else 0.05,
                     "tags": ["反讽", "情绪暗流"], "note": "语义强钩子"} for x in lines]
        H.set_judge(judge)
        base = A.analyze(copy.deepcopy(blind_p))["highlights"]
        p2_1 = A.analyze({**copy.deepcopy(blind_p),
                          "hook_semantic": {"enabled": True}})["highlights"]
        p2_off = A.analyze({**copy.deepcopy(blind_p),
                            "hook_semantic": {"enabled": True,
                                              "selection": {"enabled": False}}})["highlights"]
        ck("P2-1 提升盲区召回", recall_of(p2_1, blind_marks) > recall_of(base, blind_marks),
           {"base": recall_of(base, blind_marks), "p2_1": recall_of(p2_1, blind_marks)})
        ck("selection.enabled=false 可退回 P1 口径",
           recall_of(base, blind_marks) <= recall_of(p2_off, blind_marks)
           <= recall_of(p2_1, blind_marks),
           (recall_of(base, blind_marks), recall_of(p2_off, blind_marks),
            recall_of(p2_1, blind_marks)))
        ck("语义保送不会撑大池子", len(p2_1) <= len(base) + 2, (len(base), len(p2_1)))

        print("\n[2] P2-2 classify_candidate 语义类型升级 + v4/v5 双口径")
        p, gt, dec = build()
        beats0 = A.segment_beats(blind_p)
        A.attach_acts(beats0, blind_p.get("acts") or [])
        wide = []
        A.find_highlights(beats0, top_k=100, min_keep=100, wide_out=wide)
        gen = next((c for c in wide if c.get("generic") and c.get("text", "").strip()), None)
        ck("存在可升级的 generic 候选", gen is not None)
        if gen:
            a = copy.deepcopy(gen)
            a["_sem"] = {"score": 0.95, "tags": ["反讽"], "note": "语义强钩子"}
            A.classify_candidate(a, conflict_words=A.LEX_CONFLICT,
                                 reveal_words=A.LEX_REVEAL, ep_count=6,
                                 sem_type_upgrade=False)
            ck("默认不升级 generic", a["generic"] is True)
            b = copy.deepcopy(gen)
            b["_sem"] = {"score": 0.95, "tags": ["反讽"], "note": "语义强钩子"}
            A.classify_candidate(b, conflict_words=A.LEX_CONFLICT,
                                 reveal_words=A.LEX_REVEAL, ep_count=6,
                                 sem_type_upgrade=True)
            ck("开启后升级为具体类型", b["generic"] is False
               and b["primary_type"] == "performance", (b["primary_type"], b["generic"]))
            ck("升级后解除 0.72 衰减", b["rank_score"] > a["rank_score"],
               (a["rank_score"], b["rank_score"]))
            c = copy.deepcopy(gen)
            c["_sem"] = {"score": 0.40, "tags": ["反讽"], "note": ""}
            A.classify_candidate(c, conflict_words=A.LEX_CONFLICT,
                                 reveal_words=A.LEX_REVEAL, ep_count=6,
                                 sem_type_upgrade=True)
            ck("语义分未达线不升级", c["generic"] is True)
        v4 = A.analyze({**copy.deepcopy(blind_p), "hook_scorer": A.HOOK_SCORER_V4,
                        "hook_semantic": {"enabled": True, "type_upgrade": True}})["highlights"]
        v5 = A.analyze({**copy.deepcopy(blind_p),
                        "hook_semantic": {"enabled": True, "type_upgrade": True}})["highlights"]
        ck("v4 回退口径不被语义升级污染",
           all(not any("升级为" in str(e.get("note") or "") for e in c.get("evidence") or [])
               for c in v4))
        ck("v5 开启语义升级可运行", len(v5) > 0)

        print("\n[3] P3-1 语义独立候选源突破生成层硬边界")
        short_p, short_marks, short_dec = short_corpus([
            "原来那天站在门口的人一直是你。",
            "我早就知道这封信不是他写的。",
            "她把钥匙放回抽屉，什么也没说。",
            "这件事到此为止，别再问了。",
            "你看我的眼神，和从前不一样了。",
            "He knew the whole time, and said nothing.",
        ], ["今天天气不错，我们改天再聊。", "咖啡我放在桌上了，你记得喝。"])
        def oracle(lines):
            return [{"score": 0.95 if any(t in str(x) for t in
                     [m["text"] for m in short_marks]) else 0.05,
                     "tags": ["悬念", "情绪暗流"], "note": "语义强钩子"} for x in lines]
        H.set_judge(oracle)
        sb = A.analyze(copy.deepcopy(short_p))["highlights"]
        sp1 = A.analyze({**copy.deepcopy(short_p),
                         "hook_semantic": {"enabled": True}})["highlights"]
        sp3 = A.analyze({**copy.deepcopy(short_p),
                         "hook_semantic": {"enabled": True, "type_upgrade": True,
                                           "proposal": {"enabled": True}}})["highlights"]
        ck("生成层硬损失确实存在", recall_of(sb, short_marks) == 0, recall_of(sb, short_marks))
        ck("P1 无法突破生成层", recall_of(sp1, short_marks) == 0, recall_of(sp1, short_marks))
        ck("P3-1 捞回全部短拍强钩子", recall_of(sp3, short_marks) == len(short_marks),
           recall_of(sp3, short_marks))
        ck("P3-1 不引入诱饵", recall_of(sp3, short_dec) == 0, recall_of(sp3, short_dec))
        ck("P3-1 统计回填 proposal",
           A.analyze({**copy.deepcopy(short_p),
                      "hook_semantic": {"enabled": True,
                                        "proposal": {"enabled": True}}})
           ["hook_meta"]["semantic"].get("proposal", {}).get("proposed", 0) > 0)

        print("\n[4] 默认关闭与 v4/v5 兼容")
        H.set_judge(None)
        d1 = A.analyze(copy.deepcopy(p))
        d2 = A.analyze({**copy.deepcopy(p), "hook_semantic": {"enabled": False}})
        ck("默认关闭时结果逐项一致",
           [A.hook_key(c) for c in d1["highlights"]] ==
           [A.hook_key(c) for c in d2["highlights"]])

        print("\n[5] P3-2 真实标注门禁")
        rep = G.run_gate(cfg=G.PRESETS["p3_all"], judge_kind="oracle")
        b, a = rep["baseline"], rep["after"]
        ck("门禁基于人工审核标注", rep["human_reviewed"] is True
           and rep["label_source"] == "human_annotation")
        # 词库伪命中与声画权重修复后，基线本身已达门禁线；不再要求「基线必须差」
        ck("基线 Top10 精度达可交付水平", b["top10_labeled_precision"] >= 0.35,
           b["top10_labeled_precision"])
        ck("P2/P3 升级后 Top10 精度不回退",
           a["top10_labeled_precision"] >= b["top10_labeled_precision"],
           (b["top10_labeled_precision"], a["top10_labeled_precision"]))
        ck("P2/P3 升级后 good 平均排名前移",
           a["good_mean_rank"] < b["good_mean_rank"],
           (b["good_mean_rank"], a["good_mean_rank"]))
        ck("门禁报告标注 oracle 口径", rep["after"]["judge"] == "oracle"
           and any("理论上界" in x for x in rep["caveats"]))
        ck("升级门禁通过", rep["gate_pass"] is True)

        out = ROOT / "tests" / "results" / "hook_p2p3_test.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(CHECKS, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        H.CACHE_DIR, H.CACHE_FILE, FB.SAMPLES_FILE = OLD
        H.set_judge(None)
        shutil.rmtree(TMP, ignore_errors=True)
    bad = [c for c in CHECKS if not c["ok"]]
    print(f"\n结果：{len(CHECKS) - len(bad)}/{len(CHECKS)} 通过，失败 {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
