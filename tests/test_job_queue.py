"""任务队列与进度事件测试。

覆盖：
  A JobManager 纯逻辑：单飞、FIFO、发布回调、订阅事件、排队位次
  B app 集成：连续提交两个任务，第二个排队，依次完成且结果各自独立
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 测试产生的任务历史写到临时文件，不污染真实工作台
os.environ["DC_JOBS_PATH"] = str(Path(tempfile.mkdtemp(prefix="dc_jobs_test_")) / "jobs.json")

from engine.jobqueue import TERMINAL_STATES, JobManager  # noqa: E402

CHECKS: list[dict] = []


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name + (f"   [{detail}]" if detail and not cond else ""))


def wait_until(fn, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


def test_manager_unit():
    print("\n[A] JobManager 纯逻辑")
    published: list[str] = []
    mgr = JobManager(max_history=10)
    mgr.set_publisher(lambda j: published.append(j["id"] if j else ""))

    a = mgr.create("a")
    b = mgr.create("b")
    c = mgr.create("c")
    ck("第一个任务立即 running", a["state"] == "running", a["state"])
    ck("后续任务排队", b["state"] == "queued" and c["state"] == "queued", (b["state"], c["state"]))
    ck("排队位次递增", b.get("queue_pos") == 1 and c.get("queue_pos") == 2,
       (b.get("queue_pos"), c.get("queue_pos")))
    ck("active_id 指向第一个", mgr.active_id() == a["id"], mgr.active_id())

    sub_b = mgr.subscribe(b["id"])
    order: list[str] = []

    def runner(tag, job):
        def run():
            order.append(tag)
            time.sleep(0.03)
            job.update(state="done", phase="done", progress=100, msg="完成", result={"tag": tag})
            mgr.notify_current(job)
            mgr.finish(job["id"])
        return run

    mgr.attach(a["id"], runner("a", a))
    mgr.attach(b["id"], runner("b", b))
    mgr.attach(c["id"], runner("c", c))
    ok = wait_until(lambda: c.get("state") == "done", 5)
    ck("三个任务全部完成", ok and all(j["state"] == "done" for j in (a, b, c)),
       [a["state"], b["state"], c["state"]])
    ck("严格按 FIFO 执行", order == ["a", "b", "c"], order)
    ck("发布回调依次切到 b、c", a["id"] in published and b["id"] in published
       and c["id"] in published, published)
    ck("current 空闲时返回最近任务", (mgr.current() or {}).get("id") == c["id"],
       (mgr.current() or {}).get("id"))

    events = []
    while True:
        try:
            events.append(sub_b.get_nowait())
        except Exception:  # noqa: BLE001
            break
    ck("订阅者收到 b 的完成事件", any(e.get("id") == b["id"] and e.get("state") in TERMINAL_STATES
                                and e.get("result", {}).get("tag") == "b" for e in events),
       [e.get("state") for e in events])
    ck("订阅者不串到别的任务", all(e.get("id") == b["id"] for e in events),
       sorted({e.get("id") for e in events}))
    mgr.unsubscribe(sub_b)

    # 排队中的任务被取消：从队列移除，不占住后面的任务
    mgr2 = JobManager()
    x = mgr2.create("x")
    y = mgr2.create("y")
    z = mgr2.create("z")
    mgr2.finish(y["id"])
    ck("排队中取消不影响当前任务", mgr2.active_id() == x["id"], mgr2.active_id())
    ck("取消后排队位次重排", z.get("queue_pos") == 1, z.get("queue_pos"))


def test_app_integration():
    print("\n[B] app 任务集成")
    import app as A

    # 让当前队列处于干净状态：等已有任务结束（本测试进程刚启动通常为空）
    ck("初始无活动任务", A.JOBMGR.active_id() is None, A.JOBMGR.active_id())
    order: list[int] = []
    job1 = A._job_start("scan")

    def work1():
        order.append(1)
        time.sleep(0.12)
        return {"n": 1}

    A._bg(work1)
    job2 = A._job_start("highlight")      # 导出类：应有独立控制器，但排队中不可暂停

    def work2():
        order.append(2)
        return {"n": 2}

    A._bg(work2)
    ck("第二个任务进入排队", job2["state"] == "queued", job2["state"])
    ck("排队中不暴露暂停/取消", job2.get("cancel_supported") is False, job2.get("cancel_supported"))
    ck("排队事件也带 id/位次", job2.get("queue_pos") == 1, job2.get("queue_pos"))

    ok = wait_until(lambda: (A.STATE.get("job") or {}).get("id") == job2["id"]
                    and job2.get("state") == "done", 5)
    ck("两个任务依次完成", ok, (A.STATE.get("job") or {}).get("state"))
    ck("执行顺序 FIFO", order == [1, 2], order)
    ck("第一个任务结果独立", job1.get("result") == {"n": 1}, job1.get("result"))
    ck("第二个任务结果独立", job2.get("result") == {"n": 2}, job2.get("result"))
    ck("导出任务开始执行后可暂停/取消", job2.get("cancel_supported") is True,
       job2.get("cancel_supported"))
    ck("完成后队列空闲", A.JOBMGR.active_id() is None, A.JOBMGR.active_id())
    ck("STATE job 指向最近完成的第二个任务", (A.STATE.get("job") or {}).get("id") == job2["id"])
    ck("job 接口可按 id 查询", (A.job(job1["id"]) or {}).get("result") == {"n": 1},
       A.job(job1["id"]))
    snap = A.job(job2["id"])
    ck("对外快照不含内部字段", all(not str(k).startswith("_") for k in snap), list(snap))


def main() -> int:
    test_manager_unit()
    test_app_integration()
    failed = [c for c in CHECKS if not c["ok"]]
    RESULTS = ROOT / "tests" / "results"
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "job_queue.json").write_text(json.dumps(
        {"total": len(CHECKS), "failed": len(failed), "checks": CHECKS},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
