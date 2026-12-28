"""存储占用统计与安全清理。"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from . import audiocache, segcache

UPLOAD_GRACE_SECS = 6 * 3600     # 刚上传还没保存进项目的素材先不动


def _dir_stats(path: Path) -> tuple[int, int]:
    """返回 (字节数, 文件数)；不存在或读不了按 0 处理。"""
    if not path.exists():
        return 0, 0
    size = files = 0
    try:
        it = path.rglob("*") if path.is_dir() else [path]
        for p in it:
            try:
                if p.is_file():
                    size += p.stat().st_size
                    files += 1
            except OSError:
                pass
    except OSError:
        pass
    return size, files


def _project_texts(projects_dir: Path, extra_project: dict | None) -> list[str]:
    texts: list[str] = []
    if extra_project:
        try:
            texts.append(json.dumps(extra_project, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    if projects_dir.exists():
        for p in list(projects_dir.glob("*.json")) + list(projects_dir.glob("*.json.bak")):
            try:
                texts.append(p.read_text(encoding="utf-8"))
            except OSError:
                pass
    return texts


def uploads_report(data_dir: Path, projects_dir: Path,
                   extra_project: dict | None = None) -> dict:
    """上传目录占用：被项目引用的 / 最近刚上传的 / 可清理的。"""
    uploads = data_dir / "uploads"
    used = recent = deletable = 0
    used_bytes = recent_bytes = del_bytes = 0
    del_files: list[Path] = []
    texts = _project_texts(projects_dir, extra_project)
    now = time.time()
    if uploads.exists():
        for p in uploads.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            blob = p.name
            if any(blob in t for t in texts):
                used += 1
                used_bytes += st.st_size
            elif now - st.st_mtime < UPLOAD_GRACE_SECS:
                recent += 1
                recent_bytes += st.st_size
            else:
                deletable += 1
                del_bytes += st.st_size
                del_files.append(p)
    return {"used": used, "used_bytes": used_bytes, "recent": recent,
            "recent_bytes": recent_bytes, "deletable": deletable,
            "deletable_bytes": del_bytes, "_files": del_files}


def clean_uploads(data_dir: Path, projects_dir: Path,
                  extra_project: dict | None = None) -> tuple[int, int]:
    rep = uploads_report(data_dir, projects_dir, extra_project)
    removed_files = removed_bytes = 0
    for p in rep["_files"]:
        try:
            size = p.stat().st_size
            p.unlink()
            removed_files += 1
            removed_bytes += size
        except OSError:
            pass
    return removed_files, removed_bytes


def clear_dir(path: Path, keep_root: bool = True) -> tuple[int, int]:
    """清空目录下所有文件（保留目录本身），返回清理的文件数与字节数。"""
    files = size = 0
    if not path.exists():
        return 0, 0
    for p in list(path.rglob("*")):
        try:
            if p.is_file():
                size += p.stat().st_size
                p.unlink()
                files += 1
        except OSError:
            pass
    for d in sorted((x for x in path.rglob("*") if x.is_dir()), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    if keep_root:
        path.mkdir(parents=True, exist_ok=True)
    return files, size


def report(root: Path, extra_project: dict | None = None) -> dict:
    data_dir = root / "data"
    projects_dir = root / "projects"
    up = uploads_report(data_dir, projects_dir, extra_project)

    proj_files = list(projects_dir.glob("*.json")) if projects_dir.exists() else []
    proj_bytes = 0
    for p in proj_files:
        try:
            proj_bytes += p.stat().st_size
        except OSError:
            pass

    rows: list[tuple[str, str, Path, bool, str]] = [
        ("uploads", "上传素材", data_dir / "uploads", True,
         "只清理未被任何项目引用、且不是最近 6 小时内上传的文件"),
        ("thumbs", "缩略图 / 预览图", data_dir / "thumbs", True,
         "可随时清理，查看时会自动重新生成"),
        ("segcache", "片段编码缓存", segcache.CACHE_DIR, True,
         "重复导出 / 批量混剪的提速缓存；清理后下次导出会重新编码"),
        ("audionorm", "按集音频归一缓存", audiocache.CACHE_DIR, True,
         "启用「快速音量归一」时生成；清理后下次导出会重新生成"),
        ("act", "画面动作缓存", data_dir / "act", False,
         "清理后重新扫描动作需要重新解码整部剧，不提供一键清理"),
        ("ocr", "画面字幕 OCR 缓存", data_dir / "ocr", False,
         "重新识别画面字幕较耗时，不提供一键清理"),
        ("output", "导出成片", root / "output", False,
         "成片请自行归档 / 删除，不在这里一键清理"),
        ("logs", "运行日志", data_dir / "logs", False,
         "用于排查问题；日志自动轮转，占用有上限"),
        ("deleted", "已删除项目归档", projects_dir / "_deleted", False,
         "30 天内可撤销删除；到期自动清理"),
    ]
    items = []
    for key, label, path, clearable, tip in rows:
        size, files = _dir_stats(path)
        if key == "uploads":
            size, files = up["used_bytes"] + up["recent_bytes"] + up["deletable_bytes"], \
                up["used"] + up["recent"] + up["deletable"]
        items.append({"key": key, "label": label, "bytes": size, "files": files,
                      "clearable": clearable, "tip": tip})
    items.append({"key": "projects", "label": "项目存档", "bytes": proj_bytes,
                  "files": len(proj_files), "clearable": False,
                  "tip": "每部剧的识别与时间轴存档（不含片段缓存）"})

    usage = shutil.disk_usage(str(root))
    return {
        "root": str(root),
        "disk": {"total": usage.total, "used": usage.used, "free": usage.free},
        "items": items,
        "uploads": {k: v for k, v in up.items() if not k.startswith("_")},
    }
