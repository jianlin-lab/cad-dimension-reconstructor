@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" -m cad_reconstruct.gui
) else (
  echo 尚未安装运行环境，请先在 PowerShell 中执行 .\install.ps1
  pause
  exit /b 2
)
