"""AI 语义层对「钩子识别能力 / 数量」的增益上限实测（离线、零凭据）。

问题：加 AI 识别钩子，能不能提升识别能力和数量？
方法：在带标注的 26 集语料上做 A/B，用「按标注完美打分」的 judge 作为
      语义层能力的**理论上界**（真实模型只会低于此），对比：
        A 规则层基线（默认，语义层关闭）
        B 规则层 + 完美语义层（hook_semantic.enabled + 注入 judge）
        C 规则层 + 三段式（高召回/复核，纯规则）
        D B + C 同时开启
      另单独改变 hook_limit，验证「数量」到底由什么决定。

指标：池大小、标注召回、诱饵误判、标注高光平均/中位排名、前 10/20 命中数、
      hook_meta.semantic 统计。缓存隔离到临时目录，不污染真实存档。

用法：runtime\\python.exe tests\\bench_hooksem_gain.py
输出：tests/results/hooksem_gain.json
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
from engine import hooksem as H  # noqa: E402
from test_hook_tension import DECOYS, FILLER, TARGETS, _episode, build, cover  # noqa: E402

RESULTS = ROOT / "tests" / "results"
TMP = Path(tempfile.mkdtemp(prefix="dc_sem_gain_"))
STRONG = [t for _, t in TARGETS]
WEAK = list(DECOYS) + list(FILLER)

# 规则层信号弱、但语义上是强钩子的写法（hooksem 设计说明里列的盲区）
BLIND = [
    "你可真厉害啊，我真是谢谢你了。",           # 反讽
    "王总，茶我给您续上了，您慢慢喝。",           # 隐含权力压制
    "没事，我早就习惯了。",                       # 情绪暗流
    "门开了，站在那儿的人……竟然是。",             # 戛然而止的悬念
    "你走吧，我一点都不在乎。",                   # 口是心非
    "How thoughtful of you to remember.",      # 英文反讽
]


def perfect_judge(lines: list[str]) -> list[dict]:
    """理论上限：台词窗口里含标注强钩子 → 0.95，否则 0.05。"""
    out = []
    for ln in lines:
        s = str(ln or "")
        hit = any(t in s for t in STRONG)
        out.append({"score": 0.95 if hit else 0.05,
                    "tags": ["语义强钩子"] if hit else [], "note": "上限模拟"})
    return out


def metrics(proj: dict, gt: list[dict], decoys: list[dict], label: str) -> dict:
    t0 = time.perf_counter()
    a = A.analyze(copy.deepcopy(proj))
    elapsed = time.perf_counter() - t0
    hl = a["highlights"]
    hit = 0
    ranks = []
    for g in gt:
        found = [c for c in hl if cover(c, g) >= 0.5]
        if found:
            hit += 1
            ranks.append(min(int(c.get("priority") or 9999) for c in found))
    bad = sum(1 for d in decoys for c in hl
              if cover(c, d) >= 0.5 and not c.get("generic"))
    ranks.sort()
    return {
        "label": label,
        "pool": len(hl),
        "recall": hit,
        "recall_total": len(gt),
        "recall_rate": round(hit / len(gt), 4),
        "decoy_false_positive": bad,
        "mean_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
        "median_rank": ranks[len(ranks) // 2] if ranks else None,
        "top10": sum(1 for c in hl if int(c.get("priority") or 9999) <= 10
                     and any(cover(c, g) >= 0.5 for g in gt)),
        "top20": sum(1 for c in hl if int(c.get("priority") or 9999) <= 20
                     and any(cover(c, g) >= 0.5 for g in gt)),
        "semantic": a["hook_meta"].get("semantic"),
        "pipeline": a["hook_meta"].get("pipeline"),
        "elapsed_s": round(elapsed, 3),
    }


def blind_experiment() -> dict:
    """规则盲区语料：AI 层能否把规则层判低分的强钩子抬进池。"""
    eps, acts, marks = [], [], []
    for i, text in enumerate(BLIND, 1):
        e, a, cue = _episode(i, text, None)
        eps.append(e)
        acts += a
        marks.append({"ep": i, "g0": round(e["offset"] + cue["start"], 2),
                      "g1": round(e["offset"] + cue["end"], 2), "text": text})
    p = {"name": "__sem_blind__", "episodes": eps, "total": len(eps) * 60.0,
         "acts": acts, "sub_episodes": len(eps)}

    def stat(a: dict) -> dict:
        hl = a["highlights"]
        in_pool = [m["text"] for m in marks
                   if any(cover(c, m) >= 0.5 for c in hl)]
        sem_scored = sum(1 for c in hl if c.get("_sem"))
        ranks = [min(int(c.get("priority") or 9999) for c in hl
                     if cover(c, m) >= 0.5)
                 for m in marks if any(cover(c, m) >= 0.5 for c in hl)]
        return {"pool": len(hl), "blind_in_pool": len(in_pool),
                "in_pool_texts": in_pool,
                "mean_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
                "carries_sem": sem_scored,
                "semantic": a["hook_meta"].get("semantic")}

    def blind_judge(lines):
        return [{"score": 0.95 if any(t in str(x) for t in BLIND) else 0.05,
                 "tags": [], "note": "盲区上限"} for x in lines]

    off = A.analyze(copy.deepcopy(p))
    H.set_judge(blind_judge)
    p_on = copy.deepcopy(p)
    p_on["hook_semantic"] = {"enabled": True}
    on = A.analyze(p_on)
    H.set_judge(None)
    return {"A_rules": stat(off), "B_ai_upper_bound": stat(on),
            "blind_total": len(BLIND)}


def rank_gap(proj: dict) -> dict:
    """语义加成能撬动多少相邻换位：rank_score 相邻差值分布。"""
    a = A.analyze(copy.deepcopy(proj))
    r = [float(c.get("rank_score") or c["score"]) for c in a["highlights"]]
    diffs = [abs(r[i] - r[i + 1]) for i in range(len(r) - 1)]
    out = {"max_boost": round(H.MAX_WEIGHT * 0.95, 3), "adjacent_pairs": len(diffs),
           "rank_range": [round(min(r), 2), round(max(r), 2)]}
    for w in (0.6, 1.14, 2.0, 4.0):
        n = sum(1 for x in diffs if x < w)
        out[f"lt_{w}"] = {"n": n, "pct": round(n / len(diffs), 3)}
    return out


def show(m: dict):
    print(f"  {m['label']:<28} 池={m['pool']:>3}  召回={m['recall']}/{m['recall_total']}"
          f"  诱饵误判={m['decoy_false_positive']}  平均排名={m['mean_rank']}"
          f"  前10/前20={m['top10']}/{m['top20']}")


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    proj, gt, decoys = build()
    orig = (H.CACHE_DIR, H.CACHE_FILE)
    H.CACHE_DIR = TMP / "cache"
    H.CACHE_FILE = H.CACHE_DIR / "scores.json"
    rows = []
    try:
        print("\n[AI 语义层增益上限 · 26 集标注语料]")
        # A 基线
        rows.append(metrics(proj, gt, decoys, "A 规则层基线"))

        # B 完美语义层
        H.set_judge(perfect_judge)
        p_b = copy.deepcopy(proj)
        p_b["hook_semantic"] = {"enabled": True}
        rows.append(metrics(p_b, gt, decoys, "B +完美语义层(上限)"))

        # C 三段式（纯规则）
        H.set_judge(None)
        p_c = copy.deepcopy(proj)
        p_c["hook_pipeline"] = {"enabled": True}
        rows.append(metrics(p_c, gt, decoys, "C +三段式(纯规则)"))

        # D 两者同开
        H.set_judge(perfect_judge)
        p_d = copy.deepcopy(proj)
        p_d["hook_semantic"] = {"enabled": True}
        p_d["hook_pipeline"] = {"enabled": True}
        rows.append(metrics(p_d, gt, decoys, "D 语义层+三段式"))
        H.set_judge(None)

        # 数量由什么决定：hook_limit 与三段式召回
        limit_rows = []
        for lim in (10, 20, 40, 100):
            a = A.analyze(copy.deepcopy(proj), hook_limit=lim)
            limit_rows.append({"hook_limit": lim, "pool": len(a["highlights"])})
        blind = blind_experiment()
        gaps = rank_gap(proj)
    finally:
        H.set_judge(None)
        H.CACHE_DIR, H.CACHE_FILE = orig
        shutil.rmtree(TMP, ignore_errors=True)

    print()
    for m in rows:
        show(m)
    print("\n[数量约束验证] hook_limit → 池大小")
    for r in limit_rows:
        print(f"  hook_limit={r['hook_limit']:<4} 池={r['pool']}")

    a, b = rows[0], rows[1]
    gain = {
        "pool_delta": b["pool"] - a["pool"],
        "recall_delta": b["recall"] - a["recall"],
        "decoy_delta": b["decoy_false_positive"] - a["decoy_false_positive"],
        "rank_improvement": (a["mean_rank"] - b["mean_rank"]) if a["mean_rank"] and b["mean_rank"] else 0,
        "top10_delta": b["top10"] - a["top10"],
    }
    print("\n[规则盲区语料] 6 条反讽/暗流/戛然而止台词")
    for k in ("A_rules", "B_ai_upper_bound"):
        s = blind[k]
        print(f"  {k:<20} 池={s['pool']}  盲区入池={s['blind_in_pool']}/{blind['blind_total']}"
              f"  平均排名={s['mean_rank']}  带语义分={s['carries_sem']}"
              f"  semantic={s['semantic']}")
    print("  入池台词：", blind["B_ai_upper_bound"]["in_pool_texts"])
    print("\n[排序可撬动空间] 语义最大加成 =", gaps["max_boost"],
          " rank 范围", gaps["rank_range"])
    for w in ("0.6", "1.14", "2.0", "4.0"):
        g = gaps[f"lt_{w}"]
        print(f"  相邻差 < {w}: {g['n']}/{gaps['adjacent_pairs']} ({g['pct']*100:.0f}%)")

    print("\n[结论数据] B 相对 A 的增益（语义层理论上限）")
    for k, v in gain.items():
        print(f"  {k}: {v}")

    rep = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "corpus": {"episodes": len(proj["episodes"]), "targets": len(gt),
                      "decoys": len(decoys)},
           "rows": rows, "limit_rows": limit_rows, "gain_b_vs_a": gain,
           "blind": blind, "rank_gap": gaps,
           "semantic_stat_b": b["semantic"],
           "note": "B 使用按标注完美打分的注入 judge，代表语义层能力理论上界；"
                   "真实云端模型效果以 bench_hooksem_live.py 评估为准。"}
    (RESULTS / "hooksem_gain.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n报告：tests/results/hooksem_gain.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
