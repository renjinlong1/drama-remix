"""在桌面生成「枫的瞬剪.vbs」启动器（双击即开、无黑框）。

用绝对路径指向本脚本所在的项目目录，因此启动器放桌面也能正确找到
runtime 与 launcher.py。文件写 GBK 编码——中文 Windows 的 cscript 按
ANSI 读取 .vbs，UTF-8 会让中文提示乱码。

用法：runtime\\python.exe 生成桌面启动器.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def desktop() -> Path:
    """优先读用户桌面真实路径（可能重定向到 D 盘）。"""
    try:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_DESKTOPDIRECTORY = 0x10
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)
        p = Path(buf.value)
        if p.exists():
            return p
    except Exception:  # noqa: BLE001
        pass
    return Path.home() / "Desktop"


_LINES = [
    "' 枫的瞬剪 - 桌面启动器（双击即开，无黑框）",
    "' 由「生成桌面启动器.py」生成；项目移动后重新运行一次即可。",
    "Option Explicit",
    "Dim sh, fso, root, pyw, py, cmd, ret, launcher",
    "",
    'root = "{root}"',
    'pyw = root & "\\runtime\\pythonw.exe"',
    'py = root & "\\runtime\\python.exe"',
    'launcher = root & "\\launcher.py"',
    "",
    'Set sh = CreateObject("WScript.Shell")',
    'Set fso = CreateObject("Scripting.FileSystemObject")',
    "",
    "If Not fso.FileExists(pyw) Then",
    '    MsgBox "找不到 runtime\\pythonw.exe。" & vbCrLf & _',
    '           "项目目录可能已移动，请重新运行项目里的「生成桌面启动器.py」。", 48, "枫的瞬剪"',
    "    WScript.Quit 1",
    "End If",
    "If Not fso.FileExists(launcher) Then",
    '    MsgBox "找不到 launcher.py，项目目录可能已移动。", 48, "枫的瞬剪"',
    "    WScript.Quit 1",
    "End If",
    "",
    'cmd = """" & py & """ -c ""import fastapi, uvicorn, webview"""',
    "ret = sh.Run(cmd, 0, True)",
    "If ret <> 0 Then",
    '    If MsgBox("首次使用需要先安装桌面窗口组件（约 1 分钟）。" & vbCrLf & _',
    '              "现在开始安装吗？", 68, "枫的瞬剪") = 6 Then',
    '        sh.Run """" & root & "\\安装依赖.bat""", 1, False',
    "    End If",
    "    WScript.Quit 1",
    "End If",
    "",
    "sh.CurrentDirectory = root",
    'sh.Run """" & pyw & """ """ & launcher & """", 0, False',
    "",
]
VBS_TEMPLATE = "\n".join(_LINES)


def main() -> int:
    root = str(ROOT)
    # 项目里必须有启动器与运行时，否则生成的桌面入口点了也没用
    for rel in ("launcher.py", "runtime\\pythonw.exe", "runtime\\python.exe"):
        if not (ROOT / rel).exists():
            print(f"  [!] 缺少 {rel}，无法生成桌面启动器")
            return 1
    desk = desktop()
    out = desk / "枫的瞬剪.vbs"
    # VBS 字符串里反斜杠不转义，直接用单反斜杠
    content = VBS_TEMPLATE.format(root=root)
    out.write_bytes(content.encode("gbk"))
    print(f"  已在桌面生成：{out}")
    print(f"  指向项目：{root}")
    print("  双击桌面「枫的瞬剪」即可打开，无黑色命令行窗口。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
