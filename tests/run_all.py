"""统一测试入口（零依赖，无需 pytest）。

逐个在独立子进程里运行 tests/test_*.py，汇总通过 / 失败 / 耗时；
每个用例前后对 data/ 与 projects/ 做快照并恢复，测试不再污染真实工作台数据。

用法：
    runtime\\python.exe tests\\run_all.py            # 跑全部
    runtime\\python.exe tests\\run_all.py job_queue  # 只跑文件名含关键词的
    runtime\\python.exe tests\\run_all.py --list     # 只列用例
    runtime\\python.exe tests\\run_all.py --timeout 1800 --verbose
    runtime\\python.exe tests\\run_all.py --skip ocr_perf --timeout 600
                                                     # 排除文件名含任一 skip 关键词的用例
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
RESULTS = TESTS / "results"
PY = ROOT / "runtime" / "python.exe"
if not PY.exists():
    PY = Path(sys.executable)

# 这些目录下的文件属于用户真实数据，测试跑完要恢复原样
PROTECT_DIRS = [ROOT / "data" / "act", ROOT / "data" / "hookfeedback",
                ROOT / "data" / "uploads", ROOT / "data" / "jobs", ROOT / "projects"]
BACKUP_MAX_BYTES = 8 * 1024 * 1024


def snapshot() -> dict:
    snap: dict[str, tuple[int, int, bytes | None]] = {}
    for base in PROTECT_DIRS:
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            if "_segcache" in p.parts or "__pycache__" in p.parts:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            data = None
            if st.st_size <= BACKUP_MAX_BYTES and p.suffix.lower() in (".json", ".bak", ".txt"):
                try:
                    data = p.read_bytes()
                except OSError:
                    data = None
            snap[str(p.relative_to(ROOT))] = (st.st_size, st.st_mtime_ns, data)
    return snap


def restore(snap: dict) -> list[str]:
    """删掉测试新增文件，恢复被改动 / 删除的小文件。返回处理清单。"""
    changed: list[str] = []
    bases = [str(b.relative_to(ROOT)) for b in PROTECT_DIRS]
    # 1) 删除测试期间新增的文件
    for base in PROTECT_DIRS:
        if not base.exists():
            continue
        for p in sorted(base.rglob("*"), reverse=True):
            if not p.is_file() or "_segcache" in p.parts or "__pycache__" in p.parts:
                continue
            rel = str(p.relative_to(ROOT))
            if rel not in snap:
                try:
                    p.unlink()
                    changed.append("删除新增 " + rel)
                except OSError:
                    pass
    # 2) 还原因测试被删 / 被改的文件
    for rel, (_size, _mtime, data) in snap.items():
        p = ROOT / rel
        if p.exists() and data is None:
            continue
        if data is not None:
            try:
                if not p.exists() or p.read_bytes() != data:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(data)
                    changed.append("恢复 " + rel)
            except OSError:
                pass
    # 3) 清掉测试新建的空目录
    for base in PROTECT_DIRS:
        if not base.exists():
            continue
        for d in sorted((x for x in base.rglob("*") if x.is_dir()), reverse=True):
            try:
                if not any(d.iterdir()) and str(d.relative_to(ROOT)) not in bases:
                    d.rmdir()
            except OSError:
                pass
    return changed


def discover(filters: list[str], skips: list[str] | None = None) -> list[Path]:
    files = sorted(TESTS.glob("test_*.py"))
    if filters:
        files = [f for f in files if any(k.lower() in f.stem.lower() for k in filters)]
    if skips:
        files = [f for f in files
                 if not any(k.lower() in f.stem.lower() for k in skips)]
    return files


def run_one(path: Path, timeout: int, verbose: bool, log_dir: Path) -> dict:
    name = path.stem
    log_path = log_dir / f"{name}.log"
    t0 = time.time()
    rec = {"name": name, "ok": False, "rc": -1, "secs": 0.0, "log": str(log_path)}
    env = os.environ.copy()
    env["DC_LOG_DIR"] = str(log_dir / "_logs")
    env["DC_JOBS_PATH"] = str(log_dir / f"_jobs_{name}.json")
    env["DC_LOG_LEVEL"] = os.environ.get("DC_LOG_LEVEL", "ERROR")
    env["DC_NO_BROWSER"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONUTF8", "1")
    before = snapshot()
    try:
        with log_path.open("w", encoding="utf-8") as fh:
            proc = subprocess.run([str(PY), str(path)], cwd=str(ROOT), env=env,
                                  stdout=fh, stderr=subprocess.STDOUT, timeout=timeout)
        rec["rc"] = proc.returncode
        rec["ok"] = proc.returncode == 0
    except subprocess.TimeoutExpired:
        rec["rc"] = -9
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[run_all] 超时（{timeout}s）已终止\n")
    except Exception as e:  # noqa: BLE001
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[run_all] 启动失败：{e}\n")
    finally:
        changed = restore(before)
        rec["cleaned"] = changed
        rec["secs"] = round(time.time() - t0, 1)
    if verbose:
        txt = log_path.read_text(encoding="utf-8", errors="ignore")
        sys.stdout.write(txt)
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(description="统一测试入口")
    ap.add_argument("filters", nargs="*", help="只跑文件名包含关键词的用例")
    ap.add_argument("--skip", nargs="*", default=[], metavar="KEYWORD",
                    help="排除文件名包含任一关键词的用例（在位置关键词过滤之后生效）")
    ap.add_argument("--list", action="store_true", help="只列出用例")
    ap.add_argument("--timeout", type=int, default=1800, help="单个用例超时秒数")
    ap.add_argument("--verbose", action="store_true", help="实时打印每个用例完整输出")
    args = ap.parse_args()

    files = discover(args.filters, args.skip)
    if args.list:
        for f in files:
            print(f.name)
        print(f"共 {len(files)} 个用例")
        return 0
    if not files:
        print("没有匹配的测试用例")
        return 2

    out_dir = RESULTS / "run_all"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"统一测试入口 · {len(files)} 个用例 · 单用例超时 {args.timeout}s")
    if args.skip:
        print(f"排除关键词：{args.skip}")
    recs: list[dict] = []
    for i, f in enumerate(files, 1):
        rec = run_one(f, args.timeout, args.verbose, out_dir)
        recs.append(rec)
        flag = "PASS" if rec["ok"] else "FAIL"
        extra = f"  rc={rec['rc']}" if not rec["ok"] else ""
        if rec.get("cleaned"):
            extra += f"  (已清理 {len(rec['cleaned'])} 处测试污染)"
        print(f"[{i:02d}/{len(files)}] {flag}  {rec['name']:<24} {rec['secs']:>6.1f}s{extra}")
        if not rec["ok"]:
            tail = []
            try:
                tail = (out_dir / f"{rec['name']}.log").read_text(
                    encoding="utf-8", errors="ignore").splitlines()[-20:]
            except OSError:
                pass
            for line in tail:
                print("      " + line)
    passed = sum(1 for r in recs if r["ok"])
    summary = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "total": len(recs),
               "passed": passed, "failed": len(recs) - passed, "cases": recs}
    (RESULTS / "run_all.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果：{passed}/{len(recs)} 通过，失败 {len(recs) - passed}；明细 tests/results/run_all.json")
    return 0 if passed == len(recs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
