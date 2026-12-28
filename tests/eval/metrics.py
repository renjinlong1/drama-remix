"""离线评测指标（纯标准库，零第三方依赖）。

供 tests/eval/baseline.py 与后续人工标注对比使用：
  · CER / WER：OCR 字幕与人工真值的字符级 / 词级编辑距离错误率；
  · 边界 MAE：钩子 / 镜头切点时间边界平均绝对误差（秒）；
  · precision / recall / F1：候选命中评估；
  · Precision@K / MRR：排序质量；
  · 分位数：耗时、分数等分布汇总。

约定：任何空引用 / 空假设都不抛异常，按语义返回 None（未定义）或 0.0。
本文件不以 test_ 开头，不会被 tests/run_all.py 当作用例发现。

直接运行可做最小自检：runtime\\python.exe tests\\eval\\metrics.py
"""
from __future__ import annotations

import re
from statistics import median
from typing import Iterable, Sequence

_WORD_RE = re.compile(r"[A-Za-z0-9']+|[\u4e00-\u9fff]")


# ── 编辑距离类 ────────────────────────────────────────────────────────────

def edit_distance(a: Sequence, b: Sequence) -> int:
    """经典 DP 编辑距离（插入 / 删除 / 替换代价均为 1）。"""
    la, lb = len(a), len(b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ai = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[lb]


def _char_tokens(text: str) -> list[str]:
    """CER 按字符；忽略所有空白（OCR 换行 / 空格不应计入错误）。"""
    return [ch for ch in (text or "") if not ch.isspace()]


def _word_tokens(text: str, lang: str = "mixed") -> list[str]:
    """WER 分词。

    mixed（默认）：英文 / 数字按单词，单个汉字各算一个 token（中文没有空格分词，
    按字计与 CER 高度相关但仍保留“词级”口径，便于英文短剧字幕）。
    whitespace：严格按空白 split。
    """
    text = (text or "").lower()
    if lang == "whitespace":
        return [w for w in text.split() if w]
    return _WORD_RE.findall(text)


def cer(reference: str, hypothesis: str) -> float | None:
    """字符错误率 = 编辑距离 / 参考字符数。参考为空时未定义 → None。"""
    ref = _char_tokens(reference or "")
    hyp = _char_tokens(hypothesis or "")
    if not ref:
        return 0.0 if not hyp else None
    return edit_distance(ref, hyp) / len(ref)


def wer(reference: str, hypothesis: str, lang: str = "mixed") -> float | None:
    """词错误率 = 词级编辑距离 / 参考词数。参考为空时未定义 → None。"""
    ref = _word_tokens(reference or "", lang)
    hyp = _word_tokens(hypothesis or "", lang)
    if not ref:
        return 0.0 if not hyp else None
    return edit_distance(ref, hyp) / len(ref)


def corpus_cer(pairs: Iterable[tuple[str, str]]) -> float | None:
    """语料级 CER：总编辑距离 / 总参考字符数（而非各句 CER 的算术平均）。"""
    total_dist = 0
    total_ref = 0
    for ref, hyp in pairs:
        r = _char_tokens(ref or "")
        if not r:
            continue
        total_dist += edit_distance(r, _char_tokens(hyp or ""))
        total_ref += len(r)
    return total_dist / total_ref if total_ref else None


def corpus_wer(pairs: Iterable[tuple[str, str]], lang: str = "mixed") -> float | None:
    """语料级 WER：总编辑距离 / 总参考词数。"""
    total_dist = 0
    total_ref = 0
    for ref, hyp in pairs:
        r = _word_tokens(ref or "", lang)
        if not r:
            continue
        total_dist += edit_distance(r, _word_tokens(hyp or "", lang))
        total_ref += len(r)
    return total_dist / total_ref if total_ref else None


# ── 时间边界类 ────────────────────────────────────────────────────────────

def boundary_mae(ref_times: Sequence[float], hyp_times: Sequence[float]) -> float | None:
    """两组一一对应的时间边界平均绝对误差（秒）。长度不一致按较短对齐；空 → None。"""
    n = min(len(ref_times), len(hyp_times))
    if n == 0:
        return None
    return sum(abs(float(ref_times[i]) - float(hyp_times[i])) for i in range(n)) / n


def match_boundaries(ref: Sequence[float], hyp: Sequence[float],
                     tolerance: float = 0.5) -> dict:
    """容忍窗口内的最近邻边界匹配（每个预测最多匹配一个参考）。

    返回 {matched, precision, recall, f1, mae, tolerance}：
      · 参考边界被某个预测在 ±tolerance 秒内覆盖算召回；
      · 预测边界能匹配某个未占用参考算精确；
      · mae 只统计成功匹配对的绝对误差。
    """
    ref_s = sorted(float(x) for x in ref)
    hyp_s = sorted(float(x) for x in hyp)
    used_ref: set[int] = set()
    errors: list[float] = []
    tp = 0
    for h in hyp_s:
        best_j, best_err = -1, tolerance + 1e-9
        for j, r in enumerate(ref_s):
            if j in used_ref:
                continue
            err = abs(r - h)
            if err <= tolerance and err < best_err:
                best_j, best_err = j, err
        if best_j >= 0:
            used_ref.add(best_j)
            errors.append(best_err)
            tp += 1
    fp = len(hyp_s) - tp
    fn = len(ref_s) - tp
    p = tp / (tp + fp) if tp + fp else 0.0
    rcl = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * rcl / (p + rcl) if p + rcl > 0 else 0.0
    return {"matched": tp, "precision": round(p, 4), "recall": round(rcl, 4),
            "f1": round(f1, 4), "mae": round(sum(errors) / len(errors), 4) if errors else None,
            "tolerance": tolerance, "fp": fp, "fn": fn}


# ── 分类 / 排序类 ──────────────────────────────────────────────────────────

def prf(tp: int, fp: int, fn: int) -> dict:
    """由混淆计数算 precision / recall / f1；零分母按 0.0。"""
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    return {"tp": tp, "fp": fp, "fn": fn,
            "precision": round(p, 4), "recall": round(r, 4), "f1": round(f1, 4)}


def precision_at_k(ranked_items: Sequence, relevant: set, k: int) -> float | None:
    """前 K 个结果中相关项占比。k<=0 或列表为空 → None。"""
    if k <= 0:
        return None
    top = list(ranked_items)[:k]
    if not top:
        return None
    rel = {x for x in top if x in relevant}
    return len(rel) / len(top)


def recall_at_k(ranked_items: Sequence, relevant: set, k: int) -> float | None:
    """前 K 个结果覆盖全部相关项的比例。相关集合为空 → None。"""
    if not relevant:
        return None
    top = set(list(ranked_items)[:k])
    return len(top & set(relevant)) / len(relevant)


def mrr(rank_lists: Sequence[Sequence]) -> float | None:
    """平均倒数排名。每个元素是一条查询的有序相关性布尔序列（或 item 序列 + relevant）。

    用法一：mrr([[False, True], [True]]) → (1/2 + 1)/2 = 0.75
    无查询 → None；单查询无命中 → 0.0。
    """
    if not rank_lists:
        return None
    rrs: list[float] = []
    for flags in rank_lists:
        rr = 0.0
        for i, flag in enumerate(flags, 1):
            if flag:
                rr = 1.0 / i
                break
        rrs.append(rr)
    return sum(rrs) / len(rrs)


# ── 分布类 ────────────────────────────────────────────────────────────────

def quantiles(values: Sequence[float],
               qs: Sequence[float] = (0.5, 0.9, 0.95, 0.99)) -> dict:
    """返回 min/p50/mean/p90/p95/p99/max/n；空输入返回 {"n": 0}。"""
    xs = sorted(float(v) for v in values if v is not None)
    if not xs:
        return {"n": 0}

    def pick(q: float) -> float:
        if len(xs) == 1:
            return xs[0]
        pos = q * (len(xs) - 1)
        lo = int(pos)
        hi = min(lo + 1, len(xs) - 1)
        frac = pos - lo
        return xs[lo] * (1 - frac) + xs[hi] * frac

    out = {"n": len(xs), "min": round(xs[0], 3), "max": round(xs[-1], 3),
           "mean": round(sum(xs) / len(xs), 3), "median": round(median(xs), 3)}
    for q in qs:
        out[f"p{round(q * 100):g}"] = round(pick(q), 3)
    return out


# ── 最小自检 ───────────────────────────────────────────────────────────────

def _selftest() -> int:
    assert edit_distance("kitten", "sitting") == 3
    assert cer("你好世界", "你好") == 0.5
    assert cer("abc", "") == 1.0
    assert cer("", "") == 0.0
    assert cer("", "a") is None
    assert abs(wer("hello world", "hello word") - 0.5) < 1e-9
    assert abs(boundary_mae([1.0, 2.0], [1.2, 1.8]) - 0.2) < 1e-9
    assert boundary_mae([], [1.0]) is None
    m = match_boundaries([1.0, 2.0], [1.1, 5.0], tolerance=0.2)
    assert m["matched"] == 1 and m["fp"] == 1 and m["fn"] == 1
    assert prf(1, 1, 1)["f1"] == 0.5
    assert precision_at_k(["a", "b", "c"], {"a", "c"}, 2) == 0.5
    assert recall_at_k(["a", "b"], {"a", "c"}, 2) == 0.5
    assert abs(mrr([[False, True], [True]]) - 0.75) < 1e-9
    q = quantiles([1, 2, 3, 4])
    assert q["n"] == 4 and q["median"] == 2.5
    print("metrics self-test OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
