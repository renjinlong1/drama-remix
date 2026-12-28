"""高光钩子语义复判 / 三段式反馈接口。"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException

from appctx import LOCK, STATE
from engine import hookfeedback, hooksem
from engine import project as projmod

router = APIRouter()


@router.get("/api/hooksem")
def hooksem_state():
    """可选语义复判：缓存状态 + 当前项目开关（不回传 api_key）。"""
    with LOCK:
        p = STATE["project"]
    cfg = (p or {}).get("hook_semantic") if p else None
    safe_cfg = None
    if isinstance(cfg, dict):
        safe_cfg = {k: v for k, v in cfg.items() if k != "api_key"}
        if cfg.get("api_key"):
            safe_cfg["has_key"] = True
    return {"ok": True, **hooksem.stats(),
            "config": safe_cfg, "enabled": hooksem.enabled(cfg)}


@router.post("/api/hooksem/config")
def hooksem_config(body: dict = Body(default={})):
    """配置当前项目的语义复判：enabled / endpoint / model / api_key 及 P2/P3 子开关。

    P2/P3 子开关（默认关闭，显式开启才生效）：
      · selection：语义分进入选择层，bool 或 {"enabled","boost","line","reserve"}
      · type_upgrade：语义分把 generic 升级为具体类型，bool 或 {"enabled","line"}
      · proposal：语义独立候选源，bool 或 {"enabled","line","max_items","max_scan","max_dur"}
    只写项目字段 hook_semantic，不主动联网；下次 analyze 时按配置打分，
    失败自动降级。api_key 为空字符串表示不改动已存的值（前端不回传密钥）；
    需要清空已存密钥时显式传 clear_key=true。
    """
    with LOCK:
        p = STATE["project"]
        if not p:
            raise HTTPException(400, "尚未加载项目")
        cfg = dict(p.get("hook_semantic") or {})
        for k in ("enabled", "endpoint", "model", "api_key", "weight"):
            if k not in body:
                continue
            v = body[k]
            if k == "api_key":
                # 前端出于安全不回显密钥：空值一律视为「不改动」，绝不覆盖已存值
                if isinstance(v, str) and v.strip():
                    cfg[k] = v.strip()
                continue
            if k == "enabled":
                cfg[k] = bool(v)
            elif k == "weight":
                try:
                    cfg[k] = max(0.0, min(float(v), 10.0))
                except (TypeError, ValueError):
                    raise HTTPException(400, "weight 必须是数字")
            else:
                cfg[k] = str(v or "").strip()
        allowed_sub = {
            "selection": ("enabled", "boost", "line", "reserve"),
            "type_upgrade": ("enabled", "line"),
            "proposal": ("enabled", "line", "max_items", "max_scan", "max_dur"),
        }
        for k, keys in allowed_sub.items():
            if k not in body:
                continue
            v = body[k]
            if v is False or v is None:
                cfg[k] = False
            elif v is True:
                cfg[k] = True
            elif isinstance(v, dict):
                clean = {}
                for sk in keys:
                    if sk not in v:
                        continue
                    if sk == "enabled":
                        clean[sk] = bool(v[sk])
                    else:
                        try:
                            clean[sk] = float(v[sk])
                        except (TypeError, ValueError):
                            raise HTTPException(400, f"{k}.{sk} 必须是数字")
                cfg[k] = clean
            else:
                raise HTTPException(400, f"{k} 必须是布尔或对象")
        if body.get("clear_key"):
            cfg.pop("api_key", None)
        p["hook_semantic"] = cfg
        projmod.save(p)
    return {"ok": True, "enabled": hooksem.enabled(cfg),
            "config": {k: v for k, v in cfg.items() if k != "api_key"},
            "has_key": bool(cfg.get("api_key")),
            "msg": "已保存，重新识别钩子时生效"}


@router.post("/api/hooksem/clear")
def hooksem_clear():
    return {"ok": True, "removed": hooksem.clear_cache()}


# ── 三段式钩子识别：高召回 → 观众视角复核 → 误判样本迭代 ─────────────
@router.get("/api/hookpipeline")
def hookpipeline_state():
    """三段式状态：当前项目开关 + 误判样本统计（默认关闭，不影响主流程）。"""
    with LOCK:
        p, a = STATE["project"], STATE["analysis"]
    cfg = (p or {}).get("hook_pipeline") if p else None
    return {"ok": True, "enabled": bool(cfg) and (
                not isinstance(cfg, dict) or bool(cfg.get("enabled", True))),
            "config": cfg, "feedback": hookfeedback.stats(),
            "report": hookfeedback.index(),
            "pipeline_meta": ((a or {}).get("hook_meta") or {}).get("pipeline")}


@router.post("/api/hookpipeline/config")
def hookpipeline_config(body: dict = Body(default={})):
    """配置当前项目的三段式开关：enabled / review 等；保存后重新识别生效。"""
    with LOCK:
        p = STATE["project"]
        if not p:
            raise HTTPException(400, "尚未加载项目")
        cfg = dict(p.get("hook_pipeline") or {})
        for k in ("enabled", "review"):
            if k in body:
                cfg[k] = body[k]
        p["hook_pipeline"] = cfg
        projmod.save(p)
    return {"ok": True, "enabled": bool(cfg) and (
                not isinstance(cfg, dict) or bool(cfg.get("enabled", True))),
            "config": cfg, "msg": "已保存，重新识别钩子时生效"}


@router.post("/api/hookpipeline/feedback")
def hookpipeline_feedback(body: dict = Body(...)):
    """登记误判样本：verdict=good（漏抓）/ bad（误判），按 ep+g0 定位。"""
    try:
        ep = int(body.get("ep"))
        g0 = float(body.get("g0"))
    except (TypeError, ValueError):
        raise HTTPException(400, "ep / g0 必须是数字")
    try:
        item = hookfeedback.add(ep, g0, str(body.get("verdict") or ""),
                                reason=str(body.get("reason") or ""),
                                text=str(body.get("text") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "sample": item, "stats": hookfeedback.stats(),
            "msg": "样本已登记，重新识别后强制裁决生效"}


@router.delete("/api/hookpipeline/feedback")
def hookpipeline_feedback_delete(body: dict = Body(...)):
    """删除单个误判样本。"""
    try:
        ep, g0 = int(body.get("ep")), float(body.get("g0"))
    except (TypeError, ValueError):
        raise HTTPException(400, "ep / g0 必须是数字")
    return {"ok": hookfeedback.remove(ep, g0), "stats": hookfeedback.stats()}


@router.post("/api/hookpipeline/feedback/clear")
def hookpipeline_feedback_clear():
    return {"ok": True, "removed": hookfeedback.clear()}


@router.get("/api/hookpipeline/report")
def hookpipeline_report():
    """A/B 报告：以当前样本为准的召回增益与误判率，用于迭代验收。"""
    with LOCK:
        a = STATE["analysis"]
    meta = ((a or {}).get("hook_meta") or {}).get("pipeline") or {}
    samples = hookfeedback.all_samples()
    good = {k for k, v in samples.items() if v.get("verdict") == "good"}
    bad = {k for k, v in samples.items() if v.get("verdict") == "bad"}
    return {"ok": True, "stats": hookfeedback.stats(), "pipeline": meta,
            "good_samples": len(good), "bad_samples": len(bad),
            "note": "样本命中情况见重新识别后的 pipeline.review 统计"}
