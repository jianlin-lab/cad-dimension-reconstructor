param(
    [int]$ApiPort = 18765
)

$ErrorActionPreference = "Stop"
$ScriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
if ((Split-Path -Leaf $ScriptDirectory) -eq "scripts") {
    $ProjectRoot = Split-Path -Parent $ScriptDirectory
}
else {
    # 发布包把本脚本放在三个 EXE 旁边，便于接收方直接复验。
    $ProjectRoot = $ScriptDirectory
}
$ExecutableRoot = if (Test-Path -LiteralPath (Join-Path $ProjectRoot "dist")) {
    Join-Path $ProjectRoot "dist"
}
else {
    $ProjectRoot
}
$GuiExe = Join-Path $ExecutableRoot "CAD尺寸标注重构.exe"
$CliExe = Join-Path $ExecutableRoot "cad-reconstruct.exe"
$ApiExe = Join-Path $ExecutableRoot "cad-reconstruct-api.exe"
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$DemoInput = Join-Path $ProjectRoot "examples\demo_input.dxf"
foreach ($Required in @($GuiExe, $CliExe, $ApiExe, $DemoInput)) {
    if (-not (Test-Path -LiteralPath $Required -PathType Leaf)) {
        throw "冒烟测试缺少文件：$Required"
    }
}

# 每次使用独立结果目录，避免删除或覆盖此前的验收证据。
$Stamp = Get-Date -Format "yyyyMMdd-HHmmss-fff"
$SmokeRoot = Join-Path $ProjectRoot "reports\exe-smoke-$Stamp"
$LogRoot = Join-Path $SmokeRoot "logs"
New-Item -ItemType Directory -Path $SmokeRoot -Force | Out-Null

function Stop-OwnedExecutableTree {
    param(
        [System.Diagnostics.Process]$RootProcess,
        [string]$ExecutablePath
    )

    # PyInstaller onefile 会由引导进程再启动同路径子进程。先按父子关系和绝对
    # EXE 路径快照出本脚本拥有的进程树，避免只停引导 PID 后遗留服务进程。
    $Target = [System.IO.Path]::GetFullPath($ExecutablePath)
    $Owned = @([int]$RootProcess.Id)
    $Snapshot = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    $Changed = $true
    while ($Changed) {
        $Changed = $false
        foreach ($Candidate in $Snapshot) {
            if ($Owned -contains [int]$Candidate.ProcessId) {
                continue
            }
            if ($Owned -notcontains [int]$Candidate.ParentProcessId -or -not $Candidate.ExecutablePath) {
                continue
            }
            $CandidatePath = [System.IO.Path]::GetFullPath([string]$Candidate.ExecutablePath)
            if ($CandidatePath.Equals($Target, [System.StringComparison]::OrdinalIgnoreCase)) {
                $Owned += [int]$Candidate.ProcessId
                $Changed = $true
            }
        }
    }
    foreach ($ProcessId in ($Owned | Sort-Object -Descending)) {
        Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
    }
    $RootProcess.WaitForExit()
}

$CliOutput = Join-Path $SmokeRoot "cli_output.dxf"
$CliReport = Join-Path $SmokeRoot "cli_output.report.json"
& $CliExe process $DemoInput -o $CliOutput --report $CliReport --log-dir $LogRoot --overwrite | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "CLI 冒烟处理失败，退出码：$LASTEXITCODE"
}
$CliPayload = Get-Content -LiteralPath $CliReport -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $CliPayload.success -or $CliPayload.reconstructed_count -ne 5) {
    throw "CLI 报告不符合预期：success=$($CliPayload.success)，reconstructed=$($CliPayload.reconstructed_count)"
}
if (Test-Path -LiteralPath $PythonExe -PathType Leaf) {
    # 源码工作区可额外用 ezdxf 做结构回读；免安装发布包不要求 Python。
    & $PythonExe -c 'import ezdxf,sys; doc=ezdxf.readfile(sys.argv[1]); print("CLI_DXF_OK=" + doc.dxfversion)' $CliOutput
    if ($LASTEXITCODE -ne 0) {
        throw "CLI 输出 DXF 无法重新解析"
    }
}

$ApiStdout = Join-Path $SmokeRoot "api.stdout.log"
$ApiStderr = Join-Path $SmokeRoot "api.stderr.log"
$ApiZip = Join-Path $SmokeRoot "api_delivery.zip"
$ApiProcess = Start-Process -FilePath $ApiExe `
    -ArgumentList @("--host", "127.0.0.1", "--port", "$ApiPort") `
    -WindowStyle Hidden -RedirectStandardOutput $ApiStdout `
    -RedirectStandardError $ApiStderr -PassThru
try {
    $Health = $null
    for ($Attempt = 0; $Attempt -lt 40; $Attempt++) {
        try {
            $Health = Invoke-RestMethod -Uri "http://127.0.0.1:$ApiPort/health" -TimeoutSec 2
            if ($Health.status -eq "ok" -and $Health.offline -eq $true) {
                break
            }
        }
        catch {
            # onefile 首次解包可能需要数秒；在有界循环内等待即可。
        }
        Start-Sleep -Milliseconds 500
    }
    if ($null -eq $Health -or $Health.status -ne "ok" -or $Health.offline -ne $true) {
        throw "API 健康检查超时"
    }

    $Docs = (Invoke-WebRequest -Uri "http://127.0.0.1:$ApiPort/docs" -TimeoutSec 5).Content
    if ($Docs -match '(?i)(?:src|href)\s*=\s*["'']https?://') {
        throw "API 文档包含外部脚本或样式链接"
    }

    $HttpStatus = (& curl.exe -sS -o $ApiZip -w "%{http_code}" `
        -F "file=@$DemoInput" "http://127.0.0.1:$ApiPort/v1/process" | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $HttpStatus -ne "200") {
        throw "API 处理失败：curl=$LASTEXITCODE，HTTP=$HttpStatus"
    }

    $ApiExtract = Join-Path $SmokeRoot "api-extracted"
    Expand-Archive -LiteralPath $ApiZip -DestinationPath $ApiExtract
    $ApiReport = Get-ChildItem -LiteralPath $ApiExtract -File -Filter "*.json"
    $ApiCad = Get-ChildItem -LiteralPath $ApiExtract -File -Filter "*.dxf"
    if (@($ApiReport).Count -ne 1 -or @($ApiCad).Count -ne 1) {
        throw "API ZIP 应各包含一个 DXF 和 JSON 报告"
    }
    $ApiPayload = Get-Content -LiteralPath $ApiReport.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $ApiPayload.success -or $ApiPayload.reconstructed_count -ne 5) {
        throw "API 报告不符合预期"
    }
    if (Test-Path -LiteralPath $PythonExe -PathType Leaf) {
        & $PythonExe -c 'import ezdxf,sys; doc=ezdxf.readfile(sys.argv[1]); print("API_DXF_OK=" + doc.dxfversion)' $ApiCad.FullName
        if ($LASTEXITCODE -ne 0) {
            throw "API 输出 DXF 无法重新解析"
        }
    }
}
finally {
    Stop-OwnedExecutableTree -RootProcess $ApiProcess -ExecutablePath $ApiExe
}

# GUI 采用无界面启动方式做进程级冒烟；只终止本脚本创建的精确 PID。
$GuiProcess = Start-Process -FilePath $GuiExe -WindowStyle Hidden -PassThru
try {
    Start-Sleep -Seconds 3
    $GuiProcess.Refresh()
    if ($GuiProcess.HasExited) {
        throw "GUI 启动后提前退出，退出码：$($GuiProcess.ExitCode)"
    }
}
finally {
    Stop-OwnedExecutableTree -RootProcess $GuiProcess -ExecutablePath $GuiExe
}

Write-Output "CLI_SMOKE=PASS reconstructed=$($CliPayload.reconstructed_count)"
Write-Output "API_SMOKE=PASS status=$($Health.status) offline=$($Health.offline)"
Write-Output "GUI_SMOKE=PASS"
Write-Output "SMOKE_ROOT=$SmokeRoot"
