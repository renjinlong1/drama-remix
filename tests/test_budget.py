"""最终成片时长预算与导出约束回归测试（第 1 批）。

覆盖：
  A budget 模块：硬上限归一、尾帧净增（图片按配置 / 视频按媒体时长）、编码余量、实测复核
  B 引擎层：硬上限 60 + 尾帧 2 → 剧情 ≤ 58；600 + 2.5 → 剧情 ≤ 597.5；
    指定结尾 / 批量轮换 / 全局回退都不能绕过；strict_hook 无合规尾钩要报错；
    from_keep 手动改点超限要报错而不是静默挪点
  C 接口层：方案按当前包装算账；包装或上限变了 → 409「方案需更新」；
    旧项目不传新字段照常出片；混剪 / 高光的渲染前校验
  D 批量：请求 3 条、只有 2 个真正不同且合规的结尾 → 出 2 条并说明缺少原因

用法：runtime\\python.exe tests\\test_budget.py
输出：tests/results/budget.json；有失败时退出码 1。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import budget as B  # noqa: E402
from engine import plan as P  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


# ── 合成素材 ─────────────────────────────────────────────────────────
def project(dur: float = 600.0) -> dict:
    return {"name": "预算测试", "folder": "",
            "episodes": [{"idx": 1, "file": "01.mp4", "path": "x1.mp4", "dur": dur,
                          "offset": 0.0, "width": 720, "height": 1280,
                          "sub": "", "cues": []}],
            "total": dur}


def beats(step: float = 6.0, dur: float = 5.5, n: int = 100,
          text: str = "我们继续处理这件事。") -> list[dict]:
    out = []
    for i in range(n):
        g0 = i * step
        out.append({"ep": 1, "g0": g0, "g1": g0 + dur, "start": g0, "end": g0 + dur,
                    "dur": dur, "text": text, "cues": 1, "score": 2.0, "hits": [],
                    "act": 0.0, "aud": 0.0, "vis": 0.0, "id": i})
    return out


def with_hooks(bs: list[dict], idxs=(8, 9)) -> list[dict]:
    """把指定节拍换成「有上下文的未答问题」，用来造真悬念。"""
    for i in idxs:
        if 0 <= i < len(bs):
            bs[i]["text"] = "你凭什么这么说？"
            bs[i]["hits"] = ["冲突"]
            bs[i]["score"] = 3.6
    return bs


def tiny_png(path: Path) -> Path:
    path.write_bytes(bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000a49444154789c6360000002000100ffff0300000600"
        "0557bfabd40000000049454e44ae426082"))
    return path


def make_video(path: Path, secs: float) -> Path:
    ff = ROOT / "bin" / "ffmpeg.exe"
    subprocess.run([str(ff), "-y", "-f", "lavfi", "-i",
                    f"color=c=black:s=160x288:r=25:d={secs}",
                    "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={secs}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   capture_output=True, timeout=180)
    return path


# ── A budget 模块 ────────────────────────────────────────────────────
def section_a(tmp: Path) -> None:
    print("\nA budget 模块")
    ck("空值 = 未设上限", B.norm_max(None) is None and B.norm_max("") is None)
    ck("非数字 = 未设上限", B.norm_max("abc") is None)
    ck("非正数 = 未设上限", B.norm_max(0) is None and B.norm_max(-5) is None)
    ck("正常值原样（秒）", B.norm_max(60) == 60.0 and B.norm_max("597.5") == 597.5)

    png = tiny_png(tmp / "ef.png")
    ck("图片尾帧按配置秒数", abs(B.end_frame_seconds(str(png), 2.0) - 2.0) < 1e-6)
    ck("图片尾帧最短 0.5 秒", abs(B.end_frame_seconds(str(png), 0.1) - 0.5) < 1e-6)
    ck("不存在的尾帧 = 0", B.end_frame_seconds(str(tmp / "nope.png"), 2.0) == 0.0)
    ck("空尾帧 = 0", B.end_frame_seconds("", 2.0) == 0.0)

    vid = make_video(tmp / "ef.mp4", 3.0)
    vsec = B.end_frame_seconds(str(vid), 2.0)
    ck("视频尾帧按媒体实际时长（与配置秒数无关）",
       2.5 <= vsec <= 3.6, f"实测 {vsec:.2f}s，配置 2.0s")

    ck("只有尾帧增加时长（logo / 模板不增加）",
       B.pack_extra({"logo": str(png), "overlay": str(png)}) == 0.0)
    ck("包装净增 = 尾帧秒数",
       abs(B.pack_extra({"end_frame": str(png), "end_frame_dur": 2.0}) - 2.0) < 1e-6)

    ck("编码余量随片段数单调不减", B.enc_slack(8) > B.enc_slack(1) > 0)

    ck("未设上限：实测一律通过", B.check_measured(999.0, None)["ok"])
    ck("超限判失败", not B.check_measured(60.5, 60.0)["ok"])
    ck("边界内判通过", B.check_measured(59.9, 60.0)["ok"])
    ck("读不到时长 + 设了上限 = 不通过",
       not B.check_measured(0.0, 60.0)["ok"])
    ck("读不到时长 + 未设上限 = 不拦", B.check_measured(0.0, None)["ok"])
    ck("实测比较不四舍五入（60.4 不会被当成 60）",
       not B.check_measured(60.4, 60.0)["ok"])
    ck("容器读数精度内的边界误差不算超限（60.02 ≤ 60 + 20ms 容差）",
       B.check_measured(60.02, 60.0)["ok"])


# ── B 引擎层 ─────────────────────────────────────────────────────────
def section_b() -> None:
    print("\nB 引擎层：硬上限不能被任何路径绕过")
    proj = project()
    bs = beats()

    pl = P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0)
    ck("硬上限 60 + 尾帧 2 → 剧情 ≤ 58",
       pl["estimated"] <= 58.0 + 1e-6, f"剧情 {pl['estimated']}s")
    ck("方案自带预算明细", pl["budget"]["max_duration"] == 60.0
       and abs(pl["budget"]["pack_extra"] - 2.0) < 1e-6 and pl["budget"]["within"])
    ck("剧情 + 包装 + 编码余量 ≤ 硬上限",
       pl["estimated"] + 2.0 + B.enc_slack(len(pl["segments"])) <= 60.0 + 1e-6,
       f"{pl['estimated']} + 2 + 余量")

    pl2 = P.build(proj, bs, target=600.0, max_dur=600.0, pack_extra=2.5)
    ck("界面用例：硬上限 600 + 尾帧 2.5 → 剧情 ≤ 597.5",
       pl2["estimated"] <= 597.5 + 1e-6, f"剧情 {pl2['estimated']}s")

    # 指定结尾：远超上限 → 不被采用，且结果仍不超限
    far = {"g0": 500.0, "g1": 560.0}
    pl3 = P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0,
                  end_mode="point", end_hook=far)
    ck("指定结尾超上限 → 不采用", not pl3["end_forced"])
    ck("指定结尾超上限 → 有明确说明", "硬上限" in (pl3["end_note"] or ""),
       pl3["end_note"])
    ck("指定结尾超上限 → 成片仍不超限", pl3["estimated"] <= 58.0 + 1e-6)

    # 指定结尾在上限内 → 精确生效
    near = {"g0": 40.0, "g1": 47.5}
    pl4 = P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0,
                  end_mode="point", end_hook=near)
    ck("指定结尾在上限内 → 精确生效",
       pl4["end_forced"] and abs(pl4["to"]["g1"] - 47.5) < 0.05)
    ck("指定结尾落点性质 = forced", pl4["end_quality"] == "forced")

    # 批量轮换：任何一条都不能超上限
    over = []
    for v in range(4):
        pv = P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0, vary=v)
        over.append(pv["estimated"] + 2.0 <= 60.0 + 1e-6)
    ck("批量轮换 4 条全部不超上限", all(over), str(over))

    # 没有任何候选（素材极短）→ 兜底也不能超上限
    short_proj = project(dur=40.0)
    short_bs = [b for b in beats(n=7)]
    try:
        ps = P.build(short_proj, short_bs, target=60.0, max_dur=30.0, pack_extra=2.0)
        ck("素材不足时兜底也不超上限", ps["estimated"] + 2.0 <= 30.0 + 1e-6,
           f"剧情 {ps['estimated']}s")
    except RuntimeError as e:
        ck("素材不足时明确拒绝而不是越界", "硬上限" in str(e) or "太靠后" in str(e),
           str(e))

    # 约束互相冲突 → 可操作原因，不静默调掉
    try:
        P.build(proj, bs, target=60.0, max_dur=5.0, pack_extra=2.0)
        ck("硬上限放不下结尾 → 报错", False, "没有报错")
    except RuntimeError as e:
        ck("硬上限放不下结尾 → 报错并说明原因",
           "无法同时满足" in str(e) and "硬上限" in str(e), str(e))

    # strict_hook：只有自然落点 → 无合规尾钩
    try:
        P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0, strict_hook=True)
        ck("严格模式：只有自然落点 → 报无合规尾钩", False, "没有报错")
    except RuntimeError as e:
        ck("严格模式：只有自然落点 → 报无合规尾钩", "无合规尾钩" in str(e), str(e))

    # strict_hook：有真悬念 → 成功
    hb = with_hooks(beats(step=3.0, dur=2.5, n=200), idxs=(17, 19))
    ph = P.build(proj, hb, target=60.0, max_dur=60.0, pack_extra=2.0, strict_hook=True)
    ck("严格模式：有真悬念 → 成功", ph["end_quality"] == "hook", ph["end_quality"])

    # 落点性质如实标注
    ck("自然落点标 natural（不伪装成尾钩）",
       P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0)["end_quality"]
       == "natural")

    # 不传新字段 = 旧行为
    old = P.build(proj, bs, target=60.0)
    ck("不传硬上限 → 不拦截", old["budget"]["max_duration"] is None
       and old["budget"]["within"] is True)
    ck("不传硬上限 → 预计时长与旧口径一致",
       abs(old["estimated"] - P.build(proj, bs, target=60.0)["estimated"]) < 1e-6)

    # from_keep：手动改点超上限 → 报错，不静默挪点
    base_plan = P.build(proj, bs, target=60.0, max_dur=60.0, pack_extra=2.0)
    try:
        P.from_keep(proj, bs, [], None, 60.0, end_t=300.0,
                    max_dur=60.0, pack_extra=2.0)
        ck("手动把结尾改到超上限 → 报错", False, "没有报错")
    except RuntimeError as e:
        ck("手动把结尾改到超上限 → 报错并说明",
           "硬上限" in str(e), str(e))
    fk = P.from_keep(proj, bs, [], None, 60.0, end_t=base_plan["to"]["g1"],
                     max_dur=60.0, pack_extra=2.0)
    ck("手动改点在上限内 → 正常出方案", fk["budget"]["within"])
    ck("手动方案的落点性质 = manual", fk["end_quality"] == "manual")


# ── C 接口层 ─────────────────────────────────────────────────────────
def section_c(tmp: Path) -> None:
    print("\nC 接口层：方案按当前包装算账，变了就要重新预览")
    import app as appmod

    proj = project()
    bs = beats()
    png = tiny_png(tmp / "ef_api.png")
    vid = make_video(tmp / "ef_api.mp4", 5.0)

    saved = (appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"])
    appmod.STATE["project"] = proj
    appmod.STATE["analysis"] = {"beats": bs, "highlights": [], "stats": {}}
    appmod.STATE["plan"] = None
    try:
        body = {"target": 60, "max_duration": 60,
                "end_frame": str(png), "end_frame_dur": 2.0}
        pl = appmod.make_plan(body)
        ck("接口：方案按当前包装算账",
           pl["budget"]["max_duration"] == 60.0
           and abs(pl["budget"]["pack_extra"] - 2.0) < 1e-6)
        ck("接口：剧情 ≤ 58", pl["estimated"] <= 58.0 + 1e-6)

        # 先出方案，再换成长视频尾帧 → 旧方案不能直接报成功
        try:
            appmod.render({"title": "t", "max_duration": 60,
                           "end_frame": str(vid), "end_frame_dur": 2.0})
            ck("包装变长 → 409 方案需更新", False, "没有拦截")
        except Exception as e:
            code = getattr(e, "status_code", None)
            ck("包装变长 → 409 方案需更新", code == 409, f"status={code} {e}")
            ck("409 带可识别代码",
               (getattr(e, "headers", {}) or {}).get("X-Drama-Code")
               == "plan_needs_update")

        # 硬上限与方案不一致
        try:
            appmod.render({"title": "t", "max_duration": 30,
                           "end_frame": str(png), "end_frame_dur": 2.0})
            ck("硬上限变了 → 409", False, "没有拦截")
        except Exception as e:
            ck("硬上限变了 → 409", getattr(e, "status_code", None) == 409)

        # 方案是按上限算的，这次出片不带上限
        try:
            appmod.render({"title": "t"})
            ck("方案带上限、出片不带 → 409", False, "没有拦截")
        except Exception as e:
            ck("方案带上限、出片不带 → 409", getattr(e, "status_code", None) == 409)

        # 包装与上限都没变 → 放行（这里只验证不拦，不真出片）
        ok = appmod._budget_guard(pl, {"max_duration": 60, "end_frame": str(png),
                                       "end_frame_dur": 2.0})
        ck("包装与上限都没变 → 放行", ok["ok"] and ok["budget"]["within"])

        # 旧项目：不传新字段
        appmod.STATE["plan"] = None
        old = appmod.make_plan({"target": 60})
        ck("旧项目不传新字段 → 照常生成方案",
           old["budget"]["max_duration"] is None and old["estimated"] > 0)
        ok2 = appmod._budget_guard(old, {})
        ck("旧项目不传新字段 → 渲染前不拦", ok2["ok"])

        # 混剪 / 高光的渲染前校验
        try:
            appmod._simple_guard({"estimated": 100.0},
                                 {"max_duration": 60, "end_frame": str(png),
                                  "end_frame_dur": 2.0}, "测试方案")
            ck("混剪/高光超上限 → 400", False, "没有拦截")
        except Exception as e:
            ck("混剪/高光超上限 → 400", getattr(e, "status_code", None) == 400)
        ck("混剪/高光未设上限 → 不拦",
           appmod._simple_guard({"estimated": 9999.0}, {}, "测试方案") is None)

        # /api/plan/ends 也带预算
        ends = appmod.plan_ends({"target": 60, "max_duration": 60,
                                 "end_frame": str(png), "end_frame_dur": 2.0})
        ck("结尾候选接口返回预算", ends.get("budget", {}).get("max_duration") == 60.0)
    finally:
        appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"] = saved


# ── D 批量 ───────────────────────────────────────────────────────────
def section_d(tmp: Path) -> None:
    print("\nD 批量：请求 3 条，只有 2 个真正不同且合规的结尾")
    import app as appmod

    proj = project()
    bs = beats(step=3.0, dur=2.5, n=200)      # 密节拍：窗口内只有少数合规落点
    hook = {"g0": 0.0, "g1": 2.5}
    png = tiny_png(tmp / "ef_batch.png")
    outdir = tmp / "batch_out"

    # 先用引擎算出「这个开头在当前上限下到底有几个不同且合规的结尾」
    avail: list[float] = []
    for v in range(6):
        try:
            pv = P.build(proj, bs, target=60.0, hook=hook, max_dur=60.0,
                         pack_extra=2.0, vary=v)
        except RuntimeError:
            break
        if pv["end_quality"] == "fallback":
            continue
        g1 = float(pv["to"]["g1"])
        if not any(abs(g1 - x) < 2.0 for x in avail):
            avail.append(g1)
    print(f"   引擎给出 {len(avail)} 个不同且合规的结尾：{avail}")

    saved = (appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"],
             appmod.rendermod.render)
    appmod.STATE["project"] = proj
    appmod.STATE["analysis"] = {"beats": bs, "highlights": [], "stats": {}}
    appmod.STATE["plan"] = None
    appmod.STATE["job"] = None

    calls: list[dict] = []

    def fake_render(p, plan, out_path, opts=None, emit=None, ctl=None):
        calls.append({"out": out_path, "estimated": plan.get("estimated"),
                      "end": (plan.get("to") or {}).get("g1"),
                      "quality": plan.get("end_quality")})
        return {"video": out_path, "duration": plan.get("estimated"),
                "size_mb": 1.0, "width": 720, "height": 1280}

    appmod.rendermod.render = fake_render
    try:
        appmod.batch({"items": [{"hook": hook, "count": 3}],
                      "target": 60, "max_duration": 60,
                      "end_frame": str(png), "end_frame_dur": 2.0,
                      "outdir": str(outdir), "title": "批量预算"})
        res = None
        for _ in range(200):
            j = appmod.STATE.get("job") or {}
            if j.get("state") in ("done", "error"):
                res = j.get("result") if j.get("state") == "done" else None
                break
            time.sleep(0.05)
        ck("批量任务跑完", res is not None, f"job={appmod.STATE.get('job')}")
        if not res:
            return
        ck("请求 3 条", res["requested"] == 3, str(res["requested"]))
        ck("实出条数 = 引擎给出的合规结尾数",
           res["produced"] == len(avail) and res["produced"] < 3,
           f"实出 {res['produced']}，合规结尾 {len(avail)}")
        ck("出片数 + 跳过数 = 请求数",
           res["produced"] + len(res["skipped"]) == res["requested"])
        ck("缺少原因写明", res["skipped"] and res["skipped"][0]["reason"]
           in ("no_more_endings", "no_plan"), str(res["skipped"]))
        ends = [c["end"] for c in calls]
        ck("没有靠 jitter 凑数（结尾两两相差 ≥ 2 秒）",
           all(abs(ends[i] - ends[j]) >= 2.0
               for i in range(len(ends)) for j in range(i + 1, len(ends))),
           str(ends))
        ck("批量出的每条都不超上限",
           all(c["estimated"] + 2.0 <= 60.0 + 1e-6 for c in calls),
           str([c["estimated"] for c in calls]))
        ck("没有越界兜底充数", all(c["quality"] != "fallback" for c in calls),
           str([c["quality"] for c in calls]))
    finally:
        (appmod.STATE["project"], appmod.STATE["analysis"], appmod.STATE["plan"],
         appmod.rendermod.render) = saved
        appmod.STATE["job"] = None


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        section_a(tmp)
        section_b()
        section_c(tmp)
        section_d(tmp)
    failed = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "total": len(CHECKS), "failed": len(failed), "checks": CHECKS}
    (RESULTS / "budget.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
