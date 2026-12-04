"""方案识别：混剪 / 普通剪辑 / 重复内容 的判定口径与边界。

覆盖四类容易混淆的输入：
  · 顺剪（每集一段、首尾相接）
  · 集锦（跨很多集、全跳切，但每段 10~25 秒）
  · 混剪（3~8 秒碎切 + 主题/相关度元数据）
  · 与参照方案高度重合（重复 / 派生）

用法：runtime\\python.exe tests/test_planid.py
输出：tests/results/planid.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as APP  # noqa: E402
from engine import planid  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def seq_plan() -> dict:
    """顺剪：每集一整段，g0/g1 是全局秒，段与段首尾相接。"""
    return {"mode": "seq", "target": 300.0, "estimated": 290.0, "segments": [
        {"ep": 1, "g0": 0.0, "g1": 95.0, "dur": 95.0},
        {"ep": 2, "g0": 95.0, "g1": 190.0, "dur": 95.0},
        {"ep": 3, "g0": 190.0, "g1": 290.0, "dur": 100.0},
    ]}


def local_seq_plan() -> dict:
    """顺剪的另一种时间轴写法：段内秒（start/end），换集从 0 开始。"""
    return {"mode": "seq", "segments": [
        {"ep": 1, "start": 0.0, "end": 90.0, "dur": 90.0},
        {"ep": 2, "start": 0.0, "end": 90.0, "dur": 90.0},
        {"ep": 3, "start": 0.0, "end": 60.0, "dur": 60.0},
    ]}


def hl_plan() -> dict:
    """集锦：跨 12 集、每段 12~20 秒、全跳切、没有主题元数据。"""
    segs, t = [], 0.0
    for i in range(12):
        d = 12.0 + (i % 4) * 2
        segs.append({"ep": i + 1, "g0": t, "g1": t + d, "dur": d, "score": 9.0})
        t += d + 200.0
    return {"mode": "highlight", "segments": segs, "estimated": t}


def remix_plan() -> dict:
    """混剪：8 集、每集 1~2 段、3~6 秒碎切、带主题/风格/相关度。"""
    segs = []
    t = 0.0
    for i in range(9):
        for k in range(2):
            d = 3.5 + (i + k) % 3
            segs.append({"ep": i + 1, "start": 10.0 + k * 25, "end": 10.0 + k * 25 + d,
                         "dur": d, "relevance": 0.7, "pace": 1.1})
            t += d
    return {"mode": "auto_remix", "topic": "打脸", "style": "tight",
            "transition": "auto", "segments": segs, "estimated": t}


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)

    print("─ 结构轴")
    r = planid.identify(seq_plan())
    ck("顺剪判为普通剪辑", r["structure"]["kind"] == "linear", r["structure"])
    ck("顺剪置信度 ≥0.7", r["structure"]["confidence"] >= 0.7, r["structure"]["confidence"])
    ck("顺剪主标签为「普通剪辑」", r["label"] == "普通剪辑", r["label"])
    ck("顺剪写出连续顺接依据",
       any("首尾相接" in x["text"] for x in r["structure"]["reasons"]), r["structure"]["reasons"])

    r2 = planid.identify(local_seq_plan())
    ck("段内秒写法同样判为普通剪辑", r2["structure"]["kind"] == "linear", r2["structure"]["kind"])

    r3 = planid.identify(hl_plan())
    ck("集锦（长段 + 全跳切）不误判成混剪", r3["structure"]["kind"] == "linear",
       (r3["structure"]["kind"], r3["features"]["mean_dur"]))
    ck("集锦依据写的是段长", any("平均段长" in x["text"] for x in r3["structure"]["reasons"]),
       r3["structure"]["reasons"][:2])

    r4 = planid.identify(remix_plan())
    ck("碎切重组判为混剪", r4["structure"]["kind"] == "remix", r4["structure"])
    ck("混剪置信度 ≥0.7", r4["confidence"] >= 0.7, r4["confidence"])
    ck("混剪依据含段长/每集多段/元数据",
       any(x["code"] in ("brief", "multi_per_episode", "meta") for x in r4["structure"]["reasons"]),
       [x["code"] for x in r4["structure"]["reasons"]])

    print("─ 边界条件")
    one = {"segments": [{"ep": 1, "g0": 0, "g1": 30, "dur": 30}]}
    r5 = planid.identify(one)
    ck("单段方案结构无法判断", r5["structure"]["kind"] == "unknown", r5["structure"])
    ck("单段方案给低置信度并说明", r5["structure"]["confidence"] <= 0.25 and r5["ok"], r5["confidence"])
    ck("空方案返回 ok=False", planid.identify({"segments": []})["ok"] is False)
    ck("非方案对象返回 ok=False", planid.identify(None)["ok"] is False)
    bad = {"segments": [{"ep": 0, "g0": 5, "g1": 1}, {"ep": 1, "g0": 0, "g1": 10}]}
    ck("非法段落被跳过而不是报错", planid.identify(bad)["ok"] is True)

    print("─ 原创轴")
    base = remix_plan()
    dup = planid.identify(base, refs=[{"name": "上一批A", "segments": base["segments"]}])
    ck("与参照完全重合 = 重复", dup["originality"]["kind"] == "duplicate", dup["originality"])
    ck("重复时主标签覆盖为「重复内容」", dup["label"] == "重复内容", dup["label"])
    ck("重复判定给出重合比例", dup["originality"].get("duplicate_ratio", 0) >= 0.9,
       dup["originality"].get("duplicate_ratio"))

    half = {"name": "改写版", "segments": base["segments"][:len(base["segments"]) // 2]}
    der = planid.identify(base, refs=[half])
    ck("覆盖一半左右 = 派生", der["originality"]["kind"] in ("derivative", "duplicate"),
       der["originality"]["kind"])

    other = {"name": "别的剧", "segments": [{"ep": 30, "g0": 0, "g1": 20, "dur": 20}]}
    org = planid.identify(base, refs=[other])
    ck("无重合 = 原创", org["originality"]["kind"] == "original", org["originality"])
    ck("原创方案出现在 badges 里", "原创方案" in org["badges"], org["badges"])
    ck("没有参照时不臆断原创性",
       planid.identify(base)["originality"]["kind"] == "unknown",
       planid.identify(base)["originality"])

    print("─ 稳定性与接口")
    a = planid.identify(base, refs=[other])
    b = planid.identify(base, refs=[other])
    ck("同输入两次结果一致", a == b)
    ck("所有判定都带依据", all(x.get("text") for x in a["structure"]["reasons"]), "")

    old = {"project": APP.STATE.get("project"), "plan": APP.STATE.get("plan"),
           "autoplan": APP.STATE.get("autoplan"), "hlplan": APP.STATE.get("hlplan")}
    try:
        APP.STATE.update(project={"name": "__pid__", "episodes": [], "total": 100.0},
                         plan=seq_plan(), autoplan=remix_plan(), hlplan=hl_plan())
        r6 = APP.plan_identify({"source": "auto"})
        ck("接口按 source 识别当前方案", r6["ok"] and r6["structure"]["kind"] == "remix", r6["label"])
        ck("接口自动把其他方案当参照", r6["refs"] and r6["originality"]["kind"] != "unknown", r6)
        # 内联判定不传 refs=[] 时会把当前 STATE 里的方案当参照，
        # 这份顺剪与 STATE["plan"] 完全相同，判「重复」才是对的；这里单独验结构。
        r7 = APP.plan_identify({"plan": seq_plan(), "refs": []})
        ck("接口接受内联方案", r7["ok"] and r7["label"] == "普通剪辑", r7["label"])
        try:
            APP.plan_identify({"source": "nope"})
            ck("非法 source → 400", False, "没有抛异常")
        except Exception as e:  # HTTPException
            ck("非法 source → 400", getattr(e, "status_code", 0) == 400,
               getattr(e, "status_code", type(e).__name__))
    finally:
        APP.STATE.update(old)

    bads = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "ver": planid.PLAN_ID_VER,
           "total": len(CHECKS), "failed": len(bads), "checks": CHECKS}
    (RESULTS / "planid.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bads)} 项")
    return 1 if bads else 0


if __name__ == "__main__":
    raise SystemExit(main())
