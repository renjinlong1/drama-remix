"""枫的瞬剪 · 桌面壳启动器（pywebview）。

在原生窗口里加载现有的本地服务，界面与后端完全复用 app.py / web/，一行都不改。
关闭窗口时优雅停止服务；已在运行的服务只开新窗口、不重复起后端。

为什么不用多进程：uvicorn 与 pywebview 放在同一进程（uvicorn 跑后台线程、
webview.start 占主线程），窗口关闭能直接停服务，不会有孤儿进程残留。

用法：
    runtime\\python.exe launcher.py
环境：DC_PORT 指定端口（默认 8780，与 app.py 一致）。
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# app.py 的 main() 会主动开浏览器；壳里不需要——这里直接 import app 对象起服务，
# 不调用 main()，所以本来就不会开浏览器。仍设 NO_BROWSER 兜底第三方误触发。
os.environ.setdefault("DC_NO_BROWSER", "1")

PORT = int(os.environ.get("DC_PORT", "8780"))
URL = f"http://127.0.0.1:{PORT}"


def _port_open() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def _ours() -> bool:
    """端口上是否已是本工作台（用 /api/state 探活，别抢别的软件）。"""
    try:
        with urllib.request.urlopen(f"{URL}/api/state", timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _wait_ready(timeout: float = 30.0) -> bool:
    """等服务起来再开窗，避免窗口先显示"无法连接"。"""
    end = time.time() + timeout
    while time.time() < end:
        if _ours():
            return True
        time.sleep(0.2)
    return False


def _service_worker(holder: dict) -> None:
    """后台线程里跑 uvicorn。holder 保存 Server 引用供关闭时停止。"""
    try:
        import uvicorn
        from app import app as fastapi_app

        config = uvicorn.Config(
            fastapi_app, host="127.0.0.1", port=PORT,
            log_level=os.environ.get("DC_LOG", "warning"),
            access_log=False,
        )
        server = uvicorn.Server(config)
        holder["server"] = server
        server.run()
    except Exception as e:  # noqa: BLE001
        holder["error"] = str(e)


def main() -> int:
    try:
        import webview
    except ImportError as e:
        print(f"\n  [!] 缺少 pywebview：{e}\n  请先运行「安装依赖.bat」\n")
        return 1

    holder: dict = {}
    started_here = False
    if _port_open():
        if _ours():
            print(f"\n  枫的瞬剪已在运行：{URL}\n  正在打开窗口……\n")
        else:
            print(f"\n  [!] 端口 {PORT} 被别的程序占用，无法启动。\n")
            return 1
    else:
        # 后台线程里起服务（app 模块 import 时不会触发 app.py 的 main）
        threading.Thread(target=_service_worker, args=(holder,),
                         daemon=True, name="uvicorn-worker").start()
        started_here = True
        print("\n  枫的瞬剪启动中……\n")

    if not _wait_ready():
        err = holder.get("error")
        print(f"\n  [!] 服务启动失败：{err or '超时未就绪'}\n")
        return 1

    window = webview.create_window(
        "枫的瞬剪", URL,
        width=1360, height=860, min_size=(1024, 640),
        background_color="#FFFFFF", text_select=True,
    )

    # webview.start 必须在主线程（Windows/COM 要求），它自身是阻塞的；
    # 窗口关闭返回后，若后端是本进程起的就停掉它。
    webview.start()
    if started_here:
        server = holder.get("server")
        if server is not None:
            server.should_exit = True
            # server.run() 在 daemon 线程里会自行退出，给一点时间收尾端口
            for _ in range(25):
                if not _port_open():
                    break
                time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
