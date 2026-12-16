@echo off
chcp 65001 >nul
title 枫的瞬剪 · 生成桌面启动器
cd /d "%~dp0"
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" set "PY=python"
echo   正在桌面生成「枫的瞬剪」启动器……
"%PY%" "%~dp0生成桌面启动器.py"
echo.
pause
