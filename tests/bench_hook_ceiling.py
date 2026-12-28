"""现有架构的「钩子识别天花板」逐层解剖（离线、零凭据、不改生产代码）。

问题：现有架构下还能不能提高识别能力？是不是已经到上限？还有哪些升级方案？

方法：把识别链路拆成三层，在 26 集标注语料与 6 条规则盲区语料上量化
      每层的损失，区分「可补损失」与「硬损失」：
        ① 生成层：`find_highlights` 的窗口 + 词典/视听信号 → 候选宇宙
           （用 `wide_out` 快照，即 L0 门槛后、场景簇去重后的全部候选）
        ② 选择层：pick / 配额 / 前段密度 / 类型轮转 → 最终池
        ③ 增强层：语义复判（前 60 条重排）、三段式宽池召回、反馈收口
      另做参数扫描与「语义加成能否越过入选线」的上界估算。

关键架构事实：`wide_out` 与最终池来自**同一批 cands**，三段式的"宽池"
只是用低门槛重判类型的副本，并不比主池更宽。所有下游层都只能在这批
候选里选/排，没有任何一层能生成新候选。

用法：runtime\\python.exe tests\\bench_hook_ceiling.py
输出：tests/results/hook_ceiling.json
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from engine import analyze as A  # noqa: E402
from engine import hookfeedback as FB  # noqa: E402
from engine import hookrecall as RC  # noqa: E402
from engine import hooksem as H  # noqa: E402
from test_hook_tension import DECOYS, FILLER, TARGETS, _episode, build, cover  # noqa: E402

RESULTS = ROOT / "tests" / "results"
TMP = Path(tempfile.mkdtemp(prefix="dc_hook_ceiling_"))
STRONG = [t for _, t in TARGETS]
BLIND = [
    "你可真厉害啊，我真是谢谢你了。",
    "王总，茶我给您续上了，您慢慢喝。",
    "没事，我早就习惯了。",
    "门开了，站在那儿的人……竟然是。",
    "你走吧，我一点都不在乎。",
    "How thoughtful of you to remember.",
]


def isolate() -> None:
    """把反馈样本库与语义缓存隔离到临时目录，避免污染真实数据。"""
    H.CACHE_DIR = TMP
    H.CACHE_FILE = TMP / "scores.json"
    FB.SAMPLES_FILE = TMP / "samples.json"


def hits(pool: list[dict], marks: list[dict]) -> list[dict]:
    return [m for m in marks if any(cover(c, m) >= 0.5 for c in pool)]


def metrics(hl: list[dict], gt: list[dict], decoys: list[dict], label: str) -> dict:
    found = hits(hl, gt)
    ranks = [min(int(c.get("priority") or 9999) for c in hl if cover(c, g) >= 0.5)
             for g in found]
    bad = sum(1 for d in decoys for c in hl
              if cover(c, d) >= 0.5 and not c.get("generic"))
    return {"label": label, "pool": len(hl), "recall": len(found),
            "recall_total": len(gt), "decoy_fp": bad,
            "mean_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
            "top10": sum(1 for c in hl if int(c.get("priority") or 9999) <= 10
                         and any(cover(c, g) >= 0.5 for g in gt))}


def universe(proj: dict, lim: int = 100) -> tuple[list[dict], list[dict]]:
    """返回 (候选宇宙 wide_out, 最终池 picked)。"""
    beats = A.segment_beats(proj)
    acts = proj.get("acts") or []
    A.attach_acts(beats, acts)
    visual = A.find_visual_highlights(proj, beats, acts)
    wide: list[dict] = []
    picked, pool_total = A.find_highlights(
        beats, top_k=lim, min_keep=lim, seed=proj.get("hook_seed"),
        proj=proj, extra_visual=visual, want_pool=True, wide_out=wide)
    return wide, picked


def layered() -> dict:
    """E1：逐层损失解剖。"""
    p, gt, decoys = build()
    filler = [{"ep": 0, "g0": 0, "g1": 0, "text": t} for t in FILLER]
    wide, picked = universe(p)
    in_u = hits(wide, gt)
    in_p = hits(picked, gt)
    texts_u = {m["text"] for m in in_u}
    texts_p = {m["text"] for m in in_p}
    only_u = [m for m in in_u if m["text"] not in texts_p]
    outside = [m for m in gt if m["text"] not in texts_u]
    # 选择层可补空间：宇宙里有、池里没有的标注高光，其在宇宙中的排序位置
    gap_rows = []
    for m in only_u:
        cs = [c for c in wide if cover(c, m) >= 0.5]
        if not cs:
            continue
        eff = [float(c.get("_eff") or c.get("score") or 0.0) for c in wide]
        best = max(float(c.get("_eff") or c.get("score") or 0.0) for c in cs)
        rank = 1 + sum(1 for x in eff if x > best)
        picked_eff = [float(c.get("_eff") or c.get("score") or 0.0) for c in picked]
        line = min(picked_eff) if picked_eff else 0.0
        gap_rows.append({"text": m["text"][:24], "family": m["family"],
                         "universe_rank": rank, "eff": round(best, 2),
                         "entry_line": round(line, 2),
                         "gap": round(line - best, 2),
                         "sem_boost_1_14_enough": (best + H.MAX_WEIGHT * 0.95) >= line})
    return {
        "universe_size": len(wide), "pool_size": len(picked),
        "gt_total": len(gt), "in_universe": len(in_u), "in_pool": len(in_p),
        "selection_loss": len(only_u), "generation_loss": len(outside),
        "outside_texts": [m["text"][:24] for m in outside],
        "gap_rows": gap_rows,
        "decoy_in_universe": len(hits(wide, decoys)),
        "decoy_in_pool": len(hits(picked, decoys)),
        "wide_equals_main_source": True,
        "note": "wide_out 在 L0 门槛与场景簇去重之后取快照，与主池同源；"
                "hookrecall 仅用 relaxed_thresholds 重判类型，不新增候选",
    }


def sweep() -> list[dict]:
    """E2：零架构改动的参数空间扫描。"""
    p, gt, decoys = build()
    rows = []
    for lim in (20, 40, 60, 100):
        q = copy.deepcopy(p)
        q["hook_limit"] = lim
        rows.append(metrics(A.analyze(q)["highlights"], gt, decoys, f"limit={lim}"))
    for lim in (40, 100):
        q = copy.deepcopy(p)
        q["hook_limit"] = lim
        q["hook_pipeline"] = {"enabled": True}
        rows.append(metrics(A.analyze(q)["highlights"], gt, decoys,
                            f"limit={lim}+pipeline"))
    old = RC.RELAX_FACTOR
    try:
        for f in (0.60, 0.45, 0.30):
            RC.RELAX_FACTOR = f
            q = copy.deepcopy(p)
            q["hook_limit"] = 100
            q["hook_pipeline"] = {"enabled": True}
            a = A.analyze(q)
            r = metrics(a["highlights"], gt, decoys, f"RELAX={f}+pipeline")
            r["recovered"] = (a["hook_meta"].get("pipeline") or {}).get("recall", {}).get("recovered")
            rows.append(r)
    finally:
        RC.RELAX_FACTOR = old
    return rows


def semantic_expansion() -> dict:
    """E3：解除 MAX_BATCH=60 / 放大 MAX_WEIGHT 后的理论上界（完美 judge）。

    每组独立缓存目录，避免组间缓存污染导致 judged=0 的假象。
    w=20 用于模拟「语义分主导排序」这一架构级升级的极限收益。
    """
    p, gt, decoys = build()
    old_batch, old_weight = H.MAX_BATCH, H.MAX_WEIGHT

    def perfect(lines):
        return [{"score": 0.95 if any(t in str(x) for t in STRONG) else 0.05,
                 "tags": [], "note": "上限"} for x in lines]

    out = {}
    try:
        for batch, weight in ((60, 1.2), (100000, 1.2), (100000, 4.0), (100000, 20.0)):
            d = TMP / f"sem_b{batch}_w{weight}"
            d.mkdir(parents=True, exist_ok=True)
            H.CACHE_DIR, H.CACHE_FILE = d, d / "scores.json"
            H.MAX_BATCH, H.MAX_WEIGHT = batch, weight
            H.set_judge(perfect)
            q = copy.deepcopy(p)
            q["hook_semantic"] = {"enabled": True}
            a = A.analyze(q)
            r = metrics(a["highlights"], gt, decoys, f"batch={batch},w={weight}")
            s = a["hook_meta"].get("semantic") or {}
            r["judged"] = s.get("judged")
            r["cached"] = s.get("cached")
            out[f"b{batch}_w{weight}"] = r
    finally:
        H.MAX_BATCH, H.MAX_WEIGHT = old_batch, old_weight
        H.CACHE_DIR, H.CACHE_FILE = TMP, TMP / "scores.json"
        H.set_judge(None)
    return out


def _blind_proj() -> tuple[dict, list[dict]]:
    eps, acts, marks = [], [], []
    for i, text in enumerate(BLIND, 1):
        e, a, cue = _episode(i, text, None)
        eps.append(e)
        acts += a
        marks.append({"ep": i, "g0": round(e["offset"] + cue["start"], 2),
                      "g1": round(e["offset"] + cue["end"], 2), "text": text})
    p = {"name": "__ceiling_blind__", "episodes": eps, "total": len(eps) * 60.0,
         "acts": acts, "sub_episodes": len(eps)}
    return p, marks


def feedback_probe() -> dict:
    """E4：在有选择层损失的语料上，反馈收口能否把漏掉的钩子拉回池。"""
    p, marks = _blind_proj()
    wide, picked = universe(p)
    only_u = [m for m in hits(wide, marks) if m["text"] not in
              {x["text"] for x in hits(picked, marks)}]
    FB.SAMPLES_FILE.parent.mkdir(parents=True, exist_ok=True)
    samples = {}
    for m in only_u:
        cs = [c for c in wide if cover(c, m) >= 0.5]
        if cs:
            samples[A.hook_key(cs[0])] = {"verdict": "good", "note": "probe"}
    FB.SAMPLES_FILE.write_text(json.dumps(samples, ensure_ascii=False), encoding="utf-8")
    a = A.analyze(copy.deepcopy(p))
    after = hits(a["highlights"], marks)
    out = {"probed_good_samples": len(samples),
           "selection_loss_before": len(only_u),
           "recall_before": len(hits(picked, marks)),
           "recall_after_feedback": len(after),
           "feedback_gate_stat": a["hook_meta"].get("feedback_applied")
           or (a["hook_meta"].get("pipeline") or {}).get("feedback_applied"),
           "conclusion": "反馈层只能对已入池候选裁决，不能召回池外候选"}
    FB.SAMPLES_FILE.unlink(missing_ok=True)
    return out


def blind_universe() -> dict:
    """E5：规则盲区语料的生成层 / 选择层损失，并估算语义加成能否补回。"""
    p, marks = _blind_proj()
    wide, picked = universe(p, lim=100)
    in_u = hits(wide, marks)
    in_p = hits(picked, marks)
    texts_p = {x["text"] for x in in_p}
    eff = [float(c.get("_eff") or c.get("score") or 0.0) for c in wide]
    line = min(float(c.get("_eff") or c.get("score") or 0.0) for c in picked)
    gaps = []
    for m in in_u:
        if m["text"] in texts_p:
            continue
        cs = [c for c in wide if cover(c, m) >= 0.5]
        best = max(float(c.get("_eff") or c.get("score") or 0.0) for c in cs)
        gaps.append({"text": m["text"], "universe_rank": 1 + sum(1 for x in eff if x > best),
                     "eff": round(best, 2), "entry_line": round(line, 2),
                     "gap": round(line - best, 2),
                     "sem_boost_1_14_enough": (best + H.MAX_WEIGHT * 0.95) >= line})
    return {"blind_total": len(BLIND), "universe_size": len(wide),
            "pool_size": len(picked), "in_universe": len(in_u),
            "in_pool": len(in_p),
            "generation_loss": len(BLIND) - len(in_u),
            "selection_loss": len(in_u) - len(in_p),
            "gap_rows": gaps,
            "missed": [m["text"] for m in marks if m["text"] not in texts_p]}


def selection_upgrade_bound() -> dict:
    """E6：语义主导排序（w 放大）在「有损失」语料上的极限收益。"""
    p, marks = _blind_proj()
    old_weight, old_batch = H.MAX_WEIGHT, H.MAX_BATCH

    def perfect(lines):
        return [{"score": 0.95 if any(t in str(x) for t in BLIND) else 0.05,
                 "tags": [], "note": "盲区上限"} for x in lines]

    rows = []
    try:
        H.MAX_BATCH = 100000
        for w in (0.0, 1.2, 4.0, 20.0):
            d = TMP / f"sel_w{w}"
            d.mkdir(parents=True, exist_ok=True)
            H.CACHE_DIR, H.CACHE_FILE = d, d / "scores.json"
            H.MAX_WEIGHT = w
            H.set_judge(perfect if w else None)
            q = copy.deepcopy(p)
            if w:
                q["hook_semantic"] = {"enabled": True}
            a = A.analyze(q)
            rows.append({"weight": w, "pool": len(a["highlights"]),
                         "blind_in_pool": len(hits(a["highlights"], marks)),
                         "sem_judged": (a["hook_meta"].get("semantic") or {}).get("judged")})
    finally:
        H.MAX_WEIGHT, H.MAX_BATCH = old_weight, old_batch
        H.CACHE_DIR, H.CACHE_FILE = TMP, TMP / "scores.json"
        H.set_judge(None)
    return {"rows": rows, "max_possible": len(BLIND)}


def main() -> int:
    isolate()
    t0 = time.perf_counter()
    rep = {"version": "hook-ceiling-v1",
           "layered": layered(),
           "sweep": sweep(),
           "semantic_expansion": semantic_expansion(),
           "feedback_probe": feedback_probe(),
           "blind_universe": blind_universe(),
           "selection_upgrade_bound": selection_upgrade_bound(),
           "elapsed_s": 0.0}
    rep["elapsed_s"] = round(time.perf_counter() - t0, 2)
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "hook_ceiling.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    L = rep["layered"]
    print(f"\n[E1 逐层解剖] 宇宙 {L['universe_size']} 条 → 最终池 {L['pool_size']} 条")
    print(f"  标注 {L['gt_total']} 条：宇宙内 {L['in_universe']}，池内 {L['in_pool']}")
    print(f"  选择层可补损失 {L['selection_loss']} 条 | 生成层硬损失 {L['generation_loss']} 条")
    for r in L["gap_rows"]:
        print(f"    - {r['family']:14s} 宇宙排名 {r['universe_rank']:3d} "
              f"eff {r['eff']:6.2f} 入选线 {r['entry_line']:6.2f} "
              f"缺口 {r['gap']:6.2f} 语义加成够用={r['sem_boost_1_14_enough']}")
    print("\n[E2 参数扫描]")
    for r in rep["sweep"]:
        print(f"  {r['label']:26s} 池 {r['pool']:3d} 召回 {r['recall']}/{r['recall_total']} "
              f"诱饵 {r['decoy_fp']} 均排名 {r['mean_rank']} 前10 {r['top10']}")
    print("\n[E3 语义扩容理论上界]")
    for k, r in rep["semantic_expansion"].items():
        print(f"  {k:18s} 池 {r['pool']} 召回 {r['recall']} 均排名 {r['mean_rank']} "
              f"前10 {r['top10']} judged={r['judged']} cached={r['cached']}")
    print("\n[E4 反馈层探针]", rep["feedback_probe"])
    B = rep["blind_universe"]
    print(f"\n[E5 规则盲区] 宇宙 {B['universe_size']} 池 {B['pool_size']} "
          f"宇宙内 {B['in_universe']}/{B['blind_total']} 池内 {B['in_pool']} "
          f"生成损失 {B['generation_loss']} 选择损失 {B['selection_loss']}")
    for g in B["gap_rows"]:
        print(f"    - {g['text']} 宇宙排名 {g['universe_rank']} eff {g['eff']} "
              f"入选线 {g['entry_line']} 缺口 {g['gap']} 语义加成够用={g['sem_boost_1_14_enough']}")
    print("\n[E6 语义主导排序上界]", rep["selection_upgrade_bound"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
