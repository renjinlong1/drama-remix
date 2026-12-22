"""真实云端 LLM 语义复判 · 打分效果评估（需自备端点）。

用途
----
配好 `/chat/completions` 兼容端点后，量化「语义复判到底有没有用」：
用带标注的 31 条台词（16 强钩子 / 9 诱饵 / 6 过场寒暄，含中英文），
测真实模型的区分度、稳定性、耗时、缓存，以及对候选排序的实际影响。

凭据来源（优先级，密钥不进对话、不进仓库）
  1. 环境变量 DC_HOOK_SEM_ENDPOINT / DC_HOOK_SEM_KEY / DC_HOOK_SEM_MODEL
  2. data/hooksem_live.json（data/ 已被 .gitignore 忽略）
     {"endpoint": ".../v1/chat/completions", "api_key": "...", "model": "..."}
  3. 命令行 --endpoint / --model（key 仍从 1 或 2 读）

用法
----
  set DC_HOOK_SEM_ENDPOINT=https://.../v1/chat/completions
  set DC_HOOK_SEM_KEY=sk-...
  set DC_HOOK_SEM_MODEL=qwen-plus
  runtime\\python.exe tests\\bench_hooksem_live.py

输出：tests/results/hooksem_live.json + 控制台摘要；任何一步失败直接报错，不静默降级。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from engine import hooksem as H  # noqa: E402
from test_hook_tension import DECOYS, FILLER, TARGETS  # noqa: E402

RESULTS = ROOT / "tests" / "results"
TMP = Path(tempfile.mkdtemp(prefix="dc_hooksem_live_"))


def load_cfg(args) -> dict:
    f = ROOT / "data" / "hooksem_live.json"
    file_cfg = {}
    if f.is_file():
        try:
            file_cfg = json.loads(f.read_text(encoding="utf-8")) or {}
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"配置文件解析失败：{f} ({e})")
    cfg = {
        "endpoint": args.endpoint or os.environ.get("DC_HOOK_SEM_ENDPOINT")
        or file_cfg.get("endpoint", ""),
        "api_key": os.environ.get("DC_HOOK_SEM_KEY") or file_cfg.get("api_key", ""),
        "model": args.model or os.environ.get("DC_HOOK_SEM_MODEL")
        or file_cfg.get("model", "qwen-plus"),
    }
    cfg["endpoint"] = str(cfg["endpoint"]).rstrip("/")
    if not cfg["endpoint"]:
        raise SystemExit(
            "未配置端点。三选一：\n"
            "  1) set DC_HOOK_SEM_ENDPOINT=... 与 DC_HOOK_SEM_KEY=...\n"
            "  2) 写 data/hooksem_live.json（该文件不进仓库）\n"
            "  3) --endpoint ... 加环境变量里的 key")
    return cfg


def corpus() -> list[dict]:
    """31 条：正样本 16（标注强钩子）/ 负样本 15（诱饵 9 + 过场 6）。"""
    out = []
    for family, text in TARGETS:
        out.append({"text": text, "label": 1, "group": family,
                    "lang": "en" if text.isascii() else "zh"})
    for text in DECOYS:
        out.append({"text": text, "label": 0, "group": "decoy",
                    "lang": "en" if text.isascii() else "zh"})
    for text in FILLER:
        out.append({"text": text, "label": 0, "group": "filler",
                    "lang": "en" if text.isascii() else "zh"})
    return out


def auc(scores: list[float], labels: list[int]) -> float:
    """Mann-Whitney U 形式，ties 取平均秩；不依赖 scipy。"""
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    pos = [r for r, l in zip(ranks, labels) if l == 1]
    neg_n = len(labels) - len(pos)
    if not pos or not neg_n:
        return 0.5
    return (sum(pos) - len(pos) * (len(pos) + 1) / 2.0) / (len(pos) * neg_n)


def mean(xs) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def histogram(scores: list[float]) -> dict:
    bins = {"0-0.2": 0, "0.2-0.4": 0, "0.4-0.6": 0, "0.6-0.8": 0, "0.8-1.0": 0}
    for s in scores:
        k = min(int(s * 5), 4)
        bins[list(bins)[k]] += 1
    return bins


def evaluate(cfg: dict, rows: list[dict], weight: float) -> dict:
    """冷启动打两轮：第一轮看效果，第二轮看稳定性；缓存隔离到临时目录。"""
    judge = H.make_judge({"enabled": True, "endpoint": cfg["endpoint"],
                          "api_key": cfg["api_key"], "model": cfg["model"]})
    calls = {"n": 0}

    def counted(lines):
        calls["n"] += 1
        return judge(lines)

    texts = [r["text"] for r in rows]
    labels = [r["label"] for r in rows]

    H.clear_cache()
    t0 = time.perf_counter()
    try:
        raw = counted(texts)
    except Exception as e:  # noqa: BLE001  评估脚本要暴露失败，不降级
        raise SystemExit(f"端点调用失败：{type(e).__name__}: {e}\n"
                         f"  endpoint={cfg['endpoint']}  model={cfg['model']}\n"
                         "  检查地址、密钥、模型名、超时（当前 12s）与网络代理。")
    first_latency = time.perf_counter() - t0
    # 返回条数不符时 _norm 按位置补齐/截断，会静默错位一位，必须显式记录
    parse = {"returned": len(raw), "expected": len(rows),
             "aligned": len(raw) == len(rows),
             "numeric": sum(1 for x in raw if isinstance(x, dict)
                            and isinstance(x.get("score"), (int, float)))}
    a = [x["score"] for x in H._norm(raw, len(rows))]

    # 第二轮：清缓存后重新联网，测温度 0.2 下的打分稳定性
    H.clear_cache()
    t1 = time.perf_counter()
    raw2 = counted(texts)
    second_latency = time.perf_counter() - t1
    b = [x["score"] for x in H._norm(raw2, len(rows))]

    pos = [s for s, l in zip(a, labels) if l == 1]
    neg = [s for s, l in zip(a, labels) if l == 0]
    by_group: dict = {}
    for r, s in zip(rows, a):
        by_group.setdefault(r["group"], []).append(s)
    by_lang: dict = {}
    for r, s in zip(rows, a):
        by_lang.setdefault(r["lang"], []).append(s)

    # 缓存命中：score_candidates 同批第二次不应再联网
    H.clear_cache()
    cands = [{"ep": 1, "g0": float(i), "score": 5.0, "text": t} for i, t in enumerate(texts)]
    before = calls["n"]
    st1 = H.score_candidates(cands, judge=counted, cfg=cfg, weight=weight)
    after_first = calls["n"] - before
    st2 = H.score_candidates(cands, judge=counted, cfg=cfg, weight=weight)
    after_second = calls["n"] - before - after_first

    # 排序影响：固定规则分 5.0，加成完全来自语义分
    boosted = [c["score"] - 5.0 for c in cands]
    order = sorted(range(len(rows)), key=lambda i: -boosted[i])
    top10_pos = sum(1 for i in order[:10] if labels[i] == 1)
    top10_neg = 10 - top10_pos

    details = [{"text": r["text"], "group": r["group"], "lang": r["lang"],
                "label": r["label"], "score": a[i], "score2": b[i],
                "tags": H._norm(raw, len(rows))[i]["tags"],
                "note": H._norm(raw, len(rows))[i]["note"]}
               for i, r in enumerate(rows)]

    return {
        "config": {"endpoint": cfg["endpoint"], "model": cfg["model"],
                   "has_key": bool(cfg["api_key"]), "weight": weight,
                   "prompt_version": H.PROMPT_VERSION, "max_batch": H.MAX_BATCH,
                   "timeout_s": H.TIMEOUT},
        "parse": parse,
        "throughput": {"rows": len(rows), "calls": calls["n"],
                       "first_latency_s": round(first_latency, 3),
                       "second_latency_s": round(second_latency, 3),
                       "avg_latency_s": round((first_latency + second_latency) / 2, 3),
                       "per_row_ms": round(first_latency * 1000 / len(rows), 1)},
        "quality": {
            "auc": round(auc(a, labels), 4),
            "mean_positive": round(mean(pos), 4),
            "mean_negative": round(mean(neg), 4),
            "gap": round(mean(pos) - mean(neg), 4),
            "recall_at_0.5": round(sum(1 for s in pos if s >= 0.5) / len(pos), 4),
            "false_positive_at_0.5": round(sum(1 for s in neg if s >= 0.5) / len(neg), 4),
            "by_group": {k: round(mean(v), 4) for k, v in by_group.items()},
            "by_lang": {k: round(mean(v), 4) for k, v in by_lang.items()},
            "histogram": histogram(a),
            "stability_mad": round(mean([abs(x - y) for x, y in zip(a, b)]), 4),
        },
        "cache": {"first_call_batches": after_first, "second_call_batches": after_second,
                  "first_stat": st1, "second_stat": st2},
        "ranking": {"top10_positive": top10_pos, "top10_negative": top10_neg,
                    "max_boost": round(max(boosted), 4),
                    "mean_boost_positive": round(mean([boosted[i] for i, l in enumerate(labels) if l == 1]), 4),
                    "mean_boost_negative": round(mean([boosted[i] for i, l in enumerate(labels) if l == 0]), 4)},
        "details": details,
    }


def self_check() -> int:
    """不联网自检：用可控 mock 验证语料、指标、缓存与稳定性计算是否正确。"""
    # 完美 mock：按语料标注给分，用于校验「指标计算」本身是否正确，
    # 而不是校验 mock 的打分质量（真实端点才是被评估对象）。
    rows = corpus()
    label_by_text = {r["text"]: r["label"] for r in rows}

    class Mock(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            lines = body["messages"][1]["content"].split("\n")
            items = []
            for ln in lines:
                # 只取带编号的台词行；模板开头的说明文字不是台词
                if not re.match(r"^\d+\.\s*", ln):
                    continue
                text = re.sub(r"^\d+\.\s*", "", ln)
                items.append({"score": 0.9 if label_by_text.get(text, 0) else 0.1,
                              "tags": [], "note": "mock"})
            data = json.dumps({"choices": [{"message": {"content": json.dumps(items)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = ThreadingHTTPServer(("127.0.0.1", port), Mock)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    cfg = {"endpoint": f"http://127.0.0.1:{port}/v1/chat/completions",
           "api_key": "mock", "model": "mock"}
    orig = (H.CACHE_DIR, H.CACHE_FILE)
    H.CACHE_DIR = TMP / "cache"
    H.CACHE_FILE = H.CACHE_DIR / "scores.json"
    try:
        rep = evaluate(cfg, rows, H.MAX_WEIGHT)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)
        H.CACHE_DIR, H.CACHE_FILE = orig
        shutil.rmtree(TMP, ignore_errors=True)
    q, c = rep["quality"], rep["cache"]
    checks = [
        (f"语料 {len(rows)} 条", rep["throughput"]["rows"] == len(rows)),
        ("返回条数与语料对齐", rep["parse"]["aligned"]),
        ("AUC 计算正确（可控 mock 应接近 1）", q["auc"] >= 0.95),
        ("正负均分差 > 0.5", q["gap"] > 0.5),
        ("负样本不误升", q["false_positive_at_0.5"] <= 0.1),
        ("两轮打分稳定", q["stability_mad"] == 0),
        ("第二次不联网（缓存生效）", c["second_call_batches"] == 0),
        ("排序前 10 全为正样本", rep["ranking"]["top10_positive"] == 10),
        ("报告不含密钥", "api_key" not in json.dumps(rep["config"])),
    ]
    print("\n[评估脚本自检 · 本地 mock]")
    for name, ok in checks:
        print(("  OK   " if ok else "  FAIL ") + name)
    bad = [n for n, ok in checks if not ok]
    print(f"  AUC={q['auc']} gap={q['gap']} recall={q['recall_at_0.5']} "
          f"fp={q['false_positive_at_0.5']} mad={q['stability_mad']}")
    print(f"结果：{len(checks) - len(bad)}/{len(checks)} 通过")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--weight", type=float, default=H.MAX_WEIGHT)
    ap.add_argument("--self-check", action="store_true", help="不联网，用 mock 验证评估链路")
    args = ap.parse_args()
    if args.self_check:
        return self_check()

    cfg = load_cfg(args)
    rows = corpus()
    print(f"\n[真实端点打分评估] {cfg['endpoint']}  model={cfg['model']}")
    print(f"  语料：{len(rows)} 条（正样本 {sum(r['label'] for r in rows)} / "
          f"负样本 {sum(1 - r['label'] for r in rows)}），权重 {args.weight}")

    orig = (H.CACHE_DIR, H.CACHE_FILE)
    H.CACHE_DIR = TMP / "cache"
    H.CACHE_FILE = H.CACHE_DIR / "scores.json"
    try:
        rep = evaluate(cfg, rows, args.weight)
    finally:
        H.CACHE_DIR, H.CACHE_FILE = orig
        shutil.rmtree(TMP, ignore_errors=True)

    q, t, c, rk = rep["quality"], rep["throughput"], rep["cache"], rep["ranking"]
    print("\n── 连通与耗时 ──")
    print(f"  首调 {t['first_latency_s']}s / 二调 {t['second_latency_s']}s，"
          f"单条均摊 {t['per_row_ms']}ms，总请求 {t['calls']} 次")
    print("── 区分度 ──")
    print(f"  AUC={q['auc']}  正样本均分={q['mean_positive']}  "
          f"负样本均分={q['mean_negative']}  差值={q['gap']}")
    print(f"  正样本命中(≥0.5)={q['recall_at_0.5']}  "
          f"负样本误升(≥0.5)={q['false_positive_at_0.5']}")
    print(f"  分组：{q['by_group']}")
    print(f"  语种：{q['by_lang']}   分布：{q['histogram']}")
    print("── 稳定性与缓存 ──")
    print(f"  两轮打分平均绝对差={q['stability_mad']}；"
          f"首次联网批次={c['first_call_batches']}，二次={c['second_call_batches']}，"
          f"缓存命中={c['second_stat']['cached']}")
    print("── 对排序的影响 ──")
    print(f"  语义加成前 10 名：正样本 {rk['top10_positive']} / 负样本 {rk['top10_negative']}；"
          f"最大加成={rk['max_boost']}，正样本均加成={rk['mean_boost_positive']}，"
          f"负样本均加成={rk['mean_boost_negative']}")

    ok = (q["auc"] >= 0.75 and q["gap"] >= 0.2
          and q["false_positive_at_0.5"] <= 0.2
          and c["second_call_batches"] == 0 and rep["parse"]["aligned"])
    print(f"\n结论：{'达标（AUC≥0.75、差值≥0.2、误升≤0.2、缓存生效）' if ok else '未达标，见下明细'}")
    if not ok:
        worst = sorted(rep["details"], key=lambda d: -d["score"])[:8]
        print("  得分最高的 8 条（核对是否把诱饵/寒暄抬高）：")
        for d in worst:
            print(f"    {d['score']:.3f}  [{'正' if d['label'] else '负'}/{d['group']}] {d['text']}")
        print("  正样本得分最低的 5 条：")
        for d in sorted([x for x in rep["details"] if x["label"]], key=lambda x: x["score"])[:5]:
            print(f"    {d['score']:.3f}  [{d['group']}] {d['text']}")

    rep["verdict"] = "pass" if ok else "below_threshold"
    rep["when"] = time.strftime("%Y-%m-%d %H:%M:%S")
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "hooksem_live.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n完整报告：tests/results/hooksem_live.json（端点与模型已记录，密钥未写入）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
