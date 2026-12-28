"""渲染管线：逐段裁切 → 统一规格 → 拼接 → 叠加角标 + 原声归一。

短剧二创的成片要求很具体：
- 所有片段必须编码参数完全一致，否则 concat 会花屏
- 原声要保留，但音量要拉到平台标准（-16 LUFS）
- 角标必须全片常驻；片头剧名卡、结尾追更卡已移除，成片只保留剧情本身 + 引导尾帧
"""
from __future__ import annotations

import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import audiocache
from . import budget as bud
from . import ffmpegx, pack, segcache
from .exportctl import ExportCancelled
from . import project as proj_mod

ROOT = Path(__file__).resolve().parent.parent
FPS = 30
# 片段逐段编码是渲染最重的一段；限 2 路并发，别让同时启动的 ffmpeg 把内存顶高
RENDER_CUT_WORKERS = 2
# 每路 x264 默认会开到 CPU 线程数那么多，2 路并发时互相抢核反而更慢。
# 按核数均分并封顶 6，让两路真正并行而不是上下文切换。
RENDER_THREADS = max(2, min(8, (os.cpu_count() or 4) // max(1, RENDER_CUT_WORKERS)))


def _even(n: float) -> int:
    return max(2, int(round(n / 2)) * 2)


def pick_size(proj: dict, spec: str = "match", fit: str = "crop") -> tuple[int, int]:
    if spec and spec != "match" and "x" in spec:
        w, h = spec.lower().split("x")
        return _even(float(w)), _even(float(h))
    e = proj["episodes"][0]
    return _even(e["width"]), _even(e["height"])


def _vfilter(w: int, h: int, fit: str) -> str:
    if fit == "pad":
        return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={FPS},format=yuv420p")
    return (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,fps={FPS},format=yuv420p")


def _cut(seg: dict, proj: dict, work: Path, i: int, w: int, h: int, fit: str,
         crf: int, preset: str, vbitrate: int = 0,
         audio_kbps: int = 128, ctl=None, audio_norm: str = "film",
         progress=None) -> Path:
    """切一段。

    audio_norm="episode"：音频取自整集预归一缓存（audiocache），最终混流就不必
    整片再走 loudnorm；"film"（默认）= 源音频，最终整片归一，与旧版一致。
    """
    ep = proj_mod.ep_by_idx(proj, seg["ep"])
    out = work / f"s{i:03d}.mp4"
    dur = max(0.25, seg["dur"])
    # 同一段素材 + 同一组参数编出来的文件完全一样：命中缓存就直接复用，
    # 重复导出、批量多投（正文重合、只有结尾不同）能省掉整段重编码。
    key = ""
    try:
        key = segcache.make_key(ep, seg, w, h, fit, crf, preset,
                                vbitrate, audio_kbps,
                                audio_tag=("ep:" + audiocache.make_key(ep)
                                           if audio_norm == "episode" else "film"),
                                encoder="libx264")
        if ctl is not None:
            ctl.check()
        if segcache.place(key, out):
            return out
    except Exception:  # noqa: BLE001  缓存只是加速，任何异常都退回正常编码
        key = ""
    vf = _vfilter(w, h, fit)
    # 自动混剪的软转场：相邻段落差异大时，在切口两侧各加一小段淡入/淡出。
    # 顺剪方案不带这两个字段，行为完全不变。
    fi = max(0.0, min(0.5, float(seg.get("fade_in") or 0.0)))
    fo = max(0.0, min(0.5, float(seg.get("fade_out") or 0.0)))
    af = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    if fi or fo:
        vparts, aparts = [], []
        if fi > 0:
            vparts.append(f"fade=t=in:st=0:d={fi:.3f}")
            aparts.append(f"afade=t=in:st=0:d={fi:.3f}")
        if fo > 0:
            st = max(0.0, dur - fo)
            vparts.append(f"fade=t=out:st={st:.3f}:d={fo:.3f}")
            aparts.append(f"afade=t=out:st={st:.3f}:d={fo:.3f}")
        vf += "," + ",".join(vparts)
        af += "," + ",".join(aparts)
    args = ["-y", "-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", ep["path"]]
    norm_path = audiocache.ensure(ep) if audio_norm == "episode" else None
    if audio_norm == "episode" and not norm_path:
        raise RuntimeError("音频归一缓存不可用（可能刚被清空），请重新出片")
    if norm_path:
        # 同一时间线从归一音频里取同一段：-ss/-t 对两路输入一致
        args += ["-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", str(norm_path),
                 "-map", "0:v:0", "-map", "1:a:0"]
    elif ep.get("has_audio"):
        args += ["-map", "0:v:0", "-map", "0:a:0"]
    else:
        args += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo",
                 "-map", "0:v:0", "-map", "1:a:0"]
    # 指定 vbitrate 时走 ABR（b:v + maxrate + bufsize），用于按 400MB 上限
    # 反推码率；否则保持原来的 CRF 恒定质量模式，顺剪 / 自动混剪行为不变。
    if vbitrate > 0:
        venc = ["-b:v", f"{vbitrate}k", "-maxrate", f"{vbitrate}k",
                "-bufsize", f"{vbitrate * 2}k"]
    else:
        venc = ["-crf", str(crf)]
    args += [
        "-vf", vf,
        "-af", af,
        "-c:v", "libx264", "-preset", preset, *venc, "-g", str(FPS * 2),
        "-threads", str(RENDER_THREADS), "-filter_threads", str(RENDER_THREADS),
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
        "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", str(out),
    ]
    ffmpegx.run(args, timeout=1800, ctl=ctl, progress=progress)
    if key:
        segcache.put(key, out)
    return out


def _card_video(png: str, out: Path, dur: float, w: int, h: int, crf: int,
                preset: str, vbitrate: int = 0,
                audio_kbps: int = 128, ctl=None) -> Path:
    venc = (["-b:v", f"{vbitrate}k", "-maxrate", f"{vbitrate}k",
             "-bufsize", f"{vbitrate * 2}k"] if vbitrate > 0 else ["-crf", str(crf)])
    args = ["-y", "-loop", "1", "-t", f"{dur:.2f}", "-i", png,
            "-f", "lavfi", "-t", f"{dur:.2f}", "-i", "anullsrc=r=48000:cl=stereo",
            "-vf", f"scale={w}:{h},setsar=1,fps={FPS},format=yuv420p",
            "-c:v", "libx264", "-preset", preset, *venc, "-g", str(FPS * 2),
            "-threads", str(RENDER_THREADS), "-filter_threads", str(RENDER_THREADS),
            "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ar", "48000", "-ac", "2",
            "-shortest", str(out)]
    ffmpegx.run(args, timeout=600, ctl=ctl)
    return out


VID_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts", ".wmv"}


def _end_frame_piece(src: str, out: Path, ef_dur: float, w: int, h: int, fit: str,
                     crf: int, preset: str, vbitrate: int = 0,
                     audio_kbps: int = 128, ctl=None) -> tuple[Path, float]:
    """引导尾帧：图片 → 静帧按设定秒数；mp4 等视频 → 按原时长原样播放（含自带声音）。"""
    if Path(src).suffix.lower() not in VID_EXTS:
        png3 = out.with_suffix(".png")
        pack.prepare_end_frame(src, png3, w, h)
        dur = max(0.5, ef_dur)
        return _card_video(str(png3), out, dur, w, h, crf, preset,
                           vbitrate, audio_kbps, ctl=ctl), dur
    try:
        info = ffmpegx.probe(src)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"引导尾帧文件无法识别（不是有效的图片/视频）：{e}") from None
    dur = max(0.5, info["duration"])
    args = ["-y", "-i", src]
    if info["has_audio"]:
        args += ["-map", "0:v:0", "-map", "0:a:0"]
    else:
        args += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo",
                 "-map", "0:v:0", "-map", "1:a:0"]
    venc = (["-b:v", f"{vbitrate}k", "-maxrate", f"{vbitrate}k",
             "-bufsize", f"{vbitrate * 2}k"] if vbitrate > 0 else ["-crf", str(crf)])
    args += [
        "-vf", _vfilter(w, h, fit),
        "-af", "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo",
        "-c:v", "libx264", "-preset", preset, *venc, "-g", str(FPS * 2),
        "-threads", str(RENDER_THREADS), "-filter_threads", str(RENDER_THREADS),
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
        "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", str(out),
    ]
    ffmpegx.run(args, timeout=1200, ctl=ctl)
    return out, dur


def _shrink(path: str, vbitrate: int, audio_kbps: int, ctl=None) -> None:
    """成片超出大小上限时的兜底：按更低码率整体重压一次。

    正常按预算码率编码不会触发；编码器抖动、容器开销超预期时用它兜底，
    宁可多花一次转码，也不让导出文件突破 400MB。
    """
    src = Path(path)
    tmp = src.with_name(src.stem + "_shrink.mp4")
    args = ["-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{max(250, int(vbitrate))}k",
            "-maxrate", f"{max(250, int(vbitrate))}k",
            "-bufsize", f"{max(250, int(vbitrate)) * 2}k",
            "-g", str(FPS * 2), "-pix_fmt", "yuv420p",
            "-profile:v", "high", "-level", "4.1",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", str(tmp)]
    try:
        ffmpegx.run(args, timeout=2400, ctl=ctl)
        os.replace(tmp, src)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _discard(path: str) -> None:
    """删掉不合规的成片；删不掉也别把原始失败原因盖掉。"""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _cleanup_work(work: Path) -> None:
    """清掉中间片段。渲染异常时也必须执行，否则 projects/_r* 会一直堆在磁盘上。"""
    try:
        for f in work.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        work.rmdir()
    except BaseException:  # noqa: BLE001  删不掉就留给下次启动的 _clean_stale_work
        pass


def _concat_line(path: Path) -> str:
    """concat 清单的一行。

    路径里出现单引号（安装目录叫 `XX's 工作台`、成片名带撇号）时，
    ffmpeg 的 concat 解析器会把 `file '...'` 提前截断，整条拼接报
    "No such file"。按 ffmpeg 的规则写成 `'\\''` 才是安全的。
    统一用正斜杠，避免反斜杠被当成转义符。
    """
    p = str(path).replace("\\", "/").replace("'", "'\\''")
    return f"file '{p}'\n"


def render(proj: dict, plan: dict, out_path: str, opts: dict | None = None,
           emit=None, ctl=None) -> dict:
    """出片。ctl（engine/exportctl.py）非空时可暂停 / 取消：

      暂停在片段边界生效（当前片段编完才停），继续后接着往下走，成片与不暂停一致；
      取消会终止正在跑的 ffmpeg，并**删掉未完成的成片文件**，不留半成品。
    """
    work = Path(proj_mod.PROJ) / ("_r" + str(os.getpid()))
    _cleanup_work(work)
    work.mkdir(parents=True, exist_ok=True)
    try:
        return _render_impl(proj, plan, out_path, opts, emit, work, ctl=ctl)
    except ExportCancelled:
        # 切片 / 拼接 / 压缩阶段留下的半成品一并清掉；中间片段由 finally 负责
        _discard(out_path)
        raise
    finally:
        _cleanup_work(work)


def _render_impl(proj: dict, plan: dict, out_path: str, opts, emit, work: Path,
                 ctl=None) -> dict:
    opts = opts or {}

    def gate() -> None:
        """每个 ffmpeg 阶段开始前的检查点：暂停就等，取消就抛。"""
        if ctl is not None:
            ctl.check()

    gate()

    w, h = pick_size(proj, opts.get("size", "match"), opts.get("fit", "crop"))
    crf = int(opts.get("crf", 20))
    preset = opts.get("preset", "veryfast")
    # 高光剪辑按 400MB 上限反推的码率走 ABR；顺剪 / 自动混剪不传，仍用 CRF
    vbitrate = int(opts.get("vbitrate") or 0)
    # 逐段沿用原来的 128k；最终混流原来是 160k。高光剪辑会显式传 96k。
    audio_kbps = int(opts.get("audio_kbps") or 128)
    out_audio_kbps = int(opts.get("audio_kbps") or 160)
    max_mb = float(opts.get("max_size_mb") or 0)
    logo_path = opts.get("logo") or ""
    overlay_path = opts.get("overlay") or ""
    ov_opacity = float(opts.get("overlay_opacity", 1.0))
    end_frame_path = opts.get("end_frame") or ""
    ef_dur = float(opts.get("end_frame_dur", 2.5))
    has_end_frame = bool(end_frame_path and Path(end_frame_path).exists())
    has_overlay = bool(overlay_path and Path(overlay_path).exists())
    ef_real = max(0.5, ef_dur)  # 尾帧实际时长：视频尾帧按原时长，静帧按设定

    def say(p: float, msg: str):
        if emit:
            emit(p, msg)

    segs = [s for s in plan["segments"] if s.get("keep", True)]
    if not segs:
        raise RuntimeError("没有选中任何片段，无法渲染")

    # 音频口径：film = 整片归一到最终成片（旧行为，默认）；
    # episode = 按集预归一（首次每集约 1~3 秒，之后复用），最终混流只拷贝音频。
    use_ep = str(opts.get("audio_norm") or "film").lower() == "episode"
    if use_ep:
        eps, seen = [], set()
        for s in segs:
            if s["ep"] not in seen:
                seen.add(s["ep"])
                eps.append(proj_mod.ep_by_idx(proj, s["ep"]))

        def prep(ep):
            if ctl is not None:
                ctl.check()
            return ep, audiocache.ensure(ep)

        ok = True
        if eps:
            say(3, f"准备音频归一（{len(eps)} 集）")
            with ThreadPoolExecutor(max_workers=3) as pool:
                for i, (ep, r) in enumerate(pool.map(prep, eps), 1):
                    if not r:
                        ok = False
                    say(3 + 2 * i / len(eps),
                        f"音频归一 {i}/{len(eps)} · 第 {ep.get('idx')} 集")
        if not ok:
            # 任一集失败就整条退回整片归一：不能一半归一过、一半没归一
            use_ep = False
            say(5, "音频归一不可用，按整片归一出片")
    cut_audio = "episode" if use_ep else "film"

    # 片序：开头钩子 + 连续正片 → 引导尾帧（不再生成片头剧名卡 / 结尾追更卡）
    pieces: list[Path] = []
    total = len(segs) + (1 if has_end_frame else 0)
    done = 0

    fit = opts.get("fit", "crop")

    seg_dur_total = sum(float(x.get("dur") or 0) for x in segs) or 1.0
    done_box = {"v": 0.0, "lock": threading.Lock()}
    prog_box = {"v": 0.0}

    def say_mono(pct: float, msg: str):
        """2 路并发切片时进度可能小幅回跳，对外只报单调不减的值。"""
        with done_box["lock"]:
            if pct > prog_box["v"]:
                prog_box["v"] = pct
            val = prog_box["v"]
        say(val, msg)

    def cut_one(item):
        k, s = item
        if ctl is not None:
            ctl.check()      # 暂停时不再开新片段；取消直接抛
        sdur = max(0.25, float(s.get("dur") or 0))

        def on_prog(sec: float):
            # 片段内已经编码了多少秒 → 整体 4%~64%（长片段不再"卡住不动"）
            with done_box["lock"]:
                cur = done_box["v"] + min(sec, sdur)
            say_mono(min(63.5, 4 + 60 * cur / seg_dur_total),
                     f"剪辑片段 {k + 1}/{len(segs)} · 第 {s['ep']} 集")

        return k, _cut(s, proj, work, k, w, h, fit, crf, preset,
                       vbitrate, audio_kbps, ctl=ctl, audio_norm=cut_audio,
                       progress=on_prog)

    cut_results: dict[int, Path] = {}
    with ThreadPoolExecutor(max_workers=RENDER_CUT_WORKERS) as pool:
        for k, path in pool.map(cut_one, enumerate(segs)):
            cut_results[k] = path
            done += 1
            with done_box["lock"]:
                done_box["v"] = sum(float(segs[x].get("dur") or 0)
                                    for x in range(k + 1))
            pct = 4 + 60 * done / max(1, total)
            say(min(64, pct), f"剪辑片段 {k + 1}/{len(segs)} · 第 {segs[k]['ep']} 集")
    # pool.map 按输入顺序产出，这里再按编号显式取一次，保证拼接顺序稳定
    pieces.extend(cut_results[k] for k in range(len(segs)))
    gate()

    if has_end_frame:
        gate()
        ef_piece, ef_real = _end_frame_piece(end_frame_path, work / "c998.mp4", ef_dur,
                                             w, h, opts.get("fit", "crop"), crf, preset,
                                             vbitrate, audio_kbps, ctl=ctl)
        pieces.append(ef_piece)
        say(68, "引导尾帧")

    # ── 拼接 ──
    gate()
    lst = work / "list.txt"
    lst.write_text("".join(_concat_line(p) for p in pieces), encoding="utf-8")
    joined = work / "joined.mp4"
    ffmpegx.run(["-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)],
                timeout=1800, ctl=ctl)
    say(72, "片段拼接完成")

    # ── 包装模板 + 角标 + 原声归一 ──
    out_path = str(Path(out_path))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    args = ["-y", "-i", str(joined)]
    has_logo = bool(logo_path and Path(logo_path).exists())
    layers = 0
    fc = ""
    cur = "0:v"
    if has_overlay:
        ov = work / "overlay.png"
        pack.prepare_overlay(overlay_path, ov, w, h, ov_opacity)
        args += ["-i", str(ov)]
        # 尾帧是整屏设计稿，默认不盖模板（可用 template_on_endframe 打开）
        en = ""
        if has_end_frame and not bool(opts.get("template_on_endframe", False)):
            body_dur = max(0.0, ffmpegx.probe(str(joined))["duration"] - ef_real)
            en = f":enable='lt(t,{body_dur:.3f})'"
        fc += f"[{layers + 1}:v]format=rgba[il{layers}];"
        if not has_logo:
            fc += f"[{cur}][il{layers}]overlay=0:0:format=auto{en},format=yuv420p[v]"
        else:
            fc += f"[{cur}][il{layers}]overlay=0:0:format=auto{en}[tm{layers}];"
            cur = f"tm{layers}"
        layers += 1
    if has_logo:
        lg = work / "logo.png"
        pack.prepare_logo(logo_path, lg, w, float(opts.get("logo_ratio", 0.14)))
        margin = max(12, int(h * 0.022))
        xy = {
            "tr": f"W-w-{margin}:{margin}",
            "tl": f"{margin}:{margin}",
            "br": f"W-w-{margin}:H-h-{margin * 2}",
            "bl": f"{margin}:H-h-{margin * 2}",
        }.get(opts.get("logo_pos", "tr"), f"W-w-{margin}:{margin}")
        args += ["-i", str(lg)]
        fc += f"[{layers + 1}:v]format=rgba[il{layers}];"
        fc += f"[{cur}][il{layers}]overlay={xy}:format=auto,format=yuv420p[v]"
        layers += 1
    if layers:
        args += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a:0",
                 "-c:v", "libx264", "-preset", preset]
        if vbitrate > 0:
            args += ["-b:v", f"{vbitrate}k", "-maxrate", f"{vbitrate}k",
                     "-bufsize", f"{vbitrate * 2}k"]
        else:
            args += ["-crf", str(crf)]
        args += ["-g", str(FPS * 2), "-threads", str(RENDER_THREADS),
                 "-filter_threads", str(RENDER_THREADS), "-pix_fmt", "yuv420p",
                 "-profile:v", "high", "-level", "4.1"]
    else:
        # 没有角标 / 模板时画面不需要任何改动：直接拷贝已编码片段，只重编码音频
        # 做 loudnorm。省掉一次全片二次转码，时长/分辨率/帧率不变，还少一次画质损失。
        args += ["-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy"]
    if use_ep:
        args += ["-c:a", "copy", "-movflags", "+faststart", out_path]
    else:
        args += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                 "-c:a", "aac", "-b:a", f"{out_audio_kbps}k", "-ar", "48000", "-ac", "2",
                 "-movflags", "+faststart", out_path]
    say(78, "叠加模板角标与音量归一")
    gate()
    out_dur = max(1.0, seg_dur_total + (ef_real if has_end_frame else 0.0))

    def on_final(sec: float):
        say_mono(min(98.0, 78 + 20 * min(1.0, sec / out_dur)),
                 "叠加模板角标与音量归一")

    ffmpegx.run(args, timeout=2400, ctl=ctl, progress=on_final)

    # 大小硬约束：预算码率通常够，编码器抖动 / 容器开销超预期时再降码率重压
    size_mb = round(Path(out_path).stat().st_size / 1048576, 2)
    shrinks = 0
    while max_mb > 0 and size_mb > max_mb and shrinks < 2 and vbitrate > 0:
        shrinks += 1
        vbitrate = max(250, int(vbitrate * (max_mb / size_mb) * 0.94))
        say(88 + shrinks * 3, f"成片 {size_mb:.0f}MB 超出上限，降码率重压（第 {shrinks} 次）")
        gate()
        _shrink(out_path, vbitrate, audio_kbps, ctl=ctl)
        size_mb = round(Path(out_path).stat().st_size / 1048576, 2)
    if max_mb > 0 and size_mb > max_mb:
        raise RuntimeError(
            f"成片 {size_mb:.1f}MB 仍超过 {max_mb:.0f}MB 上限，请缩短目标时长再试")

    gate()
    max_dur = bud.norm_max(opts.get("max_duration"))
    try:
        info = ffmpegx.probe(out_path, use_cache=False)
    except Exception:  # noqa: BLE001
        # 没设硬上限时，探测失败只影响返回的时长信息；
        # 设了硬上限就不能把一个没量过的文件记成「合规」
        if max_dur is not None:
            _discard(out_path)
            raise RuntimeError("成片已生成但读不到实际时长，无法确认是否在硬上限内；未记为完成")
        info = {"duration": 0.0, "width": 0, "height": 0}
    # 渲染后复核：用最终 MP4 的实际时长（秒，未四舍五入）对硬上限。
    # 超限即失败并删掉这个文件——不靠裁掉最后几帧掩盖，也不混进完成列表。
    dur_check = bud.check_measured(float(info.get("duration") or 0.0), max_dur)
    if not dur_check["ok"]:
        _discard(out_path)
        raise RuntimeError(dur_check["msg"] + "；该文件未记为完成，已删除。请调高硬上限或缩短目标时长后重新出片")
    say(100, "成片完成")
    return {
        "video": out_path,
        "duration": round(info["duration"], 3),
        "duration_check": dur_check,
        "width": info["width"], "height": info["height"],
        "size_mb": round(size_mb, 1),
        "limit_mb": round(max_mb, 1) if max_mb > 0 else None,
        "within_limit": max_mb <= 0 or size_mb <= max_mb,
        "bitrate_kbps": vbitrate,
        "shrinks": shrinks,
        "segments": len(segs),
        "logo": bool(logo_path and Path(logo_path).exists()),
        "overlay": has_overlay, "end_frame": has_end_frame,
    }
