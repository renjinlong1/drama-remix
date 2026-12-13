"""导出任务的暂停 / 继续 / 取消。

职责边界：
  · 只管“一个正在跑的导出任务”的控制状态，不认识方案、不碰文件；
  · 暂停 = 挂起当前 ffmpeg 子进程 + 在下一个检查点阻塞（片段之间、拼接前后）；
  · 取消 = 终止当前子进程 + 让管线在下一个检查点抛 ExportCancelled；
  · 由调用方负责“取消后不留下未完成文件”（render.render 已经在做）。

为什么不用“杀进程再重跑”：重跑会把已经编好的片段全部作废，取消/继续的
语义也就不成立了。这里只在片段边界处暂停，当前片段编完就停住，继续后接着
往下走——成片结果与不暂停时完全一致。

并发：整剧出片是 2 路并发切片段，所以这里按 pid 维护一组子进程，暂停/继续/
终止对所有在跑的子进程一起生效。
"""
from __future__ import annotations

import os
import signal
import threading
import time


class ExportCancelled(Exception):
    """用户点了取消：管线应立刻停止，并清理未完成的产物。"""


class ExportCtl:
    """一个导出任务的控制器。线程安全；重复操作幂等。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paused = False
        self._cancelled = False
        self._procs: dict[int, object] = {}
        self._paused_pids: set[int] = set()
        self._paused_at = 0.0

    # ── 状态 ─────────────────────────────────────────────────────
    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def snapshot(self) -> dict:
        with self._lock:
            return {"paused": self._paused, "cancelled": self._cancelled,
                    "running_procs": len(self._procs)}

    # ── 控制 ─────────────────────────────────────────────────────
    def pause(self) -> bool:
        """暂停。返回是否真的改变了状态（重复点暂停返回 False）。"""
        with self._lock:
            if self._cancelled or self._paused:
                return False
            self._paused = True
            self._paused_at = time.time()
            pids = list(self._procs)
        for pid in pids:
            _suspend(pid)
            with self._lock:
                self._paused_pids.add(pid)
        return True

    def resume(self) -> bool:
        with self._lock:
            if not self._paused:
                return False
            self._paused = False
            pids = list(self._paused_pids)
            self._paused_pids.clear()
        for pid in pids:
            _resume(pid)
        return True

    def cancel(self) -> bool:
        """取消：先解除暂停（挂起的进程也能被终止），再终止所有子进程。"""
        with self._lock:
            if self._cancelled:
                return False
            self._cancelled = True
            self._paused = False
            pids = list(self._procs)
            self._paused_pids.clear()
        for pid in pids:
            _terminate(pid)
        return True

    # ── 管线的检查点 ─────────────────────────────────────────────
    def check(self) -> None:
        """暂停就在这里等；取消就抛。所有 ffmpeg 调用前后都要经过它。"""
        while True:
            with self._lock:
                if self._cancelled:
                    raise ExportCancelled()
                if not self._paused:
                    return
            time.sleep(0.1)

    def sleep_paused(self) -> float:
        """（给超时计时用）当前这次调用已经暂停了多久。"""
        with self._lock:
            if not self._paused or not self._paused_at:
                return 0.0
            return max(0.0, time.time() - self._paused_at)

    # ── 子进程登记（由 ffmpegx._run_ctl 调用）────────────────────
    def attach(self, proc) -> None:
        pid = int(getattr(proc, "pid", 0) or 0)
        if not pid:
            return
        with self._lock:
            self._procs[pid] = proc
            paused = self._paused
            cancelled = self._cancelled
        if cancelled:
            _terminate(pid)
            raise ExportCancelled()
        if paused:
            _suspend(pid)
            with self._lock:
                self._paused_pids.add(pid)

    def detach(self, proc) -> None:
        pid = int(getattr(proc, "pid", 0) or 0)
        with self._lock:
            self._procs.pop(pid, None)
            self._paused_pids.discard(pid)


# ── 平台实现 ─────────────────────────────────────────────────────
def _suspend(pid: int) -> None:
    if os.name == "nt":
        _win_call("NtSuspendProcess", pid)
        return
    try:
        os.kill(pid, signal.SIGSTOP)
    except OSError:
        pass


def _resume(pid: int) -> None:
    if os.name == "nt":
        _win_call("NtResumeProcess", pid)
        return
    try:
        os.kill(pid, signal.SIGCONT)
    except OSError:
        pass


def _terminate(pid: int) -> None:
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_TERMINATE = 0x0001
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateProcess.restype = wintypes.BOOL
            h = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
            if h:
                try:
                    k32.TerminateProcess(h, 1)
                finally:
                    k32.CloseHandle(h)
            return
        except Exception:  # noqa: BLE001
            return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _win_call(name: str, pid: int) -> None:
    """调用 ntdll 的 NtSuspendProcess / NtResumeProcess。

    没有现成的 Python 绑定，用 ctypes 直接调；拿不到句柄就静默跳过——
    宁可暂停晚一拍生效，也不要因为权限问题把导出搞崩。
    """
    try:
        import ctypes
        from ctypes import wintypes
        PROCESS_SUSPEND_RESUME = 0x0800
        ntdll = ctypes.windll.ntdll
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
        if not h:
            return
        try:
            fn = getattr(ntdll, name)
            fn.argtypes = [wintypes.HANDLE]
            fn.restype = ctypes.c_long
            fn(h)
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return
