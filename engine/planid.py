"""方案识别：判断一个剪辑方案是「混剪」还是「普通剪辑」，以及是「原创 / 派生 / 重复」。

为什么单独一层：混剪、顺剪、高光在数据结构上都是「一串 (集号, 起止) 区间」，
生成端知道自己是哪一种（mode 字段），但**拿到别人给的方案、或从成片回推的方案**
时 mode 不可信。这里只用方案自身的可观测特征判定，并给出置信度与逐条依据。

判定分两个正交的轴，而不是一个四选一标签：
  · 结构轴：混剪方案 / 普通剪辑（顺剪·集锦）
  · 原创轴：原创 / 派生 / 重复（与参照方案的重合度）
把「原创」和「混剪」放进同一个单标签里会产生不可判定的组合（原创的混剪？
重复的顺剪？），所以主标签取结构轴，重复时覆盖为「重复内容」，原创性单独输出。

适用范围（明确边界）：
  · 输入是**方案**（segments 列表），可以是本工具生成的，也可以是手写 / 外部导入；
  · 需要至少 2 个有效片段；只有 1 段时无法判断结构，返回 low_confidence 并说明；
  · 重复判定需要参照方案（refs）；没有参照时 originality 为 unknown，不臆断；
  · 不分析成片文件的画面/音频指纹——那需要镜头边界与音频指纹，属于另一条链路。
"""
from __future__ import annotations

from . import project as proj_mod

# 判定口径版本：字段契约不变，规则调整时递增，便于回查历史结果
PLAN_ID_VER = "planid-v1"

MIN_SEGMENTS = 2
CONTIG_TOL = 0.45          # 相邻两段首尾相差 ≤0.45 秒视为"接着播"
SHORT_SEG = 8.0            # ≤8 秒算碎切
DUP_IOU = 0.75             # 覆盖区间重合 ≥75% 且总时长接近 → 重复
DERIVE_IOU = 0.35          # 35%~75% → 派生

STRUCT_LABEL = {"remix": "混剪方案", "linear": "普通剪辑", "unknown": "无法判断"}
NOVELTY_LABEL = {"original": "原创", "derivative": "派生", "duplicate": "重复",
                 "unknown": "未知"}


def _seg_range(s: dict) -> tuple[int, float, float] | None:
    """把不同生成器的段落归一成 (集号, 起点, 终点)；字段缺失或非法就跳过。"""
    try:
        ep = int(s.get("ep") or s.get("ep_idx") or 0)
        t0 = float(s.get("g0", s.get("start", 0.0)) or 0.0)
        t1 = float(s.get("g1", s.get("end", 0.0)) or 0.0)
    except (TypeError, ValueError):
        return None
    if ep <= 0 or t1 <= t0:
        return None
    return ep, round(t0, 3), round(t1, 3)


def _segments(plan: dict) -> list[tuple[int, float, float]]:
    out = []
    for s in (plan or {}).get("segments") or []:
        r = _seg_range(s if isinstance(s, dict) else {})
        if r:
            out.append(r)
    return out


def features(plan: dict, project: dict | None = None) -> dict:
    """从方案本身提取可解释特征；所有比值都做了 0 除保护。"""
    segs = _segments(plan)
    n = len(segs)
    if not n:
        return {"segments": 0, "valid": False}

    dur = [t1 - t0 for _, t0, t1 in segs]
    total = round(sum(dur), 2)
    eps = [ep for ep, _, _ in segs]
    uniq_eps = sorted(set(eps))
    ep_span = (uniq_eps[-1] - uniq_eps[0] + 1) if uniq_eps else 0

    # 接缝：首尾相接 = 连续顺接；否则是跳切。
    # 两类时间轴都要认：
    #   · g0/g1（全局秒）——跨集也能直接比，a1 与 b0 应当接上；
    #   · start/end（集内秒）——同集直接比，换集时下一段从 0 附近开始也算顺接。
    contig = 0
    for (e1, _, a1), (e2, b0, _) in zip(segs, segs[1:]):
        if abs(b0 - a1) <= CONTIG_TOL:
            contig += 1
        elif e2 == e1 + 1 and b0 <= 1.0:
            contig += 1
    seams = max(1, n - 1)
    contig_ratio = round(contig / seams, 3)

    # 时间顺序：按 (集号, 起点) 排完是否还是原顺序
    ordered = sorted(range(n), key=lambda i: (segs[i][0], segs[i][1]))
    order_violation = sum(1 for i, j in enumerate(ordered) if i != j)

    short = sum(1 for d in dur if d <= SHORT_SEG)
    med = sorted(dur)[n // 2]
    per_ep: dict[int, int] = {}
    for ep in eps:
        per_ep[ep] = per_ep.get(ep, 0) + 1

    # 覆盖密度：成片总时长 / 跨集的实际墙钟跨度（拿不到项目总长时用集数估）
    wall = 0.0
    if project and project.get("episodes"):
        try:
            first = proj_mod.ep_by_idx(project, min(uniq_eps))
            last = proj_mod.ep_by_idx(project, max(uniq_eps))
            wall = max(1.0, (last["offset"] + last["dur"]) - first["offset"])
        except (KeyError, TypeError):
            wall = 0.0
    if wall <= 0:
        wall = max(1.0, ep_span * 90.0)
    density = round(total / wall, 3)

    meta = plan or {}
    has_topic = bool(str(meta.get("topic") or "").strip())
    has_style = bool(str(meta.get("style") or "").strip())
    has_trans = str(meta.get("transition") or "") in ("auto", "soft", "cut")
    has_relevance = any(isinstance(s, dict) and "relevance" in s
                        for s in (meta.get("segments") or []))
    has_fade = any(isinstance(s, dict) and (s.get("fade_in") or s.get("fade_out"))
                   for s in (meta.get("segments") or []))
    style_meta = 1.0 if (has_topic or has_style or has_trans) else 0.0

    return {
        "valid": True,
        "segments": n,
        "episodes": len(uniq_eps),
        "ep_span": ep_span,
        "total": total,
        "mean_dur": round(total / n, 2),
        "median_dur": round(med, 2),
        "short_ratio": round(short / n, 3),
        "contig_ratio": contig_ratio,
        "seams": seams,
        "segs_per_ep": round(n / max(1, len(uniq_eps)), 2),
        "max_per_ep": max(per_ep.values()) if per_ep else 0,
        "coverage_density": density,
        "order_violation": order_violation,
        "style_meta": style_meta,
        "relevance_meta": 1.0 if has_relevance else 0.0,
        "fade": 1.0 if has_fade else 0.0,
    }


def _structure(f: dict) -> tuple[str, float, list[dict]]:
    """结构判定：混剪 vs 普通剪辑，返回 (kind, confidence, reasons)。"""
    reasons: list[dict] = []
    if f["segments"] < MIN_SEGMENTS:
        return "unknown", 0.2, [{"code": "too_few", "weight": 1.0,
                                 "text": "只有 1 段，结构上无法区分顺剪与混剪"}]

    # 混剪证据（每项 0~1，加权后归一）
    r_ep = min(1.0, (f["episodes"] - 1) / 4.0)                 # 跨 5 集以上满分
    r_short = f["short_ratio"]                                  # 碎切比例
    r_jump = 1.0 - f["contig_ratio"]                            # 跳切比例
    r_meta = f["style_meta"] * 0.6 + f["relevance_meta"] * 0.4  # 主题 / 相关度元数据
    r_seg_ep = min(1.0, (f["segs_per_ep"] - 1) / 1.5)           # 每集多段
    # 只有 8 秒以内的平均段长才算"碎切"；集锦的段通常 10~25 秒，
    # 光靠"跨很多集 + 全是跳切"会把高光集锦也判成混剪，所以段长权重最高。
    r_brief = max(0.0, min(1.0, (12.0 - f["mean_dur"]) / 8.0))

    mix = (0.32 * r_short + 0.18 * r_seg_ep + 0.18 * r_meta
           + 0.12 * r_jump + 0.10 * r_ep + 0.10 * r_brief)

    # 普通剪辑证据：连续顺接、每集一段、段长较长
    l_contig = f["contig_ratio"]
    l_one = 1.0 if f["max_per_ep"] <= 1 else max(0.0, 1.0 - (f["max_per_ep"] - 1) * 0.4)
    l_long = 1.0 - min(1.0, f["short_ratio"] * 1.2)
    lin = 0.5 * l_contig + 0.3 * l_one + 0.2 * l_long

    # 边界条件（先于打分判断）：长段 + 少碎切 = 集锦式取段，不是碎切重组。
    # 高光集锦同样「跨很多集、几乎全跳切」，只看这两项会误判成混剪；
    # 段长是两者最稳定的区别：集锦 10~25 秒一段，混剪普遍 3~8 秒。
    if f["mean_dur"] >= 10.0 and f["short_ratio"] <= 0.35 and f["episodes"] >= 2:
        kind = "linear"
        score = 0.55 + 0.30 * min(1.0, (f["mean_dur"] - 10.0) / 15.0)
        if f["contig_ratio"] >= 0.75:
            why = f"{f['contig_ratio']:.0%} 的接缝首尾相接，是连续顺剪"
        else:
            why = "属于集锦式取段而非碎切重组"
        reasons.append({"code": "long_takes", "weight": round(score, 2),
                        "text": f"平均段长 {f['mean_dur']:.1f} 秒、{SHORT_SEG:.0f} 秒内短段仅 "
                                f"{f['short_ratio']:.0%}，{why}"})
        return kind, round(min(0.95, score), 3), reasons

    if mix >= 0.55 and mix - lin >= 0.10:
        kind, score = "remix", mix
    elif lin >= 0.55 and lin - mix >= 0.10:
        kind, score = "linear", lin
    else:
        kind, score = ("remix" if mix > lin else "linear"), max(mix, lin)
        reasons.append({"code": "close_call", "weight": 0.0,
                        "text": f"两类得分接近（混剪 {mix:.2f} / 普通 {lin:.2f}），按较高者判定"})

    if f["episodes"] >= 3:
        reasons.append({"code": "multi_episode", "weight": round(r_ep, 2),
                        "text": f"跨 {f['episodes']} 集取段"})
    if f["short_ratio"] >= 0.5:
        reasons.append({"code": "short_segments", "weight": round(r_short, 2),
                        "text": f"{f['short_ratio']:.0%} 的段不长于 {SHORT_SEG:.0f} 秒"})
    if f["contig_ratio"] <= 0.5 and f["segments"] >= 4:
        reasons.append({"code": "non_contiguous", "weight": round(r_jump, 2),
                        "text": f"{1 - f['contig_ratio']:.0%} 的接缝是跳切（不接着上一段播）"})
    if f["mean_dur"] <= 8.0:
        reasons.append({"code": "brief", "weight": round(r_brief, 2),
                        "text": f"平均段长 {f['mean_dur']:.1f} 秒，属于碎切重组"})
    if f["segs_per_ep"] >= 2:
        reasons.append({"code": "multi_per_episode", "weight": round(r_seg_ep, 2),
                        "text": f"平均每集取 {f['segs_per_ep']:.1f} 段"})
    if f["style_meta"] or f["relevance_meta"]:
        bits = []
        if f["style_meta"]:
            bits.append("主题/风格/转场")
        if f["relevance_meta"]:
            bits.append("相关度评分")
        reasons.append({"code": "meta", "weight": round(r_meta, 2),
                        "text": "方案带" + "、".join(bits) + "字段（多信号挑选的痕迹）"})
    if kind == "linear":
        reasons.append({"code": "contiguous", "weight": round(l_contig, 2),
                        "text": f"{f['contig_ratio']:.0%} 的接缝首尾相接，属于连续顺接"})
        if f["max_per_ep"] <= 1:
            reasons.append({"code": "one_per_episode", "weight": 1.0,
                            "text": "每集只取一段，符合顺剪/集锦的取法"})
    return kind, round(min(0.97, 0.35 + 0.62 * score), 3), reasons


def _overlap(a: list[tuple[int, float, float]], b: list[tuple[int, float, float]]) -> float:
    """两套方案的覆盖重合度：交集时长 / 较短一套的总时长（0~1）。"""
    if not a or not b:
        return 0.0

    def total(x):
        return sum(t1 - t0 for _, t0, t1 in x)

    inter = 0.0
    for ep1, a0, a1 in a:
        for ep2, b0, b1 in b:
            if ep1 != ep2:
                continue
            inter += max(0.0, min(a1, b1) - max(a0, b0))
    return round(inter / max(1e-6, min(total(a), total(b))), 3)


def _originality(segs, refs: list[dict] | None) -> tuple[str, float, list[dict], dict]:
    reasons: list[dict] = []
    if not refs:
        return "unknown", 0.4, [{"code": "no_refs", "weight": 0.0,
                                 "text": "没有参照方案，无法判断是否重复（不臆断）"}], {}
    best_ratio, best_name = 0.0, ""
    for r in refs:
        if not isinstance(r, dict):
            continue
        rs = _segments(r)
        if not rs:
            continue
        ov = _overlap(segs, rs)
        if ov > best_ratio:
            best_ratio, best_name = ov, str(r.get("name") or r.get("title") or "参照方案")
    detail = {"duplicate_ratio": best_ratio, "ref": best_name}
    if best_ratio >= DUP_IOU:
        return "duplicate", round(min(0.97, 0.55 + 0.45 * best_ratio), 3), [
            {"code": "duplicate", "weight": best_ratio,
             "text": f"与「{best_name}」的覆盖区间重合 {best_ratio:.0%}"}], detail
    if best_ratio >= DERIVE_IOU:
        return "derivative", round(0.45 + 0.35 * best_ratio, 3), [
            {"code": "derivative", "weight": best_ratio,
             "text": f"与「{best_name}」重合 {best_ratio:.0%}，属于改写而非照搬"}], detail
    return "original", round(min(0.95, 0.72 + 0.2 * (1 - best_ratio)), 3), [
        {"code": "original", "weight": 1 - best_ratio,
         "text": f"与参照方案最大重合 {best_ratio:.0%}，选段基本不重复"}], detail


def identify(plan: dict, *, refs: list[dict] | None = None,
             project: dict | None = None) -> dict:
    """识别一个方案：结构（混剪/普通剪辑）+ 原创性（原创/派生/重复）。

    返回结构化的结果、置信度与逐条依据；任何输入异常都返回 ok=False 而不是抛错，
    调用方（接口 / 界面）不需要再包一层 try。
    """
    if not isinstance(plan, dict):
        return {"ok": False, "error": "输入不是方案对象", "ver": PLAN_ID_VER}
    segs = _segments(plan)
    if not segs:
        return {"ok": False, "error": "方案里没有可用的片段（需要 ep + 起止时间）",
                "ver": PLAN_ID_VER}
    f = features(plan, project)
    kind, conf, reasons = _structure(f)
    nov, nconf, nreasons, detail = _originality(segs, refs)

    label = "重复内容" if nov == "duplicate" else STRUCT_LABEL.get(kind, "无法判断")
    badges = [STRUCT_LABEL.get(kind, "无法判断")]
    if nov == "original":
        badges.append("原创方案")
    elif nov == "duplicate":
        badges.append("重复内容")
    elif nov == "derivative":
        badges.append("派生方案")

    return {
        "ok": True,
        "ver": PLAN_ID_VER,
        "label": label,
        "confidence": round(min(conf, nconf if nov != "unknown" else conf), 3),
        "badges": badges,
        "structure": {"kind": kind, "label": STRUCT_LABEL.get(kind, "无法判断"),
                      "confidence": conf, "reasons": reasons},
        "originality": {"kind": nov, "label": NOVELTY_LABEL.get(nov, "未知"),
                        "confidence": nconf, "reasons": nreasons, **detail},
        "features": f,
        "scope": "按方案结构识别；不含成片画面/音频指纹比对",
    }
