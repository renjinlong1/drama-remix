"""可选 LLM 语义复判层验收。

覆盖：
  · 默认关闭：未配置 hook_semantic 时完全不触发 judge
  · 注入 judge：语义分进入 score 与 _sem / signals / evidence，不改类型
  · 缓存：同一台词第二次不重复调用 judge
  · 失败降级：judge 抛异常时 score 不变、候选排序不受影响
  · 脏数据：返回缺项 / 非数字一律 0 分
  · make_judge 端点校验（无端点时抛错，由 score_candidates 捕获降级）
  · 不污染全局缓存：测试用临时缓存目录

用法：runtime\\python.exe tests\\test_hooksem.py
输出：tests/results/hooksem.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import analyze as A  # noqa: E402
from engine import hooksem as H  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def build() -> dict:
    eps, acts = [], []
    for ep in (1, 2, 3):
        off = (ep - 1) * 60.0
        cues, cur = [], 1.0
        texts = [
            "你可真厉害啊，我真是谢谢你了",   # 反讽：语义层应给高分
            "今天天气不错，我们出去走走吧",   # 寒暄：语义层应给低分
            "你根本不知道门外站着的是谁",     # 悬念
        ]
        for k, text in enumerate(texts):
            dur = 4.5
            cues.append({"start": round(cur, 2), "end": round(cur + dur, 2),
                         "text": text})
            acts.append({"ep": ep, "g0": round(off + cur, 2),
                         "g1": round(off + cur + dur, 2),
                         "v": 0.05, "a": 0.2, "score": 0.6})
            cur += dur + 3.0
        eps.append({"idx": ep, "name": f"{ep:02d}.mp4", "path": "",
                    "dur": 65.0, "offset": off, "cues": cues})
    return {"name": "__hooksem__", "episodes": eps, "total": 195.0,
            "acts": acts, "sub_episodes": 3}


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    # 用临时缓存目录，避免污染真实缓存
    import tempfile
    tmpdir = Path(tempfile.mkdtemp(prefix="hooksem_test_"))
    H.CACHE_DIR = tmpdir
    H.CACHE_FILE = tmpdir / "scores.json"

    try:
        proj = build()

        print("\n[1] 默认关闭")
        a0 = A.analyze(proj)
        ck("未配置时语义复判关闭",
           a0["hook_meta"]["semantic"]["enabled"] is False,
           a0["hook_meta"]["semantic"])
        ck("未配置时候选无 _sem",
           all(not c.get("_sem") for c in a0["highlights"]), "")

        print("\n[2] 注入 judge：语义分进入排序与可解释")
        called: list[list[str]] = []

        def fake_judge(lines: list[str]) -> list[dict]:
            called.append(list(lines))
            out = []
            for t in lines:
                if "厉害" in t or "谢谢" in t:      # 反讽 → 高分
                    out.append({"score": 0.95, "tags": ["反讽"], "note": "口是心非"})
                elif "不知道" in t:                  # 悬念 → 中分
                    out.append({"score": 0.6, "tags": ["悬念"], "note": "信息缺口"})
                else:
                    out.append({"score": 0.05, "tags": [], "note": "寒暄"})
            return out

        H.set_judge(fake_judge)
        p1 = dict(proj, hook_semantic={"enabled": True, "model": "fake-v1"})
        a1 = A.analyze(p1)
        ck("judge 被调用", len(called) >= 1, len(called))
        ck("语义复判标记为开启",
           a1["hook_meta"]["semantic"]["enabled"] is True,
           a1["hook_meta"]["semantic"])
        sems = [c.get("_sem") for c in a1["highlights"] if c.get("_sem")]
        ck("候选带 _sem 字段", len(sems) > 0, len(sems))
        ck("语义分在 0~1", all(0 <= s["score"] <= 1 for s in sems), "")
        ck("语义分进入 signals 可解释维度",
           all("semantic" in (c.get("signals") or {}) for c in a1["highlights"]), "")
        ck("高分语义候选有 semantic 证据",
           any(any(e.get("kind") == "semantic" for e in (c.get("evidence") or []))
               for c in a1["highlights"]), "")

        print("\n[3] 缓存：同一输入第二次不重复调用")
        n_before = len(called)
        a2 = A.analyze(p1)
        ck("第二次命中缓存不新增 judge 调用",
           len(called) == n_before, (n_before, len(called)))
        ck("两次结果一致",
           [(c["ep"], c["g0"]) for c in a1["highlights"]] ==
           [(c["ep"], c["g0"]) for c in a2["highlights"]], "")

        print("\n[4] 失败降级")
        H.clear_cache()

        def bad_judge(lines):
            raise RuntimeError("模拟网络失败")

        H.set_judge(bad_judge)
        p2 = dict(proj, hook_semantic={"enabled": True, "model": "fake-v1"})
        a3 = A.analyze(p2)
        ck("judge 失败不抛异常", True, "")
        ck("统计里记录了失败",
           a3["hook_meta"]["semantic"]["failed"] > 0,
           a3["hook_meta"]["semantic"])
        ck("失败时候选排序不受影响",
           [(c["ep"], c["g0"]) for c in a3["highlights"]] ==
           [(c["ep"], c["g0"]) for c in a0["highlights"]], "")

        print("\n[5] 脏数据规整")
        norm = H._norm([{"score": "oops"}, None, {"score": 2.5}], 4)
        ck("非数字归 0", norm[0]["score"] == 0.0, norm[0])
        ck("缺项补 0 分", norm[1]["score"] == 0.0, norm[1])
        ck("越界分数裁到 1", norm[2]["score"] == 1.0, norm[2])
        ck("返回不足长度补齐", len(norm) == 4, len(norm))

        print("\n[6] 内置 judge 端点校验")
        H.set_judge(None)
        j = H.make_judge({})   # 无端点
        try:
            j(["测试"])
            ck("无端点时应抛错", False, "未抛错")
        except RuntimeError:
            ck("无端点时抛错（由上层降级）", True, "")

    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck("测试执行未抛异常", False, str(e))
    finally:
        H.set_judge(None)

    bad = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "total": len(CHECKS), "failed": len(bad), "checks": CHECKS}
    (RESULTS / "hooksem.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    if bad:
        for c in bad:
            print("  -", c["name"], c["detail"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
