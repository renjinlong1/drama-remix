"""OCR 缓存内容指纹（sidecar meta）验收（第一批 P0）。

修复的问题
----------
旧版 project._cached_ocr_srt(name, idx) 只按 data/ocr/<剧名>/epNN.srt 文件名
命中，不校验源视频。同序号视频被替换、或文件夹增删导致集序号漂移时，可能把
A 视频 OCR 出来的字幕套到 B 视频上。

本测试覆盖
----------
  1. 无 meta 的旧 epNN.srt 仍兼容命中（平滑迁移，不强制全量重 OCR）；
  2. write_ocr_meta 写入 path/size/mtime_ns/video_fps/version，严格命中；
  3. 同名视频内容被替换（size/mtime 变化）后不再命中；
  4. OCR 口径版本不一致不命中；
  5. meta 损坏时按旧缓存回退命中，不抛异常；
  6. 帧率容差 ±0.05；
  7. 真实 ffmpeg 小夹具走 project.scan()：旧缓存被复用并自动补写 meta，
     再次扫描严格命中；替换同序号视频后不再复用旧字幕。

约束：monkeypatch project.OCR_DIR 到 tempfile，绝不写真实 data/ocr；不跑 OCR。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

from engine import ocrsubs  # noqa: E402
from engine import project as P  # noqa: E402

RESULTS = ROOT / "tests" / "results"
FIXTURE = ROOT / "tests" / "fixtures" / "h264_360x640_6s"
CHECKS: list[dict] = []

SRT_TEXT = (
    "1\r\n00:00:00,500 --> 00:00:04,000\r\n"
    "Hello this is a cached subtitle for identity testing.\r\n\r\n"
    "2\r\n00:00:04,500 --> 00:00:08,000\r\n"
    "Second cue line makes the file larger than forty bytes.\r\n"
)


def ck(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def make_case(root: Path, drama: str, video_name: str = "ep01.mp4",
              payload: bytes = b"FAKE-VIDEO-PAYLOAD-" * 20) -> tuple[Path, Path]:
    """返回 (假视频路径, 已写入的 ep01.srt 路径)。"""
    vdir = root / "media"
    vdir.mkdir(parents=True, exist_ok=True)
    video = vdir / f"{drama}_{video_name}"
    video.write_bytes(payload)
    cdir = root / "ocr" / P._safe_name(drama)
    cdir.mkdir(parents=True, exist_ok=True)
    srt = cdir / "ep01.srt"
    srt.write_text(SRT_TEXT, encoding="utf-8")
    return video, srt


def run() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="dc_ocr_meta_"))
    old_ocr_dir = P.OCR_DIR
    P.OCR_DIR = tmp / "ocr"
    try:
        # ---- 1. 旧缓存（无 meta）兼容命中 -------------------------------
        v1, s1 = make_case(tmp, "D1")
        hit = P._cached_ocr_srt("D1", 1, v1, 25.0)
        ck("无 meta 旧 SRT 兼容命中", hit == s1, str(hit))

        # ---- 2. 写入 meta 后严格命中，字段完整 ---------------------------
        P.write_ocr_meta(s1, v1, 25.0, extra={"frames": 12, "ocr_calls": 7})
        meta = P.read_ocr_meta(s1) or {}
        ck("meta 版本为当前 OCR_CACHE_VERSION",
           meta.get("version") == ocrsubs.OCR_CACHE_VERSION, str(meta.get("version")))
        ck("meta 记录绝对路径", meta.get("path") == str(v1.resolve()), meta.get("path"))
        ck("meta 记录 size/mtime_ns",
           meta.get("size") == v1.stat().st_size and
           meta.get("mtime_ns") == v1.stat().st_mtime_ns)
        ck("meta 记录 video_fps 与 extra",
           abs(float(meta.get("video_fps", 0)) - 25.0) < 0.001 and
           meta.get("frames") == 12 and meta.get("ocr_calls") == 7)
        ck("带匹配 meta 严格命中", P._cached_ocr_srt("D1", 1, v1, 25.0) == s1)

        # ---- 3. 同名视频被替换（内容 + mtime 变化）后不命中 --------------
        v3, s3 = make_case(tmp, "D3", payload=b"ORIGINAL-BYTES-" * 30)
        P.write_ocr_meta(s3, v3, 25.0)
        with open(v3, "ab") as f:
            f.write(b"\nREPLACED-CONTENT-" * 40)
        future_ns = v3.stat().st_mtime_ns + 50_000_000_000  # 显式拉开 50s
        os.utime(v3, ns=(time.time_ns(), future_ns))
        ck("替换同序号视频后严格校验不命中",
           P._cached_ocr_srt("D3", 1, v3, 25.0) is None)

        # ---- 4. 版本不一致不命中 ----------------------------------------
        v4, s4 = make_case(tmp, "D4")
        P.write_ocr_meta(s4, v4, 25.0)
        m4 = P.read_ocr_meta(s4)
        m4["version"] = "ocr-v0-ancient"
        P._ocr_meta_path(s4).write_text(json.dumps(m4), encoding="utf-8")
        ck("OCR 口径版本不一致不命中", P._cached_ocr_srt("D4", 1, v4, 25.0) is None)

        # ---- 5. meta 损坏 → 回退旧缓存命中，不抛异常 ---------------------
        v5, s5 = make_case(tmp, "D5")
        P._ocr_meta_path(s5).write_text("{ this is : not valid json ", encoding="utf-8")
        ck("损坏 meta 按旧缓存回退命中", P._cached_ocr_srt("D5", 1, v5, 25.0) == s5)

        # ---- 6. 帧率容差 -------------------------------------------------
        v6, s6 = make_case(tmp, "D6")
        P.write_ocr_meta(s6, v6, 25.0)
        ck("fps 25.02 在 ±0.05 内容差命中",
           P._cached_ocr_srt("D6", 1, v6, 25.02) == s6)
        ck("fps 30.0 差异过大不命中",
           P._cached_ocr_srt("D6", 1, v6, 30.0) is None)

        # ---- 7/8. 真实夹具走 scan()：补写 meta + 替换不串字幕 -----------
        if not (FIXTURE / "01.mp4").is_file():
            ck("真实 ffmpeg 夹具存在", False, str(FIXTURE))
        else:
            media = tmp / "scanmedia"
            media.mkdir(parents=True, exist_ok=True)
            target = media / "01.mp4"
            shutil.copyfile(FIXTURE / "01.mp4", target)
            # 旧版 OCR 缓存：只有 srt，没有 meta
            legacy_dir = P.OCR_DIR / "scanmedia"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            legacy_srt = legacy_dir / "ep01.srt"
            legacy_srt.write_text(SRT_TEXT, encoding="utf-8")

            proj = P.scan(media, name="ScanDrama")
            ep0 = proj["episodes"][0]
            ck("scan 复用旧 OCR SRT", ep0.get("sub_source") == "ocr",
               ep0.get("sub_source"))
            meta_file = P._ocr_meta_path(legacy_srt)
            ck("scan 命中后自动补写 meta", meta_file.is_file())
            if meta_file.is_file():
                sm = json.loads(meta_file.read_text(encoding="utf-8"))
                ck("补写 meta 绑定当前视频指纹",
                   sm.get("backfilled") is True and
                   sm.get("path") == str(target.resolve()) and
                   sm.get("size") == target.stat().st_size and
                   sm.get("version") == ocrsubs.OCR_CACHE_VERSION,
                   str(sm)[:200])

            proj_again = P.scan(media, name="ScanDrama")
            ck("再次 scan 严格 meta 仍命中 OCR",
               proj_again["episodes"][0].get("sub_source") == "ocr")

            # 用另一集夹具同名替换 01.mp4，并显式改变 mtime
            shutil.copyfile(FIXTURE / "02.mp4", target)
            os.utime(target, ns=(time.time_ns(),
                                 target.stat().st_mtime_ns + 80_000_000_000))
            proj_replaced = P.scan(media, name="ScanDrama")
            ep_r = proj_replaced["episodes"][0]
            ck("同名视频被替换后 scan 不再套用旧 OCR 字幕",
               ep_r.get("sub_source") != "ocr" and not ep_r.get("cues"),
               f"sub_source={ep_r.get('sub_source')} cues={len(ep_r.get('cues') or [])}")

    finally:
        P.OCR_DIR = old_ocr_dir
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for c in CHECKS if c["ok"])
    failed = len(CHECKS) - passed
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / "test_ocr_cache_identity.json"
    out.write_text(json.dumps(
        {"checks": CHECKS, "passed": passed, "failed": failed},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nocr_cache_identity: {passed} passed, {failed} failed -> {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
