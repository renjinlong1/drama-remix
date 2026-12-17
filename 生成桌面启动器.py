"""在桌面生成「枫的瞬剪.bat」启动器（双击即开）。

为什么用 bat 而不是 vbs：实测本机双击 .vbs 无反应（文件关联 / 执行策略问题），
但 bat 双击必然执行。bat 用 `start` 拉起 pythonw.exe，自身立即退出，
黑色命令行只闪一下，随后只剩应用窗口。bat 用 GBK 编码且无 BOM——
中文 Windows 的 cmd 按 ANSI(GBK) 读取，UTF-8 BOM 会让首行 @echo off 变乱码。

用法：runtime\\python.exe 生成桌面启动器.py
"""
from __future__ import annotations

import ctypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def desktop() -> Path:
    """读用户桌面真实路径（可能被重定向到 D 盘）。"""
    try:
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)  # CSIDL_DESKTOPDIRECTORY
        p = Path(buf.value)
        if p.exists():
            return p
    except Exception:  # noqa: BLE001
        pass
    return Path.home() / "Desktop"


def main() -> int:
    root = str(ROOT)
    for rel in ("launcher.py", "runtime\\pythonw.exe"):
        if not (ROOT / rel).exists():
            print(f"  [!] 缺少 {rel}，无法生成桌面启动器")
            return 1
    out = desktop() / "枫的瞬剪.bat"
    # GBK 编码、无 BOM：中文路径用 GBK，cmd 按 ANSI 正确读取
    content = (
        "@echo off\r\n"
        f'cd /d "{root}"\r\n'
        f'start "" "{root}\\runtime\\pythonw.exe" "{root}\\launcher.py"\r\n'
    )
    out.write_bytes(content.encode("gbk"))
    print(f"  已在桌面生成：{out}")
    print(f"  指向项目：{root}")
    print("  双击桌面「枫的瞬剪」即可打开。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
