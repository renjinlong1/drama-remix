"""高光集锦的叙事节奏编排（可选模式，story_mode=on 时启用）。

设计目标：把"按分数选片 + 按集数时间排序"的朴素拼接，升级为有开场钩子、
有段落层次、有能量曲线的引流短片。只重新排列**已经选好的片段**并给开场段
挑最强钩子，不新增识别、不改片段内容、不碰渲染。

关键契约：
- 输入的 segments 是 hlcut 已选好的片段列表（含 ep/g0/g1/dur/score 与类型信号）；
- 输出仍是同样的片段对象列表（保持 id/keep 等字段），只是顺序不同、开场段被替换；
- 段落边界与钩子分写进 plan["rhythm"]，供前端展示，不影响 render。

排序策略（不破坏同集不重叠）：
1. 开场：从全片按"钩子分"取最强一段，并把它的起点挪到冲击峰值（前 3 秒抓人）；
2. 主体：按五段式（铺垫/升级/高潮/收尾）分配时间预算，段内按能量波浪排布；
3. 类型交替：连续两段尽量不同 primary_type，避免"连着 5 段台词冲突"的疲劳；
4. end_clip 永远最后，不参与重排。
"""
from __future__ import annotations

import math
from collections import Counter

# 五段式在"去掉开场钩子与结尾"之后的可分配占比
SECTIONS = (
    ("setup", "悬念铺垫", 0.16),
    ("rise", "冲突升级", 0.40),
    ("climax", "情感高潮", 0.35),
    ("settle", "张力回落", 0.09),
)
HOOK_SECS = 12.0          # 开场钩子段预算（含信息铺垫）
TYPE_ALTERNATE_WINDOW = 2  # 连续几段不许同类型


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def hook_score(seg: dict) -> float:
    """开场钩子分：越靠前 3 秒越炸越好。复用候选已带信号，不改识别口径。

    权重偏向"能立刻抓住眼球"的硬信号：冲击/对峙/声音爆发，其次情绪与悬念，
    短促句额外加分。分数只用于排序，不改展示 score。
    """
    burst = _f(seg.get("_burst"), _f(seg.get("act")))
    confront = _f(seg.get("_confront"))
    aud = _f(seg.get("_a"))
    emo = _f(seg.get("_emo"))
    susp = _f(seg.get("_susp_ctx"), _f(seg.get("susp")))
    sem = _f((seg.get("_sem") or {}).get("score"))
    dur = _f(seg.get("dur"), 6.0)
    short = max(0.0, 1.6 - dur / 5.0)       # ≤5s 的短促句加分
    hot = 0.35 if seg.get("subtype") in ("slap", "kiss") else 0.0
    # 冲突词命中：开场第一句最好是"滚出去 / 退婚 / 你算什么"这类有记忆点的台词，
    # 不能只看画面冲击——纯 burst 高的一句普通问话抓人但留不下印象。
    hits = min(3.0, len(seg.get("hits") or [])) * 0.30
    return (0.95 * burst + 1.55 * confront + 0.45 * aud
            + 0.85 * emo + 0.65 * susp + 0.9 * sem
            + 0.55 * short + 0.30 * hot + hits
            + 0.02 * _f(seg.get("score")))


def _align_opener(seg: dict, lead: float = 3.0) -> None:
    """把开场段起点挪向冲击峰值，保证前 3 秒内有东西发生。

    只在本集范围内挪，不跨集、不缩短到 MIN_SEG 以下；挪完同步 g0/start/dur。
    """
    peak = seg.get("_peak_t")
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        return
    lo = _f(seg.get("ep_lo"))
    hi = _f(seg.get("ep_hi"))
    g0, g1 = _f(seg.get("g0")), _f(seg.get("g1"))
    if lo <= 0 and hi <= 0:      # 没有集边界信息就不挪，避免过度假设
        return
    want = max(lo, min(peak - 0.8, g1 - 2.5))   # 冲击点前 0.8 秒入画
    want = max(g0, min(want, g0 + lead, g1 - 2.5))
    if want <= g0 + 0.05:
        return
    seg["g0"] = round(want, 3)
    seg["start"] = round(want - lo, 3)
    seg["dur"] = round(g1 - want, 3)


def _energy(seg: dict) -> float:
    """片段能量：用来排波浪，段内低→高→峰→回落。"""
    return (1.1 * _f(seg.get("_burst"), _f(seg.get("act")))
            + 0.5 * _f(seg.get("_a"))
            + 0.7 * _f(seg.get("_emo"))
            + 0.4 * _f(seg.get("_confront"))
            + 0.02 * _f(seg.get("score")))


def _wave_order(items: list[dict]) -> list[dict]:
    """能量波浪：按能量排序后重排成 低→中→高→峰→回落 的锯齿形。

    相邻段能量不单调，避免"先放完所有炸点再放一堆平的"这种疲劳曲线。
    """
    if len(items) <= 2:
        return list(items)
    s = sorted(items, key=_energy)
    out: list[dict] = []
    left, right = 0, len(s) - 1
    while left <= right:
        out.append(s[left]); left += 1
        if left <= right:
            out.append(s[right]); right -= 1
    return out


def _spread_types(items: list[dict]) -> list[dict]:
    """类型交替：尽量让相邻段的主类型不同（只做局部交换，不打乱能量大局）。"""
    out = list(items)
    for i in range(1, len(out)):
        cur = out[i].get("primary_type") or "other"
        prev = [out[j].get("primary_type") or "other"
                for j in range(max(0, i - TYPE_ALTERNATE_WINDOW), i)]
        if cur not in prev:
            continue
        for k in range(i + 1, len(out)):
            if (out[k].get("primary_type") or "other") not in prev:
                out[i], out[k] = out[k], out[i]
                break
    return out


def arrange(segments: list[dict], *, target: float,
            hook_secs: float = HOOK_SECS) -> tuple[list[dict], dict]:
    """把已选片段编排成有钩子的叙事节奏。

    返回 (新片段列表, rhythm 元数据)。不改传入对象的共享状态之外的东西。
    """
    if not segments:
        return [], {}
    end = [s for s in segments if s.get("end_clip")]
    body = [s for s in segments if not s.get("end_clip")]
    if not body:
        return list(segments), {}

    info: dict = {"mode": "story", "hook_secs": round(hook_secs, 1),
                  "opener": {}, "sections": []}

    # 1) 开场钩子：取钩子分最高的一段，挪到冲击峰值
    hook_idx = max(range(len(body)), key=lambda i: hook_score(body[i]))
    opener = body.pop(hook_idx)
    info["opener"] = {
        "ep": opener.get("ep"), "start": opener.get("start"),
        "dur": opener.get("dur"), "hook_score": round(hook_score(opener), 3),
        "type": opener.get("primary_type") or "",
        "label": opener.get("primary_label") or "",
        "text": str(opener.get("text") or "")[:60],
    }
    _align_opener(opener, lead=max(2.0, hook_secs / 4.0))

    # 2) 剩余片段按目标时长切进各段落（按 dur 累计，不按条数）
    body.sort(key=lambda s: (_f(s.get("g0")), _f(s.get("ep"))))
    total = sum(_f(s.get("dur")) for s in body) or 1.0
    budget = {name: total * share for name, _label, share in SECTIONS}
    grouped: dict[str, list[dict]] = {name: [] for name, _l, _s in SECTIONS}
    acc = 0.0
    for name, _label, _share in SECTIONS:
        cap = acc + budget[name]
        while body and (acc + _f(body[0].get("dur")) <= cap or not grouped[name]):
            s = body.pop(0)
            grouped[name].append(s)
            acc += _f(s.get("dur"))
        acc = cap
    for s in body:                      # 预算不足时余下的并入高潮段
        grouped["climax"].append(s)

    ordered: list[dict] = []
    for name, label, _share in SECTIONS:
        part = _spread_types(_wave_order(grouped[name]))
        info["sections"].append({
            "key": name, "label": label, "clips": len(part),
            "secs": round(sum(_f(s.get("dur")) for s in part), 1),
            "from": round(sum(_f(s.get("dur")) for s in ordered), 1),
        })
        ordered.extend(part)

    out = [opener] + ordered + end
    info["total"] = round(sum(_f(s.get("dur")) for s in out), 1)
    info["clips"] = len(out)
    return out, info
