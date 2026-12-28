"""app.py 与拆分路由共用的运行上下文：路径、全局状态、日志与本地来源校验。"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from urllib.parse import urlparse

from fastapi import HTTPException

from engine import logsetup

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA = ROOT / "data"
UPLOADS = DATA / "uploads"
THUMBS = DATA / "thumbs"
OUTPUT = ROOT / "output"
for _d in (DATA, UPLOADS, THUMBS, OUTPUT, ROOT / "projects"):
    _d.mkdir(parents=True, exist_ok=True)

LOG_PATH = logsetup.setup(ROOT)
log = logging.getLogger("drama.app")

# 上传单文件上限（MB，可用 DC_MAX_UPLOAD_MB 调整）；按块流式写盘，不整文件进内存
UPLOAD_MAX_MB = max(1, int(os.environ.get("DC_MAX_UPLOAD_MB") or 512))
UPLOAD_MAX_BYTES = UPLOAD_MAX_MB * 1024 * 1024
UPLOAD_CHUNK = 1024 * 1024

STATE: dict = {"project": None, "analysis": None, "plan": None, "job": None,
               "exports": set(), "forgotten": set(),
               "multimodal": None, "autoplan": None, "hlplan": None}
LOCK = threading.Lock()

# 浏览器预览要直读的本地素材类型（/api/file）
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
}
VID_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts", ".wmv"}


def _origin_ok(value: str | None) -> bool:
    """只放行本机页面（空 Origin/Referer 视为本地直接调用，如 curl）。"""
    if not value:
        return True
    try:
        host = (urlparse(value).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _local_only(request) -> None:
    """挡掉外部网页对本地接口的跨站调用（本地服务没有鉴权）。"""
    if request is None:
        return
    origin = request.headers.get("origin") or ""
    referer = request.headers.get("referer") or ""
    if (origin and not _origin_ok(origin)) or (referer and not _origin_ok(referer)):
        raise HTTPException(403, "只允许本机界面调用该接口")
