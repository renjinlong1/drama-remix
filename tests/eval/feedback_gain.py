"""真实反馈 A/B 回放与钩子增益验证（离线、隔离、可复现）。

做什么
------
读取人工标注文件（默认 tests/eval/labels.example.json，字段 human_verdict 填
good / bad），在**临时隔离的反馈库**上对同一项目深拷贝跑两次 analyze：

  · before：空反馈；
  · after ：写入标注反馈（格式与 data/hookfeedback/samples.json 完全一致）。

然后在“被标注的 key 集合”上对比池成员、排名、Top-K 构成与边界误差，输出：
  tests/results/eval/feedback_gain_<时间戳>.json
  tests/results/eval/feedback_gain_latest.json   （仅真实人工轮更新）

诚实的评估边界（重要）
----------------------
当前反馈闭环是**实例级键控裁决**：bad 只剔除对应 key，good 只保留/提权对应
key，不会把规则泛化到未标注候选，也无法把“从未进入候选池”的 good key 凭空
召回。因此本报告度量的是：
  1. 反馈裁决是否被端到端正确执行（剔除率 / 保留率 / 提权）；
  2. 反馈对**已标注集合**的排名与 Top-K 席位影响。
它**不是**对未见过剧集 / 未标注候选的泛化准确率；全部标签同时用于干预与评估，
属于干预回放（intervention replay），不能当作 held-out 测试成绩汇报。

用法
----
  # 1) 先编辑 tests/eval/labels.example.json，填 human_verdict（good/bad）
  runtime\\python.exe tests\\eval\\feedback_gain.py
  runtime\\python.exe tests\\eval\\feedback_gain.py --labels tests\\eval\\labels.ai-draft.json
      # AI 草稿默认被守卫拦截；审核后置 human_reviewed=true 按人工轮跑，
      # 或加 --accept-ai-draft 仅出“未审核机器草稿”机制预览（禁止 --apply-real）
  runtime\\python.exe tests\\eval\\feedback_gain.py --reuse-archive   # 走存档批次复用路径
  runtime\\python.exe tests\\eval\\feedback_gain.py --demo           # 无标注时的合成自检（非真实增益）
  runtime\\python.exe tests\\eval\\feedback_gain.py --apply-real     # 额外把人工标签写入真实反馈库（会先备份）

红线
----
  · 默认只写临时反馈库与 tests/results/eval，绝不触碰真实 data/hookfeedback；
  · 只 json.load 项目并在 deepcopy 上 analyze，绝不调用 project.save()；
  · --apply-real 是唯一会写真实反馈库的入口，且写入前备份现有 samples.json。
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
from engine import hookfeedback as HF  # noqa: E402
from engine import hookreview as HR  # noqa: E402
import metrics as M  # noqa: E402

PROJECTS_DIR = ROOT / "projects"
EVAL_RESULTS = ROOT / "tests" / "results" / "eval"
DEFAULT_LABELS = HERE / "labels.example.json"
VALID_VERDICTS = {"good", "bad"}
DEFAULT_TOP_KS = [10, 20, 50, 100]


# ── 输入定位与标签装载 ────────────────────────────────────────────────────

def newest_project() -> Path:
    files = [p for p in PROJECTS_DIR.glob("*.json") if p.is_file()]
    if not files:
        raise SystemExit(f"projects/ 下没有项目 JSON：{PROJECTS_DIR}")
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[0]


def load_labels(path: Path) -> tuple[list[dict], dict]:
    """返回 (有效人工标签, 装载统计)。human_verdict 为空 / 非法的条目跳过。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    rows = doc.get("labels") if isinstance(doc, dict) else doc
    if not isinstance(rows, list):
        raise SystemExit("标签文件格式：需要顶层 labels 列表")
    valid: list[dict] = []
    empty = invalid = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        v = str(r.get("human_verdict") or "").strip().lower()
        if not v:
            empty += 1
            continue
        if v not in VALID_VERDICTS:
            invalid += 1
            continue
        if r.get("ep") is None or r.get("g0") is None:
            invalid += 1
            continue
        valid.append({
            "key": str(r.get("key") or HF.key_of(r["ep"], r["g0"])),
            "ep": int(r["ep"]), "g0": float(r["g0"]),
            "g1": r.get("g1"), "text": str(r.get("text") or ""),
            "verdict": v,
            "human_g0": r.get("human_g0"), "human_g1": r.get("human_g1"),
            "note": str(r.get("note") or ""),
        })
    is_ai_draft = isinstance(doc, dict) and (
        str(doc.get("label_source") or "") == "ai_draft_pending_review"
        or any(isinstance(r, dict) and r.get("ai_verdict") for r in rows))
    human_reviewed = bool(isinstance(doc, dict) and doc.get("human_reviewed") is True)
    stats = {"total_rows": len(rows), "valid": len(valid),
             "empty_verdict": empty, "invalid": invalid,
             "good": sum(1 for x in valid if x["verdict"] == "good"),
             "bad": sum(1 for x in valid if x["verdict"] == "bad"),
             "ai_draft": bool(is_ai_draft), "human_reviewed": human_reviewed}
    return valid, stats


def make_demo_labels(pool: list[dict], n: int = 12) -> list[dict]:
    """合成自检标签：从基线池前部交替取 good/bad。

    仅用于验证“写入反馈 → analyze → 裁决 → 报告”管线连通；标签来自钩子自身
    排序，绝不能解读为人工真值或钩子质量增益。
    """
    labels: list[dict] = []
    for i, c in enumerate(pool[:n]):
        labels.append({
            "key": A.hook_key(c), "ep": int(c["ep"]), "g0": float(c["g0"]),
            "g1": c.get("g1"), "text": str(c.get("text") or "")[:120],
            "verdict": "good" if i % 2 == 0 else "bad",
            "human_g0": None, "human_g1": None, "note": "synthetic_demo",
        })
    return labels


# ── 隔离执行 ────────────────────────────────────────────────────────────────

class isolated_feedback:
    """把 hookfeedback 模块级 STORE/SAMPLES_FILE 指向临时目录（同专项测试）。"""

    def __enter__(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="dc_fb_gain_"))
        self._old_store, self._old_file = HF.STORE, HF.SAMPLES_FILE
        HF.STORE = self._tmp
        HF.SAMPLES_FILE = self._tmp / "samples.json"
        return self._tmp

    def __exit__(self, *exc):
        HF.STORE, HF.SAMPLES_FILE = self._old_store, self._old_file
        shutil.rmtree(self._tmp, ignore_errors=True)
        return False


def run_analyze(proj: dict, labels: list[dict], *, fresh: bool,
                hook_limit: int) -> dict:
    """在隔离反馈库中写入 labels 并跑一次 analyze；labels 为空即基线。"""
    work = copy.deepcopy(proj)
    if fresh:
        work.pop("hook_current_items", None)
    with isolated_feedback():
        for lb in labels:
            HF.add(lb["ep"], lb["g0"], lb["verdict"],
                   reason=lb.get("note", ""), text=lb.get("text", ""))
        return A.analyze(work, hook_limit=hook_limit)


# ── 对比与指标 ──────────────────────────────────────────────────────────────

def pool_map(result: dict) -> dict[str, dict]:
    return {A.hook_key(c): c for c in (result.get("highlights") or [])}


def rank_of(ordered: list[dict], key: str) -> int | None:
    for i, c in enumerate(ordered, 1):
        if A.hook_key(c) == key:
            return i
    return None


def rank_stats(rows: list[dict]) -> dict:
    ranks = [r["rank"] for r in rows if r.get("rank") is not None]
    rr = [1.0 / r for r in ranks]
    return {
        "n": len(ranks),
        "rank": M.quantiles(ranks),
        "mean_reciprocal_rank": round(sum(rr) / len(rr), 4) if rr else None,
    }


def topk_view(ordered: list[dict], label_by_key: dict[str, dict], k: int) -> dict:
    top = ordered[:k]
    good = bad = 0
    for c in top:
        lb = label_by_key.get(A.hook_key(c))
        if not lb:
            continue
        if lb["verdict"] == "good":
            good += 1
        else:
            bad += 1
    labeled = good + bad
    return {
        "k": min(k, len(ordered)),
        "pool_size": len(ordered),
        "labeled_good": good,
        "labeled_bad": bad,
        "unlabeled": len(top) - labeled,
        "labeled_precision": round(good / labeled, 4) if labeled else None,
        "labeled_coverage": round(labeled / len(top), 4) if top else None,
        "good_recall_against_all_good_labels": None,  # 外层用总数补
    }


def compare(proj: dict, before: dict, after: dict, labels: list[dict],
            top_ks: list[int]) -> dict:
    b_order = before.get("highlights") or []
    a_order = after.get("highlights") or []

    def norm_order(hl: list[dict]) -> list[dict]:
        """统一排序口径：反馈 gate 在有干预时会按 (-score, g0) 全量重排，
        而无干预的 before 保持流水线原序（并非纯 score 序）。排名对比必须
        额外在同一排序口径下计算，否则混入排序规则切换效应。"""
        return sorted(hl, key=lambda c: (-float(c.get("score") or 0.0),
                                          float(c.get("g0") or 0.0)))

    b_norm, a_norm = norm_order(b_order), norm_order(a_order)
    b_map, a_map = pool_map(before), pool_map(after)
    b_norm_rank = {A.hook_key(c): i for i, c in enumerate(b_norm, 1)}
    a_norm_rank = {A.hook_key(c): i for i, c in enumerate(a_norm, 1)}
    label_by_key = {lb["key"]: lb for lb in labels}

    per_label: list[dict] = []
    good_before_rows, good_after_rows, bad_before_rows = [], [], []
    good_before_nrows, good_after_nrows, bad_before_nrows = [], [], []
    bad_in_pool = bad_removed = bad_persisted = 0
    good_in_pool = good_kept = good_missing_after = 0
    good_absent_before, bad_absent_before = [], []
    boost_deltas: list[float] = []

    for lb in labels:
        key = lb["key"]
        bc, ac = b_map.get(key), a_map.get(key)
        br = rank_of(b_order, key)
        ar = rank_of(a_order, key)
        bnr, anr = b_norm_rank.get(key), a_norm_rank.get(key)
        bs = float(bc["score"]) if bc else None
        as_ = float(ac["score"]) if ac else None
        delta = round(as_ - bs, 3) if bs is not None and as_ is not None else None
        row = {"key": key, "verdict": lb["verdict"], "ep": lb["ep"],
               "before_rank": br, "after_rank": ar,
               "before_norm_rank": bnr, "after_norm_rank": anr,
               "before_score": bs, "after_score": as_, "score_delta": delta,
               "text": lb["text"][:160]}

        if lb["verdict"] == "bad":
            if bc is None:
                row["outcome"] = "absent_before"
                bad_absent_before.append(key)
            else:
                bad_in_pool += 1
                bad_before_rows.append({"rank": br})
                bad_before_nrows.append({"rank": bnr})
                if ac is None:
                    row["outcome"] = "removed"
                    bad_removed += 1
                else:
                    row["outcome"] = "persisted"
                    bad_persisted += 1
        else:
            if bc is None:
                row["outcome"] = "absent_before_unrecoverable"
                good_absent_before.append(key)
            else:
                good_in_pool += 1
                good_before_rows.append({"rank": br})
                good_before_nrows.append({"rank": bnr})
                if ac is not None:
                    row["outcome"] = "kept"
                    good_kept += 1
                    good_after_rows.append({"rank": ar})
                    good_after_nrows.append({"rank": anr})
                    if delta is not None:
                        boost_deltas.append(delta)
                else:
                    row["outcome"] = "missing_after"
                    good_missing_after += 1
        per_label.append(row)

    # Top-K：before / after 生产顺序 + 统一归一化顺序，并补 good 标签召回
    # （分母=全部 good 标签）。生产顺序在归档轮的 before 是存档编排序，而 after
    # 被 gate 按 (-score,g0) 全量重排，两者口径不同；归一化 TopK 才是同口径因果对比。
    total_good = sum(1 for x in labels if x["verdict"] == "good")

    def finalized(view: dict) -> dict:
        if total_good:
            view["good_recall_against_all_good_labels"] = round(
                view["labeled_good"] / total_good, 4)
        return view

    topk = []
    for k in top_ks:
        bv = finalized(topk_view(b_order, label_by_key, k))
        av = finalized(topk_view(a_order, label_by_key, k))
        bn = finalized(topk_view(b_norm, label_by_key, k))
        an = finalized(topk_view(a_norm, label_by_key, k))
        topk.append({"before": bv, "after": av,
                     "normalized": {"before": bn, "after": an}})

    b_keys, a_keys = set(b_map), set(a_map)
    human_g0 = [(lb["g0"], lb["human_g0"]) for lb in labels
                if lb.get("human_g0") is not None]
    human_g1 = [(float(lb["g1"]), lb["human_g1"]) for lb in labels
                if lb.get("human_g1") is not None and lb.get("g1") is not None]
    boundary = {
        "corrected_starts": len(human_g0),
        "start_mae_sec": M.boundary_mae([a for a, _ in human_g0],
                                       [b for _, b in human_g0]),
        "corrected_ends": len(human_g1),
        "end_mae_sec": M.boundary_mae([a for a, _ in human_g1],
                                     [b for _, b in human_g1]),
        "consumed_by_feedback_loop": False,
        "note": "当前反馈闭环只按 key 做 keep/drop/提权，不消费人工边界修正；"
                "这里仅记录边界 MAE，供后续边界校准能力使用。",
    }

    enforcement = {
        "bad_total": sum(1 for x in labels if x["verdict"] == "bad"),
        "bad_in_baseline_pool": bad_in_pool,
        "bad_removed": bad_removed,
        "bad_removed_rate": round(bad_removed / bad_in_pool, 4) if bad_in_pool else None,
        "bad_persisted": bad_persisted,
        "bad_absent_before": len(bad_absent_before),
        "good_total": total_good,
        "good_in_baseline_pool": good_in_pool,
        "good_kept": good_kept,
        "good_kept_rate": round(good_kept / good_in_pool, 4) if good_in_pool else None,
        "good_missing_after": good_missing_after,
        "good_absent_before_unrecoverable": len(good_absent_before),
        "good_boost_delta_observed": M.quantiles(boost_deltas) if boost_deltas else None,
        "expected_good_boost": HR.FEEDBACK_GOOD_BOOST,
    }
    ranking = {
        "order_note": "actual_* 是 analyze 返回的生产顺序（有反馈时 gate 会全池按分重排）；"
                      "normalized_* 是 before/after 统一按 (-score,g0) 重排后的同口径排名，"
                      "其前后差异只反映反馈造成的分数与成员变化。",
        "good_before_actual": rank_stats(good_before_rows),
        "good_after_actual": rank_stats(good_after_rows),
        "good_before_normalized": rank_stats(good_before_nrows),
        "good_after_normalized": rank_stats(good_after_nrows),
        "bad_before_actual": rank_stats(bad_before_rows),
        "bad_before_normalized": rank_stats(bad_before_nrows),
    }
    pool_diff = {
        "before_count": len(b_order), "after_count": len(a_order),
        "removed_by_key_count": len(b_keys - a_keys),
        "added_by_key_count": len(a_keys - b_keys),
        "before_only_sample": sorted(b_keys - a_keys)[:20],
        "after_only_sample": sorted(a_keys - b_keys)[:20],
    }

    conclusions = build_conclusions(enforcement, ranking, topk, total_good, labels)
    caveats = [
        "实例级干预回放：反馈只对标注 key 生效，不代表对未标注 / 跨集候选的泛化效果。",
        "未标注候选不计为负例；labeled_precision 只在 Top-K 中“已被人工标注”的子集上计算。",
        "good 反馈不能召回从未进入候选池的 key（见 good_absent_before_unrecoverable）。",
        "全部标签同时用于干预与评估，存在同集评估口径；如需泛化结论需跨项目 / 跨集留出标签。",
        "人工边界修正（human_g0/g1）当前不参与反馈裁决。",
    ]
    return {"enforcement": enforcement, "ranking": ranking, "topk": topk,
            "pool_diff": pool_diff, "boundary": boundary,
            "conclusions": conclusions, "caveats": caveats,
            "per_label": per_label}


def build_conclusions(enf: dict, rank: dict, topk: list[dict],
                      total_good: int, labels: list[dict]) -> list[str]:
    out: list[str] = []
    if enf["bad_in_baseline_pool"]:
        out.append(
            f"bad 裁决执行：基线池中的 {enf['bad_in_baseline_pool']} 条坏钩子，"
            f"反馈后剔除 {enf['bad_removed']} 条"
            f"（{enf['bad_removed_rate'] * 100:.0f}%），残留 {enf['bad_persisted']} 条。")
    else:
        out.append("bad 标签的 key 均不在基线候选池中，本轮没有可执行的剔除对象。")
    if enf["good_in_baseline_pool"]:
        out.append(
            f"good 裁决执行：基线池中的 {enf['good_in_baseline_pool']} 条好钩子，"
            f"反馈后保留 {enf['good_kept']} 条"
            f"（{enf['good_kept_rate'] * 100:.0f}%），"
            f"实测提权 delta 分布 {enf['good_boost_delta_observed']}（期望 +{enf['expected_good_boost']}）。")
        nbefore = rank["good_before_normalized"].get("rank") or {}
        nafter = rank["good_after_normalized"].get("rank") or {}
        if nbefore.get("mean") is not None and nafter.get("mean") is not None:
            out.append(
                f"good 同口径归一化平均排名（统一按 -score,g0 排序）："
                f"{nbefore['mean']} → {nafter['mean']}（数值越小越靠前）；"
                f"生产顺序平均排名："
                f"{(rank['good_before_actual'].get('rank') or {}).get('mean')} → "
                f"{(rank['good_after_actual'].get('rank') or {}).get('mean')}"
                "（后者含 gate 全池重排的口径切换，不能单独归因于反馈）。")
    if enf["good_absent_before_unrecoverable"]:
        out.append(
            f"有 {enf['good_absent_before_unrecoverable']} 条 good 标签不在候选池，"
            "当前实例级反馈无法凭空召回（需召回层改进，属 P1 范畴）。")
    t10 = next((t for t in topk if t["before"]["k"] == 10), None)
    if t10 and t10["before"]["labeled_precision"] is not None:
        out.append(
            f"Top10 生产顺序已标注子集精度："
            f"{t10['before']['labeled_precision']} → {t10['after']['labeled_precision']}"
            f"（覆盖 {t10['before']['labeled_coverage']} → "
            f"{t10['after']['labeled_coverage']}，分母仅含已标注条目）。")
        n10 = t10.get("normalized") or {}
        nb, na = n10.get("before") or {}, n10.get("after") or {}
        if nb.get("labeled_precision") is not None:
            out.append(
                f"Top10 同口径归一化精度（统一按 -score,g0 排序，剥离 gate 重排效应）："
                f"{nb['labeled_precision']} → {na['labeled_precision']}，"
                f"good 召回 {nb.get('good_recall_against_all_good_labels')} → "
                f"{na.get('good_recall_against_all_good_labels')}。")
    if not labels:
        out.append("本轮没有有效标签，未产生任何反馈干预。")
    return out


# ── 真实库导入（唯一写真实 data/hookfeedback 的入口）──────────────────────

def apply_to_real_store(labels: list[dict]) -> dict:
    """把人工标签写入真实反馈库；写入前备份现有 samples.json。"""
    HF.STORE.mkdir(parents=True, exist_ok=True)
    backup = None
    if HF.SAMPLES_FILE.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = HF.STORE / f"samples.backup-{stamp}.json"
        shutil.copy2(HF.SAMPLES_FILE, backup)
    added = 0
    for lb in labels:
        HF.add(lb["ep"], lb["g0"], lb["verdict"],
               reason=lb.get("note", ""), text=lb.get("text", ""))
        added += 1
    return {"added": added, "store": str(HF.SAMPLES_FILE),
            "backup": str(backup) if backup else None,
            "stats": HF.stats()}


# ── 主流程 ──────────────────────────────────────────────────────────────────

def run_round(proj_path: Path, labels: list[dict], label_source: str, *,
              fresh: bool, top_ks: list[int], reuse_archive: bool,
              apply_real: bool, labels_file: Path | None = None) -> tuple[dict, Path | None]:
    proj = json.loads(proj_path.read_text(encoding="utf-8"))
    hook_limit = int(proj.get("hook_limit") or 100)
    use_fresh = fresh and not reuse_archive

    print(f"[feedback-gain] 项目：{proj_path.name}")
    print(f"[feedback-gain] 标签：{len(labels)} 条有效（source={label_source}）；"
          f"模式={'存档复用' if reuse_archive else ('全新重算' if use_fresh else '项目原样')}")
    if label_source == "ai_draft_unreviewed":
        print("[feedback-gain] ！！当前标签是【未经人工审核的 AI 机器草稿】，"
              "本轮数字仅为机制预览，不构成真实人工反馈或钩子增益结论。")

    before = run_analyze(proj, [], fresh=use_fresh, hook_limit=hook_limit)
    after = run_analyze(proj, labels, fresh=use_fresh, hook_limit=hook_limit)

    cmp_ = compare(proj, before, after, labels, top_ks)
    if label_source == "ai_draft_unreviewed":
        cmp_["caveats"].insert(
            0, "【机器草稿】本轮标签是 AI 预标注且未经人工审核（human_reviewed=false），"
               "只能验证机制与预览量级，不能作为真实人工反馈，也不能作为钩子真实增益/泛化结论。")
    report = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        # human_annotation | ai_draft_unreviewed | synthetic_demo
        "label_source": label_source,
        "labels_file": (str(labels_file) if labels_file and label_source
                        in ("human_annotation", "ai_draft_unreviewed") else None),
        "project": {"path": str(proj_path), "name": proj.get("name"),
                    "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.localtime(proj_path.stat().st_mtime))},
        "config": {"fresh": use_fresh, "reuse_archive": reuse_archive,
                   "hook_limit": hook_limit, "top_ks": top_ks,
                   "feedback_entries": len(labels)},
        "baseline": {"pool_count": len(before.get("highlights") or []),
                     "pipeline": (before.get("hook_meta") or {}).get("pipeline")},
        "intervention": {"pool_count": len(after.get("highlights") or []),
                         "pipeline": (after.get("hook_meta") or {}).get("pipeline")},
        **cmp_,
    }

    real_import = None
    if apply_real:
        if label_source != "human_annotation":
            print("[feedback-gain] 拒绝把非人工标签写入真实反馈库。")
        else:
            real_import = apply_to_real_store(labels)
            report["real_import"] = real_import
            print(f"[feedback-gain] 已写入真实反馈库：{real_import}")

    EVAL_RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if label_source == "human_annotation":
        out = EVAL_RESULTS / f"feedback_gain_{stamp}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        latest = EVAL_RESULTS / "feedback_gain_latest.json"
        latest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    elif label_source == "ai_draft_unreviewed":
        out = EVAL_RESULTS / f"feedback_gain_aidraft_{stamp}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        latest = None
    else:
        out = EVAL_RESULTS / f"feedback_gain_demo_{stamp}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        latest = None

    print("\n== 结论（实例级回放，非泛化成绩）==")
    for c in report["conclusions"]:
        print(" - " + c)
    print(f"\n[feedback-gain] 报告：{out}")
    if latest:
        print(f"[feedback-gain] 最新副本：{latest}")
    return report, out


def main() -> int:
    ap = argparse.ArgumentParser(description="真实反馈 A/B 回放与钩子增益验证")
    ap.add_argument("--labels", default=str(DEFAULT_LABELS), help="人工标注 JSON")
    ap.add_argument("--project", default=None, help="项目 JSON；默认 projects/ 最新")
    ap.add_argument("--fresh", action=argparse.BooleanOptionalAction, default=True,
                    help="深拷贝中移除存档批次强制全新重算（默认开）")
    ap.add_argument("--reuse-archive", action="store_true",
                    help="走项目当前 hook_current_items 存档复用路径（与 --fresh 互斥）")
    ap.add_argument("--top-k", default=",".join(map(str, DEFAULT_TOP_KS)),
                    help="逗号分隔的 K 列表，默认 10,20,50,100")
    ap.add_argument("--demo", action="store_true",
                    help="无人工标注时用合成标签跑通管线（报告明确标记，禁止当真实增益）")
    ap.add_argument("--apply-real", action="store_true",
                    help="把人工标签写入真实 data/hookfeedback（会先备份；默认只写临时库）")
    ap.add_argument("--accept-ai-draft", action="store_true",
                    help="允许在 human_reviewed=false 时运行 AI 草稿；报告标记为未审核机器草稿")
    args = ap.parse_args()

    top_ks = sorted({int(x) for x in str(args.top_k).split(",") if x.strip()})
    proj_path = Path(args.project) if args.project else newest_project()
    if not proj_path.is_absolute():
        proj_path = (Path.cwd() / proj_path).resolve()
    if not proj_path.exists():
        print(f"项目文件不存在：{proj_path}")
        return 2

    labels_path = Path(args.labels)
    labels: list[dict] = []
    source = "human_annotation"
    load_stats = None
    if labels_path.exists():
        labels, load_stats = load_labels(labels_path)
        print(f"[feedback-gain] 装载标注：{load_stats}")
    elif not args.demo:
        print(f"标签文件不存在：{labels_path}（可先运行 baseline.py --init-labels 生成）")
        return 2

    if not labels and not args.demo:
        print("\n[feedback-gain] 标注文件里没有任何已填写 human_verdict=good/bad 的条目。")
        print("请先编辑：" + str(labels_path))
        print("填好后重新运行本命令；或先用 --demo 跑合成自检（不代表真实增益）。")
        return 2

    # AI 草稿守卫：未人工审核的机器标签默认不得冒充真实反馈
    if load_stats and load_stats.get("ai_draft"):
        if load_stats.get("human_reviewed"):
            source = "human_annotation"
            print("[feedback-gain] AI 草稿已经人工审核（human_reviewed=true），按人工标注出正式报告。")
        elif args.accept_ai_draft:
            source = "ai_draft_unreviewed"
        else:
            print("\n[feedback-gain] 该文件是【未经人工审核的 AI 草稿】（human_reviewed=false）。")
            print("请二选一：")
            print("  1) 打开 " + str(labels_path) + " 逐条审核/修改 human_verdict，")
            print("     然后把顶层 \"human_reviewed\" 改为 true，再重新运行；")
            print("  2) 仅做机制预览：加 --accept-ai-draft（报告明确标记机器草稿，"
                  "不构成真实增益结论，也禁止 --apply-real）。")
            return 2

    if args.demo and not labels:
        # 合成标签需要先跑一次基线池
        proj = json.loads(proj_path.read_text(encoding="utf-8"))
        hook_limit = int(proj.get("hook_limit") or 100)
        base = run_analyze(proj, [], fresh=not args.reuse_archive, hook_limit=hook_limit)
        labels = make_demo_labels(base.get("highlights") or [])
        source = "synthetic_demo"
        if not labels:
            print("基线池为空，无法构造 demo 标签。")
            return 2

    run_round(proj_path, labels, source, fresh=args.fresh, top_ks=top_ks,
              reuse_archive=args.reuse_archive, apply_real=args.apply_real,
              labels_file=labels_path if labels_path.exists() else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
