@echo off
title 枫的瞬剪
cd /d "%~dp0"
set PYTHONIOENCODING=gbk
set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo.
  echo   [!] 没有找到 Python
  echo.
  pause
  exit /b 1
)
"%PY%" -c "import fastapi, uvicorn, webview" 2>nul
if errorlevel 1 (
  echo   首次使用：正在安装桌面窗口依赖，约 1 分钟……
  call "%~dp0安装依赖.bat"
)
echo.
echo   枫的瞬剪启动中……将打开独立窗口
echo   关闭窗口即退出程序
echo.
"%PY%" launcher.py
if errorlevel 1 pause
goto :eof
