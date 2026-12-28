"""离线基线采集：钩子候选 / OCR 字幕 / 性能结果，只读取、只写 tests/results/eval。

用法（在工作台根目录）：
    runtime\\python.exe tests\\eval\\baseline.py
    runtime\\python.exe tests\\eval\\baseline.py --project "projects\\xxx.json"
    runtime\\python.exe tests\\eval\\baseline.py --no-hooks --init-labels

红线：
  · 只 json.load 项目文件，钩子分析在 copy.deepcopy 上跑，绝不调用 project.save()；
  · 不触碰 data/hookfeedback 等用户数据（analyze 对反馈只读）；
  · 输出 tests/results/eval/baseline_<时间戳>.json 与 baseline_latest.json；
  · --init-labels 生成 tests/eval/labels.example.json（已存在则不覆盖）。
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

from engine import analyze as A  # noqa: E402
import metrics as M  # noqa: E402

PROJECTS_DIR = ROOT / "projects"
EVAL_RESULTS = ROOT / "tests" / "results" / "eval"
LABELS_TEMPLATE = HERE / "labels.example.json"

PERF_FILES = [
    "ocr_perf.json", "scan_perf.json", "import_perf.json", "hwaccel_perf.json",
    "video_perf_after.json", "segcache.json", "audiocache.json", "run_all.json",
]


def newest_project() -> Path:
    files = [p for p in PROJECTS_DIR.glob("*.json") if p.is_file()]
    if not files:
        raise SystemExit(f"projects/ 下没有项目 JSON：{PROJECTS_DIR}")
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[0]


def hook_record(c: dict, rank: int) -> dict:
    text = str(c.get("text") or "")
    return {
        "rank": rank,
        "key": A.hook_key(c),
        "ep": c.get("ep"),
        "g0": c.get("g0"),
        "g1": c.get("g1"),
        "dur": c.get("dur"),
        "score": c.get("score"),
        "kind": c.get("kind"),
        "primary_label": c.get("primary_label"),
        "source": c.get("source"),
        "text": text[:200],
    }


def hooks_section(proj: dict, fresh: bool = False) -> dict:
    """在深拷贝上跑一次 analyze，汇总钩子池分布 / 稳定性 / 前 20 条。

    fresh=True 时删掉深拷贝里的 hook_current_items，强制走全新识别 + 三段式流水线；
    磁盘上的真实项目不受影响。默认走 analyze 自己的“同口径存档批次复用”。
    """
    t0 = time.perf_counter()
    work = copy.deepcopy(proj)
    if fresh:
        work.pop("hook_current_items", None)
    limit = int(work.get("hook_limit") or 100)
    result = A.analyze(work, hook_limit=limit)
    secs = round(time.perf_counter() - t0, 2)

    hl = result.get("highlights") or []
    meta = result.get("hook_meta") or {}
    scores = [float(c.get("score") or 0.0) for c in hl]
    archived = proj.get("hook_current_items") or []
    fresh_keys = [A.hook_key(c) for c in hl]
    archived_keys = [A.hook_key(c) for c in archived if isinstance(c, dict)]

    overlap: dict[str, float] = {}
    for k in (10, 25, 50, 100):
        if fresh_keys and archived_keys:
            fk = set(fresh_keys[:k])
            ak = set(archived_keys[:k])
            denom = min(k, len(fk), len(ak)) or 1
            overlap[f"top{k}"] = round(len(fk & ak) / denom, 3)

    return {
        "ran": True,
        "mode": "fresh_recompute" if fresh else "default_reuse_if_valid",
        "secs": secs,
        "limit": limit,
        "fresh_count": len(hl),
        "archived_count": len(archived),
        "score": M.quantiles(scores),
        "kind_dist": dict(Counter(str(c.get("kind") or "?") for c in hl).most_common()),
        "source_dist": dict(Counter(str(c.get("source") or "?") for c in hl).most_common()),
        "overlap_archived": overlap,
        "scorer": meta.get("scorer"),
        "pipeline": meta.get("pipeline"),
        "top20": [hook_record(c, i + 1) for i, c in enumerate(hl[:20])],
        "_fresh_all": [hook_record(c, i + 1) for i, c in enumerate(hl[:50])],
    }


def ocr_section(proj: dict) -> dict:
    eps = proj.get("episodes") or []
    cues_per_ep = [len(e.get("cues") or []) for e in eps if isinstance(e, dict)]
    ocr_eps = [e for e in eps if isinstance(e, dict) and (e.get("ocr") or e.get("sub_source") == "ocr")]
    secs, frames, hits, calls = [], 0, 0, 0
    for e in ocr_eps:
        o = e.get("ocr") or {}
        if isinstance(o.get("secs"), (int, float)):
            secs.append(float(o["secs"]))
        frames += int(o.get("frames") or 0)
        hits += int(o.get("hit_frames") or 0)
        calls += int(o.get("ocr_calls") or 0)
    total_dur = sum(float(e.get("dur") or 0.0) for e in eps if isinstance(e, dict))
    return {
        "episodes": len(eps),
        "ocr_episodes": len(ocr_eps),
        "cues_total": sum(cues_per_ep),
        "cues_per_ep": M.quantiles(cues_per_ep),
        "video_total_secs": round(total_dur, 2),
        "ocr_secs": M.quantiles(secs),
        "ocr_frames": frames,
        "ocr_hit_frames": hits,
        "ocr_calls": calls,
        "ocr_total_secs": round(sum(secs), 2),
        "realtime_factor": round(total_dur / sum(secs), 2) if sum(secs) > 0 else None,
    }


def perf_section() -> dict:
    out: dict = {}
    for name in PERF_FILES:
        p = ROOT / "tests" / "results" / name
        if not p.exists():
            out[name] = {"exists": False}
            continue
        item: dict = {"exists": True, "mtime": time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(p.stat().st_mtime))}
        try:
            item["data"] = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            item["error"] = repr(e)
        out[name] = item
    return out


def init_labels(proj: dict, hooks: dict | None) -> Path:
    if LABELS_TEMPLATE.exists():
        print(f"[init-labels] 已存在，保留不覆盖：{LABELS_TEMPLATE}")
        return LABELS_TEMPLATE
    candidates: list[dict] = []
    if hooks and hooks.get("_fresh_all"):
        candidates = hooks["_fresh_all"]
    else:
        archived = proj.get("hook_current_items") or []
        candidates = [hook_record(c, i + 1) for i, c in enumerate(archived[:50])]
    labels = [{
        "rank": c["rank"],
        "key": c["key"],
        "ep": c["ep"],
        "g0": c["g0"],
        "g1": c["g1"],
        "text": c["text"],
        "human_verdict": "",          # good / bad / unsure
        "human_g0": None,             # 人工修正后的起点（秒）
        "human_g1": None,
        "note": "",
    } for c in candidates[:50]]
    doc = {
        "_doc": "人工标注模板：逐条填 human_verdict（good/bad/unsure），"
                "可选填 human_g0/human_g1 修正边界与 note。供 tests/eval 后续评分使用。",
        "project": proj.get("name"),
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "labels": labels,
    }
    LABELS_TEMPLATE.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[init-labels] 已生成 {len(labels)} 条：{LABELS_TEMPLATE}")
    return LABELS_TEMPLATE


def main() -> int:
    ap = argparse.ArgumentParser(description="钩子 / OCR / 性能离线基线（只读）")
    ap.add_argument("--project", default=None, help="项目 JSON 路径；默认 projects/ 下最新文件")
    ap.add_argument("--hooks", action=argparse.BooleanOptionalAction, default=True,
                    help="是否在深拷贝上重跑钩子分析（--no-hooks 跳过）")
    ap.add_argument("--ocr", action=argparse.BooleanOptionalAction, default=True,
                    help="是否汇总 OCR / 字幕指标")
    ap.add_argument("--perf", action=argparse.BooleanOptionalAction, default=True,
                    help="是否汇总 tests/results 下既有性能结果")
    ap.add_argument("--init-labels", action="store_true",
                    help="生成人工标注模板 tests/eval/labels.example.json（不覆盖已有）")
    ap.add_argument("--fresh", action="store_true",
                    help="深拷贝中移除存档钩子批次，强制全新识别（不改动磁盘项目）")
    args = ap.parse_args()

    proj_path = Path(args.project) if args.project else newest_project()
    if not proj_path.is_absolute():
        proj_path = (Path.cwd() / proj_path).resolve()
    print(f"[baseline] 项目：{proj_path}")
    proj = json.loads(proj_path.read_text(encoding="utf-8"))

    report: dict = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "project": {
            "path": str(proj_path),
            "name": proj.get("name"),
            "episodes": len(proj.get("episodes") or []),
            "total": proj.get("total"),
            "sub_total": proj.get("sub_total"),
            "acts": len(proj.get("acts") or []) if isinstance(proj.get("acts"), list) else None,
            "hook_scorer": proj.get("hook_scorer"),
            "hook_limit": proj.get("hook_limit"),
            "hook_pipeline": proj.get("hook_pipeline"),
        },
    }

    hooks = None
    if args.hooks:
        print(f"[baseline] 钩子分析（深拷贝，不保存，mode={'fresh' if args.fresh else 'default'}）…")
        try:
            hooks = hooks_section(proj, fresh=args.fresh)
            report["hooks"] = {k: v for k, v in hooks.items() if not k.startswith("_")}
            print(f"  -> fresh={hooks['fresh_count']} archived={hooks['archived_count']} "
                  f"secs={hooks['secs']}s overlap={hooks['overlap_archived']}")
        except Exception as e:  # noqa: BLE001  基线工具要尽量产出其余部分
            report["hooks"] = {"ran": False, "error": repr(e),
                               "traceback": traceback.format_exc()[-2000:]}
            print(f"  !! 钩子分析失败：{e!r}")

    if args.ocr:
        report["ocr"] = ocr_section(proj)
        print(f"[baseline] OCR：{report['ocr']['ocr_episodes']} 集 / "
              f"{report['ocr']['cues_total']} 条字幕 / "
              f"OCR 总耗时 {report['ocr']['ocr_total_secs']}s")

    if args.perf:
        report["perf"] = perf_section()
        present = [k for k, v in report["perf"].items() if v.get("exists")]
        print(f"[baseline] 性能文件：{len(present)}/{len(PERF_FILES)} 个存在")

    if args.init_labels:
        init_labels(proj, hooks)

    EVAL_RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = EVAL_RESULTS / f"baseline_{stamp}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    latest = EVAL_RESULTS / "baseline_latest.json"
    latest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[baseline] 完成：{out}")
    print(f"[baseline] 最新副本：{latest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
