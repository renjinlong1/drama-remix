"""NVENC 硬编 vs libx264 独立基准（不修改 app.py / render.py 主路径）。

流程：
  1. 选一个真实片源（默认 Nola 第一集；不存在则取最新项目第一集；
     再不行回退 tests/fixtures/h264_720x1280_15s/01.mp4）；
  2. 取中段约 12 秒，分别用生产口径 libx264(veryfast/crf20) 与
     h264_nvenc(p4/vbr/cq23，失败降级 medium/cq23) 编码；
  3. 记录墙钟 / 字节 / 平均码率 / stderr fps；
  4. 用 ffmpeg ssim filter 以源片段为参考打分；VMAF 尽力而为，不可用记 skipped；
  5. 按 P1 判据（墙钟更短、SSIM 差距 ≤0.02、码率偏差 ≤15%）给建议。

产物：
  tests/results/eval/nvenc_bench.json
  tests/results/eval/nvenc_x264.mp4
  tests/results/eval/nvenc_nvenc.mp4

用法：
  runtime\\python.exe tests\\eval\\nvenc_bench.py
  runtime\\python.exe tests\\eval\\nvenc_bench.py --src "X:\\ep1.mp4" --start 10 --dur 12
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FFMPEG = ROOT / "bin" / "ffmpeg.exe"
OUT_DIR = ROOT / "tests" / "results" / "eval"
X264_OUT = OUT_DIR / "nvenc_x264.mp4"
NV_OUT = OUT_DIR / "nvenc_nvenc.mp4"

NOLA_EP1 = Path(r"D:\阿里云盘下载\12\12-21-27\When Nola Left Briar Hollow 2"
                r"\When Nola Left Briar Hollow 2\1.mp4")
FIXTURE = ROOT / "tests" / "fixtures" / "h264_720x1280_15s" / "01.mp4"
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

X264_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-profile:v", "high"]
NV_PROFILES = [
    ("p4+vbr+cq23", ["-c:v", "h264_nvenc", "-preset", "p4",
                     "-rc", "vbr", "-cq", "23", "-pix_fmt", "yuv420p"]),
    ("medium+cq23", ["-c:v", "h264_nvenc", "-preset", "medium",
                     "-cq", "23", "-pix_fmt", "yuv420p"]),
]


def run_cmd(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, timeout=timeout,
        creationflags=CREATE_NO_WINDOW)


def ffmpeg_version() -> str:
    try:
        p = run_cmd([str(FFMPEG), "-version"], timeout=30)
        out = (p.stdout or b"").decode("utf-8", "replace")
        return out.splitlines()[0] if out else "unknown"
    except Exception as e:  # noqa: BLE001
        return f"unknown ({e!r})"


def nvenc_listed() -> bool:
    try:
        p = run_cmd([str(FFMPEG), "-hide_banner", "-encoders"], timeout=30)
        txt = (p.stdout or b"").decode("utf-8", "replace")
        return "h264_nvenc" in txt
    except Exception:  # noqa: BLE001
        return False


def probe_duration(src: Path) -> float | None:
    """从 `ffmpeg -i` 的 stderr 解析 Duration，避免依赖 ffprobe。"""
    try:
        p = run_cmd([str(FFMPEG), "-hide_banner", "-i", str(src)], timeout=30)
        err = (p.stderr or b"").decode("utf-8", "replace")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
        if m:
            h, mm, ss = m.groups()
            return int(h) * 3600 + int(mm) * 60 + float(ss)
    except Exception:  # noqa: BLE001
        pass
    return None


def pick_source(cli_src: str | None) -> tuple[Path, str]:
    if cli_src:
        return Path(cli_src), "cli"
    if NOLA_EP1.exists():
        return NOLA_EP1, "nola_default"
    # Nola 项目已被删除时：取最新项目 JSON 的第一集
    try:
        sys.path.insert(0, str(ROOT))
        from engine import project as proj_mod  # noqa: E402
        projects = sorted((ROOT / "projects").glob("*.json"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
        for pj in projects:
            data = json.loads(pj.read_text(encoding="utf-8"))
            eps = data.get("episodes") or []
            if eps and eps[0].get("path") and Path(eps[0]["path"]).exists():
                return Path(eps[0]["path"]), f"newest_project:{pj.name}"
    except Exception:  # noqa: BLE001
        pass
    return FIXTURE, "fixture_fallback"


def parse_fps(stderr: str) -> float | None:
    hits = re.findall(r"fps=\s*([0-9]+(?:\.[0-9]+)?)", stderr)
    if hits:
        try:
            return float(hits[-1])
        except ValueError:
            return None
    return None


def parse_last(pattern: str, stderr: str, cast=float):
    hits = re.findall(pattern, stderr)
    if not hits:
        return None
    try:
        return cast(hits[-1])
    except (ValueError, TypeError):
        return None


def encode_one(src: Path, start: float, dur: float, out: Path,
               vargs: list[str], timeout: int = 600) -> dict:
    cmd = [str(FFMPEG), "-y", "-hide_banner", "-ss", f"{start:.3f}",
           "-t", f"{dur:.3f}", "-i", str(src), *vargs, "-an", str(out)]
    t0 = time.perf_counter()
    rec: dict = {"ok": False, "wall_secs": None, "bytes": None,
                 "bitrate_kbps": None, "fps": None, "cmd_video_args": vargs,
                 "stderr_tail": ""}
    try:
        p = run_cmd(cmd, timeout=timeout)
        wall = time.perf_counter() - t0
        err = (p.stderr or b"").decode("utf-8", "replace")
        frames = parse_last(r"frame=\s*(\d+)", err, int)
        speed_x = parse_last(r"speed=\s*([0-9]+(?:\.[0-9]+)?)x", err, float)
        fps_reported = parse_fps(err)
        # 该 gyan 构建在最终统计行可能给出 fps=0.0（但 speed 正常），
        # 用 帧数/墙钟 兜底一个可信的编码吞吐。
        fps_effective = round(frames / wall, 1) if frames and wall > 0 else None
        rec["wall_secs"] = round(wall, 3)
        rec["frames"] = frames
        rec["speed_x"] = speed_x
        rec["fps_reported"] = fps_reported
        rec["fps"] = fps_effective if fps_effective and fps_effective > 0 else fps_reported
        rec["returncode"] = p.returncode
        rec["stderr_tail"] = err[-800:]
        if p.returncode == 0 and out.is_file() and out.stat().st_size > 1024:
            size = out.stat().st_size
            rec.update(ok=True, bytes=size,
                       bitrate_kbps=round(size * 8 / max(dur, 0.01) / 1000, 1))
    except subprocess.TimeoutExpired:
        rec["stderr_tail"] = f"timeout after {timeout}s"
    except Exception as e:  # noqa: BLE001
        rec["stderr_tail"] = repr(e)
    return rec


def ssim_against_source(src: Path, encoded: Path, start: float, dur: float) -> dict:
    cmd = [str(FFMPEG), "-hide_banner", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
           "-i", str(src), "-i", str(encoded), "-lavfi", "ssim", "-f", "null", "-"]
    try:
        p = run_cmd(cmd, timeout=300)
        err = (p.stderr or b"").decode("utf-8", "replace")
        m = re.search(r"All:([0-9]+(?:\.[0-9]+)?)", err)
        return {"ok": p.returncode == 0 and bool(m),
                "ssim": float(m.group(1)) if m else None,
                "stderr_tail": err[-500:] if not m else ""}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ssim": None, "stderr_tail": repr(e)}


def vmaf_against_source(src: Path, encoded: Path, start: float, dur: float) -> dict:
    """尽力而为：多数精简构建缺 VMAF 模型，失败即 skipped，不影响主结论。"""
    cmd = [str(FFMPEG), "-hide_banner", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
           "-i", str(src), "-i", str(encoded), "-lavfi", "libvmaf", "-f", "null", "-"]
    try:
        p = run_cmd(cmd, timeout=300)
        err = (p.stderr or b"").decode("utf-8", "replace")
        m = re.search(r"VMAF score:\s*([0-9]+(?:\.[0-9]+)?)", err)
        if m:
            return {"status": "ok", "vmaf": float(m.group(1))}
        return {"status": "skipped", "reason": "libvmaf unavailable or model load failed",
                "stderr_tail": err[-500:]}
    except Exception as e:  # noqa: BLE001
        return {"status": "skipped", "reason": repr(e)}


def main() -> int:
    ap = argparse.ArgumentParser(description="NVENC vs libx264 独立基准")
    ap.add_argument("--src", default=None, help="片源路径；默认按计划顺序自动选择")
    ap.add_argument("--start", type=float, default=10.0)
    ap.add_argument("--dur", type=float, default=12.0)
    args = ap.parse_args()

    if not FFMPEG.exists():
        print(f"找不到 ffmpeg：{FFMPEG}")
        return 2
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    src, selection = pick_source(args.src)
    src_exists = src.exists()
    dur_total = probe_duration(src) if src_exists else None
    start, clip_dur = args.start, args.dur
    if dur_total is not None and start + clip_dur > dur_total:
        # 短片（如 15s 夹具）自动贴到片尾前，保证取得到完整片段
        start = max(0.0, dur_total - clip_dur - 0.2)
        clip_dur = max(1.0, min(args.dur, dur_total - start - 0.2))
    print(f"[nvenc-bench] source={src} ({selection}) exists={src_exists} "
          f"duration={dur_total} clip={start:.2f}+{clip_dur:.2f}s")
    if not src_exists:
        print("片源不存在，且无可用回退夹具；可用 --src 指定")
        return 2

    version = ffmpeg_version()
    encoders_has_nv = nvenc_listed()
    print(f"[nvenc-bench] {version}")
    print(f"[nvenc-bench] h264_nvenc listed: {encoders_has_nv}")

    print("[nvenc-bench] 编码 x264 …")
    x264 = encode_one(src, start, clip_dur, X264_OUT, X264_ARGS)
    print(f"  ok={x264['ok']} wall={x264['wall_secs']}s fps={x264['fps']} "
          f"kbps={x264['bitrate_kbps']}")

    nvenc = None
    attempts: list[dict] = []
    for label, vargs in NV_PROFILES:
        print(f"[nvenc-bench] 编码 NVENC（{label}）…")
        rec = encode_one(src, start, clip_dur, NV_OUT, vargs)
        rec["profile"] = label
        attempts.append({"profile": label, "ok": rec["ok"],
                         "returncode": rec.get("returncode"),
                         "stderr_tail": rec.get("stderr_tail", "")[-400:]})
        if rec["ok"]:
            nvenc = rec
            break
        print(f"  失败：{rec.get('stderr_tail', '')[-200:]}")

    ssim = {"x264": None, "nvenc": None}
    if x264["ok"]:
        r = ssim_against_source(src, X264_OUT, start, clip_dur)
        ssim["x264"] = r["ssim"]
        print(f"[nvenc-bench] SSIM x264 vs source: {r['ssim']}")
    if nvenc and nvenc["ok"]:
        r = ssim_against_source(src, NV_OUT, start, clip_dur)
        ssim["nvenc"] = r["ssim"]
        print(f"[nvenc-bench] SSIM nvenc vs source: {r['ssim']}")

    vmaf = vmaf_against_source(src, NV_OUT, start, clip_dur) if nvenc and nvenc["ok"] \
        else {"status": "skipped", "reason": "nvenc output unavailable"}

    criteria = {
        "nvenc_available": bool(nvenc and nvenc["ok"]),
        "wall_shorter": bool(nvenc and x264["ok"] and
                             nvenc["wall_secs"] < x264["wall_secs"]),
        "ssim_gap_le_0.02": bool(
            ssim["x264"] is not None and ssim["nvenc"] is not None and
            (ssim["x264"] - ssim["nvenc"]) <= 0.02),
        "bitrate_diff_pct_le_15": bool(
            nvenc and x264["ok"] and x264["bitrate_kbps"] and
            abs(nvenc["bitrate_kbps"] - x264["bitrate_kbps"])
            / x264["bitrate_kbps"] <= 0.15),
    }
    recommend = bool(nvenc and x264["ok"] and criteria["wall_shorter"]
                     and criteria["ssim_gap_le_0.02"]
                     and criteria["bitrate_diff_pct_le_15"])

    report = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ffmpeg_version": version,
        "h264_nvenc_listed": encoders_has_nv,
        "source": {"path": str(src), "selection": selection,
                   "exists": src_exists, "duration_secs": dur_total,
                   "size_bytes": src.stat().st_size if src_exists else None},
        "clip": {"start": round(start, 3), "dur": round(clip_dur, 3)},
        "x264": x264,
        "nvenc": nvenc,
        "nvenc_attempts": attempts,
        "ssim_vs_source": ssim,
        "vmaf": vmaf,
        "criteria": criteria,
        "recommend_p1_nvenc": recommend,
        "note": "判据：NVENC 墙钟更短、SSIM 差距 ≤0.02、码率偏差 ≤15% 才建议进入 P1 正式改造。",
    }
    out_json = OUT_DIR / "nvenc_bench.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[nvenc-bench] criteria={json.dumps(criteria, ensure_ascii=False)}")
    print(f"[nvenc-bench] recommend_p1_nvenc={recommend}")
    print(f"[nvenc-bench] 报告：{out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
