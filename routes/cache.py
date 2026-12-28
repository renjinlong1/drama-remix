"""编码/音频缓存状态与清理接口。"""
from __future__ import annotations

from fastapi import APIRouter

from appctx import STATE
from engine import audiocache as audiocachemod
from engine import segcache as segcachemod

router = APIRouter()


@router.get("/api/segcache")
def segcache_state():
    """已编码片段缓存：命中它就跳过重编码。重复导出 / 批量多投的主要提速来源。"""
    return {"ok": True, **segcachemod.stats()}


@router.post("/api/segcache/clear")
def segcache_clear():
    """清空片段缓存（安全：正在跑的导出已经把需要的片段硬链接进中间目录）。"""
    return {"ok": True, "removed": segcachemod.clear()}


@router.get("/api/audiocache")
def audiocache_state():
    """整集音频预归一缓存：命中后最终混流不再做 loudnorm（按集归一模式）。"""
    return {"ok": True, **audiocachemod.stats()}


@router.post("/api/audiocache/clear")
def audiocache_clear():
    return {"ok": True, "removed": audiocachemod.clear()}
