@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
if exist "cad-reconstruct-api.exe" (
  "cad-reconstruct-api.exe" --host 127.0.0.1 --port 8765
  exit /b !errorlevel!
)
if not exist ".venv\Scripts\python.exe" (
  echo 未找到 API 可执行程序或 Python 环境，请先运行 install.ps1
  exit /b 2
)
".venv\Scripts\python.exe" -m cad_reconstruct.api --host 127.0.0.1 --port 8765
