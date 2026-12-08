$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

if (-not (Test-Path -LiteralPath ".venv\Scripts\python.exe")) {
    py -3 -m venv .venv
    if ($LASTEXITCODE -ne 0) {
        throw "创建虚拟环境失败，退出码：$LASTEXITCODE"
    }
}

& ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "升级 pip 失败，退出码：$LASTEXITCODE"
}
& ".venv\Scripts\python.exe" -m pip install -e ".[api]"
if ($LASTEXITCODE -ne 0) {
    throw "安装项目失败，退出码：$LASTEXITCODE"
}
Write-Host "安装完成。可双击 run_gui.bat，或执行 .venv\Scripts\cad-reconstruct.exe --help"
