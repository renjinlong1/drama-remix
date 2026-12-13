"""最终成片时长预算：把「目标时长」和「最终文件硬上限」拆成两件事。

  target        目标时长：只约束剧情片段，保留原有 ±窗口（结尾 +3% / -15%）。
  max_duration  最终文件硬上限（秒，可选）：对**最终时间线**负责——
                剧情片段 + 包装净增 + 转场净变化 都要算进去。
                明确填写后，自动回退、手动指定、批量轮换、放宽限制都不能绕过。

预算口径：
  · 引导尾帧不参与悬念打分，但必须纳入时长预算。
    图片按配置的停留时长；视频按媒体实际时长。
  · 只叠画面的 logo / 包装模板不增加时长。
  · 转场：本工具的淡入淡出做在片段内部（不重叠），净变化为 0。
  · 去尾帧只会让成片变短，不会突破上限，不重复扣减。

兼容：不传 max_duration 的旧项目、旧接口调用，行为与之前完全一致
（只多返回一份预算明细，不做任何拦截）。
"""
from __future__ import annotations

from pathlib import Path

from . import ffmpegx

# 编码后的文件通常比「片段时长之和」略长：每段音频 AAC 帧对齐会补几十毫秒。
# 这是量出来的工程余量，不是显示层四舍五入——方案阶段先把它从预算里扣掉，
# 渲染后再用实测时长复核，两处用同一组数字。
ENC_SLACK_BASE = 0.05
ENC_SLACK_PER_SEG = 0.03
# 渲染后复核的容差：容器时长的读数精度是 10 毫秒。
FILE_TOL = 0.02

VID_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts", ".wmv"}


def enc_slack(n_pieces: int) -> float:
    return ENC_SLACK_BASE + ENC_SLACK_PER_SEG * max(1, int(n_pieces))


def end_frame_seconds(path: str, ef_dur: float = 2.5) -> float:
    """引导尾帧给最终时间线净增多少秒；没有尾帧 / 文件不在 = 0。

    与 render._end_frame_piece 用同一口径：图片 = max(0.5, 设定秒数)，
    视频 = max(0.5, 媒体时长)。只叠画面的 logo / 模板不在这里，它们不增加时长。
    """
    if not path:
        return 0.0
    p = Path(str(path))
    if not p.exists():
        return 0.0
    if p.suffix.lower() not in VID_EXTS:
        try:
            return max(0.5, float(ef_dur))
        except (TypeError, ValueError):
            return 2.5
    try:
        return max(0.5, float(ffmpegx.probe(p)["duration"]))
    except Exception:  # noqa: BLE001
        return 0.0


def pack_extra(opts: dict | None) -> float:
    """包装净增时长：只有引导尾帧会增加时长。"""
    opts = opts or {}
    return end_frame_seconds(opts.get("end_frame") or "", opts.get("end_frame_dur", 2.5))


def norm_max(value) -> float | None:
    """把请求里的硬上限归一成秒；空 / 非数字 / 非正数 = 未设置。"""
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return round(v, 3) if v > 0 else None


def summary(story: float, opts: dict | None, plan: dict | None = None) -> dict:
    """给界面看的预算明细（单位：秒）。旧方案没有 budget 字段也照样能算。"""
    extra = pack_extra(opts)
    mx = norm_max((opts or {}).get("max_duration"))
    if mx is None and plan and plan.get("budget"):
        mx = norm_max(plan["budget"].get("max_duration"))
    final = round(float(story) + extra, 2)
    return {"story": round(float(story), 2), "pack_extra": round(extra, 2),
            "final": final, "max_duration": mx,
            "within": (True if mx is None else final <= mx)}


def same(a, b) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= 0.01


def precheck(plan: dict, opts: dict | None) -> dict:
    """渲染前：方案是不是还按当前包装 / 硬上限算过账。

    返回 {"ok": True, "budget": 明细} 或 {"ok": False, "code": ..., "msg": ...}。
    不设硬上限时保持旧行为：包装怎么改都不拦，只把明细报出来。
    """
    opts = opts or {}
    stored = plan.get("budget") or {}
    mx_render = norm_max(opts.get("max_duration"))
    mx_plan = norm_max(stored.get("max_duration"))
    b = summary(plan.get("estimated") or 0.0, opts, plan)
    if mx_render is None and mx_plan is None:
        return {"ok": True, "budget": b}
    if mx_render is None and mx_plan is not None:
        return {"ok": False, "code": "plan_needs_update",
                "msg": "方案是按硬上限算的，这次出片没有带硬上限：请重新生成方案后再出片"}
    if not same(mx_render, mx_plan) or not same(pack_extra(opts), stored.get("pack_extra")):
        return {"ok": False, "code": "plan_needs_update",
                "msg": (f"包装或硬上限变了（包装净增 {b['pack_extra']:.1f} 秒，"
                        f"硬上限 {mx_render:g} 秒），方案需要按新的时长重新计算："
                        "已切点不再可靠，请重新预览后再出片")}
    if not b["within"]:
        return {"ok": False, "code": "plan_needs_update",
                "msg": (f"方案预计成片 {b['final']:.1f} 秒，超过硬上限 {mx_render:g} 秒"
                        "（人工删拍或指定结尾改变了时长）：请重新生成方案后再出片")}
    return {"ok": True, "budget": b}


def check_measured(duration: float, max_duration, pieces: int = 1) -> dict:
    """渲染后：用最终 MP4 的实测时长复核。超限就是失败，不靠裁掉最后几帧掩盖。"""
    mx = norm_max(max_duration)
    if duration <= 0:
        return {"ok": mx is None, "max_duration": mx, "duration": round(float(duration), 3),
                "msg": "读不到成片实际时长，无法确认是否合规" if mx is not None else ""}
    if mx is None:
        return {"ok": True, "max_duration": None, "duration": round(float(duration), 3), "msg": ""}
    ok = float(duration) <= mx + FILE_TOL
    return {"ok": ok, "max_duration": mx, "duration": round(float(duration), 3),
            "msg": "" if ok else f"成片实际时长 {duration:.2f} 秒，超过硬上限 {mx:g} 秒"}
