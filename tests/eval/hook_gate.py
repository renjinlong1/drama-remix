"""真实剧集标注门禁：以人工审核标注替代合成语料做钩子识别 A/B。

做什么
------
读取 80 集真实项目与 50 条人工审核标注（tests/eval/labels.ai-draft.json，
human_reviewed=true），在深拷贝上跑基线 / 指定配置两组 analyze，输出：
  · 标注集合上的池内召回、Top-K 标注精度、PRF、good 平均排名 / MRR；
  · 两组差值（delta），用于判断 P2 / P3 升级在真实数据上是否真的有收益；
  · 明确的 judge 口径标记（none=真实默认 / oracle=理论上界 / mock=本地代理）。

红线
----
  · 只 json.load 项目与标注，analyze 在 copy.deepcopy 上跑，绝不调用 project.save()；
  · hooksem 缓存与反馈库隔离到临时目录，不触碰 data/ 与 projects/；
  · 只写 tests/results/eval/hook_gate_latest.json 与时间戳版，报告不含密钥。

用法（在工作台根目录）
----------------------
    runtime\\python.exe tests\\eval\\hook_gate.py
    runtime\\python.exe tests\\eval\\hook_gate.py --config '{"hook_semantic":{"enabled":true,"type_upgrade":true,"proposal":{"enabled":true}}}' --judge oracle
    runtime\\python.exe tests\\eval\\hook_gate.py --no-gate       # 只出报告不判达标
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

from engine import analyze as A  # noqa: E402
from engine import hookfeedback as FB  # noqa: E402
from engine import hooksem as H  # noqa: E402
import metrics as M  # noqa: E402

EVAL_RESULTS = ROOT / "tests" / "results" / "eval"
DEFAULT_LABELS = HERE / "labels.ai-draft.json"
DEFAULT_PROJECT_NAME = "Back to Pre-Apocalypse Rewriting Fate with My Five Brothers"

PRESETS = {
    "p1": {"enabled": True, "selection": {"enabled": False}},
    "p2_1": {"enabled": True},
    "p2_all": {"enabled": True, "type_upgrade": True},
    "p3_all": {"enabled": True, "type_upgrade": True,
               "proposal": {"enabled": True}},
}


def find_project(explicit: str = "") -> Path:
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            p = ROOT / p
        if not p.is_file():
            raise SystemExit(f"项目文件不存在：{p}")
        return p
    for base in (ROOT / "projects", ROOT / "projects" / "_deleted"):
        if not base.exists():
            continue
        hits = sorted((p for p in base.glob(f"*{DEFAULT_PROJECT_NAME}*.json")
                       if not p.name.endswith(".act.json")),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        if hits:
            return hits[0]
    raise SystemExit("找不到真实标注对应的项目 JSON，请用 --project 指定")


def load_labels(path: Path, accept_draft: bool = False) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    if not d.get("human_reviewed") and not accept_draft:
        raise SystemExit("标注尚未人工审核（human_reviewed != true）；"
                         "审核后改为 true，或显式传 --accept-ai-draft 仅看机制预览")
    labels = d.get("labels") or []
    good = [x for x in labels if x.get("human_verdict") == "good"]
    bad = [x for x in labels if x.get("human_verdict") == "bad"]
    if not good or not bad:
        raise SystemExit("标注集中 good / bad 不能为空")
    return {"doc": d, "labels": labels, "good": good, "bad": bad,
            "label_source": ("human_annotation" if d.get("human_reviewed")
                             else "ai_draft_unreviewed")}


def make_judge(kind: str, good: list[dict], bad: list[dict]):
    """oracle 按标注文本完美打分（能力理论上界）；mock 用朴素关键词代理。"""
    if kind == "none":
        return None
    pos = [str(x.get("text") or "")[:24] for x in good if x.get("text")]
    neg = [str(x.get("text") or "")[:24] for x in bad if x.get("text")]
    strong = ("求你", "恨你", "跪下", "放过我", "滚出去", "答应过",
              "你算什么东西", "最后一次机会", "真相", "pROMISED", "beg you",
              "hate you", "dare you", " owe me", "blood is on your hands")
    if kind == "oracle":
        def judge(lines: list[str]) -> list[dict]:
            out = []
            for x in lines:
                t = str(x or "")
                if any(s in t for s in pos):
                    out.append({"score": 0.95, "tags": ["语义强钩子"], "note": "标注正例"})
                elif any(s in t for s in neg):
                    out.append({"score": 0.05, "tags": [], "note": "标注负例"})
                else:
                    out.append({"score": 0.10, "tags": [], "note": ""})
            return out
        return judge
    if kind == "mock":
        def judge(lines: list[str]) -> list[dict]:
            return [{"score": 0.85 if any(s.lower() in str(x or "").lower() for s in strong)
                     else 0.12, "tags": [], "note": "keyword-proxy"} for x in lines]
        return judge
    raise SystemExit(f"未知 judge 类型：{kind}（可选 none / oracle / mock）")


def evaluate(proj: dict, lab: dict, *, cfg: dict | None = None,
             judge_kind: str = "none") -> dict:
    work = copy.deepcopy(proj)
    work.pop("hook_current_items", None)       # 强制全新识别，杜绝存档批次复用
    if cfg is not None:
        work["hook_semantic"] = copy.deepcopy(cfg)
    judge = make_judge(judge_kind, lab["good"], lab["bad"])
    H.set_judge(judge)
    try:
        t0 = time.perf_counter()
        a = A.analyze(work)
    finally:
        H.set_judge(None)
    hl = a["highlights"]
    keys = [A.hook_key(c) for c in hl]
    kset = set(keys)
    good_k = {x["key"] for x in lab["good"]}
    bad_k = {x["key"] for x in lab["bad"]}

    tp = len(good_k & kset)
    fp = len(bad_k & kset)
    fn = len(good_k) - tp
    tn = len(bad_k) - fp
    positions = [i + 1 for i, k in enumerate(keys) if k in good_k]
    bad_pos = [i + 1 for i, k in enumerate(keys) if k in bad_k]
    out = {
        "bad_mean_rank": round(sum(bad_pos) / len(bad_pos), 2) if bad_pos else None,
        "judge": judge_kind,
        "config": cfg,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "pool": len(hl),
        "pool_good": tp, "pool_good_total": len(good_k),
        "pool_bad": fp, "pool_bad_total": len(bad_k),
        "labeled_prf": M.prf(tp, fp, fn),
        "good_in_pool_recall": round(tp / len(good_k), 4),
        "good_mean_rank": round(sum(positions) / len(positions), 2) if positions else None,
        "good_mrr": round(sum(1.0 / r for r in positions) / len(good_k), 4),
        "semantic": a["hook_meta"].get("semantic") or {},
        "pipeline": a["hook_meta"].get("pipeline") or {},
    }
    for k in (10, 20, 50):
        lab_top = [x for x in keys[:k] if x in good_k | bad_k]
        g = sum(1 for x in lab_top if x in good_k)
        out[f"top{k}_labeled_precision"] = round(g / len(lab_top), 4) if lab_top else None
        out[f"top{k}_labeled_cover"] = len(lab_top)
        out[f"top{k}_good"] = g
        out[f"top{k}_bad"] = len(lab_top) - g
    return out


def run_gate(project: Path | None = None, labels_path: Path | None = None,
             cfg: dict | None = None, judge_kind: str = "none",
             accept_draft: bool = False, gate: bool = True) -> dict:
    """返回完整门禁报告（同时供测试直接调用）。"""
    proj_path = project or find_project()
    lab_path = labels_path or DEFAULT_LABELS
    lab = load_labels(lab_path, accept_draft)
    proj = json.loads(proj_path.read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="dc_hook_gate_"))
    old_cache, old_file = H.CACHE_DIR, H.CACHE_FILE
    old_fb = FB.SAMPLES_FILE
    H.CACHE_DIR, H.CACHE_FILE = tmp, tmp / "scores.json"
    FB.SAMPLES_FILE = tmp / "samples.json"
    try:
        base = evaluate(proj, lab, cfg=None, judge_kind="none")
        after = evaluate(proj, lab, cfg=cfg, judge_kind=judge_kind) if cfg else None
    finally:
        H.CACHE_DIR, H.CACHE_FILE, FB.SAMPLES_FILE = old_cache, old_file, old_fb
        H.set_judge(None)
        shutil.rmtree(tmp, ignore_errors=True)

    delta = None
    if after:
        delta = {
            "pool": after["pool"] - base["pool"],
            "pool_good": after["pool_good"] - base["pool_good"],
            "pool_bad": after["pool_bad"] - base["pool_bad"],
            "top10_labeled_precision": (_sub(after["top10_labeled_precision"],
                                             base["top10_labeled_precision"])),
            "top20_labeled_precision": (_sub(after["top20_labeled_precision"],
                                             base["top20_labeled_precision"])),
            "good_mean_rank": _sub(after["good_mean_rank"], base["good_mean_rank"]),
            "good_mrr": _sub(after["good_mrr"], base["good_mrr"]),
        }
    target = after or base
    checks = []
    if gate:
        checks = [
            {"name": "标注正例全部在池内",
             "ok": target["good_in_pool_recall"] >= 0.95,
             "value": target["good_in_pool_recall"]},
            {"name": "Top10 已标注精度 ≥ 0.35",
             "ok": (target["top10_labeled_precision"] or 0) >= 0.35,
             "value": target["top10_labeled_precision"]},
            {"name": "Top20 已标注精度 ≥ 0.40",
             "ok": (target["top20_labeled_precision"] or 0) >= 0.40,
             "value": target["top20_labeled_precision"]},
            {"name": "good 平均排名优于 bad",
             "ok": (target["good_mean_rank"] is not None
                    and target["bad_mean_rank"] is not None
                    and target["good_mean_rank"] < target["bad_mean_rank"]),
             "value": {"good": target["good_mean_rank"], "bad": target["bad_mean_rank"]}},
        ]
    return {
        "version": "hook-gate-v1",
        "mode": "upgrade_gate" if after else "baseline_audit",
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "project": {"path": str(proj_path), "name": proj.get("name"),
                    "episodes": len(proj.get("episodes") or [])},
        "labels_file": str(lab_path),
        "label_source": lab["label_source"],
        "human_reviewed": bool(lab["doc"].get("human_reviewed")),
        "caveats": [
            "标注只覆盖基线池中的 50 条候选；未标注候选不计为负例，Top-K 精度是已标注子集口径。",
            "oracle judge 按标注文本完美打分，代表语义能力理论上界，不是真实云端模型成绩。",
            "本项目为单部真实剧集，跨剧泛化仍需更多标注项目。",
        ],
        "baseline": base,
        "after": after,
        "delta": delta,
        "checks": checks,
        # 基线体检只报告现状，不判达标；指定升级配置后才形成门禁结论
        "gate_pass": (all(c["ok"] for c in checks) if (checks and after) else None),
    }


def _sub(a, b):
    return round(a - b, 4) if (a is not None and b is not None) else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="")
    ap.add_argument("--labels", default="")
    ap.add_argument("--config", default="")
    ap.add_argument("--preset", default="", choices=tuple(PRESETS))
    ap.add_argument("--judge", default="none", choices=("none", "oracle", "mock"))
    ap.add_argument("--accept-ai-draft", action="store_true")
    ap.add_argument("--no-gate", action="store_true")
    args = ap.parse_args()
    cfg = (json.loads(args.config) if args.config
           else PRESETS.get(args.preset))
    rep = run_gate(
        project=find_project(args.project) if args.project else None,
        labels_path=Path(args.labels) if args.labels else None,
        cfg=cfg, judge_kind=args.judge,
        accept_draft=args.accept_ai_draft, gate=not args.no_gate)
    EVAL_RESULTS.mkdir(parents=True, exist_ok=True)
    (EVAL_RESULTS / "hook_gate_latest.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    (EVAL_RESULTS / ("hook_gate_" + time.strftime("%Y%m%d-%H%M%S") + ".json")).write_text(
        json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    b, a = rep["baseline"], rep["after"]
    print(f"基线：pool={b['pool']} good={b['pool_good']}/{b['pool_good_total']} "
          f"bad={b['pool_bad']}/{b['pool_bad_total']} "
          f"Top10精度={b['top10_labeled_precision']} "
          f"Top20精度={b['top20_labeled_precision']} "
          f"good均排名={b['good_mean_rank']} MRR={b['good_mrr']}")
    if a:
        print(f"配置：pool={a['pool']} good={a['pool_good']} bad={a['pool_bad']} "
              f"Top10精度={a['top10_labeled_precision']} "
              f"good均排名={a['good_mean_rank']} delta={rep['delta']}")
    for c in rep["checks"]:
        print(("  OK   " if c["ok"] else "  FAIL ") + c["name"] + f" [{c['value']}]")
    print("门禁：", ("通过" if rep["gate_pass"] else "未通过")
          if rep["gate_pass"] is not None else "基线体检（未设升级配置）")
    return 1 if rep["gate_pass"] is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
