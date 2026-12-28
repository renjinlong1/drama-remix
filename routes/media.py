"""素材上传、媒体探测、包装预览与打开目录接口。"""
from __future__ import annotations

import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Body, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from appctx import (DATA, LOCK, STATE, THUMBS, UPLOADS, UPLOAD_CHUNK,
                    UPLOAD_MAX_BYTES, UPLOAD_MAX_MB, VID_EXTS, log)
from engine import ffmpegx, pack
from engine import render as rendermod

router = APIRouter()

CARD_KINDS = ("overlay", "endframe")


@router.post("/api/upload")
async def upload(request: Request, file: UploadFile = File(...)):
    ext = Path(file.filename or "x.png").suffix.lower() or ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp") and ext not in VID_EXTS:
        raise HTTPException(400, "只支持 png/jpg/webp 图片或 mp4/mov 等视频")
    # 先按 Content-Length 粗筛（留 1 MB 给 multipart 头），别把超大请求整段收进来
    clen = request.headers.get("content-length") or ""
    if clen.isdigit() and int(clen) > UPLOAD_MAX_BYTES + 1024 * 1024:
        log.warning("上传被拒绝：%s（超过上限 %s MB）", file.filename, UPLOAD_MAX_MB)
        raise HTTPException(413, f"文件超过上限 {UPLOAD_MAX_MB} MB，请压缩后再上传")
    name = f"{int(time.time())}_{random.randint(100, 999)}{ext}"
    dest = UPLOADS / name
    tmp = UPLOADS / f".{name}.{os.getpid()}.{threading.get_ident()}.part"
    total = 0
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = await file.read(UPLOAD_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > UPLOAD_MAX_BYTES:
                    raise HTTPException(413, f"文件超过上限 {UPLOAD_MAX_MB} MB，请压缩后再上传")
                out.write(chunk)
        if total <= 0:
            raise HTTPException(400, "上传的文件是空的")
        os.replace(tmp, dest)
    except HTTPException as e:
        tmp.unlink(missing_ok=True)
        log.warning("上传被拒绝：%s（%s）", file.filename, e.detail)
        raise
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        log.exception("上传保存失败：%s", file.filename)
        raise HTTPException(500, f"保存上传文件失败：{e}") from None
    finally:
        await file.close()
    log.info("上传成功：%s → %s（%.1f MB）", file.filename, name, total / 1024 / 1024)
    return {"path": str(dest), "name": file.filename, "size": total}


@router.get("/api/media/info")
def media_info(p: str = ""):
    """探测上传的尾帧素材：图片还是视频、时长、并生成一张缩略图。"""
    src = p.strip().strip('"')
    f = Path(src)
    if not f.exists():
        raise HTTPException(404, "文件不存在")
    ext = f.suffix.lower()
    is_video = ext in VID_EXTS
    out = {"is_video": is_video, "duration": 0.0, "width": 0, "height": 0,
           "has_audio": False, "thumb": ""}
    key = THUMBS / f"up_{f.stem[:40]}_{f.stat().st_size}.jpg"
    if is_video:
        try:
            info = ffmpegx.probe(src)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"视频无法识别：{e}") from None
        out.update(duration=round(info["duration"], 2), width=info["width"],
                   height=info["height"], has_audio=info["has_audio"])
        if not key.exists():
            ffmpegx.run(["-y", "-ss", f"{min(1.0, max(0.1, info['duration'] / 2)):.2f}",
                         "-i", src, "-frames:v", "1", "-q:v", "4", str(key)],
                        timeout=60, check=False)
    else:
        try:
            from PIL import Image
            with Image.open(src) as im:
                out["width"], out["height"] = im.size
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "不是有效的图片文件") from None
        key = Path(src)
    if key.exists():
        out["thumb"] = "/api/file?p=" + quote(str(key))
    return out


@router.post("/api/card/preview")
def card_preview(body: dict = Body(...)):
    """生成模板叠加 / 引导尾帧 预览图，不跑整片。"""
    with LOCK:
        p = STATE["project"]
    kind = body.get("kind", "overlay")
    if kind not in CARD_KINDS:
        raise HTTPException(400, "未知预览类型")
    size = body.get("size", "match")
    w, h = rendermod.pick_size(p, size) if p else (720, 1280)
    bg = None
    if p:
        e = p["episodes"][0]
        bg = str(THUMBS / f"preview_{e['idx']}.jpg")
        if not Path(bg).exists():
            ffmpegx.run(["-y", "-ss", "1", "-i", e["path"], "-frames:v", "1",
                         "-vf", f"scale={w}:-2", "-q:v", "4", bg], timeout=60, check=False)
    out = DATA / f"_card_{kind}.png"
    if kind == "overlay":
        src = body.get("overlay") or ""
        if not src or not Path(src).exists():
            raise HTTPException(400, "先上传包装模板 png")
        opacity = float(body.get("overlay_opacity", 1.0))
        pack.compose_preview(bg if bg and Path(bg).exists() else None,
                             src, out, w, h, opacity)
    else:  # endframe
        src = body.get("end_frame") or ""
        if not src or not Path(src).exists():
            raise HTTPException(400, "先上传引导尾帧（png 或 mp4）")
        if Path(src).suffix.lower() in VID_EXTS:
            # 视频尾帧：抽中段一帧作为预览（实际成片播放整段视频）
            try:
                d = ffmpegx.probe(src)["duration"]
            except Exception as e:  # noqa: BLE001
                raise HTTPException(400, f"视频无法识别：{e}") from None
            ffmpegx.run(["-y", "-ss", f"{min(1.0, max(0.1, d / 2)):.2f}", "-i", src,
                         "-frames:v", "1", "-vf",
                         f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                         f"crop={w}:{h}", "-q:v", "4", str(out)], timeout=60)
        else:
            pack.prepare_end_frame(src, out, w, h)
    return {"url": f"/api/card/show?kind={kind}&t={int(time.time() * 1000)}"}


@router.get("/api/card/show")
def card_show(kind: str = "overlay"):
    if kind not in CARD_KINDS:
        raise HTTPException(400, "未知预览类型")
    f = DATA / f"_card_{kind}.png"
    if not f.exists():
        raise HTTPException(404, "还没生成预览")
    return FileResponse(str(f), media_type="image/png")


@router.post("/api/reveal")
def reveal(body: dict = Body(...)):
    """在系统文件管理器里打开成片所在文件夹。"""
    raw = str(body.get("path") or "").strip().strip('"')
    if not raw:
        raise HTTPException(400, "还没指定文件夹")
    p = Path(raw).expanduser()
    if not p.is_dir():
        raise HTTPException(404, "文件夹不存在，可能被移走了")
    try:
        if os.name == "nt":
            os.startfile(str(p))  # noqa: S606  本地单机工具，打开自己的目录
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"打不开资源管理器：{e}") from None
    return {"ok": True, "path": str(p)}
