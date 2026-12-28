"""三段式②：按观众视角复核（会不会划走）。

为什么需要
----------
主池的 `rank_score` 回答"这条符不符合钩子的类型定义"，观众视角回答另一个问题：
"把这条放在开头 3 秒，观众会不会停下来看"。两者正交——规则判定为"台词冲突"
的未必抓人（"你算什么东西"天天有），被判过场的反而可能留了巨大悬念。

三维打分（0~1）
--------------
  · curiosity  好奇缺口：留了没答的问题 / 身份未揭 / 话没说完
  · impact     即时冲击：开场 3 秒有动作、爆发、情绪拐点、语速骤升
  · info       信息密度：这条让人设 / 关系 / 冲突推进多少

裁决（verdict）
--------------
  keep    加权分 ≥ keep_line，或命中 good 样本 → 提权进池
  demote  介于 drop_line 与 keep_line → 留池但沉底
  drop    低于 drop_line，或命中 bad 样本 → 剔除

两条通路：默认本地代理 judge（零依赖、离线）；可选 LLM judge（复用 hooksem 注入），
失败自动降级到本地代理，不破坏主流程。**只改排序与入选，不改类型判定。**
"""
from __future__ import annotations

from . import analyze as az

REVIEW_VERSION = "review-v1"
KEEP_LINE = 0.58
DROP_LINE = 0.30
WEIGHTS = {"curiosity": 0.38, "impact": 0.34, "info": 0.28}
MAX_WEIGHT = 1.0  # 复核分对排序分的加成上限


def enabled(cfg) -> bool:
    if not cfg:
        return False
    if isinstance(cfg, dict):
        return bool(cfg.get("enabled", True))
    return True


def _clamp01(x) -> float:
    return round(min(1.0, max(0.0, float(x or 0.0))), 3)


def local_score(c: dict) -> dict:
    """本地代理 judge：从已有信号映射三维观众分（零依赖、可解释）。"""
    sig = c.get("signals") or {}
    dyn = {k[4:]: float(v or 0.0) for k, v in sig.items() if k.startswith("dyn_")}
    # 好奇：悬念上下文 + 信息缺口 + 未答问题
    curiosity = _clamp01(1.5 * float(sig.get("suspctx") or 0.0)
                         + 0.5 * float(sig.get("suspense") or 0.0)
                         + 0.3 * float(c.get("susp") or 0.0))
    # 即时冲击：声音/画面冲击 + 动态爆发 + 情绪转向 + 对峙
    impact = _clamp01(0.9 * float(sig.get("intensity") or 0.0)
                      + 0.7 * float(sig.get("audio") or 0.0)
                      + 1.2 * dyn.get("onset", 0.0)
                      + 0.6 * dyn.get("dynamic", 0.0)
                      + 0.8 * float(sig.get("turn") or 0.0)
                      + 0.7 * float(sig.get("confront") or 0.0)
                      + 0.5 * float(c.get("_burst") or 0.0))
    # 信息密度：冲突台词 + 身份揭晓 + 情绪浓度 + 权力/升级结构
    info = _clamp01(0.9 * float(sig.get("dialog") or 0.0)
                    + 1.0 * float(sig.get("reveal") or 0.0)
                    + 0.7 * float(sig.get("emotion") or 0.0)
                    + 0.4 * float(sig.get("power") or 0.0)
                    + 0.4 * float(sig.get("escalation") or 0.0)
                    + 0.3 * dyn.get("cutpace", 0.0))
    total = round(sum(WEIGHTS[k] * v for k, v in
                      (("curiosity", curiosity), ("impact", impact), ("info", info))), 3)
    return {"curiosity": curiosity, "impact": impact, "info": info,
            "total": total, "source": "local"}


def _merge(c: dict) -> dict:
    """复核三维分 → 裁决 + 排序加成（不改类型字段）。"""
    r = dict(c.get("_review") or {})
    total = float(r.get("total") or 0.0)
    feedback = c.get("_feedback") or {}
    forced = feedback.get("verdict")
    if forced == "good":
        verdict = "keep"
    elif forced == "bad":
        verdict = "drop"
    elif total >= KEEP_LINE:
        verdict = "keep"
    elif total < DROP_LINE:
        verdict = "drop"
    else:
        verdict = "demote"
    r["verdict"] = verdict
    if forced in ("good", "bad"):
        r["forced_by"] = "feedback"
    # 排序加成：keep 提权、drop 剔除、demote 轻降
    c["review"] = r
    if verdict == "keep":
        c["score"] = round(float(c.get("score") or 0.0) + MAX_WEIGHT * total, 2)
    elif verdict == "demote":
        c["score"] = round(float(c.get("score") or 0.0) - 0.3 * MAX_WEIGHT, 2)
    return verdict


def review(cands: list[dict], judge=None, cfg=None, feedback=None) -> dict:
    """对候选做观众视角复核：本地代理 / 可选 LLM；失败降级；反馈强制裁决。

    `judge` 为可选回调：`judge(lines: list[str]) -> list[dict]`，返回
    {"curiosity","impact","info"} 三字段，长度同输入。任何异常都退回本地代理。
    """
    stat = {"enabled": bool(cands), "judged": 0, "failed": 0,
            "keep": 0, "demote": 0, "drop": 0, "version": REVIEW_VERSION}
    if not cands:
        return stat

    judge_results = None
    if judge is not None and enabled(cfg):
        try:
            lines = [(c.get("_focus") or c.get("text") or "").strip()[:180] for c in cands]
            judge_results = judge(lines)
            if not isinstance(judge_results, list):
                judge_results = None
        except Exception:  # noqa: BLE001 失败降级到本地代理
            stat["failed"] = len(cands)
            judge_results = None

    for i, c in enumerate(cands):
        if judge_results is not None and i < len(judge_results) and isinstance(judge_results[i], dict):
            jr = judge_results[i]
            try:
                cu, im, inf = (_clamp01(jr.get("curiosity")), _clamp01(jr.get("impact")),
                               _clamp01(jr.get("info")))
            except Exception:  # noqa: BLE001
                cu, im, inf = (0.0, 0.0, 0.0)
            total = round(sum(WEIGHTS[k] * v for k, v in
                              (("curiosity", cu), ("impact", im), ("info", inf))), 3)
            c["_review"] = {"curiosity": cu, "impact": im, "info": inf,
                            "total": total, "source": "judge"}
            stat["judged"] += 1
        else:
            c["_review"] = local_score(c)
        # 反馈样本按 hook_key 注入强制裁决
        if feedback is not None:
            key = az.hook_key(c)
            c["_feedback"] = feedback.get(key) or {}
        v = _merge(c)
        stat[v] = stat.get(v, 0) + 1
    return stat


def filtered(cands: list[dict]) -> list[dict]:
    """剔除裁决为 drop 的候选（keep/demote 保留，由排序决定先后）。"""
    return [c for c in cands if (c.get("review") or {}).get("verdict") != "drop"]


# 用户显式 good 样本对主池候选的提权幅度，与 _merge() 中 keep 的加分上限同量级
FEEDBACK_GOOD_BOOST = MAX_WEIGHT


def apply_feedback(cands: list[dict], feedback: dict | None) -> dict:
    """只应用用户 good/bad 样本的强制裁决，不跑三维评分、不改钩子类型。

    与 review() 的区别：review() 会重算本地/LLM 观众分并按分数改 score，
    适合召回小池；全量主池直接调 review() 会整体扰动既有排序。这里只做
    反馈收口，保证「无反馈时候选对象零改动」。

    幂等：同一次流水线里 review() 已对召回候选按 feedback 加过分（候选带
    review.forced_by == "feedback"），本函数不会对其重复加分。

    返回 {"applied","good","bad"}。
    """
    stat = {"applied": 0, "good": 0, "bad": 0}
    if not cands or not feedback:
        return stat
    for c in cands:
        try:
            key = az.hook_key(c)
        except Exception:  # noqa: BLE001 脏候选不应中断整池收口
            continue
        fb = feedback.get(key)
        if not isinstance(fb, dict):
            continue
        verdict = fb.get("verdict")
        if verdict not in ("good", "bad"):
            continue
        stat["applied"] += 1
        c["_feedback"] = fb
        rv = dict(c.get("review") or {})
        already_forced = rv.get("forced_by") == "feedback" or bool(c.get("_feedback_applied"))
        rv["forced_by"] = "feedback"
        if verdict == "bad":
            rv["verdict"] = "drop"
            c["review"] = rv
            c["_feedback_applied"] = True
            stat["bad"] += 1
        else:
            rv["verdict"] = "keep"
            c["review"] = rv
            if not already_forced:
                c["score"] = round(float(c.get("score") or 0.0) + FEEDBACK_GOOD_BOOST, 2)
            c["_feedback_applied"] = True
            stat["good"] += 1
    return stat


def apply_and_filter(cands: list[dict], feedback: dict | None) -> tuple[list[dict], dict]:
    """apply_feedback + 统一剔除 drop 候选。返回 (保留候选, 统计含 dropped)。"""
    stat = apply_feedback(cands, feedback)
    kept = [c for c in cands if (c.get("review") or {}).get("verdict") != "drop"]
    stat["dropped"] = len(cands) - len(kept)
    return kept, stat
