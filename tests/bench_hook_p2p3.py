"""P2 / P3 升级的量化验证（离线、零凭据、隔离数据）。

在四类语料上对比基线 → P1 → P2-1 → P2-1+2 → P2+P3-1：
  1. synthetic：26 集标注语料（三层饱和，验证不退化）
  2. blind    ：6 条规则盲区（选择层缺口，验证 P2 收益）
  3. short    ：6 条 2.2s 短拍强钩子（生成层硬损失，验证 P3-1 突破边界）
  4. real     ：真实 80 集项目 + 50 条人工审核标注（验证真实排序收益）

judge 为「按标注完美打分」的注入回调，代表语义模型能力的理论上界；
本脚本衡量的是架构升级能释放多少空间，不是某个真实云端模型的实测成绩。

用法：runtime\\python.exe tests\\bench_hook_p2p3.py
输出：tests/results/hook_p2p3.json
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
from engine import hooksem as H  # noqa: E402
from test_hook_tension import DECOYS, FILLER, TARGETS, _episode, build, cover  # noqa: E402

RESULTS = ROOT / "tests" / "results"
TMP = Path(tempfile.mkdtemp(prefix="dc_hook_p2p3_"))
REAL_PROJ = ROOT / "projects" / "_deleted" / (
    "Back to Pre-Apocalypse Rewriting Fate with My Five Brothers_20261223-132735.json")
LABELS = ROOT / "tests" / "eval" / "labels.ai-draft.json"

BLIND = [
    "你可真厉害啊，我真是谢谢你了。",
    "王总，茶我给您续上了，您慢慢喝。",
    "没事，我早就习惯了。",
    "门开了，站在那儿的人……竟然是。",
    "你走吧，我一点都不在乎。",
    "How thoughtful of you to remember.",
]
# 2.2s 短拍 + 无 LEX_CONFLICT / 无感叹反问 / 无画面声音冲击 → 规则层 short_strong=False，
# 根本不会为这段生成候选（生成层硬损失）
SHORT = [
    "原来那天站在门口的人一直是你。",
    "我早就知道这封信不是他写的。",
    "她把钥匙放回抽屉，什么也没说。",
    "这件事到此为止，别再问了。",
    "你看我的眼神，和从前不一样了。",
    "He knew the whole time, and said nothing.",
]
SHORT_DECOYS = [
    "今天天气不错，我们改天再聊。",
    "咖啡我放在桌上了，你记得喝。",
    "我先去忙了，回头再联系。",
]

CONFIGS = {
    "base": None,
    "p1": {"enabled": True, "selection": {"enabled": False}},
    "p2_1": {"enabled": True},
    "p2_all": {"enabled": True, "type_upgrade": True},
    "p3_all": {"enabled": True, "type_upgrade": True,
               "proposal": {"enabled": True}},
}


def isolate() -> None:
    H.CACHE_DIR = TMP
    H.CACHE_FILE = TMP / "scores.json"
    FB.SAMPLES_FILE = TMP / "samples.json"


def hits(pool: list[dict], marks: list[dict]) -> list[dict]:
    return [m for m in marks if any(cover(c, m) >= 0.5 for c in pool)]


def make_judge(strong: list[str], weak: list[str]):
    def judge(lines: list[str]) -> list[dict]:
        out = []
        for x in lines:
            t = str(x or "")
            if any(s in t for s in strong):
                out.append({"score": 0.95, "tags": ["反讽", "情绪暗流"], "note": "语义强钩子"})
            elif any(s in t for s in weak):
                out.append({"score": 0.05, "tags": [], "note": "过场"})
            else:
                out.append({"score": 0.15, "tags": [], "note": ""})
        return out
    return judge


def synth_metrics(hl: list[dict], gt: list[dict], decoys: list[dict]) -> dict:
    found = hits(hl, gt)
    ranks = [min(int(c.get("priority") or 9999) for c in hl if cover(c, g) >= 0.5)
             for g in found]
    fp = sum(1 for d in decoys for c in hl if cover(c, d) >= 0.5)
    return {"pool": len(hl), "recall": len(found), "recall_total": len(gt),
            "decoy_fp": fp,
            "mean_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
            "top10": sum(1 for r in ranks if r <= 10),
            "top20": sum(1 for r in ranks if r <= 20),
            "missed": [g["text"] for g in gt if g["text"] not in {x["text"] for x in found}]}


def small_corpus(texts: list[str], decoy_texts: list[str], *, short: bool = False):
    """每句独成一集，FILLER 铺底；short=True 时目标集只有 1 个 2.2s 短拍，
    使规则层窗口 dur<2.6 且 short_strong=False → 真正生成不出候选。"""
    eps, acts, marks, decoy_marks = [], [], [], []
    ep = 1
    for texts_group, is_target in ((texts, True), (decoy_texts, False)):
        for text in texts_group:
            offset = (ep - 1) * 60.0
            cues, a = [], []
            cursor = 0.5
            n_beats = 1 if short else 6
            for k in range(n_beats):
                target_k = 0 if short else 3
                t = text if k == target_k else FILLER[(ep + k) % len(FILLER)]
                dur = 2.2 if (short and k == 0) else (6.0 if (not short and k == 3) else 4.5)
                cues.append({"start": round(cursor, 2), "end": round(cursor + dur, 2), "text": t})
                a.append({"ep": ep, "g0": round(offset + cursor, 2),
                          "g1": round(offset + cursor + dur, 2),
                          "v": 0.02, "a": 0.30, "score": 0.6})
                cursor += dur + 0.7
            eps.append({"idx": ep, "name": f"{ep:02d}.mp4", "path": "", "dur": 60.0,
                        "offset": offset, "cues": cues})
            acts += a
            cue = cues[0 if short else 3]
            m = {"ep": ep, "g0": round(offset + cue["start"], 2),
                 "g1": round(offset + cue["end"], 2), "text": text}
            (marks if is_target else decoy_marks).append(m)
            ep += 1
    proj = {"name": "__p2p3__", "episodes": eps, "total": len(eps) * 60.0,
            "acts": acts, "sub_episodes": len(eps)}
    return proj, marks, decoy_marks


def real_metrics(hl: list[dict], labels: list[dict]) -> dict:
    keys = [A.hook_key(c) for c in hl]
    kset = set(keys)
    good = {x["key"] for x in labels if x["human_verdict"] == "good"}
    bad = {x["key"] for x in labels if x["human_verdict"] == "bad"}
    pos = [i + 1 for i, k in enumerate(keys) if k in good]
    out = {"pool": len(hl),
           "pool_good": len(good & kset), "pool_bad": len(bad & kset),
           "good_total": len(good), "bad_total": len(bad)}
    for k in (10, 20, 50):
        lab = [x for x in keys[:k] if x in good | bad]
        g = sum(1 for x in lab if x in good)
        out[f"top{k}_labeled_precision"] = round(g / len(lab), 4) if lab else None
        out[f"top{k}_labeled_cover"] = len(lab)
        out[f"top{k}_good"] = g
        out[f"top{k}_bad"] = len(lab) - g
    out["good_mean_rank"] = round(sum(pos) / len(pos), 2) if pos else None
    out["good_mrr"] = round(sum(1.0 / r for r in pos) / len(good), 4) if good else None
    return out


def main() -> int:
    t0 = time.perf_counter()
    isolate()
    report = {"version": "p2p3-v1", "judge": "oracle-upper-bound",
              "configs": {}, "corpus": {}}

    corpus_sets = {}
    p, gt, dec = build()
    corpus_sets["synthetic"] = (p, gt, dec, [t for _, t in TARGETS], list(DECOYS) + list(FILLER))
    corpus_sets["blind"] = (*small_corpus(BLIND, ["你吃了吗？要不要一起吃点东西。"]),
                            BLIND, ["你吃了吗？要不要一起吃点东西。"])
    corpus_sets["short"] = (*small_corpus(SHORT, SHORT_DECOYS, short=True),
                            SHORT, SHORT_DECOYS)
    real = json.loads(REAL_PROJ.read_text(encoding="utf-8"))
    labels = json.loads(LABELS.read_text(encoding="utf-8"))["labels"]
    good_texts = [str(x.get("text") or "")[:24] for x in labels if x["human_verdict"] == "good"]
    bad_texts = [str(x.get("text") or "")[:24] for x in labels if x["human_verdict"] == "bad"]
    corpus_sets["real"] = (real, labels, [],
                           [t for t in good_texts if t], [t for t in bad_texts if t])

    for name, (proj, gt, dec, strong, weak) in corpus_sets.items():
        report["corpus"][name] = {"targets": len(gt), "decoys": len(dec),
                                  "episodes": len(proj.get("episodes") or [])}
        rows = {}
        for cname, cfg in CONFIGS.items():
            H.clear_cache()
            H.set_judge(make_judge(strong, weak))
            q = copy.deepcopy(proj)
            q.pop("hook_current_items", None)   # 强制全新识别，不用存档批次
            if cfg is not None:
                q["hook_semantic"] = copy.deepcopy(cfg)
            a = A.analyze(q)
            if name == "real":
                m = real_metrics(a["highlights"], gt)
            else:
                m = synth_metrics(a["highlights"], gt, dec)
            m["semantic"] = a["hook_meta"].get("semantic") or {}
            rows[cname] = m
            print(f"[{name:9s}] {cname:7s} pool={m['pool']:3d} "
                  f"recall={m.get('recall', m.get('pool_good'))} "
                  f"fp={m.get('decoy_fp', m.get('pool_bad'))} "
                  + (f"top10_prec={m.get('top10_labeled_precision')} "
                     f"mean_rank={m.get('good_mean_rank')}"
                     if name == "real" else
                     f"mean_rank={m.get('mean_rank')} top10={m.get('top10')}"))
        report["configs"][name] = rows

    H.set_judge(None)
    shutil.rmtree(TMP, ignore_errors=True)
    report["elapsed_s"] = round(time.perf_counter() - t0, 2)
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "hook_p2p3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n报告：tests/results/hook_p2p3.json，耗时", report["elapsed_s"], "s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
