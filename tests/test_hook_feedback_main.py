"""主池钩子反馈闭环验收（第一批 P0）。

背景
----
三段式流水线原本只对 hookrecall 召回的宽池候选调用 hookreview(feedback=...)，
用户对「主池候选」直接标记的 good/bad 在重新识别（尤其复用存档批次）时不一定
生效。P0 在 analyze._feedback_gate() 统一收口，本测试把这条闭环钉死：

  1. 无反馈时候选 key 集合 / 分数两次完全一致（零行为变化）；
  2. 主池候选标 bad → 普通识别路径被剔除；
  3. 主池候选标 good → 保留、一次性提权、重复重算不重复加分；
  4. 复用存档批次（hook_current_items）路径同样应用 bad；
  5. 开启 hook_pipeline 的全新计算路径也生效，且统计落到 hook_meta.pipeline。

约束
----
  · 不依赖 pytest，可直接 runtime\\python.exe tests\\test_hook_feedback_main.py；
  · hookfeedback 存储全部 monkeypatch 到 tempfile，绝不触碰真实 data/hookfeedback；
  · 复用 tests/test_hook_tension.py 的 build() 夹具（24 集迷你语料，秒级）。
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

try:  # Windows 控制台 / 子进程捕获统一 UTF-8
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

from engine import analyze as A  # noqa: E402
from engine import hookfeedback as HF  # noqa: E402
from engine import hookreview as HR  # noqa: E402
import test_hook_tension as T  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


class isolated_feedback:
    """把 hookfeedback 的模块级 STORE/SAMPLES_FILE 指向临时目录。"""

    def __enter__(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="dc_fb_main_"))
        self._old_store = HF.STORE
        self._old_file = HF.SAMPLES_FILE
        HF.STORE = self._tmp
        HF.SAMPLES_FILE = self._tmp / "samples.json"
        return self._tmp

    def __exit__(self, *exc):
        HF.STORE = self._old_store
        HF.SAMPLES_FILE = self._old_file
        try:
            import shutil
            shutil.rmtree(self._tmp, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
        return False


def keys_of(hl: list[dict]) -> list[str]:
    return [A.hook_key(c) for c in hl]


def snapshot(hl: list[dict]) -> list[tuple[str, float]]:
    return [(A.hook_key(c), round(float(c.get("score") or 0.0), 3)) for c in hl]


def run() -> int:
    proj0, _gt, _decoys = T.build()
    proj0["hook_limit"] = 50

    with isolated_feedback():
        # ---- 1. 无反馈：确定性 + 不写 feedback_applied --------------------
        HF.clear()
        r1 = A.analyze(copy.deepcopy(proj0), hook_limit=50)
        h1 = r1["highlights"]
        ck("夹具产出非空主池", len(h1) >= 10, f"n={len(h1)}")
        snap1 = snapshot(h1)
        r2 = A.analyze(copy.deepcopy(proj0), hook_limit=50)
        snap2 = snapshot(r2["highlights"])
        ck("无反馈时两次识别 key/分数完全一致", snap1 == snap2,
           f"{len(snap1)} vs {len(snap2)}")
        ck("无反馈时不写 feedback_applied",
           "feedback_applied" not in r1["hook_meta"]["pipeline"],
           str(r1["hook_meta"]["pipeline"]))

        # ---- 2. 主池 bad：普通识别（pipeline 默认关）被剔除 --------------
        HF.clear()
        bad_t = h1[0]
        bad_key = A.hook_key(bad_t)
        HF.add(bad_t["ep"], bad_t["g0"], "bad", text=str(bad_t.get("text") or ""))
        rb = A.analyze(copy.deepcopy(proj0), hook_limit=50)
        rb_keys = keys_of(rb["highlights"])
        ck("主池 bad 候选在普通识别路径被剔除", bad_key not in rb_keys, bad_key)
        fb_stat = rb["hook_meta"]["pipeline"].get("feedback_applied") or {}
        ck("hook_meta.pipeline 记录 bad=1", fb_stat.get("bad") == 1, str(fb_stat))
        ck("剔除后候选数恰好 -1（不补位、不丢其它）",
           len(rb["highlights"]) == len(h1) - 1,
           f"{len(rb['highlights'])} vs {len(h1) - 1}")

        # ---- 3. 主池 good：保留 + 一次性提权 + 重算不重复加 --------------
        HF.clear()
        good_t = h1[1]
        good_key = A.hook_key(good_t)
        base_score = round(float(good_t.get("score") or 0.0), 3)
        HF.add(good_t["ep"], good_t["g0"], "good", text=str(good_t.get("text") or ""))
        rg1 = A.analyze(copy.deepcopy(proj0), hook_limit=50)
        g1 = next((c for c in rg1["highlights"] if A.hook_key(c) == good_key), None)
        ck("主池 good 候选保留", g1 is not None, good_key)
        if g1 is not None:
            expect = round(base_score + HR.FEEDBACK_GOOD_BOOST, 3)
            actual = round(float(g1.get("score") or 0.0), 3)
            ck("good 提权幅度恰好为 FEEDBACK_GOOD_BOOST",
               abs(actual - expect) < 0.011, f"{actual} != {expect}")
            ck("候选 review.forced_by=feedback",
               (g1.get("review") or {}).get("forced_by") == "feedback")
        rg2 = A.analyze(copy.deepcopy(proj0), hook_limit=50)
        g2 = next((c for c in rg2["highlights"] if A.hook_key(c) == good_key), None)
        ck("再次重新识别分数不重复累加",
               g1 is not None and g2 is not None and
               abs(float(g2.get("score") or 0.0) - float(g1.get("score") or 0.0)) < 0.001,
               f"{g2.get('score') if g2 else None} vs {g1.get('score') if g1 else None}")

        # ---- 4. reusable 存档批次路径同样应用 bad ------------------------
        HF.clear()
        cur = copy.deepcopy(h1)
        proj_reuse = copy.deepcopy(proj0)
        proj_reuse["hook_scorer"] = A.HOOK_SCORER
        proj_reuse["hook_current_items"] = cur
        reuse_t = cur[2]
        reuse_key = A.hook_key(reuse_t)
        HF.add(reuse_t["ep"], reuse_t["g0"], "bad")
        rr = A.analyze(proj_reuse, hook_limit=50)
        rr_keys = keys_of(rr["highlights"])
        ck("复用存档批次路径 bad 候选被过滤", reuse_key not in rr_keys, reuse_key)
        ck("复用批次其余候选原样保留（数量 -1）",
           len(rr["highlights"]) == len(cur) - 1,
           f"{len(rr['highlights'])} vs {len(cur) - 1}")
        ck("复用批次仍带 scorer 口径",
           rr["hook_meta"]["scorer"] in (A.HOOK_SCORER, A.HOOK_SCORER_V4))

        # ---- 5. 开启 hook_pipeline 的新算路径集成 ------------------------
        HF.clear()
        proj_pipe = copy.deepcopy(proj0)
        proj_pipe["hook_pipeline"] = {"enabled": True}
        rp0 = A.analyze(copy.deepcopy(proj_pipe), hook_limit=50)
        hp0 = rp0["highlights"]
        ck("pipeline 开启时仍产出候选", len(hp0) >= 10, f"n={len(hp0)}")
        pipe_t = hp0[0]
        pipe_key = A.hook_key(pipe_t)
        HF.add(pipe_t["ep"], pipe_t["g0"], "bad")
        rp = A.analyze(copy.deepcopy(proj_pipe), hook_limit=50)
        rp_keys = keys_of(rp["highlights"])
        ck("pipeline 路径 bad 候选被剔除", pipe_key not in rp_keys, pipe_key)
        pstat = rp["hook_meta"]["pipeline"].get("feedback_applied") or {}
        ck("pipeline 统计 feedback_applied 含 bad", pstat.get("bad") == 1, str(pstat))
        ck("pipeline 统计 final_count 与返回一致",
           rp["hook_meta"]["pipeline"].get("final_count") == len(rp["highlights"]),
           str(rp["hook_meta"]["pipeline"].get("final_count")))

    passed = sum(1 for c in CHECKS if c["ok"])
    failed = len(CHECKS) - passed
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / "test_hook_feedback_main.json"
    out.write_text(json.dumps(
        {"checks": CHECKS, "passed": passed, "failed": failed},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nhook_feedback_main: {passed} passed, {failed} failed -> {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
