"""英文词库伪命中与声画权重回归验收（零第三方依赖）。

真实 80 集英文剧标注门禁暴露的两类伪命中：
  1) `_WordTrie.scan(boundary=True)` 把 "don't" 切成 power 类黑帮头衔 "don"；
  2) `million` / `billion` / `ceo` / `chairman` / `actually` 等金额、职务与
     语气副词被当成 reveal「身份/真相反转」，`used to` 被当成 reversal；
  3) 声画强度（`act_n` / `aud_n` / `lead_bonus`）权重过高，压过台词内容。

用法：runtime\\python.exe tests\\test_hook_lex.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "eval"))

from engine import analyze as A  # noqa: E402
from engine import hookfeedback as FB  # noqa: E402
from engine import hooksem as H  # noqa: E402
import hook_gate as G  # noqa: E402

CHECKS: list[dict] = []
TMP = Path(tempfile.mkdtemp(prefix="dc_test_hook_lex_"))
OLD = (H.CACHE_DIR, H.CACHE_FILE, FB.SAMPLES_FILE)


def ck(name: str, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def main() -> int:
    H.CACHE_DIR, H.CACHE_FILE = TMP, TMP / "scores.json"
    FB.SAMPLES_FILE = TMP / "samples.json"
    try:
        print("[1] 词边界：缩写不再被切成短词")
        for s in ("i don't know", "don’t leave me", "you don't sound right"):
            ck(f"缩写不命中 don: {s}", "don" not in A._EN_TRIE.scan(s, boundary=True))
        ck("真实头衔仍命中 don", "don" in A._EN_TRIE.scan("the don arrived", boundary=True))
        ck("撇号短语完整命中", "don't leave" in A._EN_TRIE.scan(
            "please don't leave me", boundary=True))

        print("\n[2] 金额 / 职务 / 语气副词移出 reveal 与 reversal")
        reveal_words = set(A.EN_LEX["reveal"][1])
        reversal_words = set(A.EN_LEX["reversal"][1])
        for w in ("million", "billion", "ceo", "chairman", "actually"):
            ck(f"reveal 不含 {w}", w not in reveal_words)
        ck("reversal 不含 used to", "used to" not in reversal_words)
        for w in ("million", "billion", "ceo", "chairman"):
            ck(f"REVEAL_WEAK 无残留 {w}", w not in A.REVEAL_WEAK)
        _, hits = A._hits("sitting at seventy-two million net. Warren, you're the best")
        ck("财务旁白不命中 reveal 词", "million" not in hits, hits)
        _, hits = A._hits("the heir claimed the inheritance")
        ck("真实身份词 heir / inheritance 仍命中", "heir" in hits and "inheritance" in hits, hits)

        print("\n[3] 真实 80 集标注门禁回归护栏")
        rep = G.run_gate(cfg=None, judge_kind="none", gate=False)
        b = rep["baseline"]
        ck("基线 Top10 精度 ≥ 0.60", (b["top10_labeled_precision"] or 0) >= 0.60,
           b["top10_labeled_precision"])
        ck("基线 Top20 精度 ≥ 0.60", (b["top20_labeled_precision"] or 0) >= 0.60,
           b["top20_labeled_precision"])
        ck("good 平均排名优于 bad",
           b["good_mean_rank"] is not None and b["bad_mean_rank"] is not None
           and b["good_mean_rank"] < b["bad_mean_rank"],
           {"good": b["good_mean_rank"], "bad": b["bad_mean_rank"]})
        import copy
        import json
        proj = json.loads(G.find_project().read_text(encoding="utf-8"))
        proj.pop("hook_current_items", None)
        hl = A.analyze(copy.deepcopy(proj))["highlights"]
        fake_reveal = [
            A.hook_key(c) for c in hl
            if any("身份/真相线索" in str(e.get("note") or "")
                   and any(w in str(e.get("note") or "").lower()
                           for w in ("million", "billion", "ceo", "chairman"))
                   for e in (c.get("evidence") or []))
        ]
        ck("全池无金额/职务伪身份线索", not fake_reveal, fake_reveal[:5])
    finally:
        H.CACHE_DIR, H.CACHE_FILE, FB.SAMPLES_FILE = OLD
        H.set_judge(None)
        shutil.rmtree(TMP, ignore_errors=True)

    bad = [c for c in CHECKS if not c["ok"]]
    print(f"\n结果：{len(CHECKS) - len(bad)}/{len(CHECKS)} 通过，失败 {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
