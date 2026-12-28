"""硬件解码状态、自检与模式切换接口。"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request

from appctx import _local_only
from engine import hwaccel

router = APIRouter()


@router.get("/api/hwaccel")
def hwaccel_state():
    """硬件解码完整状态：能力、后端、自检明细、收益基准、运行期回退次数。"""
    return hwaccel.detect()


@router.post("/api/hwaccel/recheck")
def hwaccel_recheck(body: dict = Body(default={}), request: Request = None):
    """重新自检。可传 sample=本机视频路径，让基准更贴近当前这部剧。"""
    _local_only(request)
    body = body if isinstance(body, dict) else {}
    sample = body.get("sample") or None
    if sample:
        good = hwaccel.valid_sample(sample)
        if not good:
            raise HTTPException(400, "sample 必须是本机存在且可解码的视频文件路径"
                                     "（不支持网络路径 / URL）")
        sample = good
    return hwaccel.recheck(sample)


@router.post("/api/hwaccel/mode")
def hwaccel_mode(body: dict = Body(default={}), request: Request = None):
    """切换模式：default(默认软件) / auto(能力可用即启用) / smart(仅实测更快才启用)
    / off / 具体后端名。"""
    _local_only(request)
    body = body if isinstance(body, dict) else {}
    mode = str(body.get("mode") if body.get("mode") is not None else "default").strip().lower()
    if mode not in ("default", "", "auto", "smart", "off") \
            and mode not in hwaccel.compiled_methods():
        raise HTTPException(400, f"不支持的解码模式：{mode}")
    return hwaccel.set_mode(mode)
