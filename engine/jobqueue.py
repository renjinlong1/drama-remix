"""后台任务队列与进度广播。

同一时间只执行一个任务（多个任务会争用 CPU 和当前项目状态），
后提交的任务按 FIFO 排队而不是直接 409；每个任务有独立 id，
状态保存在内存注册表里，供 /api/job?job_id= 与 /api/job/stream(SSE) 查询。
"""
from __future__ import annotations

import itertools
import json
import os
import queue
import threading
import time
import uuid
from collections import OrderedDict, deque
from pathlib import Path

TERMINAL_STATES = ("done", "error", "cancelled")


def public_job(job: dict | None) -> dict | None:
    """对外快照：去掉下划线开头的内部字段。"""
    if not job:
        return job
    return {k: v for k, v in job.items() if not str(k).startswith("_")}


class JobManager:
    def __init__(self, max_history: int = 30, state_path: Path | str | None = None):
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, dict] = OrderedDict()
        self._runners: dict[str, object] = {}
        self._threads: set[str] = set()
        self._pending: deque[str] = deque()
        self._active: str | None = None
        self._seq = itertools.count(1)
        self._max_history = max(1, int(max_history))
        self._subs: list[tuple[queue.Queue, str | None]] = []
        self._publisher = None
        self._state_path = Path(state_path) if state_path else None
        if self._state_path is not None:
            self._load()

    # ── 落盘与恢复 ────────────────────────────────────────────────
    def _save(self) -> None:
        """把任务表原子写盘；进度刷新很频繁，只在创建 / 切换 / 结束 / 显式 persist 时写。"""
        if self._state_path is None:
            return
        try:
            rows = [dict(j) for j in self._jobs.values()]
            payload = {"v": 1, "saved_at": time.time(), "jobs": rows}
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_name(
                f".{self._state_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except Exception:  # noqa: BLE001 落盘失败不能让任务队列崩掉
            try:
                import logging
                logging.getLogger("drama.jobs").warning("任务状态落盘失败", exc_info=True)
            except Exception:  # noqa: BLE001
                pass

    def _load(self) -> None:
        """启动时恢复历史；上次未结束的任务标记为中断，不自动执行。"""
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            rows = data.get("jobs") if isinstance(data, dict) else []
            if not isinstance(rows, list):
                return
        except Exception:  # noqa: BLE001 损坏的存档不能阻止服务启动
            return
        changed = False
        with self._lock:
            for j in rows[-self._max_history:]:
                if not isinstance(j, dict) or not j.get("id"):
                    continue
                if j.get("state") in ("running", "queued"):
                    j["state"] = "error"
                    j["phase"] = "error"
                    j["progress"] = 100
                    j["interrupted"] = True
                    j["paused"] = False
                    j["cancel_requested"] = False
                    j["msg"] = "服务重启，上次任务被中断" + ("（可在任务面板重新执行）" if j.get("_replay") else "")
                    changed = True
                self._jobs[str(j["id"])] = j
        if changed:
            self._save()

    def persist(self) -> None:
        with self._lock:
            self._save()

    # ── 当前任务切换通知 ──────────────────────────────────────────
    def set_publisher(self, fn) -> None:
        self._publisher = fn

    def _publish(self, job: dict | None) -> None:
        fn = self._publisher
        if fn is not None:
            try:
                fn(job)
            except Exception:  # noqa: BLE001 发布失败不能影响队列
                pass

    # ── 订阅（SSE）────────────────────────────────────────────────
    def subscribe(self, job_id: str | None = None) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self._lock:
            self._subs.append((q, job_id or None))
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs = [(x, want) for x, want in self._subs if x is not q]

    def _notify(self, job: dict) -> None:
        snap = public_job(job)
        if snap is None:
            return
        with self._lock:
            subs = list(self._subs)
        for q, want in subs:
            if want is not None and want != snap.get("id"):
                continue
            try:
                q.put_nowait(snap)
            except queue.Full:
                try:
                    q.get_nowait()          # 丢掉旧帧，保证最新进度能送达
                    q.put_nowait(snap)
                except queue.Empty:
                    pass

    def notify_current(self, job: dict | None = None) -> None:
        if job is None:
            job = self.current()
        if job:
            self._notify(job)

    # ── 查询 ──────────────────────────────────────────────────────
    def get(self, job_id: str | None) -> dict | None:
        if not job_id:
            return None
        with self._lock:
            return self._jobs.get(job_id)

    def exists(self, job_id: str | None) -> bool:
        return self.get(job_id) is not None

    def active_id(self) -> str | None:
        with self._lock:
            return self._active

    def current(self) -> dict | None:
        """正在跑的任务；空闲时返回最近一次任务。"""
        with self._lock:
            if self._active and self._active in self._jobs:
                return self._jobs[self._active]
            if self._jobs:
                return next(reversed(self._jobs.values()))
            return None

    def queued_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def all_jobs(self) -> list[dict]:
        """按创建顺序返回全部历史任务（内部原始字典副本）。"""
        with self._lock:
            return [dict(j) for j in self._jobs.values()]

    def interrupted_jobs(self) -> list[dict]:
        """上次服务退出时没跑完、且还没被重新执行过的任务。"""
        with self._lock:
            return [dict(j) for j in self._jobs.values()
                    if j.get("interrupted") and not j.get("recovered")]

    def mark_recovered(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job["recovered"] = True
                job["interrupted"] = False
                self._save()

    # ── 创建 / 挂载 / 结束 ────────────────────────────────────────
    def _prune(self) -> None:
        while len(self._jobs) > self._max_history:
            old = next(iter(self._jobs))
            if old == self._active or old in self._pending:
                break
            self._jobs.pop(old, None)
            self._runners.pop(old, None)

    def create(self, kind: str, cancel_supported: bool = False) -> dict:
        with self._lock:
            jid = f"{int(time.time() * 1000):x}-{next(self._seq)}"
            now = time.time()
            busy = self._active is not None
            job = {
                "id": jid, "kind": kind,
                "state": "queued" if busy else "running",
                "progress": 0, "phase": "queued",
                "msg": "", "result": None, "t0": now,
                "paused": False, "cancel_requested": False,
                "cancel_supported": bool(cancel_supported),
            }
            if busy:
                pos = len(self._pending) + 1
                job["queue_pos"] = pos
                job["msg"] = f"排队中（第 {pos} 位）"
                self._jobs[jid] = job
                self._pending.append(jid)
                self._notify(job)
            else:
                self._active = jid
                job["msg"] = "准备中"
                job["started"] = now
                self._jobs[jid] = job
                self._publish(job)
                self._notify(job)
            self._prune()
            self._save()
            return job

    def attach(self, job_id: str, runner) -> bool:
        """给任务挂上执行函数；若它是当前任务就立刻开线程。"""
        start = False
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.get("state") in TERMINAL_STATES:
                return False
            self._runners[job_id] = runner
            if self._active == job_id and job_id not in self._threads:
                self._threads.add(job_id)
                start = True
        if start:
            threading.Thread(target=self._execute, args=(job_id, runner),
                             daemon=True, name=f"job-{job_id}").start()
        return True

    def _execute(self, job_id: str, runner) -> None:
        try:
            runner()
        except Exception:  # noqa: BLE001 runner 自身应捕获，这里只兜线程不静默死掉
            import logging
            logging.getLogger("drama.job").exception("任务线程异常：%s", job_id)
            job = self.get(job_id)
            if job and job.get("state") not in TERMINAL_STATES:
                job.update(state="error", phase="error", progress=100,
                           msg="后台任务异常", paused=False, cancel_requested=False)
                self.notify_current(job)
                self.finish(job_id)
        finally:
            with self._lock:
                self._threads.discard(job_id)

    def finish(self, job_id: str | None) -> None:
        """当前任务收尾后，把队首的下一个任务提升为当前任务。"""
        if not job_id:
            return
        with self._lock:
            if job_id in self._pending:
                try:
                    self._pending.remove(job_id)
                except ValueError:
                    pass
                self._resync_queue_positions()
                self._save()
                return
            if self._active != job_id:
                return
            self._active = None
            nxt = None
            while self._pending:
                nid = self._pending.popleft()
                nj = self._jobs.get(nid)
                if not nj or nj.get("state") != "queued":
                    continue
                self._active = nid
                nj.update(state="running", msg="准备中", phase="queued",
                          started=time.time())
                nj.pop("queue_pos", None)
                nxt = nj
                break
            self._resync_queue_positions()
            self._save()
            if nxt is None:
                return
            nid = nxt["id"]
            runner = self._runners.pop(nid, None)
            started = False
            if runner is not None and nid not in self._threads:
                self._threads.add(nid)
                started = True
            self._publish(nxt)
            self._notify(nxt)
        if started:
            threading.Thread(target=self._execute, args=(nid, runner),
                             daemon=True, name=f"job-{nid}").start()

    def _resync_queue_positions(self) -> None:
        for i, nid in enumerate(list(self._pending), 1):
            nj = self._jobs.get(nid)
            if nj and nj.get("state") == "queued":
                nj["queue_pos"] = i
                nj["msg"] = f"排队中（第 {i} 位）"
