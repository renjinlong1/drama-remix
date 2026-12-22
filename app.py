"""枫的瞬剪 · 本地服务。

启动后浏览器打开 127.0.0.1:8780，三步产出素材：
导入剧集 → 选钩子 → 顺剪出片。
"""
from __future__ import annotations

import json
import hashlib
import itertools
import math
import os
import re
import random
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

import uvicorn
from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from engine import analyze as analyzemod
from engine import audiocache as audiocachemod
from engine import budget as budmod
from engine.exportctl import ExportCancelled, ExportCtl
from engine import autocut as autocutmod
from engine import ffmpegx, hlcut, hooksem, hookfeedback, hwaccel, multimodal as mmmod, naming, ocrsubs, pack
from engine import plan as planmod
from engine import segcache as segcachemod
from engine import planid as planidmod
from engine import project as projmod
from engine import render as rendermod
from engine import subs, vision

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA = ROOT / "data"
UPLOADS = DATA / "uploads"
THUMBS = DATA / "thumbs"
OUTPUT = ROOT / "output"
for d in (DATA, UPLOADS, THUMBS, OUTPUT, ROOT / "projects"):
    d.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="枫的瞬剪")
app.mount("/assets", StaticFiles(directory=str(WEB)), name="assets")

STATE: dict = {"project": None, "analysis": None, "plan": None, "job": None,
               "exports": set(), "forgotten": set(),
               "multimodal": None, "autoplan": None, "hlplan": None}
LOCK = threading.Lock()

# 导入两段式：动作扫描是整集解码，几十集要几十秒到几分钟。
# 待扫集数超过这个阈值时，先把时间轴 / 钩子交给界面，动作扫描转后台补。
ACTS_DEFER_AFTER = max(1, int(os.environ.get("DC_ACTS_DEFER") or 8))
SCAN_ACTS_MODES = ("auto", "defer", "sync")


def _acts_decision(pending: int, mode: str) -> tuple[bool, str]:
    """返回 (是否延后到后台, 本次动作扫描状态)。

    - cached：没有待扫集数，直接用缓存
    - inline：本次同步扫完（auto 且待扫不超过阈值，或调用方强制 sync）
    - deferred：先出时间轴，前端接着调 /api/acts 补扫
    """
    if pending <= 0:
        return False, "cached"
    if mode == "sync":
        return False, "inline"
    if mode == "defer":
        return True, "deferred"
    return (pending > ACTS_DEFER_AFTER), (
        "deferred" if pending > ACTS_DEFER_AFTER else "inline")

# 浏览器预览要直读的本地素材类型（/api/file）
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
}


def _clean_stale_work():
    """清掉上次异常退出留下的渲染中间目录（_r*）与半截 .tmp，1 小时内的不动，可能在用。"""
    for d in (ROOT / "projects").glob("_r*"):
        try:
            if d.is_dir() and time.time() - d.stat().st_mtime > 3600:
                shutil.rmtree(d, ignore_errors=True)
        except BaseException:  # noqa: BLE001
            pass
    # 原子写用的是「.剧名.json.<pid>.tmp」：进程在 replace 之前被杀会留下它。
    # 它们不匹配 recent() 的 *.json，不会被当成项目，但会一直堆在 projects 里。
    for f in (ROOT / "projects").glob(".*.tmp"):
        try:
            if f.is_file() and time.time() - f.stat().st_mtime > 3600:
                f.unlink(missing_ok=True)
        except BaseException:  # noqa: BLE001
            pass


# ── 任务 ────────────────────────────────────────────────────────────
# 只有导出类任务支持暂停 / 取消：导入、OCR、动作扫描没有"半成品文件"的概念，
# 也停不到一个干净的边界上，所以不给它们开这个口子。
EXPORT_KINDS = {"render", "batch", "autocut", "autocut_batch", "highlight"}

_JOB_CTL: ExportCtl | None = None


def _job_ctl() -> ExportCtl | None:
    with LOCK:
        return _JOB_CTL


def _render_out(p: dict, pl: dict, out, opts: dict, emit, ctl) -> dict:
    """渲染统一出口：没有控制器时保持旧调用方式（5 个参数）。"""
    if ctl is None:
        return rendermod.render(p, pl, out, opts, emit)
    return rendermod.render(p, pl, out, opts, emit, ctl=ctl)


def _job_start(kind: str):
    global _JOB_CTL
    with LOCK:
        if STATE["job"] and STATE["job"]["state"] == "running":
            raise HTTPException(409, "有任务正在跑，等它完成")
        ctl = ExportCtl() if kind in EXPORT_KINDS else None
        _JOB_CTL = ctl
        STATE["job"] = {"kind": kind, "state": "running", "progress": 0,
                        "phase": "queued", "msg": "准备中", "result": None,
                        "t0": time.time(),
                        "paused": False, "cancel_requested": False,
                        "cancel_supported": ctl is not None}


def _job_emit(pct: float, msg: str, phase: str = ""):
    if not STATE["job"]:
        return
    # 暂停期间不再让管线刷进度：否则「已暂停」会被下一句 "剪辑片段 3/8" 盖掉
    if STATE["job"].get("paused") or STATE["job"].get("cancel_requested"):
        return
    STATE["job"]["progress"] = round(max(0, min(100, pct)), 1)
    STATE["job"]["msg"] = msg
    if phase:
        STATE["job"]["phase"] = phase


def _job_done(result=None, err: str | None = None):
    global _JOB_CTL
    if not STATE["job"]:
        return
    _JOB_CTL = None
    STATE["job"].update(paused=False, cancel_requested=False)
    if err:
        STATE["job"].update(state="error", msg=err, progress=100, phase="error")
    else:
        STATE["job"].update(state="done", msg="完成", progress=100, phase="done",
                            result=result)


def _job_cancelled():
    """取消是正常收尾，不是失败：重开导出时不该看到一条红色报错。"""
    global _JOB_CTL
    if not STATE["job"]:
        return
    STATE["job"].update(state="cancelled", phase="cancelled", result=None,
                        paused=False, cancel_requested=False,
                        msg="已取消，未保留未完成文件")
    _JOB_CTL = None


def _bg(fn, *a, **kw):
    def run():
        try:
            r = fn(*a, **kw)
            _job_done(result=r)
        except ExportCancelled:
            _job_cancelled()
        except Exception as e:  # noqa: BLE001
            _job_done(err=str(e))
    threading.Thread(target=run, daemon=True).start()


# ── 基础 ────────────────────────────────────────────────────────────
def _asset_ver() -> str:
    """前端资源指纹：改过 app.js/style.css 就换版本号，避免浏览器拿旧 JS。"""
    v = 0
    for n in ("app.js", "style.css", "index.html"):
        try:
            v = max(v, int((WEB / n).stat().st_mtime))
        except OSError:
            pass
    return str(v)


@app.middleware("http")
async def _asset_no_cache(request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/assets/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/", response_class=HTMLResponse)
def index():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    v = _asset_ver()
    for n in ("app.js", "style.css"):
        html = html.replace(f'/assets/{n}"', f'/assets/{n}?v={v}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/status")
def status():
    av = _asset_ver()
    try:
        path = ffmpegx.ffmpeg()
        ver = ffmpegx.version()
    except Exception as e:  # noqa: BLE001
        return {"ffmpeg": False, "error": str(e), "asset_ver": av}
    ok_ocr, ocr_msg = ocrsubs.available()
    # 这里只读状态快照，不触发自检（自检含一次短基准，会拖慢首屏）。
    # 服务启动时已在后台线程预热，前端拿 checking=true 会再拉一次 /api/hwaccel。
    return {"ffmpeg": True, "ffmpeg_path": path, "ffmpeg_version": ver,
            "ocr": ok_ocr, "ocr_msg": ocr_msg, "hwaccel": hwaccel.status(),
            "projects": projmod.recent(8), "asset_ver": av}


@app.get("/api/hwaccel")
def hwaccel_state():
    """硬件解码完整状态：能力、后端、自检明细、收益基准、运行期回退次数。"""
    return hwaccel.detect()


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


@app.post("/api/hwaccel/recheck")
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


@app.post("/api/hwaccel/mode")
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


def _check_scan_folder(folder: str) -> None:
    """导入前把路径问题说清楚，别让后台任务抛一句英文 OSError 就没了下文。"""
    if not folder:
        raise ValueError("请先填剧集文件夹路径，或点「选择…」挑一个文件夹")
    p = Path(folder)
    try:
        exists, is_dir = p.exists(), p.is_dir()
    except OSError as e:
        raise ValueError(f"路径无法访问：{folder}（{e}）。盘符是否插好、网络盘是否连上？") from None
    if not exists:
        raise ValueError(f"文件夹不存在：{folder}。移动硬盘 / 网络盘没连上，或路径已经改过？")
    if not is_dir:
        raise ValueError(f"这不是文件夹：{folder}，请选择装剧集的文件夹，不要直接选视频文件")
    try:
        next(p.iterdir(), None)
    except PermissionError as e:
        raise ValueError(f"没有权限读取这个文件夹：{folder}。换一个目录，或以管理员身份运行（{e}）") from None
    except OSError as e:
        raise ValueError(f"读取文件夹失败：{folder}（{e}）") from None


@app.post("/api/scan")
def scan(body: dict = Body(...)):
    """两段式导入。

    第一段（本接口）：分集 + 字幕配对 / OCR + 动作缓存清点 + 剧情分析，
    动作扫描要解码整集，待扫超过阈值时**延后**，先把时间轴和钩子交给界面；
    第二段（前端随后调 `/api/acts`，force=false）：只补没扫过 / 上次失败的集。

    请求体 acts: auto（默认，按阈值决定）/ defer（有活就延后）/ sync（一定扫完）。
    """
    # 从资源管理器粘过来的路径常带引号 / 全角空格，先统一规范化
    folder = (body.get("folder") or "").strip().strip('"').strip("'").replace("\u3000", " ").strip()
    name = (body.get("name") or "").strip()
    use_ocr = bool(body.get("ocr", True))
    acts_mode = str(body.get("acts") or "auto").strip().lower()
    if acts_mode not in SCAN_ACTS_MODES:
        raise HTTPException(400, f"不支持的动作扫描模式：{acts_mode}（可选 auto / defer / sync）")
    name, notice = _resolve_proj_name(name, folder)
    # 同名剧刚从「最近项目」删掉又重新导入：撤销墓碑，允许它作为新项目落盘
    with LOCK:
        STATE["forgotten"].discard(projmod._safe_name(name))
        STATE["multimodal"] = None
        STATE["autoplan"], STATE["hlplan"] = None, None
    _job_start("scan")

    def work():
        _check_scan_folder(folder)
        _job_emit(2, "扫描剧集与字幕", "index")
        p = projmod.scan(folder, name)
        # 钩子池的随机种子：换台电脑 / 重新导入同一部剧，高光开头不会一模一样
        p["hook_seed"] = random.randint(1, 2 ** 31 - 1)
        # 没有字幕文件的集：从画面里的硬字幕识别台词
        if use_ocr and p["sub_episodes"] < len(p["episodes"]):
            def ocr_progress(pct, msg):
                _job_emit(5 + pct * 0.85, "OCR · " + msg, "ocr")
            try:
                r = projmod.apply_ocr(p, progress=ocr_progress)
                if r["eps"]:
                    print(f"[ocr] {r['eps']} 集，{r['cues']} 句台词，用时 {r['secs']}s", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[ocr] 跳过：{e}", flush=True)

        # ── 动作扫描：先清点缓存，再决定同步还是延后 ──
        _job_emit(86, "清点动作缓存", "acts")
        pending_before = vision.pending(p, ROOT)
        defer, acts_state = _acts_decision(pending_before, acts_mode)
        acts_info = {"mode": acts_state, "deferred": defer,
                     "pending_before": pending_before, "pending_after": pending_before,
                     "scanned": 0, "events": 0, "failed": 0,
                     "cache_hit": max(0, len(p["episodes"]) - pending_before),
                     "threshold": ACTS_DEFER_AFTER, "error": ""}
        if defer:
            # 时间轴先出：老缓存已经扫过的集立刻可用，没扫的等后台补
            p["acts"] = vision.cached_events(p, ROOT)
            acts_info["events"] = len(p["acts"])
            _job_emit(89, f"时间轴先出，{pending_before} 集画面动作转后台补扫", "acts")
            print(f"[acts] 延后：待扫 {pending_before} 集 > 阈值 {ACTS_DEFER_AFTER}", flush=True)
        elif pending_before <= 0:
            # 0 集待扫也走一次 scan_project：如果命中的是老「按剧名」缓存，
            # 这里顺手迁到新的「文件夹名 + 路径哈希」键上，再读事件（不解码）。
            try:
                v = vision.scan_project(p, ROOT)
                p["acts"] = v["events"]
                acts_info.update(events=len(v["events"]),
                                 cache_hit=v.get("cache_hit", 0),
                                 error=v.get("cache_error") or "")
            except Exception:  # noqa: BLE001
                p["acts"] = vision.cached_events(p, ROOT)
                acts_info["events"] = len(p["acts"])
            print(f"[acts] 缓存命中：{len(p['acts'])} 个动作点", flush=True)
        else:
            _job_emit(86, "扫描画面冲突（打人 / 砸东西 / 情绪爆发）", "acts")
            try:
                v = vision.scan_project(
                    p, ROOT,
                    progress=lambda pct, msg: _job_emit(86 + pct * 0.08, msg, "acts"),
                    should_stop=lambda: projmod._safe_name(p["name"]) in STATE["forgotten"])
                p["acts"] = v["events"]
                acts_info.update(scanned=v.get("scanned", 0),
                                 pending_after=v.get("pending", 0),
                                 events=len(v["events"]),
                                 failed=len(v.get("failed") or []),
                                 cache_hit=v.get("cache_hit", 0),
                                 error=v.get("cache_error") or "")
                print(f"[acts] {len(v['events'])} 个动作点 / {v['eps']} 集"
                      f"（本次扫 {v.get('scanned', 0)} 集，缓存命中 {v.get('cache_hit', 0)}）",
                      flush=True)
                if v.get("failed"):
                    print(f"[acts] {len(v['failed'])} 集扫描失败，已跳过："
                          + " / ".join(f"第{x['ep']}集" for x in v["failed"][:5]), flush=True)
            except Exception as e:  # noqa: BLE001
                # 扫描失败别把上一份动作点清空：钩子至少还能按旧数据排序
                p["acts"] = vision.cached_events(p, ROOT)
                acts_info.update(mode="failed", error=str(e)[:200],
                                 events=len(p["acts"]))
                print(f"[acts] 跳过：{e}", flush=True)

        # 删除「最近项目」时可能正有这次扫描在跑：别让它把刚清掉的项目再写回来
        with LOCK:
            dropped = projmod._safe_name(p["name"]) in STATE["forgotten"]
        if dropped:
            return None     # 前端 onDone 收到空结果，只刷新列表、不把旧剧画回界面
        projmod.save(p)
        _job_emit(95, "分析剧情", "analyze")
        a = analyzemod.analyze(p)
        with LOCK:
            if projmod._safe_name(p["name"]) in STATE["forgotten"]:
                return None
            STATE["project"] = p
            STATE["analysis"] = a
            STATE["plan"] = None
        acts_info["pending_after"] = vision.pending(p, ROOT)
        out = _proj_payload(p, a)
        out["acts_info"] = acts_info
        out["acts_mode"] = acts_state
        out["pending_acts"] = acts_info["pending_after"]
        if notice:
            out["notice"] = notice
        # 分析已经完成，趁用户在看界面时把候选缩略图焐热
        _prewarm_thumbs()
        return out
    _bg(work)
    return {"ok": True, "name": name, "notice": notice,
            "acts": acts_mode, "defer_threshold": ACTS_DEFER_AFTER,
            "phases": ["index", "ocr", "acts", "analyze"]}


def _resolve_proj_name(name: str, folder: str) -> tuple[str, str]:
    """同名但指向另一个文件夹时改用别的名字。

    导入面板的「剧名」默认沿用上一部剧的名字，选了新文件夹却忘了改，
    就会把原来那部剧的项目文件覆盖掉（整剧时间轴、动作点全丢）。
    """
    if not name or not folder:
        return name, ""
    path = projmod.PROJ / (projmod._safe_name(name) + ".json")
    if not path.exists():
        return name, ""
    try:
        old = projmod.load(path)
        old_folder = str(old.get("folder") or "")
    except Exception:  # noqa: BLE001
        return name, ""

    def norm(p: str) -> str:
        try:
            return os.path.normcase(os.path.abspath(p))
        except Exception:  # noqa: BLE001
            return (p or "").lower()

    if old_folder and norm(old_folder) == norm(folder):
        return name, ""
    # 同名项目的源素材已经不在这台电脑上（换机后带过来的旧存档）：
    # 那个项目本来就用不了，这次直接沿用这个名字；旧文件另存一份 .bak 兜底
    if old_folder and not Path(old_folder).exists():
        return name, f"「{name}」的旧存档源视频不在这台电脑上，本次导入会替换它（旧文件已备份为 {name}.json.bak）"

    alt = _free_proj_name(Path(folder).name.strip() or name)
    return alt, f"「{name}」已经是另一部剧的项目，这次改存为「{alt}」，原项目不会被覆盖"


def _free_proj_name(base: str) -> str:
    """找一个还没被占用的项目名：X → X (2) → X (3)…"""
    cand = base
    i = 2
    while (projmod.PROJ / (projmod._safe_name(cand) + ".json")).exists():
        cand = f"{base} ({i})"
        i += 1
    return cand


@app.post("/api/ocr")
def run_ocr(body: dict = Body(default={})):
    """给当前项目里没台词的集补做画面字幕识别。"""
    with LOCK:
        p = STATE["project"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    force = bool(body.get("force", False))
    _job_start("ocr")

    def work():
        r = projmod.apply_ocr(p, progress=lambda pct, msg: _job_emit(pct, "OCR · " + msg),
                              force=force)
        projmod.save(p)
        _job_emit(95, "重新分析剧情")
        a = analyzemod.analyze(p)
        with LOCK:
            STATE["analysis"] = a
            STATE["plan"] = None
        out = _proj_payload(p, a)
        out["ocr"] = r
        return out
    _bg(work)
    return {"ok": True}


@app.post("/api/acts")
def scan_acts(body: dict = Body(default={})):
    """补扫画面冲突点（扇巴掌 / 砸东西 / 情绪爆发）。

    台词分只能看见"说了什么"，动手的镜头往往一句台词都没有，靠这一步补上。
    `force=false`（默认）只补动作缓存里缺的 / 上次失败的集，重复调用是幂等的；
    用户主动「重新扫描」时传 `force=true` 才会整剧重扫。
    """
    with LOCK:
        p = STATE["project"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    body = body or {}
    force = bool(body.get("force", False))
    _job_start("acts")

    def work():
        before = vision.pending(p, ROOT)
        _job_emit(2, f"动作扫描：{before} 集待补", "acts")
        v = vision.scan_project(
            p, ROOT, force=force,
            progress=lambda pct, msg: _job_emit(pct * 0.9, msg, "acts"),
            should_stop=lambda: projmod._safe_name(p["name"]) in STATE["forgotten"])
        if v.get("aborted"):
            return None
        p["acts"] = v["events"]
        projmod.save(p)
        _job_emit(94, "重新分析剧情", "analyze")
        a = analyzemod.analyze(p)
        with LOCK:
            if STATE["project"] is not p:
                return None
            STATE["analysis"] = a
            STATE["plan"] = None
        out = _proj_payload(p, a)
        out["acts_info"] = {
            "mode": "inline", "deferred": False,
            "pending_before": before, "pending_after": v.get("pending", 0),
            "scanned": v.get("scanned", 0), "events": len(v["events"]),
            "failed": len(v.get("failed") or []),
            "cache_hit": v.get("cache_hit", 0),
            "cache_key": v.get("cache_key", ""),
            "cache_file": v.get("cache_file", ""),
            "error": v.get("cache_error") or ""}
        out["pending_acts"] = v.get("pending", 0)
        out["acts_mode"] = "inline"
        return out
    _bg(work)
    return {"ok": True, "force": force, "phases": ["acts", "analyze"]}


@app.post("/api/project/delete")
def delete_project(body: dict = Body(...)):
    """把「最近项目」里的条目连根清掉。

    以前只 unlink 一个 projects/*.json：同名 .json.bak、画面动作缓存、
    recent() 的内存元数据、以及仍在后台跑的扫描都有可能把它再带回来；
    重新导入时按钮就像"还认得这部剧"一样不干活。现在统一走 projmod.forget()，
    并给正在跑的扫描立一个墓碑，防止它把已删的项目重新写回磁盘 / STATE。

    data/ocr 的字幕缓存按界面承诺保留，重新导入仍然秒级命中。
    """
    raw = (body.get("path") or "").strip()
    if not raw:
        raise HTTPException(400, "缺少项目路径")
    root = Path(projmod.PROJ).resolve()
    try:
        target = Path(raw).resolve()
        target.relative_to(root)          # 只允许删 projects 目录下的文件
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "只能删除项目存档（projects 目录内）")
    if target.suffix.lower() != ".json":
        raise HTTPException(400, "只能删除项目存档（.json）")

    name = target.stem
    folder = ""
    try:
        if target.exists():
            folder = str(projmod.load(target).get("folder") or "")
    except Exception:  # noqa: BLE001
        pass
    # 先立墓碑再删：后台扫描每完成一集都会检查这个集合，
    # 避免「删缓存 → 扫描又写回 → 删除完成」的竞态留下一份幽灵缓存。
    with LOCK:
        STATE["forgotten"].add(name)
    removed = projmod.forget(name, folder)   # 存档 + .bak + 动作缓存 + 失效 recent 缓存
    with LOCK:
        cur = STATE["project"]
        is_cur = bool(cur) and projmod._safe_name(cur.get("name") or "") == name
        if is_cur:
            STATE["project"] = None
            STATE["analysis"] = None
            STATE["plan"] = None
            STATE["multimodal"] = None
            STATE["autoplan"], STATE["hlplan"] = None, None
    return {"ok": True, "name": name, "folder": folder,
            "current": is_cur, "removed": len(removed)}


@app.get("/api/projects/deleted")
def projects_deleted():
    """可撤销的已删除项目（最近 30 天 / 最多 50 份），给界面「撤销删除」用。"""
    return {"ok": True, "items": projmod.list_deleted()}


@app.post("/api/project/restore")
def project_restore(body: dict = Body(...)):
    """把归档的项目放回最近项目；动作缓存能一起放就一起放。"""
    r = projmod.restore_deleted(str(body.get("file") or ""))
    if not r.get("ok"):
        raise HTTPException(400, r.get("error") or "恢复失败")
    with LOCK:
        # 撤销墓碑：否则后台扫描收尾时会认为它"已被删除"而不写回
        STATE["forgotten"].discard(projmod._safe_name(r["name"]))
    return r


@app.post("/api/projects/purge_missing")
def purge_missing():
    """一键清掉源视频不在这台电脑上的项目（换电脑后收拾旧存档用）。"""
    gone = projmod.purge_missing()
    drop = {projmod._safe_name(x) for x in gone}
    with LOCK:
        # 先立墓碑，避免后台扫描在清理过程中把动作缓存写回来
        STATE["forgotten"].update(drop)
    for nm in drop:
        projmod.forget(nm)
    with LOCK:
        cur = STATE["project"]
        if cur and projmod._safe_name(cur.get("name") or "") in drop:
            STATE["project"] = None
            STATE["analysis"] = None
            STATE["plan"] = None
            STATE["multimodal"] = None
            STATE["autoplan"], STATE["hlplan"] = None, None
    return {"ok": True, "removed": gone}


@app.post("/api/open")
def open_project(body: dict = Body(...)):
    path = body.get("path") or ""
    if not Path(path).exists():
        raise HTTPException(404, "项目文件不存在")
    p = projmod.load(path)
    # 打开旧项目也走同一套判断：待补集数多就先出界面，前端随后 /api/acts 补扫；
    # 只差几集时同步补完，用户不必再等第二轮。
    pending = vision.pending(p, ROOT)
    defer, mode = _acts_decision(pending, "auto")
    changed = False
    if defer:
        p["acts"] = vision.cached_events(p, ROOT)
    elif pending:
        try:
            v = vision.scan_project(p, ROOT, should_stop=lambda: False)
            p["acts"] = v["events"]
            changed = True
        except Exception:  # noqa: BLE001 打不开缓存也能先用旧动作点
            p.setdefault("acts", [])
    else:
        # 缓存是唯一事实来源：项目里存的 acts 可能来自上一次缓存 / 旧版本
        p["acts"] = vision.cached_events(p, ROOT)
    if changed:
        projmod.save(p)
    a = analyzemod.analyze(p)
    with LOCK:
        STATE["project"] = p
        STATE["analysis"] = a
        STATE["plan"] = None
        STATE["multimodal"] = None
        STATE["autoplan"], STATE["hlplan"] = None, None
    _prewarm_thumbs()
    out = _proj_payload(p, a)
    out["pending_acts"] = vision.pending(p, ROOT)
    out["acts_mode"] = mode
    return out


def _proj_payload(p: dict, a: dict) -> dict:
    eps = [{"idx": e["idx"], "file": e["file"], "dur": round(e["dur"], 2),
            "w": e["width"], "h": e["height"], "sub": e["sub"],
            "cues": len(e["cues"]), "offset": e["offset"],
            "sub_source": e.get("sub_source", "")} for e in p["episodes"]]
    return {
        "name": p["name"], "folder": p.get("folder", ""), "total": p["total"], "eps": eps,
        "folder_ok": projmod.folder_ok(p),
        "sub_episodes": p["sub_episodes"],
        "ocr_eps": p.get("ocr_eps", 0),
        "stats": a["stats"],
        "beats": a["beats"],
        "highlights": a["highlights"],
        "hook_limit": p.get("hook_limit", 100),
        "hook_meta": a.get("hook_meta") or {},
        "hook_pipeline": p.get("hook_pipeline"),
        "acts": a.get("acts", 0),
        "pending_acts": vision.pending(p, ROOT),
        "endings": a.get("endings", []),
    }


@app.get("/api/state")
def state():
    _restore_last_project()
    with LOCK:
        p, a, pl = STATE["project"], STATE["analysis"], STATE["plan"]
    if not p:
        return {"ready": False}
    out = _proj_payload(p, a)
    out["ready"] = True
    out["plan"] = pl
    # 直接返回序列化结果：payload 全是基本类型，绕开 FastAPI 的递归编码，
    # 少一次 170KB 级的中间对象树分配（每次刷新页面都会走这里）
    body = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    return Response(content=body, media_type="application/json; charset=utf-8")


def _merge_hook_items(old, new) -> list[dict]:
    """按 hook_key 合并展示过的候选，保留完整 g0/g1，供场景簇换批排除。"""
    by: dict[str, dict] = {}
    for c in list(old or []) + list(new or []):
        if isinstance(c, dict) and c.get("ep") is not None:
            by[analyzemod.hook_key(c)] = c
    return list(by.values())


@app.post("/api/hooks/reseed")
def hooks_reseed(body: dict = Body(default={})):
    """换一批高光开头候选 / 按新上限重算。

    换一批：把展示过的候选按**场景簇整体排除**（不是逐条换起头），
    从没看过的画面里再抽一批；池子空了明确提示，并允许一键从头再看。
    改上限：body 里带 hook_limit（10-100）+ new_seed=false + exclude=[]，
    只按全池重算，不换画面/不换种子；选中开头由前端按 key 保留。
    """
    with LOCK:
        p = STATE["project"]
        a = STATE["analysis"]
    if not p:
        raise HTTPException(400, "还没导入剧集")

    body = body or {}
    reset = bool(body.get("reset"))
    cur = (a or {}).get("highlights") or []
    # 记住导入时的种子：重置回到第一批时恢复它，而不是用换批时的新种子
    if "hook_seed_initial" not in p:
        p["hook_seed_initial"] = p.get("hook_seed")
    try:
        lim = int(body.get("hook_limit"))
    except (TypeError, ValueError):
        lim = 0
    if lim:
        p["hook_limit"] = max(10, min(100, lim))
    new_seed = bool(body.get("new_seed", True))

    if reset:
        p["hook_shown"] = []
        p["hook_current"] = []
        p["hook_current_items"] = []
        p["hook_shown_items"] = []
        p["hook_seed"] = p.get("hook_seed_initial")
        new_seed = False          # 重置回到第一批，不换种子
        exclude: list[dict] = []
    else:
        # 改上限：前端显式传 exclude=[] + new_seed=false，只按全池重算；
        # 换批：历史展示过的场景 + 当前批一起排除，保证批间不重叠。
        # 当前这一批也要进展示记录：第一次换批时它还没进过 hook_shown_items，
        # 只记 hl 会让第 2 批把第 1 批排除了、却仍和第 1 屏重叠。
        p["hook_shown_items"] = _merge_hook_items(p.get("hook_shown_items"), cur)
        p["hook_shown"] = sorted(set(p.get("hook_shown") or [])
                                 | {analyzemod.hook_key(c) for c in cur})
        if "exclude" in body and body.get("new_seed") is False:
            exclude = list(body.get("exclude") or [])
        else:
            exclude = _merge_hook_items(p.get("hook_shown_items"), cur)
            exclude += list(body.get("exclude") or [])
        if new_seed:
            p["hook_seed"] = random.randint(1, 2 ** 31 - 1)

    hl, pool = analyzemod.hook_batch(
        p, exclude=exclude or None,
        top_k=p.get("hook_limit", 100), allow_old=False)
    # 少于 3 条不值得换一屏，按"没新的了"处理，但把它报出来
    if not reset and len(hl) < 3:
        p["hook_shown"] = sorted(set(p.get("hook_shown") or [])
                                 | {analyzemod.hook_key(c) for c in cur})
        p["hook_shown_items"] = _merge_hook_items(p.get("hook_shown_items"), cur)
        projmod.save(p)
        left = max(0, pool)
        if left:
            msg = f"没看过的候选只剩 {left} 个，凑不成新的一批了"
        else:
            msg = f"这部剧能用的高光候选已经全部展示过了（共 {len(p['hook_shown'])} 个）"
        return {"ok": False, "exhausted": True, "can_reset": True,
                "msg": msg, "left": left, "shown_total": len(p["hook_shown"]),
                "hook_limit": p.get("hook_limit", 100),
                "highlights": cur}

    p["hook_shown"] = sorted(set(p.get("hook_shown") or [])
                             | {analyzemod.hook_key(c) for c in hl})
    p["hook_current"] = [analyzemod.hook_key(c) for c in hl]
    p["hook_current_items"] = hl
    p["hook_scorer"] = analyzemod.HOOK_SCORER
    p["hook_shown_items"] = _merge_hook_items(p.get("hook_shown_items"), hl)
    projmod.save(p)
    with LOCK:
        meta = dict((a or {}).get("hook_meta") or {})
        meta["front_count"] = sum(1 for c in hl if c.get("front"))
        meta["limit"] = p.get("hook_limit", 100)
        STATE["analysis"] = {**(a or {}), "highlights": hl, "hook_meta": meta,
                             "hook_limit": p.get("hook_limit", 100)}
        # 钩子换了，旧方案的开头已经不是这一批
        STATE["plan"] = None
    _prewarm_thumbs()
    return {"ok": True, "seed": p.get("hook_seed"), "highlights": hl,
            "hook_limit": p.get("hook_limit", 100),
            "remaining": max(0, pool - len(hl)),
            "shown_total": len(p["hook_shown"])}


def _restore_last_project():
    """服务重启后自动接回上次用的项目，省得每次都要在「最近项目」里点一下。

    只接回**源视频还在这台电脑上**的项目。便携包如果是带着旧存档过来的，
    那些记着别人电脑路径（F:\\…）的项目就跳过——否则一打开就是一屏黑缩略图，
    还会让人误以为"导入新剧却识别成了旧剧"。
    """
    with LOCK:
        if STATE["project"]:
            return
    try:
        items = projmod.recent(12)
    except Exception:  # noqa: BLE001
        return
    for it in items:
        if it.get("missing"):
            continue
        path = Path(it.get("path") or (Path(projmod.PROJ) / (projmod._safe_name(it["name"]) + ".json")))
        if not path.exists():
            continue
        try:
            p = projmod.load(path)
            a = analyzemod.analyze(p)
        except Exception:  # noqa: BLE001
            continue
        with LOCK:
            if not STATE["project"]:
                STATE["project"], STATE["analysis"], STATE["plan"] = p, a, None
                STATE["multimodal"], STATE["autoplan"], STATE["hlplan"] = None, None, None
        _prewarm_thumbs()
        return


def _simple_guard(plan: dict, body: dict, what: str) -> None:
    """混剪 / 高光的渲染前校验：这两类方案出片前刚生成，只需核对最终时长。"""
    mx = budmod.norm_max(body.get("max_duration"))
    if mx is None:
        return
    b = budmod.summary(plan.get("estimated") or 0.0, _pack_opts(body, ""), None)
    if not b["within"]:
        raise HTTPException(400, f"{what}预计成片 {b['final']:.1f} 秒（剧情 {b['story']:.1f} + "
                                 f"包装 {b['pack_extra']:.1f}），超过硬上限 {mx:g} 秒；"
                                 "请缩短目标时长或引导尾帧")


@app.post("/api/plan")
def make_plan(body: dict = Body(...)):
    with LOCK:
        p, a = STATE["project"], STATE["analysis"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    if not (a and a.get("beats")):
        raise HTTPException(400, NO_SUB_MSG)
    target = _to_num(body.get("target", 360))
    if target is None:
        raise HTTPException(400, "目标时长请填 1-25 分钟")
    if target < 60 or target > 1500:
        raise HTTPException(400, "目标时长请填 1-25 分钟")
    hook = body.get("hook")
    end_hook = body.get("end_hook")
    tm, tf = _to_tail(body)
    md, extra, strict = _plan_budget(body)
    try:
        pl = planmod.build(p, a["beats"], target=target, hook=hook,
                           end_hook=end_hook,
                           end_mode=str(body.get("end_mode") or "auto"),
                           tightness=_to_num(body.get("tightness"), 0.0),
                           end_ep=_to_int(body.get("end_ep")),
                           lead=_to_lead(body.get("hook_lead")),
                           tail_mode=tm, tail_fixed=tf,
                           max_dur=md, pack_extra=extra, strict_hook=strict)
    except RuntimeError as e:
        # 开头太靠后、没有可用剧情这类问题，是用户能改的，给 400 而不是 500
        raise HTTPException(400, str(e)) from None
    planmod.restat(p, pl)
    with LOCK:
        STATE["plan"] = pl
    return pl


@app.post("/api/plan/ends")
def plan_ends(body: dict = Body(...)):
    """某个开头在当前目标时长下能用的结尾候选（给批量结尾指定面板用）。

    结尾候选是跟着开头走的：换个开头，可行的结束点就不一样，
    所以面板要对每个批量开头单独算一遍（纯计算，毫秒级）。
    """
    with LOCK:
        p, a = STATE["project"], STATE["analysis"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    if not (a and a.get("beats")):
        raise HTTPException(400, NO_SUB_MSG)
    target = _to_num(body.get("target", 360))
    if target is None:
        raise HTTPException(400, "目标时长请填 1-25 分钟")
    if target < 60 or target > 1500:
        raise HTTPException(400, "目标时长请填 1-25 分钟")
    try:
        tm, tf = _to_tail(body)
        md, extra, _strict = _plan_budget(body)
        pl = planmod.build(p, a["beats"], target=target, hook=body.get("hook"),
                           tightness=_to_num(body.get("tightness"), 0.0),
                           lead=_to_lead(body.get("hook_lead")),
                           tail_mode=tm, tail_fixed=tf, max_dur=md, pack_extra=extra)
    except RuntimeError as e:
        return {"ends": [], "error": str(e)}
    return {"ends": pl.get("end_cands", []),
            "budget": pl.get("budget"), "end_quality": pl.get("end_quality")}


def _to_int(v):
    try:
        n = int(v)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _to_num(v, default: float | None = None) -> float | None:
    """把请求里的数字字段转成 float；空值 / 非数字 / NaN / inf 一律回落到默认值。

    以前这些字段直接 `float(...)` / `int(...)`：前端传个空字符串、或者用户
    在输入框里打了半个数字，接口就抛 ValueError 变成 500，日志里只剩一句
    英文 traceback。统一在这里收口，非法输入按默认值处理，正常数字一字不差。
    """
    try:
        n = float(v)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(n):
        return default
    return n


def _to_tail(body: dict) -> tuple[str, float]:
    """去尾帧：(模式, 固定秒数)。auto 自动识别 / fixed 固定秒数 / off 不去。"""
    mode = str(body.get("tail_mode") or "auto").lower()
    if mode not in ("auto", "fixed", "off"):
        mode = "auto"
    try:
        fixed = max(0.3, min(6.0, float(body.get("tail_fixed", 2.0))))
    except (TypeError, ValueError):
        fixed = 2.0
    return mode, fixed


def _to_lead(v) -> float:
    """开头入戏（秒）：钩子起点再往前切多少。0-5 秒，非法值当 0。"""
    try:
        return max(0.0, min(5.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


@app.post("/api/plan/beats")
def plan_beats(body: dict = Body(...)):
    """时间轴上微调节拍后重新拼段。"""
    with LOCK:
        p, a, pl = STATE["project"], STATE["analysis"], STATE["plan"]
    if not p or not a:
        raise HTTPException(400, "还没有导入剧集")
    if not a.get("beats"):
        raise HTTPException(400, NO_SUB_MSG)
    drop = body.get("beats_drop") or []
    hook = body.get("hook") or (pl or {}).get("hook")
    target = _to_num(body.get("target"), None)
    if target is None:
        target = _to_num((pl or {}).get("target"), 360) or 360.0
    end_t = (pl or {}).get("to", {}).get("g1")
    if body.get("end_t"):
        end_t = _to_num(body["end_t"], end_t)
    lead = _to_lead(body.get("hook_lead", (pl or {}).get("hook_lead", 0.0)))
    tm, tf = _to_tail({"tail_mode": body.get("tail_mode", (pl or {}).get("tail_mode")),
                       "tail_fixed": body.get("tail_fixed", 2.0)})
    try:
        md, extra, _strict = _plan_budget(body)
        newpl = planmod.from_keep(p, a["beats"], drop, hook, target, end_t=end_t,
                                  lead=lead, tail_mode=tm, tail_fixed=tf,
                                  max_dur=md, pack_extra=extra)
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from None
    planmod.restat(p, newpl)
    with LOCK:
        STATE["plan"] = newpl
    return newpl


def _pack_opts(body: dict, title: str) -> dict:
    """渲染/批量共用的包装与输出参数。

    数字字段统一走 `_to_num`：前端输入框清空 / 粘进非数字时按默认值处理，
    不让 `int('')` 之类的 ValueError 变成本该是 400 的 500。
    """
    return {
        "size": body.get("size", "match"),
        "fit": body.get("fit", "crop"),
        "crf": int(_to_num(body.get("crf"), 20)),
        "title": title,
        "logo": body.get("logo", ""),
        "logo_pos": body.get("logo_pos", "tr"),
        "logo_ratio": _to_num(body.get("logo_ratio"), 0.14),
        "overlay": body.get("overlay", ""),
        "overlay_opacity": _to_num(body.get("overlay_opacity"), 1.0),
        "end_frame": body.get("end_frame", ""),
        "end_frame_dur": _to_num(body.get("end_frame_dur"), 2.5),
        "template_on_endframe": bool(body.get("template_on_endframe", False)),
        # 最终文件硬上限（秒）：留空 = 不设，行为与旧版一致
        "max_duration": _to_num(body.get("max_duration")),
        # 音量归一口径：film = 整片归一（默认，旧行为）；episode = 按集预归一缓存（更快）
        "audio_norm": ("episode" if str(body.get("audio_norm") or "film").lower()
                       == "episode" else "film"),
    }


def _plan_budget(body: dict) -> tuple[float | None, float, bool]:
    """方案阶段用到的时长预算：(硬上限, 包装净增, 是否严格要求可靠尾钩)。

    方案必须按「当前界面上的包装」算账：先出方案、后换一个 5 秒的视频尾帧，
    旧方案就会凭空多出几秒。所以生成方案时也读同一份包装参数。
    """
    return (budmod.norm_max(body.get("max_duration")), budmod.pack_extra(_pack_opts(body, "")),
            bool(body.get("strict_hook", False)))


def _budget_guard(plan: dict, body: dict) -> dict:
    """渲染前校验：包装 / 人工删拍 / 指定尾钩是否改变了预算。不通过直接 409。"""
    r = budmod.precheck(plan, _pack_opts(body, ""))
    if not r.get("ok"):
        # 409 = 方案和当前包装 / 上限对不上；前端凭响应头识别后重新生成方案，
        # 不静默换点，让用户重新预览
        raise HTTPException(409, r.get("msg") or "方案需更新",
                            headers={"X-Drama-Code": str(r.get("code") or "plan_needs_update")})
    return r


def _safe_name(title: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "", title)[:40] or "成片"


def _name_tpl(body: dict) -> str:
    """取导出命名模板；语法不对就地 400，别等渲染到一半才失败。"""
    tpl = str(body.get("name_tpl") or "").strip()
    if not tpl:
        return ""
    try:
        naming.parse(tpl)
    except naming.NameTemplateError as e:
        raise HTTPException(400, str(e)) from None
    return tpl


def _out_dir(body: dict, safe: str) -> Path:
    """成片落到哪儿：留空就放 output/；指定了本地文件夹就在里面建一个「剧名_时间」子文件夹。

    用户选的路径可能是 D 盘任意目录，先建好再把目录登记进 STATE["exports"]，
    好让 /api/video、/api/file 放行这些成片的预览。
    """
    raw = str(body.get("outdir") or "").strip().strip('"')
    if not raw:
        return OUTPUT
    base = Path(raw).expanduser()
    if not base.is_absolute():
        base = ROOT / base
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(400, f"保存目录建不了：{e}") from None
    if not base.is_dir():
        raise HTTPException(400, f"这不是文件夹：{base}")
    if body.get("outdir_sub", True):
        stem = f"{safe}_{time.strftime('%Y%m%d-%H%M%S')}"
        d = base / stem
        n = 1
        while d.exists():          # 同一秒连开两批，别互相覆盖
            n += 1
            d = base / f"{stem}_{n}"
        try:
            d.mkdir(parents=True)
        except OSError as e:
            raise HTTPException(400, f"保存目录建不了：{e}") from None
    else:
        d = base
    with LOCK:
        STATE["exports"].add(str(d.resolve()))
    return d


def _alloc_items(items: list, total: int | None) -> list[tuple[dict, int]]:
    """把「导出成片数量」分到各开头。

    total 为空/0 → 用每张卡片右下 ×N 自己设的条数（老逻辑）；
    total 有值     → 总数优先，在各开头之间轮流平均分，顺序靠前的多拿一条。
    """
    items = [it for it in items if it and it.get("hook")]
    if not items:
        return []
    if total and total > 0:
        total = max(1, min(200, int(total)))
        n = len(items)
        if total < n:                      # 总数比开头还少：只留前 total 个开头各 1 条
            return [(it, 1) for it in items[:total]]
        base, extra = divmod(total, n)
        return [(it, base + (1 if i < extra else 0)) for i, it in enumerate(items)]
    return [(it, max(1, min(20, int(it.get("count") or 1)))) for it in items]


@app.post("/api/name/preview")
def name_preview(body: dict = Body(...)):
    """命名模板实时预览。

    只做格式化，不查磁盘——真实导出遇到同名会自动往后顺延，这里不假装知道。
    前后端共用这一份规则，避免界面预览和实际文件名对不上。
    """
    tpl = str(body.get("name_tpl") or "").strip()
    if not tpl:
        return {"ok": True, "empty": True, "names": []}
    try:
        r = naming.preview(tpl, body.get("count") or 3)
    except naming.NameTemplateError as e:
        return {"ok": False, "msg": str(e)}
    r["ok"] = True
    return r


# ── 多模态识别 / 自动混剪 ────────────────────────────────────────────
def _mm_cache_for(p: dict) -> dict | None:
    """项目没换片源时复用落盘的画面 / 声音特征。"""
    path = mmmod.cache_path(p["name"], ROOT)
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if d.get("version") != mmmod.CACHE_VERSION or d.get("name") != p["name"]:
        return None
    eps = d.get("eps") or {}
    for e in p["episodes"]:
        r = eps.get(str(e["idx"]))
        if (not r or r.get("file") != e["file"]
                or abs(float(r.get("dur", -1)) - float(e["dur"])) > 0.5):
            return None
    return d


def _cur_project() -> tuple[dict | None, dict | None]:
    """服务刚重启时 STATE 还是空的：先按现有 /api/state 的规则接回上一部剧。"""
    with LOCK:
        p, a = STATE["project"], STATE["analysis"]
    if not p:
        _restore_last_project()
        with LOCK:
            p, a = STATE["project"], STATE["analysis"]
    return p, a


def _mm_fused(p: dict, a: dict) -> dict:
    """内存里没有就现场融合一次；没有深度缓存时纯文本降级也能出方案。"""
    with LOCK:
        f = STATE.get("multimodal")
    if f and f.get("project") == p["name"] and f.get("units"):
        return f
    cache = _mm_cache_for(p)
    fused = mmmod.fuse(p, (a or {}).get("beats") or [], p.get("acts") or [],
                       cache, (a or {}).get("highlights") or [])
    fused.update(project=p["name"], deep=bool(cache))
    with LOCK:
        STATE["multimodal"] = fused
    return fused


@app.get("/api/multimodal")
def multimodal_state():
    p, a = _cur_project()
    if not p:
        return {"ready": False, "deep": False, "stats": mmmod.summarize([]), "topics": []}
    f = _mm_fused(p, a or {})
    return {"ready": True, "deep": bool(f.get("deep")), "source": f.get("source"),
            "stats": f["stats"], "topics": f["stats"]["topics"], "units": len(f["units"]),
            "styles": {k: v["label"] for k, v in autocutmod.STYLES.items()}}


@app.post("/api/multimodal/scan")
def multimodal_scan(body: dict = Body(default={})):
    """全剧画面 / 声音采样（后台任务），完成后重算融合结果。"""
    p, a = _cur_project()
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    force = bool(body.get("force", False))
    _job_start("multimodal")

    def work():
        _job_emit(2, "准备多模态识别")
        mmmod.scan_project(p, ROOT, force=force,
                           progress=lambda pct, msg: _job_emit(2 + pct * 0.88, msg))
        cache = _mm_cache_for(p)
        fused = mmmod.fuse(p, (a or {}).get("beats") or [], p.get("acts") or [],
                           cache, (a or {}).get("highlights") or [])
        fused.update(project=p["name"], deep=bool(cache))
        _job_emit(95, "融合主题 / 场景 / 情绪 / 节奏")
        with LOCK:
            STATE["multimodal"] = fused
            STATE["autoplan"], STATE["hlplan"] = None, None
        return {"ready": True, "deep": bool(cache), "stats": fused["stats"],
                "units": len(fused["units"])}

    _bg(work)
    return {"ok": True}


AUTOCUT_MAX_PLANS = 9


def _ac_plan_of(raw: dict, idx: int) -> dict:
    """把前端提交的一条混剪方案归一成引擎参数；非法值直接 400，并指明是哪一条。

    批量任务的参数校验放在起任务之前：一条方案写错就整批拒绝，
    不会出现"跑完 3 条才发现第 4 条风格不存在"。
    """
    name = str(raw.get("name") or "").strip()[:24] or f"方案{idx:02d}"
    try:
        target = float(raw.get("target", 180))
    except (TypeError, ValueError):
        raise HTTPException(400, f"方案「{name}」的目标时长不是数字")
    if target < 30 or target > 900:
        raise HTTPException(400, f"方案「{name}」的目标时长请填 30-900 秒")
    style = str(raw.get("style") or "steady")
    if style not in autocutmod.STYLES:
        raise HTTPException(400, f"方案「{name}」的节奏风格不支持：{style}")
    trans = str(raw.get("transition") or "auto")
    if trans not in ("auto", "soft", "cut"):
        raise HTTPException(400, f"方案「{name}」的转场不支持：{trans}")
    return {"index": idx, "name": name,
            "topic": str(raw.get("topic") or "").strip()[:30],
            "target": target, "style": style, "transition": trans,
            "relax": bool(raw.get("relax", False))}


@app.post("/api/autocut/plan")
def autocut_plan(body: dict = Body(...)):
    """生成自动混剪方案；失败时返回结构化反馈（素材不足 / 主题冲突 / 节奏不匹配）。"""
    p, a = _cur_project()
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    f = _mm_fused(p, a or {})
    r = autocutmod.build(
        p, f["units"],
        topic=str(body.get("topic") or "").strip(),
        target=float(body.get("target", 180)),
        style=str(body.get("style") or "steady"),
        transition=str(body.get("transition") or "auto"),
        relax=bool(body.get("relax", False)))
    with LOCK:
        STATE["autoplan"] = r["plan"] if r.get("plan") else None
    r["deep"] = bool(f.get("deep"))
    r["detected"] = f["stats"]["topics"][:6]
    r["units"] = len(f["units"])
    return r


@app.post("/api/autocut/render")
def autocut_render(body: dict = Body(...)):
    """把自动混剪方案渲染成完整 mp4（复用主渲染管线，含软转场淡入淡出）。"""
    p, _a = _cur_project()
    with LOCK:
        pl = STATE.get("autoplan")
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    if not pl:
        raise HTTPException(400, "先生成自动混剪方案")
    title = (body.get("title") or (p["name"] + "_自动混剪")).strip()
    safe = _safe_name(title)
    tpl = _name_tpl(body)
    outdir = _out_dir(body, safe)
    if tpl:
        out = naming.Namer(outdir, tpl).next()
    else:
        out = outdir / f"{safe}.mp4"
        if out.exists():
            out = outdir / f"{safe}_{random.randint(1, 999)}.mp4"
    opts = _pack_opts(body, title)
    _simple_guard(pl, body, "自动混剪方案")
    _job_start("autocut")

    def work():
        ctl = _job_ctl()
        r = _render_out(p, pl, str(out), opts, _job_emit, ctl)
        r.update(dir=str(outdir), name=out.name, mode="auto_remix")
        return r

    _bg(work)
    return {"ok": True, "out": str(out), "dir": str(outdir)}


@app.post("/api/autocut/batch")
def autocut_batch(body: dict = Body(...)):
    """多方案批量混剪：每条方案独立建方案、独立渲染，单条失败不影响其他条。

    与单方案流程的关系：
      · `/api/autocut/plan` + `/api/autocut/render` 保持原样（一条方案、可先看清单再出片）；
      · 本接口把「建方案 → 出片」串成一次任务，方案参数各自独立，
        结果按 `序号 + 方案名` 命名，便于回查是哪套参数产出的。
    """
    p, a = _cur_project()
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    raw = body.get("plans")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(400, "至少配置一个混剪方案")
    if len(raw) > AUTOCUT_MAX_PLANS:
        raise HTTPException(400, f"一次最多 {AUTOCUT_MAX_PLANS} 个方案")
    plans = [_ac_plan_of(x if isinstance(x, dict) else {}, i + 1)
             for i, x in enumerate(raw)]
    f = _mm_fused(p, a or {})
    title = (body.get("title") or (p["name"] + "_自动混剪")).strip()
    safe = _safe_name(title)
    outdir = _out_dir(body, safe)
    opts = _pack_opts(body, title)
    tpl = _name_tpl(body)
    namer = naming.Namer(outdir, tpl) if tpl else None

    _simple_guard({"estimated": 0.0}, body, "自动混剪方案")   # 先校验包装本身放得下
    _job_start("autocut_batch")
    with LOCK:
        STATE["job"]["items"] = [{
            "index": pl["index"], "name": pl["name"], "state": "pending",
            "pct": 0, "msg": "等待", "out": "", "error": "",
            "target": pl["target"], "style": pl["style"],
        } for pl in plans]
    n = len(plans)
    _job_emit(0, f"共 {n} 条方案，逐条生成并出片", "plan")

    def set_item(i: int, **kw):
        with LOCK:
            for it in (STATE["job"] or {}).get("items") or []:
                if it.get("index") == i:
                    it.update(kw)
                    break

    def work():
        ctl = _job_ctl()
        results, errors = [], []
        for k, pl in enumerate(plans):
            if ctl is not None:
                ctl.check()          # 取消后不再开新的一条；暂停在条与条之间生效
            i, name = pl["index"], pl["name"]
            base_pct = k / n * 100.0
            set_item(i, state="building", msg="生成方案")
            _job_emit(base_pct, f"方案{i}「{name}」· 生成混剪方案", "plan")
            try:
                r = autocutmod.build(
                    p, f["units"], topic=pl["topic"], target=pl["target"],
                    style=pl["style"], transition=pl["transition"],
                    relax=pl["relax"])
                plan = r.get("plan")
                if not plan:
                    fb = r.get("feedback") or {}
                    raise RuntimeError(fb.get("msg") or "素材不足，无法生成方案")
                segs = int((r.get("metrics") or {}).get("segments")
                           or len(plan.get("segments") or []))
                set_item(i, segments=segs, estimated=plan.get("estimated"))
                # 文件名带「序号 + 方案名」，一串成片里能直接看出是哪套参数
                tag = f"{i:02d}_{_safe_name(name)}"
                if namer:
                    base = namer.next()
                    out = base.with_name(f"{base.stem}__{tag}{base.suffix}")
                else:
                    out = outdir / f"{safe}__{tag}.mp4"
                    if out.exists():
                        out = outdir / f"{safe}__{tag}_{random.randint(1, 999)}.mp4"
                _simple_guard(plan, body, f"方案{i}「{name}」")
                set_item(i, state="rendering", out=str(out), msg="渲染中")

                def emit(pct: float, msg: str, _i=i, _name=name, _base=base_pct):
                    _job_emit(_base + max(0.0, min(100.0, pct)) / 100.0 * (100.0 / n),
                              f"方案{_i}「{_name}」· {msg}", "render")
                    set_item(_i, pct=round(max(0.0, min(100.0, pct)), 1), msg=msg)

                rr = _render_out(p, plan, str(out),
                                 {**opts, "title": f"{title} · {name}"}, emit, ctl)
                results.append({
                    "plan": i, "name": name, "out": rr["video"], "file": out.name,
                    "duration": rr.get("duration"), "size_mb": rr.get("size_mb"),
                    "segments": segs, "target": pl["target"], "style": pl["style"],
                    "topic": pl["topic"], "transition": pl["transition"],
                    "relax": pl["relax"],
                })
                set_item(i, state="done", pct=100, msg="完成",
                         duration=rr.get("duration"), size_mb=rr.get("size_mb"))
                _job_emit((k + 1) / n * 100.0, f"方案{i}「{name}」· 完成", "render")
            except ExportCancelled:
                set_item(i, state="cancelled", msg="已取消")
                raise                # 取消是整批结束，不是「这条失败」
            except Exception as e:  # noqa: BLE001 单条失败不能拖垮整批
                msg = str(e)[:200]
                errors.append({"plan": i, "name": name, "error": msg})
                set_item(i, state="error", error=msg, msg="失败")
                print(f"[autocut-batch] 方案{i}「{name}」失败：{msg}", flush=True)
                _job_emit((k + 1) / n * 100.0,
                          f"方案{i}「{name}」· 失败（继续下一条）", "render")
        return {"total": n, "done": len(results), "failed": len(errors),
                "results": results, "errors": errors,
                "dir": str(outdir), "title": title}

    _bg(work)
    return {"ok": True, "total": n, "dir": str(outdir), "plans": plans}


@app.post("/api/plan/identify")
def plan_identify(body: dict = Body(default={})):
    """识别一个方案：混剪 / 普通剪辑，以及与现有方案是否重复。

    `plan` 直接给方案体；或传 `source=auto|seq|hl` 识别当前已生成的那一个。
    不传 refs 时，自动拿另外两类当前方案做参照（重复判定需要参照才有意义）。
    """
    src = str(body.get("source") or "").strip().lower()
    with LOCK:
        p = STATE.get("project")
        raw = body.get("plan")
        cur = {"auto": STATE.get("autoplan"), "seq": STATE.get("plan"),
               "hl": STATE.get("hlplan")}
    if raw is None:
        if src not in cur:
            raise HTTPException(400, "请传入 plan，或指定 source=auto|seq|hl")
        raw = cur.get(src)
        if not raw:
            raise HTTPException(400, "当前没有可识别的方案，先生成一次")
    refs = body.get("refs")
    if not isinstance(refs, list):
        refs = [{"name": n, "segments": (x or {}).get("segments") or []}
                for n, x in cur.items() if x and x is not raw]
    r = planidmod.identify(raw, refs=refs, project=p)
    r["source"] = src or "inline"
    r["refs"] = [str(x.get("name")) for x in refs]
    return r


@app.post("/api/highlight/plan")
def highlight_plan(body: dict = Body(...)):
    """高光剪辑：整剧扫描 → 按目标时长选片 → 每段去尾帧 → 生成集锦方案。"""
    p, a = _cur_project()
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    if not (a and a.get("beats")):
        raise HTTPException(400, NO_SUB_MSG)
    try:
        target = float(body.get("target", 600))
    except (TypeError, ValueError):
        target = 600.0
    if target < 60 or target > hlcut.MAX_TARGET:
        raise HTTPException(400, f"高光目标时长请填 1-{int(hlcut.MAX_TARGET / 60)} 分钟")
    try:
        r = hlcut.build(
            p, a["beats"], p.get("acts") or [],
            target=target,
            end_mode=str(body.get("end_mode") or "auto"),
            end_key=str(body.get("end_key") or ""),
            end_ep=body.get("end_ep"), end_start=body.get("end_start"),
            end_end=body.get("end_end"),
            tail_mode=str(body.get("tail_mode") or "auto"),
            tail_fixed=float(body.get("tail_fixed", 0.5) or 0.5),
            max_size_mb=float(body.get("max_size_mb", 400) or 400),
            relax=bool(body.get("relax", False)),
            story_mode=str(body.get("story_mode") or "off"))
    except (TypeError, ValueError) as e:
        raise HTTPException(400, f"高光方案参数不对：{e}") from None
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from None
    with LOCK:
        STATE["hlplan"] = r.get("plan")
    return r


@app.post("/api/highlight/render")
def highlight_render(body: dict = Body(...)):
    """渲染高光集锦；码率由 400MB 上限反推，超限会自动重压。"""
    p, _a = _cur_project()
    with LOCK:
        pl = STATE.get("hlplan")
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    if not pl:
        raise HTTPException(400, "先生成高光剪辑方案")
    if not pl.get("complete") and not bool(body.get("relax", False)):
        raise HTTPException(400, "素材不足，成片会明显短于目标时长；"
                                 "请降低目标时长，或勾选「放宽限制」")
    title = (body.get("title") or (p["name"] + "_高光")).strip()
    safe = _safe_name(title)
    tpl = _name_tpl(body)
    outdir = _out_dir(body, safe)
    if tpl:
        out = naming.Namer(outdir, tpl).next()
    else:
        out = outdir / f"{safe}.mp4"
        if out.exists():
            out = outdir / f"{safe}_{random.randint(1, 999)}.mp4"
    opts = _pack_opts(body, title)
    bit = pl.get("bitrate") or {}
    opts.update({
        "vbitrate": int(bit.get("video_kbps") or 0),
        "audio_kbps": int(bit.get("audio_kbps") or 96),
        "max_size_mb": float(bit.get("max_size_mb") or 400),
    })
    _simple_guard(pl, body, "高光剪辑方案")
    _job_start("highlight")

    def work():
        ctl = _job_ctl()
        r = _render_out(p, pl, str(out), opts, _job_emit, ctl)
        r.update(dir=str(outdir), name=out.name, mode="highlight_cut")
        return r

    _bg(work)
    return {"ok": True, "out": str(out), "dir": str(outdir)}


@app.post("/api/render")
def render(body: dict = Body(...)):
    with LOCK:
        p, pl = STATE["project"], STATE["plan"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    if not pl:
        raise HTTPException(400, "先生成顺剪方案")
    title = (body.get("title") or p["name"]).strip()
    safe = _safe_name(title)
    tpl = _name_tpl(body)
    outdir = _out_dir(body, safe)
    if tpl:
        # 模板模式：末尾数字就是起始序号；同名文件由 Namer 顺延，不覆盖旧成片
        out = naming.Namer(outdir, tpl).next()
    else:
        out = outdir / f"{safe}.mp4"
        if out.exists():
            out = outdir / f"{safe}_{random.randint(1, 999)}.mp4"
    opts = _pack_opts(body, title)
    _budget_guard(pl, body)      # 包装 / 硬上限 / 人工删拍变了 → 409 方案需更新
    _job_start("render")

    def work():
        ctl = _job_ctl()
        r = _render_out(p, pl, str(out), opts, _job_emit, ctl)
        r["dir"] = str(outdir)
        r["name"] = out.name
        r["budget"] = budmod.summary(pl.get("estimated") or 0.0, opts, pl)
        return r

    _bg(work)
    return {"ok": True, "out": str(out), "dir": str(outdir)}


@app.post("/api/batch")
def batch(body: dict = Body(...)):
    """批量产出：[{hook:{g0,g1}, count:n, ends:[{g0,g1}|null,...]}]，
    可用 total 直接指定本批总条数；ends[k-1] 为第 k 条指定结尾钩子（null=自动轮换）。"""
    with LOCK:
        p, a = STATE["project"], STATE["analysis"]
    if not p or not a:
        raise HTTPException(400, "还没有导入剧集")
    if not a.get("beats"):
        raise HTTPException(400, NO_SUB_MSG)
    items = body.get("items") or []
    if not items:
        raise HTTPException(400, "先在高光钩子候选里用 ×N 选出要批量产出的开头")
    total = _to_int(body.get("total"))
    alloc = _alloc_items(items, total)
    if not alloc:
        raise HTTPException(400, "先在高光钩子候选里用 ×N 选出要批量产出的开头")
    target = _to_num(body.get("target", 360))
    if target is None:
        raise HTTPException(400, "目标时长请填 1-25 分钟")
    if target < 60 or target > 1500:
        raise HTTPException(400, "目标时长请填 1-25 分钟")
    end_hook = body.get("end_hook")
    jitter = min(0.5, max(0.0, _to_num(body.get("jitter"), 0.12)))
    end_mode = str(body.get("end_mode") or "auto")
    tightness = _to_num(body.get("tightness"), 0.0)
    end_ep = _to_int(body.get("end_ep"))
    lead = _to_lead(body.get("hook_lead"))
    tm, tf = _to_tail(body)
    md, extra, strict = _plan_budget(body)
    title = (body.get("title") or p["name"]).strip()
    safe = _safe_name(title)
    tpl = _name_tpl(body)
    outdir = _out_dir(body, safe)
    namer = naming.Namer(outdir, tpl) if tpl else None
    opts = _pack_opts(body, title)

    jobs = []
    for hi, (it, n) in enumerate(alloc, 1):
        # ends: 每条成片可单独指定结尾钩子 {g0,g1}（下标 = 第几条-1），null = 自动
        ends = it.get("ends") if isinstance(it.get("ends"), list) else []
        ends = list(ends)[:n] + [None] * max(0, n - len(ends))
        for k in range(1, n + 1):
            jobs.append((hi, k, n, it["hook"], ends[k - 1]))

    _job_start("batch")

    def work():
        ctl = _job_ctl()
        results = []
        errors = []
        total_jobs = len(jobs)
        # 每个开头已经出过的结尾落点（整剧时间，秒）：同一开头轮换出的结尾如果和
        # 已出的一样，就只是「换个切法」而不是「另一个结尾」，不拿来凑条数
        ends_done: dict[int, list[float]] = {}
        for idx, (hi, k, n, hook, end_pick) in enumerate(jobs):
            if ctl is not None:
                ctl.check()          # 取消后不再开下一条；暂停在条与条之间生效
            # 第 1 条用标准方案；第 k 条 vary=k-1：结尾强制轮换到第 k 优候选，
            # 而不是靠随机碰运气（随机大多落回 top1，两条就一模一样了）。
            # 本条指定了结尾（批量结尾指定面板）→ 用 point 模式精确卡到那里
            eh_k = None
            if isinstance(end_pick, dict) and end_pick.get("g1"):
                try:
                    g1 = min(p["total"], max(0.0, float(end_pick["g1"])))
                    if g1 > 0:
                        eh_k = {"g0": max(0.0, float(end_pick.get("g0") or 0)), "g1": g1}
                except (TypeError, ValueError):
                    eh_k = None
            seed = random.randrange(1, 2**31) if k > 1 else None
            try:
                pl = planmod.build(p, a["beats"], target=target, hook=hook,
                                   end_hook=eh_k or end_hook,
                                   end_mode="point" if eh_k else end_mode,
                                   seed=seed,
                                   jitter=jitter if seed else 0.0,
                                   tightness=tightness,
                                   end_ep=end_ep, vary=k - 1, lead=lead,
                                   tail_mode=tm, tail_fixed=tf,
                                   max_dur=md, pack_extra=extra,
                                   strict_hook=strict and not eh_k)
            except Exception as e:  # noqa: BLE001  单个开头排不出方案，跳过别拖垮整批
                errors.append({"hook": hi, "copy": k, "msg": str(e), "code": "no_plan"})
                print(f"[batch] 开头{hi} 第{k}条 跳过：{e}", flush=True)
                continue
            planmod.restat(p, pl)
            end_g1 = float((pl.get("to") or {}).get("g1") or 0.0)
            done = ends_done.setdefault(hi, [])
            if k > 1 and any(abs(end_g1 - x) < 2.0 for x in done):
                msg = (f"没有第 {k} 个不同的合规结尾：这个开头在时长范围内只有 "
                       f"{len(done)} 个可用落点，其余会重复或超出时长约束，这条不出")
                errors.append({"hook": hi, "copy": k, "msg": msg,
                               "code": "no_more_endings", "available": len(done)})
                print(f"[batch] 开头{hi} 第{k}条 跳过：{msg}", flush=True)
                continue
            if k > 1 and md is not None and pl.get("end_quality") == "fallback":
                # 设了硬上限时，「超出目标时长窗口的兜底落点」不算合规结尾：
                # 宁可少出一条并说明原因，也不拿一条明显偏短的片子凑数。
                msg = (f"没有第 {k} 个合规结尾：其余落点都超出目标时长窗口"
                       f"（只有 {len(done)} 个在窗口内），这条不出")
                errors.append({"hook": hi, "copy": k, "msg": msg,
                               "code": "no_more_endings", "available": len(done)})
                print(f"[batch] 开头{hi} 第{k}条 跳过：{msg}", flush=True)
                continue
            done.append(end_g1)
            with LOCK:
                STATE["plan"] = pl
            # 序号按「实际开始渲染」的顺序发：方案排不出来的那条不占号，
            # 渲染阶段失败的那条占号作废（不回收），避免复用号撞上残留半成品
            out = namer.next() if namer else outdir / f"{safe}_开头{hi:02d}_{k:02d}.mp4"

            def emit(pct: float, msg: str, _idx=idx, _hi=hi, _k=k, _n=n):
                _job_emit((_idx + max(0.0, min(100.0, pct)) / 100.0) / total_jobs * 100.0,
                          f"开头{_hi} · 第{_k}/{_n}条 · {msg}")

            try:
                r = _render_out(p, pl, str(out), opts, emit, ctl)
            except ExportCancelled:
                raise                # 取消是整批结束，不是「这条渲染失败」
            except Exception as e:  # noqa: BLE001  单条渲染失败，别把整批带下去
                errors.append({"hook": hi, "copy": k, "msg": f"渲染失败：{e}",
                               "code": "render_failed"})
                print(f"[batch] 开头{hi} 第{k}条 渲染失败：{e}", flush=True)
                continue
            # 指定的结尾若离目标时长太远会被引擎退回自动，这里按实际落点如实标注
            to_g1 = float((pl.get("to") or {}).get("g1") or 0)
            spec_used = bool(eh_k) and abs(to_g1 - eh_k["g1"]) < 0.5
            results.append({"video": r["video"], "duration": r["duration"],
                            "size_mb": r["size_mb"], "hook": hi, "copy": k,
                            "name": out.name,
                            "duration_check": r.get("duration_check"),
                            "from": pl.get("from"), "to": pl.get("to"),
                            "end_reason": pl.get("end_reason"),
                            "end_quality": pl.get("end_quality"),
                            "end_spec": spec_used})
        return {"count": len(results), "results": results, "errors": errors,
                "dir": str(outdir), "total": total_jobs,
                # 可出数量与缺少原因分开报：请求了几条、实际出了几条、每条为什么没出
                "requested": total_jobs, "produced": len(results),
                "skipped": [{"hook": e["hook"], "copy": e["copy"],
                             "reason": e.get("code") or "no_plan"} for e in errors],
                "budget": budmod.summary(0.0, opts, None)}

    _bg(work)
    return {"ok": True, "total": len(jobs), "dir": str(outdir)}


@app.post("/api/reveal")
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


@app.get("/api/segcache")
def segcache_state():
    """已编码片段缓存：命中它就跳过重编码。重复导出 / 批量多投的主要提速来源。"""
    return {"ok": True, **segcachemod.stats()}


@app.post("/api/segcache/clear")
def segcache_clear():
    """清空片段缓存（安全：正在跑的导出已经把需要的片段硬链接进中间目录）。"""
    return {"ok": True, "removed": segcachemod.clear()}


@app.get("/api/audiocache")
def audiocache_state():
    """整集音频预归一缓存：命中后最终混流不再做 loudnorm（按集归一模式）。"""
    return {"ok": True, **audiocachemod.stats()}


@app.post("/api/audiocache/clear")
def audiocache_clear():
    return {"ok": True, "removed": audiocachemod.clear()}


@app.get("/api/hooksem")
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


@app.post("/api/hooksem/config")
def hooksem_config(body: dict = Body(default={})):
    """配置当前项目的语义复判：enabled / endpoint / model / api_key。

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
        if body.get("clear_key"):
            cfg.pop("api_key", None)
        p["hook_semantic"] = cfg
        projmod.save(p)
    return {"ok": True, "enabled": hooksem.enabled(cfg),
            "config": {k: v for k, v in cfg.items() if k != "api_key"},
            "has_key": bool(cfg.get("api_key")),
            "msg": "已保存，重新识别钩子时生效"}


@app.post("/api/hooksem/clear")
def hooksem_clear():
    return {"ok": True, "removed": hooksem.clear_cache()}


# ── 三段式钩子识别：高召回 → 观众视角复核 → 误判样本迭代 ─────────────
@app.get("/api/hookpipeline")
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


@app.post("/api/hookpipeline/config")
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


@app.post("/api/hookpipeline/feedback")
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


@app.delete("/api/hookpipeline/feedback")
def hookpipeline_feedback_delete(body: dict = Body(...)):
    """删除单个误判样本。"""
    try:
        ep, g0 = int(body.get("ep")), float(body.get("g0"))
    except (TypeError, ValueError):
        raise HTTPException(400, "ep / g0 必须是数字")
    return {"ok": hookfeedback.remove(ep, g0), "stats": hookfeedback.stats()}


@app.post("/api/hookpipeline/feedback/clear")
def hookpipeline_feedback_clear():
    return {"ok": True, "removed": hookfeedback.clear()}


@app.get("/api/hookpipeline/report")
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


@app.get("/api/job")
def job():
    return STATE["job"] or {"state": "idle", "progress": 0, "msg": ""}


def _export_job() -> tuple[dict, ExportCtl]:
    """取当前导出任务 + 控制器；不是导出任务 / 已经结束就给出可读原因。"""
    with LOCK:
        j = STATE.get("job") or {}
        ctl = _JOB_CTL
    if not j or j.get("state") != "running":
        raise HTTPException(400, "当前没有正在进行的任务")
    if j.get("kind") not in EXPORT_KINDS:
        raise HTTPException(400, "只有导出任务支持暂停 / 取消；导入、识别和扫描请等它跑完")
    if ctl is None:
        raise HTTPException(409, "任务正在收尾，已无法暂停 / 取消")
    return j, ctl


@app.post("/api/job/pause")
def job_pause(body: dict = Body(default={})):
    """暂停 / 继续导出。body: {"paused": true|false}。

    暂停在片段边界生效（当前片段编完才停住），继续后接着往下走；
    重复点暂停 / 继续是幂等的，返回 changed=false。
    """
    body = body if isinstance(body, dict) else {}
    paused = bool(body.get("paused", True))
    j, ctl = _export_job()
    changed = ctl.pause() if paused else ctl.resume()
    with LOCK:
        cur = STATE.get("job")
        if not cur or cur is not j:
            raise HTTPException(409, "任务状态已变化，请刷新后再试")
        cur["paused"] = paused
        if paused:
            cur["msg"] = "已暂停（当前片段编完生效）· 点「继续导出」恢复"
        elif changed:
            cur["msg"] = "继续导出…"
        snap = dict(cur)
    return {"ok": True, "paused": paused, "changed": changed, "job": snap}


@app.post("/api/job/cancel")
def job_cancel():
    """取消导出：终止正在跑的 ffmpeg，未完成的成片文件会被删除，不记为完成。"""
    j, ctl = _export_job()
    with LOCK:
        cur = STATE.get("job")
        if not cur or cur is not j:
            raise HTTPException(409, "任务状态已变化，请刷新后再试")
        if cur.get("cancel_requested"):
            return {"ok": True, "changed": False, "job": dict(cur)}   # 重复点击幂等
        cur["cancel_requested"] = True
        cur["paused"] = False
        cur["msg"] = "正在取消，未完成文件会被删除…"
    ctl.cancel()
    with LOCK:
        return {"ok": True, "changed": True, "job": dict(STATE.get("job") or {})}


@app.get("/api/video")
def video(path: str):
    p = Path(path)
    if not p.exists() or p.suffix.lower() != ".mp4":
        raise HTTPException(404, "文件不存在")
    rp = p.resolve()
    with LOCK:
        exports = set(STATE["exports"])
    # 只放行项目内文件，和本次会话导出到外部文件夹的成片
    if ROOT not in rp.parents and str(rp.parent) not in exports:
        raise HTTPException(403, "只允许访问项目内文件")
    return FileResponse(str(p), media_type="video/mp4")


@app.get("/api/file")
def get_file(p: str):
    """本地素材直读：图片（logo/模板/尾帧）+ 视频（成片预览用的视频尾帧）。"""
    f = Path(p)
    mt = MEDIA_TYPES.get(f.suffix.lower())
    if not f.exists() or not mt:
        raise HTTPException(404, "文件不存在，或不是可预览的图片/视频")
    return FileResponse(str(f), media_type=mt)


@app.get("/api/src")
def src_video(ep: int):
    """某一集的原片视频流，给高光钩子/结尾候选做预览播放（支持 Range 拖动）。"""
    with LOCK:
        p = STATE["project"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    try:
        e = projmod.ep_by_idx(p, int(ep))
    except KeyError:
        raise HTTPException(404, f"没有第 {ep} 集")
    f = Path(e["path"])
    if not f.exists():
        raise HTTPException(404, f"找不到第 {ep} 集的视频文件：{e['file']}")
    return FileResponse(str(f), media_type="video/mp4")


THUMB_LIMIT = 2000
# 抽帧是 6 路并发生成，`_thumb_new += 1` 在多线程下会丢计数（+= 不是原子操作），
# 结果就是「该清理的时候没触发」。用 itertools.count 的 next() 拿递增号，
# GIL 下天然原子，不用再加锁。
_thumb_new = itertools.count(1)


def _prune_thumbs(limit: int = THUMB_LIMIT) -> None:
    """抽帧缓存 LRU：只留最近 limit 张。

    以前每张缩略图按「文件名+时间点」永久留盘，长时间多剧切换后会无限堆积。
    只在生成新图时低频触发，避免每次请求都扫一遍目录。
    """
    try:
        files = [p for p in THUMBS.glob("*.jpg") if p.is_file()]
        if len(files) <= limit:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files[:len(files) - limit]:
            try:
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass


# 抽帧要起 ffmpeg：刷新页面时二十多张卡片会同时请求，不限制并发会互相抢 CPU，
# 实测 6 路左右吞吐最好、也最稳。
_THUMB_SEM = threading.Semaphore(6)


def _thumb_key(ep: dict, t: float) -> Path:
    tt = max(0.0, min(float(ep["dur"]) - 0.1, float(t)))
    # 只按文件名会串图：两部剧都有 01.mp4 时，「01_42.jpg」会被上一部剧复用，
    # 换剧后候选卡片显示的是别的剧的画面。路径哈希进 key，彻底分开。
    h = hashlib.sha1(str(Path(ep.get("path") or ep.get("file") or "")).lower()
                     .encode("utf-8")).hexdigest()[:8]
    return THUMBS / f"{h}_{int(tt * 2)}.jpg"


def _ensure_thumb(ep: dict, t: float) -> Path:
    """取（必要时生成）一帧缩略图，返回文件路径。"""
    key = _thumb_key(ep, t)
    if key.exists():
        return key
    with _THUMB_SEM:
        if not key.exists():          # 排队期间别人可能已经生成
            tt = max(0.0, min(float(ep["dur"]) - 0.1, float(t)))
            ffmpegx.run(["-y", "-threads", "1", "-ss", f"{tt:.2f}", "-i", ep["path"],
                         "-frames:v", "1", "-an", "-vf", "scale=180:-2", "-q:v", "5",
                         str(key)], timeout=60, check=False)
            if next(_thumb_new) % 50 == 0:
                _prune_thumbs()
    return key


def _prewarm_thumbs(limit: int = 24) -> None:
    """分析完成后后台预热：先候选缩略图（首屏可见），再逐集尾帧（建方案要用）。

    以前缩略图是一张张串行生成的（24 张约 3.5 秒）；改成 6 路并发后
    约 0.7 秒完成。尾帧检测放在缩略图之后，避免十几个 ffmpeg 一起抢 CPU。
    """
    def run():
        try:
            with LOCK:
                p, a = STATE["project"], STATE["analysis"]
            if not p:
                return
            from concurrent.futures import ThreadPoolExecutor

            items = []
            for c in ((a or {}).get("highlights") or [])[:limit]:
                try:
                    ep = projmod.ep_by_idx(p, c["ep"])
                    in_ep = max(0.0, float(c["g0"]) - ep["offset"])
                    t = in_ep + min(0.8, max(0.2, float(c.get("dur") or 6) * 0.35))
                    items.append((ep, min(t, max(0.0, ep["dur"] - 0.2))))
                except Exception:     # noqa: BLE001
                    continue

            def thumb(pair):
                try:
                    _ensure_thumb(pair[0], pair[1])
                except Exception:     # noqa: BLE001
                    pass

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(thumb, items))

            from engine import tailcard

            def tail(e):
                try:
                    tailcard.card_len(e.get("path", ""), float(e.get("dur", 0.0)))
                except Exception:     # noqa: BLE001
                    pass

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(tail, p.get("episodes") or []))
        except Exception:             # noqa: BLE001
            pass
    threading.Thread(target=run, daemon=True, name="thumb-prewarm").start()


@app.get("/api/frame")
def frame(ep: int, t: float = 1.0):
    with LOCK:
        p = STATE["project"]
    if not p:
        raise HTTPException(400, "还没有导入剧集")
    try:
        e = projmod.ep_by_idx(p, ep)
    except KeyError:
        # 与 /api/src 保持一致：集号越界是「找不到」，不是服务端故障。
        # 以前这里让 KeyError 冒出去，前端拿到 500 会当成后端崩了。
        raise HTTPException(404, f"没有第 {ep} 集") from None
    key = _ensure_thumb(e, t)
    if not key.exists():
        raise HTTPException(404, "取帧失败")
    return FileResponse(str(key), media_type="image/jpeg")


VID_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts", ".wmv"}


@app.get("/api/doctor")
def doctor():
    """自检：换电脑后画面黑、取帧失败时，一眼看出缺什么。
    检查 ffmpeg 能否执行、目录能否写、源视频还在不在、真取一帧试试。"""
    items: list[dict] = []

    def add(ok: bool, item: str, msg: str) -> None:
        items.append({"ok": bool(ok), "item": item, "msg": msg})

    ff = None
    try:
        ff = ffmpegx.ffmpeg()
        # -version 的输出在 stdout（probe 用的 stderr 是空的），别拿错流
        r = ffmpegx.run(["-version"], timeout=20, check=False)
        lines = (r.stdout or r.stderr).decode("utf-8", "replace").strip().splitlines()
        ver = lines[0] if lines else "可用"
        add(True, "ffmpeg 引擎", f"{ver}（{ff}）")
    except Exception as e:  # noqa: BLE001
        add(False, "ffmpeg 引擎", f"用不了：{e}。多半是 bin\\ffmpeg.exe 被杀毒软件隔离了，"
                                  f"把整个文件夹加进白名单再解压一次")

    for name, d in (("data 目录", DATA), ("缩略图缓存", THUMBS), ("输出目录", OUTPUT)):
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".wtest"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            add(True, name + "可写", str(d))
        except Exception as e:  # noqa: BLE001
            add(False, name + "可写", f"{d} 写不进去：{e}（别放在只读位置或受保护目录）")

    with LOCK:
        p = STATE["project"]
    if not p:                    # 刚重启还没人调过 /api/state 时，先把上次的项目接回来
        _restore_last_project()
        with LOCK:
            p = STATE["project"]
    if p and p.get("episodes"):
        e = p["episodes"][0]
        src = Path(e.get("path", ""))
        add(src.exists(), "源视频",
            f"第 {e['idx']} 集：{src}" if src.exists()
            else f"第 {e['idx']} 集文件不在了：{src}——视频文件夹没跟过来，或盘符/路径变了，"
                 f"重新导入一次这个项目的文件夹即可")
        if ff and src.exists():
            tmp = THUMBS / "_doctor.jpg"
            r = ffmpegx.run(["-y", "-ss", "1.00", "-i", str(src), "-frames:v", "1",
                             "-vf", "scale=180:-2", "-q:v", "5", str(tmp)],
                            timeout=60, check=False)
            ok = tmp.exists() and tmp.stat().st_size > 0
            if ok:
                add(True, "取帧实测", f"第 {e['idx']} 集能正常出图（{tmp.stat().st_size // 1024} KB）")
                tmp.unlink(missing_ok=True)
            else:
                err = r.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
                add(False, "取帧实测", "抽帧失败：" + " / ".join(err))
    else:
        add(True, "源视频", "还没导入项目，导入后再自检")

    try:
        free = shutil.disk_usage(str(OUTPUT)).free / 2 ** 30
        add(free > 2, "磁盘空间", f"输出盘还剩 {free:.1f} GB")
    except Exception:  # noqa: BLE001
        pass

    try:
        hs = hwaccel.detect()
        if hs["mode"] == "hardware":
            bm = hs.get("benchmark") or {}
            extra = (f" 短样片基准：硬件 {bm.get('hw_ms')}ms / 软件 {bm.get('sw_ms')}ms"
                     if bm.get("valid") else "")
            add(True, "硬件解码", f"已启用 {hs['backend_label']}（{hs['backend']}）。{extra}")
        elif hs["capable"]:
            add(True, "硬件解码", f"设备可用，已自动回退软件解码（不影响使用）：{hs['reason']}")
        else:
            add(True, "硬件解码", f"当前使用软件解码（不影响使用）：{hs['reason']}")
        if hs["attempts"]:
            detail = "；".join(f"{a['name']}：{'通过' if a['ok'] else a['reason'][:64]}"
                               for a in hs["attempts"])
            add(True, "后端自检", detail)
        if hs["advisory"]:
            add(True, "解码建议", hs["advisory"])
        if hs["fallbacks"]:
            add(True, "解码回退", f"运行期已自动回退 {hs['fallbacks']} 次；"
                                  f"最近一次：{hs['last_error'] or '无错误信息'}")
        if hs["degraded"]:
            add(True, "解码降级", f"硬件连续失败，已整进程降级为软件解码：{hs['reason']}")
    except Exception as e:  # noqa: BLE001  自检本身异常不能让 doctor 整个 500
        add(True, "硬件解码", f"自检未完成，按软件解码运行：{e}")

    add(True, "运行环境", f"Python {sys.version.split()[0]} · {sys.platform}")
    return {"ok": all(x["ok"] for x in items), "items": items}



@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    ext = Path(file.filename or "x.png").suffix.lower() or ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp") and ext not in VID_EXTS:
        raise HTTPException(400, "只支持 png/jpg/webp 图片或 mp4/mov 等视频")
    name = f"{int(time.time())}_{random.randint(100, 999)}{ext}"
    dest = UPLOADS / name
    dest.write_bytes(await file.read())
    return {"path": str(dest), "name": file.filename}


@app.get("/api/media/info")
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
        out["thumb"] = "/api/file?p=" + requests_quote(str(key))
    return out


def requests_quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s)


CARD_KINDS = ("overlay", "endframe")

NO_SUB_MSG = ("没有读到台词：这个文件夹里既没有字幕文件（srt / ass / vtt），"
              "画面里也没识别到硬字幕。可以点「从画面识别字幕」再试一次，"
              "或给每集配上字幕文件后重新扫描——字幕和视频放同一文件夹、同名或按集数对应均可。")


@app.post("/api/card/preview")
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


@app.get("/api/card/show")
def card_show(kind: str = "overlay"):
    if kind not in CARD_KINDS:
        raise HTTPException(400, "未知预览类型")
    f = DATA / f"_card_{kind}.png"
    if not f.exists():
        raise HTTPException(404, "还没生成预览")
    return FileResponse(str(f), media_type="image/png")


@app.post("/api/folder/pick")
def pick_folder():
    """调系统选择框选文件夹（Windows）。

    便携运行时精简掉了 tkinter，旧实现必然抛 ModuleNotFoundError，
    调用方永远拿到空路径——表现就是「选择文件夹」点了没反应。
    改成 Win32 Shell 的 SHBrowseForFolderW，纯标准库 ctypes，零新增依赖。
    """
    if os.name != "nt":
        return {"folder": "", "error": "系统文件夹选择框仅支持 Windows，请用内置目录浏览器"}
    try:
        import ctypes
        from ctypes import wintypes

        class BROWSEINFO(ctypes.Structure):
            _fields_ = [("hwndOwner", wintypes.HWND), ("pidlRoot", ctypes.c_void_p),
                        ("pszDisplayName", wintypes.LPWSTR), ("lpszTitle", wintypes.LPWSTR),
                        ("ulFlags", ctypes.c_uint), ("lpfn", ctypes.c_void_p),
                        ("lParam", ctypes.c_ssize_t), ("iImage", ctypes.c_int)]

        shell32 = ctypes.windll.shell32
        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFO)]
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
        shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
        buf = ctypes.create_unicode_buffer(1024)
        # BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE | BIF_EDITBOX
        bi = BROWSEINFO()
        bi.pszDisplayName = ctypes.cast(buf, wintypes.LPWSTR)
        bi.lpszTitle = "选择文件夹"
        bi.ulFlags = 0x0001 | 0x0040 | 0x0010
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return {"folder": ""}          # 用户取消
        try:
            out = ctypes.create_unicode_buffer(1024)
            folder = out.value if shell32.SHGetPathFromIDListW(pidl, out) else ""
        finally:
            ctypes.windll.ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            ctypes.windll.ole32.CoTaskMemFree(pidl)
        return {"folder": folder}
    except Exception as e:  # noqa: BLE001
        return {"folder": "", "error": str(e)}


@app.get("/api/folder/list")
def folder_list(path: str = ""):
    """内置目录浏览器：path 为空列盘符，否则列出该目录下的子文件夹 + 视频/字幕文件。

    返回字段 dirs / videos / subs 保持向后兼容，额外提供 files / empty / notice。
    """
    clean = (path or "").strip().strip('"').strip("'").replace("\u3000", " ").strip()
    if not clean:
        return _list_drives()
    if os.name == "nt":
        # 盘符后面那个冒号是合法的，其余 Windows 禁止的字符要单独说清楚，
        # 否则会被误报成「路径不存在」，让人白查一遍移动硬盘
        tail = clean[2:] if len(clean) > 2 and clean[1] == ":" else clean
        bad = [c for c in '<>"|?*' if c in tail]
        if bad:
            raise HTTPException(
                400, f"路径里有 Windows 不允许的字符（{' '.join(bad)}）：{clean}。请重新粘贴完整路径"
            )
    try:
        p = Path(clean)
        exists = p.exists()
    except (OSError, ValueError) as e:
        raise HTTPException(
            400, f"路径格式不正确或无法访问：{clean}（{e}）。检查盘符是否插好、网络盘是否已连接"
        ) from None
    if not exists:
        raise HTTPException(
            404, f"路径不存在或当前访问不到：{clean}。移动硬盘 / 网络盘是不是没连上，或文件夹改名了？"
                 f"点下方「回到此电脑」重新选盘符，也可以直接在上方粘贴完整路径"
        )
    try:
        is_dir = p.is_dir()
    except OSError as e:
        raise HTTPException(403, f"无法判断这是不是文件夹：{clean}（{e}）") from None
    if not is_dir:
        raise HTTPException(400, f"这不是文件夹：{clean}。请选择装剧集的「文件夹」，不要直接选视频文件")
    return _list_dir(str(p))


def _list_drives() -> dict:
    """列出本机盘符；某个盘读不了只跳过它，不让整页失败。"""
    if os.name != "nt":
        return _list_dir(str(Path.home()))
    import string
    drives: list[dict] = []
    failed: list[str] = []
    for ch in string.ascii_uppercase:
        d = f"{ch}:\\"
        try:
            if Path(d).exists():
                drives.append({"name": f"{ch} 盘", "path": d})
        except (OSError, ValueError):
            failed.append(ch)
    notice = ""
    if not drives:
        notice = "没检测到可用盘符，可以直接在上方输入框粘贴完整路径后回车"
    elif failed:
        notice = "部分盘符暂时读不到，已跳过：" + "、".join(failed)
    return {"path": "", "parent": None, "dirs": drives,
            "files": [], "videos": 0, "subs": 0,
            "empty": not drives, "notice": notice}


def _list_dir(path_str: str) -> dict:
    """读一个目录：子文件夹 + 视频/字幕文件。

    只遍历一次 iterdir；单个坏链接 / 无权限条目只跳过自己，不再让整页 500。
    这里不复用 subs.list_videos()：那个函数是给导入流程用的，未做异常保护，
    在目录浏览器里直接调会因为一个读不了的条目把整个接口带崩。
    """
    p = Path(path_str)
    dirs: list[dict] = []
    files: list[dict] = []
    skipped = 0
    try:
        entries = list(p.iterdir())
    except PermissionError as e:
        raise HTTPException(
            403, f"没有权限读取这个文件夹：{p}。换一个目录，或右键「以管理员身份运行」启动工具（{e}）"
        ) from None
    except OSError as e:
        raise HTTPException(
            403, f"读取目录失败：{p}（{e}）。磁盘是不是拔了、网络盘掉线了，或路径太长？"
        ) from None

    for c in sorted(entries, key=lambda x: x.name.lower()):
        name = c.name
        if name.startswith((".", "$")) or name in ("System Volume Information",):
            continue
        try:
            is_dir = c.is_dir()
            is_file = c.is_file() if not is_dir else False
        except OSError:
            skipped += 1
            continue
        if is_dir:
            dirs.append({"name": name, "path": str(c)})
        elif is_file:
            ext = c.suffix.lower()
            if ext in subs.VIDEO_EXT:
                kind = "video"
            elif ext in subs.SUB_EXT:
                kind = "sub"
            else:
                continue
            try:
                size = c.stat().st_size
            except OSError:
                size = 0
            files.append({"name": name, "path": str(c), "kind": kind, "size": size})

    videos = sum(1 for f in files if f["kind"] == "video")
    subs_n = sum(1 for f in files if f["kind"] == "sub")
    notice = f"有 {skipped} 个条目读不到（权限不足或链接损坏），已跳过" if skipped else ""
    parent = str(p.parent) if p.parent != p else None
    return {"path": str(p), "parent": parent, "dirs": dirs,
            "files": files, "videos": videos, "subs": subs_n,
            "empty": not dirs and not files, "notice": notice}


@app.exception_handler(HTTPException)
def _http_err(request, exc):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


@app.exception_handler(Exception)
def _unhandled(request, exc: Exception):
    """兜底：任何未预期异常也把具体原因返给前端，别只给一句 Internal Server Error。"""
    msg = str(exc).strip() or exc.__class__.__name__
    return JSONResponse({"detail": f"服务内部错误：{msg}"}, status_code=500)


def _port_busy(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ours_on_port(port: int) -> bool:
    """端口上是不是已经有一个枫的瞬剪在跑（别把别的软件当成自己）。"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    _clean_stale_work()
    # 硬件解码自检放后台：含一次短基准，别拖慢服务启动和首屏
    threading.Thread(target=hwaccel.detect, daemon=True, name="hwaccel-probe").start()
    port = int(os.environ.get("DC_PORT", 8780))
    url = f"http://127.0.0.1:{port}"
    if _port_busy(port) and _ours_on_port(port):
        # 已经开着一个枫的瞬剪了：直接把界面带到前台，不要抢端口报错
        print(f"\n  枫的瞬剪已经在运行：{url}\n  正在打开浏览器……\n")
        if not os.environ.get("DC_NO_BROWSER"):
            webbrowser.open(url)
        time.sleep(1.0)
        return
    print(f"\n  枫的瞬剪已启动：{url}\n  关闭此窗口即退出\n")
    if not os.environ.get("DC_NO_BROWSER"):
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=port,
                log_level=os.environ.get("DC_LOG", "warning"))


if __name__ == "__main__":
    main()
