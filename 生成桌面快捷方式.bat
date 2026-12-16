@echo off
chcp 65001 >nul
title 枫的瞬剪 · 生成桌面快捷方式
cd /d "%~dp0"
set "VBS=%~dp0枫的瞬剪.vbs"
if not exist "%VBS%" (
  echo   [!] 找不到「枫的瞬剪.vbs」，请在 drama-remix 目录内运行本脚本
  pause
  exit /b 1
)
for /f "delims=" %%D in ('powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"') do set "DESK=%%D"
if not defined DESK (
  echo   [!] 无法定位桌面目录
  pause
  exit /b 1
)
set "LNK=%DESK%\枫的瞬剪.lnk"
powershell -NoProfile -Command ^
  "$s=New-Object -ComObject WScript.Shell;" ^
  "$k=$s.CreateShortcut('%LNK%');" ^
  "$k.TargetPath='%VBS%';" ^
  "$k.WorkingDirectory='%~dp0';" ^
  "$k.IconLocation='%SystemRoot%\System32\shell32.dll,14';" ^
  "$k.Description='枫的瞬剪 - 短剧顺剪工作台';" ^
  "$k.Save();"
if exist "%LNK%" (
  echo.
  echo   已在桌面创建快捷方式：枫的瞬剪
  echo   以后双击桌面图标即可打开，无黑色命令行窗口。
  echo.
) else (
  echo.
  echo   [!] 创建失败，可能是桌面权限或安全软件拦截。
  echo   可手动为「枫的瞬剪.vbs」创建快捷方式放到桌面。
  echo.
)
pause
