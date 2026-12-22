"""三段式③：误判样本回流与迭代（好钩子 / 坏钩子）。

闭环
----
  · 漏抓（good）：本该是钩子却没进池 → 标记后，复核阶段强制 keep，
    并计入召回增益统计。
  · 误判（bad）：不是钩子却进了池 → 标记后，复核阶段强制 drop，
    并计入误判率统计。
  · 样本落盘、带版本、可去重可清空；`report()` 输出 A/B 对比所需的指标。

样本只影响**运行时的复核裁决与排序校准**，不自动改规则代码、不碰类型字段，
因此可解释、可回退、无副作用。默认关闭三段式时读取也不影响主流程。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "hookfeedback"
SAMPLES_FILE = STORE / "samples.json"
VERSION = "feedback-v1"
_LOCK = threading.Lock()

_VALID = {"good", "bad"}


def _load() -> dict:
    try:
        d = json.loads(SAMPLES_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 损坏当空
        return {}


def _save(samples: dict) -> None:
    try:
        STORE.mkdir(parents=True, exist_ok=True)
        tmp = SAMPLES_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(samples, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, SAMPLES_FILE)
    except OSError:  # noqa: BLE001 写失败不影响主流程
        pass


def key_of(ep, g0) -> str:
    """与 analyze.hook_key 同一格式：集号@全局秒数（保留 1 位小数）。

    必须与候选的 hook_key 一致，否则反馈索引按 key 查不到，强制裁决失效。
    """
    return f"{int(ep)}@{float(g0):.1f}"


def add(ep, g0, verdict: str, *, reason: str = "", text: str = "") -> dict:
    """登记一条误判样本。verdict: good（漏抓）/ bad（误判）。"""
    verdict = str(verdict or "").strip().lower()
    if verdict not in _VALID:
        raise ValueError("verdict 必须是 good 或 bad")
    key = key_of(ep, g0)
    with _LOCK:
        samples = _load()
        samples[key] = {
            "key": key, "verdict": verdict,
            "reason": str(reason or "")[:60], "text": str(text or "")[:120],
            "version": VERSION, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save(samples)
    return samples[key]


def remove(ep, g0) -> bool:
    key = key_of(ep, g0)
    with _LOCK:
        samples = _load()
        if key not in samples:
            return False
        samples.pop(key, None)
        _save(samples)
    return True


def all_samples() -> dict:
    return _load()


def clear() -> int:
    with _LOCK:
        n = len(_load())
        try:
            if SAMPLES_FILE.exists():
                SAMPLES_FILE.unlink()
        except OSError:
            pass
    return n


def index() -> dict:
    """给复核阶段用的 {hook_key: {verdict}} 索引。"""
    return {k: {"verdict": v.get("verdict")} for k, v in _load().items()}


def report(before: dict, after: dict) -> dict:
    """A/B 对比报告：召回增益、误判率、样本分布。

    before/after 各含 {"recalled": [key...], "in_pool": [key...]}。
    """
    b_rec, a_rec = set(before.get("recalled") or []), set(after.get("recalled") or [])
    b_pool, a_pool = set(before.get("in_pool") or []), set(after.get("in_pool") or [])
    samples = _load()
    good = {k for k, v in samples.items() if v.get("verdict") == "good"}
    bad = {k for k, v in samples.items() if v.get("verdict") == "bad"}
    return {
        "version": VERSION,
        "sample_count": len(samples),
        "good_samples": len(good), "bad_samples": len(bad),
        "recall_gain": len(a_rec - b_rec),
        "good_recovered": len(good & a_rec),
        "bad_removed": len(bad - a_pool),
        "pool_before": len(b_pool), "pool_after": len(a_pool),
        "summary": (f"新增召回 {len(a_rec - b_rec)} 条，"
                    f"good 样本命中 {len(good & a_rec)}/{max(1, len(good))}，"
                    f"bad 样本剔除 {len(bad - a_pool)}/{max(1, len(bad))}"),
    }


def stats() -> dict:
    samples = _load()
    good = sum(1 for v in samples.values() if v.get("verdict") == "good")
    return {"entries": len(samples), "good": good,
            "bad": len(samples) - good, "version": VERSION,
            "file": str(SAMPLES_FILE)}
