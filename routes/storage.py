"""存储占用统计与清理接口。"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request

from appctx import LOCK, ROOT, STATE, THUMBS, _local_only
from engine import audiocache, segcache
from engine import storage as storagemod

router = APIRouter()

_DATA = ROOT / "data"
_PROJECTS = ROOT / "projects"


def _report():
    with LOCK:
        cur = STATE.get("project")
    return storagemod.report(ROOT, extra_project=cur)


@router.get("/api/storage")
def storage_state():
    """各数据目录占用 + 磁盘余量 + 上传素材引用情况。"""
    return {"ok": True, **_report()}


@router.post("/api/storage/clean")
def storage_clean(body: dict = Body(default={}), request: Request = None):
    """清理指定目录；只支持可安全重建的缓存和未引用的上传素材。"""
    _local_only(request)
    body = body if isinstance(body, dict) else {}
    target = str(body.get("target") or "").strip().lower()
    with LOCK:
        cur = STATE.get("project")
    if target == "thumbs":
        removed_files, removed_bytes = storagemod.clear_dir(THUMBS)
    elif target == "segcache":
        size, files = storagemod._dir_stats(segcache.CACHE_DIR)
        segcache.clear()
        removed_files, removed_bytes = files, size
    elif target == "audionorm":
        size, files = storagemod._dir_stats(audiocache.CACHE_DIR)
        audiocache.clear()
        removed_files, removed_bytes = files, size
    elif target == "uploads":
        removed_files, removed_bytes = storagemod.clean_uploads(_DATA, _PROJECTS, cur)
    else:
        raise HTTPException(400, f"不支持清理这个目录：{target or '(空)'}")
    return {"ok": True, "target": target, "removed_files": removed_files,
            "removed_bytes": removed_bytes, **_report()}
