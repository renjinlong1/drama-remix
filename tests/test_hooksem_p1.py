"""P1 升级验收：语义层全池覆盖 + 分批请求 + 复核层 judge 注入。

覆盖：
  · MAX_BATCH 从 60 放大到全池（实测 ~390 条有台词候选，旧版只覆盖 15%）
  · JUDGE_CHUNK 分批：单批 ≤40 条、结果按位置对齐、失败按批隔离
  · 文本级缓存复用：同批第二次零联网；主池与复核层共享同一份缓存
  · as_review_judge 三维映射：score→(curiosity,impact,info)
  · _run_pipeline 注入 judge：review.judge == "semantic"，裁决分布受语义分影响
  · review.enabled=false 显式关闭 AI 复核；无端点时降级本地代理不中断主流程
  · cfg.max_batch 可覆盖上限

用法：runtime\\python.exe tests\\test_hooksem_p1.py
输出：tests/results/hooksem_p1.json
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from engine import analyze as A  # noqa: E402
from engine import hookfeedback as FB  # noqa: E402
from engine import hooksem as H  # noqa: E402
from test_hook_tension import build  # noqa: E402

RESULTS = ROOT / "tests" / "results"
TMP = Path(tempfile.mkdtemp(prefix="dc_sem_p1_"))
CHECKS: list[dict] = []


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def isolate():
    H.CACHE_DIR, H.CACHE_FILE = TMP, TMP / "scores.json"
    FB.SAMPLES_FILE = TMP / "samples.json"


def main() -> int:
    isolate()
    proj, gt, decoys = build()
    calls: list[list[str]] = []

    def judge(lines: list[str]):
        calls.append(list(lines))
        # 按文本自身编号判分，避免批内重编号导致「位置对齐」误判
        out = []
        for ln in lines:
            digits = "".join(ch for ch in str(ln) if ch.isdigit())
            idx = int(digits) if digits else 0
            hi = (idx % 3 == 0)
            out.append({"score": 0.9 if hi else 0.15,
                        "tags": ["语义"] if hi else [], "note": "p1"})
        return out

    # 1) 全池覆盖 + 分批
    H.set_judge(judge)
    cands = [{"text": f"台词样本 {i}", "_focus": f"台词样本 {i}", "score": 10.0}
             for i in range(100)]
    st = H.score_candidates(cands, judge=judge, cfg={"enabled": True})
    ck("默认 MAX_BATCH>=390", H.MAX_BATCH >= 390, H.MAX_BATCH)
    ck("JUDGE_CHUNK 合理", 1 <= H.JUDGE_CHUNK <= 60, H.JUDGE_CHUNK)
    ck("100 条全部打分", st["judged"] == 100, st)
    ck("按 JUDGE_CHUNK 分批",
       st["batches"] == (100 + H.JUDGE_CHUNK - 1) // H.JUDGE_CHUNK
       and all(len(b) <= H.JUDGE_CHUNK for b in calls), st)
    ck("分批结果按位置对齐",
       abs(cands[0]["_sem"]["score"] - 0.9) < 1e-6
       and abs(cands[1]["_sem"]["score"] - 0.15) < 1e-6
       and abs(cands[99]["_sem"]["score"] - 0.9) < 1e-6,
       [c.get("_sem") for c in cands[:3]])

    # 2) 缓存复用：第二次零联网
    n_calls = len(calls)
    cands2 = [{"text": f"台词样本 {i}", "_focus": f"台词样本 {i}", "score": 10.0}
              for i in range(100)]
    st2 = H.score_candidates(cands2, judge=judge, cfg={"enabled": True})
    ck("二调零联网", len(calls) == n_calls and st2["judged"] == 0
       and st2["cached"] == 100, st2)
    ck("缓存写回一致", all(cands[i]["_sem"] == cands2[i]["_sem"] for i in range(100)))

    # 3) cfg.max_batch 可覆盖上限
    H.clear_cache()
    calls.clear()
    cands3 = [{"text": f"限流样本 {i}", "_focus": f"限流样本 {i}", "score": 10.0}
              for i in range(20)]
    st3 = H.score_candidates(cands3, judge=judge,
                             cfg={"enabled": True, "max_batch": 5})
    ck("max_batch 覆盖生效", st3["judged"] == 5, st3)

    # 4) 单批失败隔离
    H.clear_cache()
    calls.clear()
    bad_calls = []

    def half_fail(lines: list[str]):
        bad_calls.append(len(lines))
        if len(bad_calls) == 2:
            raise RuntimeError("模拟第二批超时")
        return [{"score": 0.8} for _ in lines]

    cands4 = [{"text": f"隔离样本 {i}", "_focus": f"隔离样本 {i}", "score": 10.0}
              for i in range(H.JUDGE_CHUNK * 3)]
    st4 = H.score_candidates(cands4, judge=half_fail, cfg={"enabled": True})
    ok_scores = [c["_sem"]["score"] for c in cands4]
    ck("单批失败只影响该批",
       st4["failed"] == H.JUDGE_CHUNK and st4["judged"] == H.JUDGE_CHUNK * 2,
       st4)
    ck("其余批正常加成",
       abs(ok_scores[0] - 0.8) < 1e-6 and ok_scores[H.JUDGE_CHUNK] == 0.0
       and abs(ok_scores[H.JUDGE_CHUNK * 2] - 0.8) < 1e-6,
       [ok_scores[0], ok_scores[H.JUDGE_CHUNK], ok_scores[H.JUDGE_CHUNK * 2]])

    # 5) as_review_judge 三维映射 + 缓存共享
    H.clear_cache()
    calls.clear()
    ada = H.as_review_judge(judge, {"enabled": True})
    r1 = ada(["共享台词 A", "共享台词 B"])
    n1 = len(calls)
    r2 = ada(["共享台词 A", "共享台词 B"])
    ck("三维映射正确",
       all(set(x) == {"curiosity", "impact", "info"} for x in r1)
       and r1[0]["curiosity"] == r1[0]["impact"] == r1[0]["info"], r1)
    ck("复核层复用语义缓存", len(calls) == n1 and r1 == r2, len(calls))

    # 6) _run_pipeline 注入 judge 端到端
    H.clear_cache()
    calls.clear()
    def all_high(lines):
        calls.append(list(lines))
        return [{"score": 0.95, "tags": [], "note": ""} for _ in lines]

    H.set_judge(all_high)
    q = copy.deepcopy(proj)
    q["hook_limit"] = 100
    q["hook_semantic"] = {"enabled": True}
    q["hook_pipeline"] = {"enabled": True}
    a = A.analyze(q)
    sem = a["hook_meta"].get("semantic") or {}
    pipe = a["hook_meta"].get("pipeline") or {}
    rv = pipe.get("review") or {}
    ck("全池候选被语义层覆盖",
       sem.get("judged", 0) + sem.get("cached", 0) >= 300, sem)
    ck("分批请求生效",
       sem.get("batches", 0) >= 1 and all(len(b) <= H.JUDGE_CHUNK for b in calls),
       {"batches": sem.get("batches"), "chunk": H.JUDGE_CHUNK})
    ck("复核层使用语义 judge", rv.get("judge") == "semantic", rv)
    ck("复核层正常裁决", rv.get("judged", 0) > 0 and rv.get("failed", 0) == 0, rv)
    ck("高语义分使复核 drop 归零", rv.get("drop", 1) == 0, rv)
    ck("主池与复核共享缓存不重复联网",
       sum(len(b) for b in calls) <= sem.get("judged", 0) + rv.get("judged", 0),
       {"calls": sum(len(b) for b in calls),
        "sem_judged": sem.get("judged"), "review_judged": rv.get("judged")})

    # 7) review.enabled=false 显式关闭 AI 复核
    H.clear_cache()
    calls.clear()
    q2 = copy.deepcopy(proj)
    q2["hook_limit"] = 100
    q2["hook_semantic"] = {"enabled": True}
    q2["hook_pipeline"] = {"enabled": True, "review": {"enabled": False}}
    a2 = A.analyze(q2)
    rv2 = (a2["hook_meta"].get("pipeline") or {}).get("review") or {}
    ck("review.enabled=false 关闭 AI 复核", rv2.get("judge") is None, rv2)
    s2 = a2["hook_meta"].get("semantic") or {}
    ck("关闭后仍走语义主池", s2.get("judged", 0) + s2.get("cached", 0) >= 300, s2)

    # 8) 无端点时复核降级本地代理
    H.set_judge(None)
    H.clear_cache()
    q3 = copy.deepcopy(proj)
    q3["hook_limit"] = 100
    q3["hook_semantic"] = {"enabled": True, "endpoint": ""}
    q3["hook_pipeline"] = {"enabled": True}
    a3 = A.analyze(q3)
    sem3 = a3["hook_meta"].get("semantic") or {}
    rv3 = (a3["hook_meta"].get("pipeline") or {}).get("review") or {}
    ck("无端点不中断主流程", len(a3["highlights"]) > 0 and sem3.get("failed", 0) > 0, sem3)
    ck("复核层降级本地代理", rv3.get("failed", 0) > 0 or rv3.get("judged", 0) == 0, rv3)

    H.set_judge(None)
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "hooksem_p1.json").write_text(
        json.dumps({"checks": CHECKS, "passed": sum(1 for c in CHECKS if c["ok"]),
                    "total": len(CHECKS)}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    bad = [c for c in CHECKS if not c["ok"]]
    print(f"\n结果：{len(CHECKS) - len(bad)}/{len(CHECKS)} 通过，失败 {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
