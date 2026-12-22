"""三段式①：高召回找候选（宽池）。

为什么需要
----------
`tension-v5` 的主池是配额/去重/前段密度/类型轮转层层筛选后的结果，稳定但偏保守：
  · 同一场戏只留一个代表、每集限量、过场沉底——被挤掉的候选里可能真有好钩子；
  · 放宽门槛重判时，"弱悬念 / 情绪暗流 / 纯画面冲击"会重新获得具体类型。

本层不改主池，只做两件事：
  1. 用放宽的类型门槛（L1）重判宽池，找出"低门槛下算钩子、主口径下不算"的候选；
  2. 给出 `recall_reason` 与 `recall_score`，交第二段（观众视角复核）裁决它们是否
     真的该进池——**召回层只负责"捞回来"，不负责"最终入选"**。

设计约束：零额外解码（全部来自已扫描 beats/acts）、默认关闭、可回退。
"""
from __future__ import annotations

from . import analyze as az

# 宽池门槛：主口径的 0.6 倍，下限 0.15，让"弱信号"重新进入具体类型判定。
RELAX_FACTOR = 0.60
RELAX_FLOOR = 0.15
RECALL_VERSION = "recall-v1"

# 捞回意图：给复核层的可读说明
_REASON = {
    "generic": "主口径判过场，低门槛下有弱信号",
    "weak_type": "主口径类型强度略低于门槛",
    "crowded_out": "同场/同集被主池配额挤掉",
}


def relaxed_thresholds() -> dict:
    return {t: max(RELAX_FLOOR, round(v * RELAX_FACTOR, 3))
            for t, v in az.TYPE_THRESH.items()}


def _covered(c: dict, pool: list[dict]) -> bool:
    """这条候选是否已被主池覆盖（同集 + 时间重叠 >50%）。"""
    for p in pool:
        if int(p.get("ep", 0)) != int(c.get("ep", 0)):
            continue
        ov = min(float(p.get("g1", 0)), float(c.get("g1", 0))) - max(
            float(p.get("g0", 0)), float(c.get("g0", 0)))
        if ov > 0.5 * max(0.1, min(float(p.get("g1", 0)) - float(p.get("g0", 0)),
                                   float(c.get("g1", 0)) - float(c.get("g0", 0)))):
            return True
    return False


def recall(wide_pool: list[dict], main_pool: list[dict], ep_count: int) -> dict:
    """从宽池中找出被主池漏掉的候选，低门槛重判并标注召回原因。

    返回 {"recovered": [...], "wide_count": N, "main_count": M, "version": ...}。
    recovered 里的候选带 `recall` 字段（reason / score / type），供复核阶段裁决。
    """
    thr = relaxed_thresholds()
    recovered: list[dict] = []
    for c in wide_pool:
        if _covered(c, main_pool):
            continue
        # 用低门槛重判一份副本，得到"如果放宽，它是什么类型"
        probe = dict(c)
        # 保留原始数据，重判只改副本的类型字段
        try:
            az.classify_candidate(probe, conflict_words=az.LEX_CONFLICT,
                                  reveal_words=az.LEX_REVEAL,
                                  ep_count=ep_count, thresholds=thr)
        except Exception:  # noqa: BLE001 单条重判失败不拖垮召回
            continue
        was_generic = bool(c.get("generic"))
        now_specific = bool(probe.get("types"))
        if not now_specific:
            continue
        # 召回分：低门槛下的主类强度 + 原始排序分的归一项（温和）
        st = float((probe.get("type_scores") or {}).get(probe.get("primary_type"), 0.0))
        raw = float(c.get("score") or 0.0)
        rscore = round(min(1.0, 0.6 * st + 0.4 * min(1.0, raw / 20.0)), 3)
        item = dict(c)
        item.pop("_dyn", None)
        item["recall"] = {
            "reason": (_REASON["generic"] if was_generic else _REASON["weak_type"]),
            "score": rscore,
            "type": probe.get("primary_type"),
            "type_label": probe.get("primary_label"),
            "version": RECALL_VERSION,
        }
        recovered.append(item)
    recovered.sort(key=lambda x: -float((x.get("recall") or {}).get("score", 0.0)))
    return {"recovered": recovered, "wide_count": len(wide_pool),
            "main_count": len(main_pool), "version": RECALL_VERSION}
