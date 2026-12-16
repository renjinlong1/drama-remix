' 枫的瞬剪 · 无黑框启动器（双击即开）
' 用 pythonw.exe 后台启动桌面壳，任务栏只出现应用窗口，不弹黑色命令行。
' 退出：关闭应用窗口即退出（launcher.py 会停掉本地服务）。

Option Explicit
Dim sh, fso, root, pyw, py, cmd, ret, launcher

Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)

pyw = root & "\runtime\pythonw.exe"
py  = root & "\runtime\python.exe"
launcher = root & "\launcher.py"

If Not fso.FileExists(pyw) Then
    MsgBox "找不到 runtime\pythonw.exe。" & vbCrLf & _
           "请改用「启动应用.bat」，或重新解压完整便携包。", 48, "枫的瞬剪"
    WScript.Quit 1
End If
If Not fso.FileExists(launcher) Then
    MsgBox "找不到 launcher.py，请在 drama-remix 目录内运行本脚本。", 48, "枫的瞬剪"
    WScript.Quit 1
End If

' 依赖预检：用带控制台的 python.exe 隐藏运行，失败则弹窗并引导安装。
' 0 = 隐藏窗口，True = 等待返回码。
cmd = """" & py & """ -c ""import fastapi, uvicorn, webview"""
ret = sh.Run(cmd, 0, True)
If ret <> 0 Then
    If MsgBox("首次使用需要先安装桌面窗口组件（约 1 分钟）。" & vbCrLf & _
              "现在开始安装吗？", 68, "枫的瞬剪") = 6 Then
        sh.Run """" & root & "\安装依赖.bat""", 1, False
    End If
    WScript.Quit 1
End If

' 无窗口启动桌面壳：pythonw 不产生控制台，窗口样式 0 再隐藏一次。
sh.CurrentDirectory = root
sh.Run """" & pyw & """ """ & launcher & """", 0, False
