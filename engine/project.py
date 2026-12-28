"""项目模型：导入分集、配对字幕、建立整剧时间轴。

整剧时间轴 = 各集按顺序首尾相接，每集有一个 offset。
分析、打分、规划都在全局时间轴上做，渲染时再映射回（集, 集内时间）。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import ffmpegx, ocrsubs, subs

ROOT = Path(__file__).resolve().parent.parent
PROJ = ROOT / "projects"
OCR_DIR = ROOT / "data" / "ocr"


def _safe_name(name: str) -> str:
    return "".join(ch for ch in (name or "") if ch not in '\\/:*?"<>|').strip() or "project"


DELETED_DIR = "_deleted"     # 删项目前留副本，放在 projects 子目录里（recent 只扫 *.json）
DELETED_KEEP = 50            # 归档最多留 50 份
DELETED_DAYS = 30            # 归档最多留 30 天（先到先清，别把磁盘当回收站）


def _archive(path: Path, dst_name: str | None = None) -> None:
    """把即将删除的文件复制一份到 projects/_deleted/。

    复制而不是移动：调用方仍然按原路径 unlink，行为不变。归档失败一律忽略
    （磁盘满 / 权限问题不能反过来让删除失败）。
    dst_name 用于让「项目存档」和「动作缓存」成对：两者用同一个时间戳，
    撤销时才能把缓存一起放回去。
    """
    try:
        if not path.is_file():
            return
        d = PROJ / DELETED_DIR
        d.mkdir(parents=True, exist_ok=True)
        dst = d / (dst_name or f"{path.stem}_{time.strftime('%Y%m%d-%H%M%S')}.json")
        n = 1
        while dst.exists():          # 同一秒删两个同名项目
            n += 1
            dst = d / f"{dst.stem}_{n}.json"
        shutil.copyfile(path, dst)
        _prune_deleted(d)
    except Exception:       # noqa: BLE001 归档只是兜底，不能影响正常删除
        pass


def _prune_deleted(d: Path) -> None:
    """归档保留 30 天、最多 50 份，先到先清。

    只按 20 份清会在频繁换剧时把昨天误删的那份挤掉；30 天 + 50 份
    相当于「近一个月的删除都能撤销」，体积只有几 MB。
    """
    now = time.time()
    files = sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime)
    stale = [f for f in files if now - f.stat().st_mtime > DELETED_DAYS * 86400]
    for f in stale:
        f.unlink(missing_ok=True)
    rest = [f for f in files if f not in stale]
    for f in rest[:-DELETED_KEEP]:
        f.unlink(missing_ok=True)


def list_deleted() -> list[dict]:
    """可撤销的已删除项目（不含动作缓存那一半）。"""
    d = PROJ / DELETED_DIR
    if not d.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(d.glob("*.json"), key=lambda x: -x.stat().st_mtime):
        if f.name.endswith(".act.json"):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 归档坏了就不列，别让列表报错
            continue
        out.append({
            "file": f.name,
            "name": str(data.get("name") or f.stem),
            "episodes": len(data.get("episodes") or []),
            "folder": str(data.get("folder") or ""),
            "folder_ok": _folder_state(data) == "ok",
            "when": time.strftime("%Y-%m-%d %H:%M",
                                  time.localtime(f.stat().st_mtime)),
            "has_act": (d / f"{f.stem}.act.json").is_file(),
        })
    return out


def restore_deleted(file: str) -> dict:
    """把归档的项目放回 projects/，动作缓存能一起放就一起放。"""
    d = PROJ / DELETED_DIR
    src = d / Path(str(file or "")).name
    if not src.is_file() or src.name.endswith(".act.json"):
        return {"ok": False, "error": "归档不存在"}
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "归档已损坏，无法恢复"}
    name = str(data.get("name") or src.stem)
    dst = PROJ / f"{_safe_name(name)}.json"
    if dst.exists():
        return {"ok": False, "error": "同名项目已存在，先删掉或改名再恢复"}
    try:
        PROJ.mkdir(exist_ok=True)
        shutil.copyfile(src, dst)
    except OSError as e:
        return {"ok": False, "error": f"写入失败：{e}"}
    act_ok = False
    act = d / f"{src.stem}.act.json"
    if act.is_file():
        try:
            from . import vision as visionmod
            target = visionmod.cache_file({"name": name,
                                           "folder": data.get("folder") or ""}, ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(act, target)
            act_ok = True
        except Exception:  # noqa: BLE001 缓存放不回去只影响重扫时间，不影响恢复
            act_ok = False
    _RECENT_CACHE.update(key=None, items=[])
    return {"ok": True, "name": name, "path": str(dst), "act_restored": act_ok,
            "folder_ok": _folder_state(data) == "ok"}


def _ocr_meta_path(srt: Path) -> Path:
    """epNN.srt 对应的内容指纹 sidecar：epNN.meta.json。"""
    return srt.with_name(srt.stem + ".meta.json")


def read_ocr_meta(srt: Path) -> dict | None:
    """读取 OCR 缓存 sidecar；不存在 / 损坏 / 非对象一律返回 None（按旧缓存兼容）。"""
    try:
        mp = _ocr_meta_path(srt)
        if not mp.is_file():
            return None
        d = json.loads(mp.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def write_ocr_meta(srt: Path, video: "str | Path | None" = None,
                   video_fps: float | None = None, extra: dict | None = None) -> None:
    """原子写入 OCR 缓存 sidecar。任何失败都不得影响字幕主流程。"""
    try:
        data: dict = {"version": ocrsubs.OCR_CACHE_VERSION}
        if video is not None:
            data.update(ocrsubs.cache_identity(video, video_fps))
        if extra:
            for k, v in extra.items():
                if k != "version":
                    data[k] = v
        mp = _ocr_meta_path(srt)
        tmp = mp.with_name(mp.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, mp)
    except OSError:
        pass


def _ocr_meta_matches(meta: dict | None, video: Path | None,
                      video_fps: float | None) -> bool:
    """严格校验 sidecar：OCR 口径版本 + 源视频路径/大小/mtime（+帧率）一致。"""
    if not isinstance(meta, dict):
        return False
    if meta.get("version") != ocrsubs.OCR_CACHE_VERSION:
        return False
    if video is None:
        return True
    try:
        if meta.get("path") and meta["path"] != str(video.resolve()):
            return False
        st = video.stat()
        if int(meta.get("size", -1)) != st.st_size:
            return False
        if int(meta.get("mtime_ns", -1)) != st.st_mtime_ns:
            return False
        if video_fps is not None and meta.get("video_fps") is not None:
            if abs(float(meta["video_fps"]) - float(video_fps)) > 0.05:
                return False
    except (OSError, TypeError, ValueError):
        return False
    return True


def _cached_ocr_srt(name: str, idx: int, video: Path | None = None,
                    video_fps: float | None = None) -> Path | None:
    """以前 OCR 识别过的字幕（data/ocr/<剧名>/epNN.srt）。

    有 epNN.meta.json 时按「OCR 口径版本 + 源视频指纹」严格校验，防止同序号
    视频被替换 / 文件夹增删导致序号漂移后复用错字幕；没有 sidecar 的旧缓存
    继续兼容命中，由 scan() 命中后补写 meta（平滑迁移，不强制全量重 OCR）。
    """
    for cand in {_safe_name(name), _safe_name(Path(name).name)}:
        p = OCR_DIR / cand / f"ep{idx:02d}.srt"
        if not (p.exists() and p.stat().st_size > 40):
            continue
        meta = read_ocr_meta(p)
        if meta is not None and not _ocr_meta_matches(meta, video, video_fps):
            continue
        return p
    return None


def scan(folder: str | Path, name: str = "") -> dict:
    folder = Path(folder)
    if not folder.exists():
        raise RuntimeError("文件夹不存在")
    videos = subs.list_videos(folder)
    if not videos:
        raise RuntimeError("这个文件夹里没有找到视频文件（支持 mp4/mkv/mov/avi 等）")
    sub_files = subs.list_subs(folder)
    pairs = subs.pair_subtitles(videos, sub_files)
    pname = name or folder.name

    # 探测并发做：每集一次 ffmpeg -i 约 60~120ms，44 集串行要 4 秒；
    # 8 路并发后 ≈0.6 秒，且 probe 有按「路径+大小+mtime」的缓存。
    def probe_one(v: Path):
        try:
            return v, ffmpegx.probe(v), ""
        except Exception as e:      # noqa: BLE001 坏文件跳过，别让整次导入失败
            return v, None, str(e)

    workers = max(1, min(8, os.cpu_count() or 4))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        probed = list(pool.map(probe_one, videos))
    skipped = [{"file": v.name, "error": err[:200]} for v, info, err in probed if info is None]
    playable = [(v, info) for v, info, _err in probed if info is not None]
    if not playable:
        raise RuntimeError("这些视频都读不出来：" +
                           " / ".join(x["file"] for x in skipped[:3]))
    if skipped:
        print(f"[scan] 跳过 {len(skipped)} 个无法读取的文件："
              + " / ".join(x["file"] for x in skipped[:3]), flush=True)

    episodes: list[dict] = []
    offset = 0.0
    for i, (v, info) in enumerate(playable):
        sp = pairs.get(str(v))
        cues = subs.load_subtitle(sp) if sp else []
        src = "file" if sp else ""
        # 没有字幕文件时，接回之前从画面识别出来的字幕，避免重新导入把 OCR 结果丢掉
        # 先按文件夹名找（真正的剧身份），再退回剧名，防止改了剧名就串到别的剧
        if not cues:
            cached = (_cached_ocr_srt(folder.name, i + 1, v, info.get("fps"))
                      or _cached_ocr_srt(pname, i + 1, v, info.get("fps")))
            if cached:
                # 旧 OCR 缓存坏了（半截文件 / 换系统时编码变了）不能让整次导入失败：
                # 当作没有字幕继续走，需要时用户还能手动重跑画面识别。
                try:
                    cues = subs.load_subtitle(cached)
                except Exception:  # noqa: BLE001
                    cues = []
                if cues:
                    src = "ocr"
                    sp = cached
                    # 旧版缓存没有 sidecar：本次确认能读出字幕，就补上视频指纹，
                    # 下次导入即可严格校验（替换同序号视频不会再串用旧字幕）。
                    if read_ocr_meta(cached) is None:
                        write_ocr_meta(cached, v, info.get("fps"),
                                       extra={"backfilled": True, "source": "scan"})
        ep = {
            "idx": i + 1,
            "file": v.name,
            "path": str(v),
            "sub": sp.name if sp else "",
            "sub_path": str(sp) if sp else "",
            "sub_source": src,
            "ocr": None,
            "dur": round(info["duration"], 3),
            "width": info["width"],
            "height": info["height"],
            "fps": info["fps"] or 30.0,
            "has_audio": info["has_audio"],
            "offset": round(offset, 3),
            "cues": cues,
        }
        offset += info["duration"]
        episodes.append(ep)

    with_cues = sum(1 for e in episodes if e["cues"])
    proj = {
        "name": pname,
        "folder": str(folder),
        "created_at": time.strftime("%Y-%m-%d %H:%M"),
        "episodes": episodes,
        "total": round(offset, 3),
        "sub_episodes": with_cues,
        "sub_total": len(sub_files),
        "ocr_eps": sum(1 for e in episodes if e["sub_source"] == "ocr"),
        "skipped": skipped,
    }
    return proj


def apply_ocr(proj: dict, progress=None, force: bool = False,
              fps: float = ocrsubs.DEFAULT_FPS) -> dict:
    """对没有字幕的集做画面硬字幕识别（OCR），把结果写进 srt 缓存并挂到项目上。

    只补「没有台词」的集；已经配了字幕文件的集不动。force=True 时连之前 OCR 出来的重做。
    """
    ok, msg = ocrsubs.available()
    if not ok:
        raise RuntimeError(msg)
    # 缓存目录用文件夹名（剧的真实身份）：剧名是用户随手起的，改了就会串到别的剧
    _fname = Path(proj.get("folder") or "").name
    out_dir = OCR_DIR / _safe_name(_fname or proj["name"])
    out_dir.mkdir(parents=True, exist_ok=True)

    targets = []
    for e in proj["episodes"]:
        if e.get("cues"):
            if force and e.get("sub_source") == "ocr":
                targets.append(e)
        else:
            targets.append(e)
    if not targets:
        return {"eps": 0, "cues": 0, "secs": 0.0, "empty": 0}

    from concurrent.futures import ThreadPoolExecutor, as_completed

    total_cues = 0
    empty = 0
    secs = 0.0
    n = len(targets)
    workers = ocrsubs.ocr_workers()
    # 集级并发：RapidOCR 单引擎已实测并发安全（cues 逐条与串行一致）。
    # 引擎本身限到 2 线程，并发 3 路总 CPU 约 600%，远低于旧的 1392%，
    # 但墙钟时间按集数缩短。结果按 targets 原位写回，顺序与串行完全一致。
    done = 0
    results: dict[int, dict] = {}

    def one(idx: int, ep: dict):
        r = ocrsubs.ocr_video(ep["path"], fps=fps, progress=None, label="")
        return idx, ep, r

    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futs = {pool.submit(one, i, ep): (i, ep) for i, ep in enumerate(targets)}
        for fut in as_completed(futs):
            i, ep = futs[fut]
            try:
                _i, _ep, r = fut.result()
            except Exception as e:      # noqa: BLE001 单集失败不拖垮整次导入
                print(f"[ocr] 第{ep['idx']}集识别失败：{e}", flush=True)
                # 失败集按空结果处理，行为与旧版"识别不出"一致
                r = {"cues": [], "frames": 0, "hit_frames": 0,
                     "ocr_calls": 0, "secs": 0.0}
            results[i] = (ep, r)
            done += 1
            if progress:
                # 进度只按完成数推进，保证单调，不因并发完成顺序回跳
                progress(done / n * 100,
                         f"第 {ep['idx']} 集 · 识别出 {len(r['cues'])} 句台词"
                         f"（{done}/{n} 集）")
    finally:
        pool.shutdown(wait=True)

    # 按 targets 原顺序回填，确保 episodes 顺序、缓存内容、统计与串行一致
    for i, ep in enumerate(targets):
        _e, r = results[i]
        srt = out_dir / f"ep{ep['idx']:02d}.srt"
        ocrsubs.write_srt(r["cues"], srt)
        write_ocr_meta(srt, ep.get("path"), ep.get("fps"), extra={
            "sample_fps": fps,
            "frames": r["frames"], "hit_frames": r["hit_frames"],
            "ocr_calls": r["ocr_calls"], "secs": r["secs"],
        })
        ep["cues"] = r["cues"]
        ep["sub"] = srt.name
        ep["sub_path"] = str(srt)
        ep["sub_source"] = "ocr"
        ep["ocr"] = {"frames": r["frames"], "hit_frames": r["hit_frames"],
                     "ocr_calls": r["ocr_calls"], "secs": r["secs"]}
        total_cues += len(r["cues"])
        secs += r["secs"]
        if not r["cues"]:
            empty += 1

    proj["sub_episodes"] = sum(1 for e in proj["episodes"] if e["cues"])
    proj["ocr_eps"] = sum(1 for e in proj["episodes"] if e.get("sub_source") == "ocr")
    return {"eps": n, "cues": total_cues, "secs": round(secs, 1), "empty": empty}


def all_cues(proj: dict) -> list[dict]:
    """展平成全局时间轴的台词列表。"""
    out = []
    for ep in proj["episodes"]:
        for c in ep["cues"]:
            out.append({
                "ep": ep["idx"], "i": c["i"],
                "start": c["start"], "end": c["end"],
                "g0": round(ep["offset"] + c["start"], 3),
                "g1": round(ep["offset"] + c["end"], 3),
                "text": c["text"],
            })
    out.sort(key=lambda c: c["g0"])
    return out


def ep_by_idx(proj: dict, idx: int) -> dict:
    for e in proj["episodes"]:
        if e["idx"] == idx:
            return e
    raise KeyError(idx)


def loc(proj: dict, gtime: float) -> tuple[int, float]:
    """全局时间 → (集号, 集内时间)。"""
    for e in proj["episodes"]:
        if e["offset"] <= gtime < e["offset"] + e["dur"]:
            return e["idx"], max(0.0, gtime - e["offset"])
    last = proj["episodes"][-1]
    return last["idx"], max(0.0, min(last["dur"], gtime - last["offset"]))


_LOCK_GUARD = threading.Lock()
_SAVE_LOCKS: dict[str, threading.RLock] = {}


def _save_lock(path: Path) -> threading.RLock:
    """同一个项目文件一把锁：导出线程与界面保存并发时串行写，别互相覆盖半截文件。"""
    key = str(path)
    with _LOCK_GUARD:
        lk = _SAVE_LOCKS.get(key)
        if lk is None:
            lk = _SAVE_LOCKS[key] = threading.RLock()
        return lk


def save(proj: dict) -> str:
    """把项目写成 projects/<剧名>.json。

    写入必须原子：直接 `write_text` 时，进程被杀 / 断电 / 磁盘写满都会留下
    半截 JSON，而 `recent()` 读到坏 JSON 会直接跳过——用户看到的就是
    「这部剧凭空消失了」，原时间轴、动作点、钩子池全没了。
    改成「临时文件 + os.replace」后，要么是旧文件，要么是新文件，不会半截。
    """
    PROJ.mkdir(exist_ok=True)
    path = PROJ / f"{_safe_name(proj['name'])}.json"
    with _save_lock(path):
        # 同名项目换了另一部剧：先把旧存档另存一份 .bak，万一判断错了还能捞回来
        if path.exists():
            try:
                prev = json.loads(path.read_text(encoding="utf-8"))
                if str(prev.get("folder") or "") != str(proj.get("folder") or ""):
                    (PROJ / (path.stem + ".json.bak")).write_bytes(path.read_bytes())
            except Exception:  # noqa: BLE001
                pass
        text = json.dumps({**proj}, ensure_ascii=False)
        # 临时文件名带线程号 + 随机串：同进程多线程同时保存也不会撞名
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            for attempt in range(3):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    # Windows 上杀毒 / 索引服务可能短暂占着目标文件
                    if attempt == 2:
                        raise
                    time.sleep(0.05)
        finally:
            try:
                tmp.unlink(missing_ok=True)     # 异常路径别把 .tmp 留在 projects 里
            except OSError:
                pass
    return str(path)


def load(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _folder_state(proj: dict) -> str:
    """源视频的三种状态：ok / gone / unknown。

    "不在"和"暂时看不到"必须分开：移动硬盘休眠、网盘目录被占用、盘符刚掉线时，
    `is_dir()` 会瞬时返回 False。旧实现把它当"源视频已删除"，一次瞬断就把整个
    项目库清空了（2026-12-04 实测：两部剧的素材目录其实都在，却被判失效删除）。

    判定规则：目录不在、但**父目录可访问** → 确实被删了（gone）；
    目录和父目录都不可访问 → 无法判断（unknown），一律保留。
    """
    folder = str(proj.get("folder") or "").strip()
    if folder:
        p = Path(folder)
        try:
            if p.is_dir():
                return "ok"
        except OSError:
            return "unknown"
        try:
            return "gone" if p.parent.is_dir() else "unknown"
        except OSError:
            return "unknown"
    eps = proj.get("episodes") or []
    if not eps:
        return "gone"
    try:
        return "ok" if Path(str(eps[0].get("path") or "")).exists() else "gone"
    except OSError:
        return "unknown"


def folder_ok(proj: dict) -> bool:
    """这部剧的源视频是不是还在这台电脑上（unknown 按"还在"处理，宁可留着）。"""
    return _folder_state(proj) != "gone"


_RECENT_CACHE: dict = {"key": None, "items": []}


def recent(limit: int = 12) -> list[dict]:
    """最近项目列表。

    以前每次调用都把 12 个项目 JSON 全量读出来解析（单个 150KB 上下），
    而 /api/status 每次刷新页面都会问一次。这里按「文件名 + mtime + 大小」
    缓存元数据，只有项目真有变化才重读；missing 仍然实时判断（拔盘要能立刻反映）。
    """
    PROJ.mkdir(exist_ok=True)
    stamped = []
    for p in PROJ.glob("*.json"):
        try:
            st = p.stat()
        except OSError:
            continue
        stamped.append((st.st_mtime, st.st_size, p))
    stamped.sort(reverse=True)
    files = stamped[:limit]
    key = tuple((str(p), m, sz) for m, sz, p in files)
    if _RECENT_CACHE["key"] == key:
        base = _RECENT_CACHE["items"]
    else:
        base = []
        for _m, _sz, p in files:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                base.append({"name": d.get("name", p.stem), "total": d.get("total", 0),
                             "eps": len(d.get("episodes", [])), "path": str(p),
                             "folder": d.get("folder", ""),
                             "created_at": d.get("created_at", "")})
            except Exception:
                continue
        _RECENT_CACHE.update(key=key, items=base)
    return [{**x, "missing": not folder_ok(x)} for x in base]


def forget(name: str, folder: str = "") -> list[str]:
    """彻底清掉一部剧在本机留下的**项目记录**。

    删「最近项目」时只 unlink 掉 projects/*.json 是不够的：同名 .json.bak
    会留着旧时间轴，data/act 的动作点缓存会让重新导入挂上旧片的事件，
    recent() 的元数据缓存还可能把已删的条目再吐回列表。这三处一起清，
    重新导入才会真正按新项目走一遍扫描分析。

    动作缓存现在按「素材文件夹名 + 路径哈希」存，所以优先用项目里记录的
    folder 精确删除；调用方没传 folder 时自己从项目存档里读一次。
    data/ocr 的字幕缓存按界面承诺保留（按文件夹名索引、带自校验），
    原片与成片也一律不动。

    真正 unlink 之前会把项目 JSON 复制到 projects/_deleted/：删档是不可逆的
    （半截时间轴、钩子池全都在这一个文件里），留一份副本，误删还能捞回来。
    """
    safe = _safe_name(name)
    removed: list[str] = []
    if not folder:
        try:
            jf = PROJ / f"{safe}.json"
            if jf.exists():
                folder = str(json.loads(jf.read_text(encoding="utf-8")).get("folder") or "")
        except Exception:  # noqa: BLE001 存档坏了也继续清能清的
            folder = ""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    _archive(PROJ / f"{safe}.json", f"{safe}_{stamp}.json")
    try:        # 动作缓存一起归档，撤销时才能秒级恢复（否则要重扫几分钟）
        from . import vision as visionmod
        for cp in (visionmod.cache_file({"name": name, "folder": folder}, ROOT),
                   visionmod.cache_path(visionmod._safe_file(name), ROOT)):
            if cp.is_file():
                _archive(cp, f"{safe}_{stamp}.act.json")
                break
    except Exception:  # noqa: BLE001 归档失败不影响删除
        pass
    for p in (PROJ / f"{safe}.json", PROJ / f"{safe}.json.bak",
              ROOT / "data" / "multimodal" / f"{safe}.json"):
        try:
            if p.exists():
                p.unlink()
                removed.append(str(p))
        except OSError:
            continue
    try:
        from . import vision as visionmod
        removed.extend(visionmod.drop_cache({"name": name, "folder": folder}, ROOT))
    except Exception:  # noqa: BLE001 缓存模块不可用也不能让删除失败
        for p in (ROOT / "data" / "act" / f"{safe}.json",):
            try:
                if p.exists():
                    p.unlink()
                    removed.append(str(p))
            except OSError:
                pass
    _RECENT_CACHE.update(key=None, items=[])   # 下一轮 recent() 必须重读目录
    return removed


def purge_missing() -> list[str]:
    """删掉源视频已经不在这台电脑上的项目（只动 projects/*.json 与动作缓存）。

    data/ocr 里的字幕缓存保留：真有那么一天把原片找回来，重新导入还能直接命中。
    """
    PROJ.mkdir(exist_ok=True)
    gone: list[str] = []
    for p in PROJ.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        # 只有"确定不在"才删；unknown（盘没挂上 / 目录临时不可访问）一律保留
        if _folder_state(d) != "gone":
            continue
        try:
            from . import vision as visionmod
            visionmod.drop_cache(d, ROOT)
        except Exception:  # noqa: BLE001
            pass
        try:
            p.unlink()
            gone.append(str(d.get("name") or p.stem))
        except OSError:
            continue
    _RECENT_CACHE.update(key=None, items=[])
    return gone
