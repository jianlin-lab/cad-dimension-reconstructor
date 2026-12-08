param(
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

if (-not (Test-Path -LiteralPath ".build-venv\Scripts\python.exe")) {
    if ($Python) {
        & $Python -m venv .build-venv
    }
    else {
        & py -3.11 -m venv .build-venv
    }
    if ($LASTEXITCODE -ne 0) {
        throw "创建构建虚拟环境失败，退出码：$LASTEXITCODE"
    }
}

& ".build-venv\Scripts\python.exe" -m pip install --disable-pip-version-check -e ".[api,build]"
if ($LASTEXITCODE -ne 0) {
    throw "安装构建依赖失败，退出码：$LASTEXITCODE"
}
& ".build-venv\Scripts\pyinstaller.exe" --noconfirm --clean --onefile --windowed `
    --name "CAD尺寸标注重构" --collect-all ezdxf `
    "packaging\gui_entry.py"
if ($LASTEXITCODE -ne 0) {
    throw "构建桌面版失败，退出码：$LASTEXITCODE"
}
& ".build-venv\Scripts\pyinstaller.exe" --noconfirm --clean --onefile --console `
    --name "cad-reconstruct" --collect-all ezdxf `
    "packaging\cli_entry.py"
if ($LASTEXITCODE -ne 0) {
    throw "构建命令行版失败，退出码：$LASTEXITCODE"
}
& ".build-venv\Scripts\pyinstaller.exe" --noconfirm --clean --onefile --console `
    --name "cad-reconstruct-api" --collect-all ezdxf --collect-all fastapi `
    --collect-all starlette --collect-all uvicorn `
    "packaging\api_entry.py"
if ($LASTEXITCODE -ne 0) {
    throw "构建本机 API 版失败，退出码：$LASTEXITCODE"
}

$Artifacts = @(
    "dist\CAD尺寸标注重构.exe",
    "dist\cad-reconstruct.exe",
    "dist\cad-reconstruct-api.exe"
)
foreach ($Artifact in $Artifacts) {
    if (-not (Test-Path -LiteralPath $Artifact) -or (Get-Item -LiteralPath $Artifact).Length -le 0) {
        throw "构建产物缺失或为空：$Artifact"
    }
}

Write-Host "构建完成：$ProjectRoot\dist"
