$ErrorActionPreference = 'Stop'

$ServiceTask = "XLikesMediaArchiverService"
$TrayTask = "XLikesMediaArchiverTray"
$FirewallRuleName = "XLikesMediaArchiver-WebUI-8765"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExePath = Join-Path $AppDir "XLikesMediaArchiver.exe"

if (Test-Path $ExePath) {
    $ExecutePath = $ExePath
    $ServiceArgs = "--service"
} else {
    $MainPy = Join-Path $AppDir "main.py"
    if (-not (Test-Path $MainPy)) {
        throw "未找到 XLikesMediaArchiver.exe 或 main.py：$AppDir"
    }
    $PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
    if (-not $PythonW) {
        $PythonW = (Get-Command py.exe).Source
    }
    $ExecutePath = $PythonW
    $ServiceArgs = "`"$MainPy`" --service"
}

$UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$ServiceAction = New-ScheduledTaskAction -Execute $ExecutePath -Argument $ServiceArgs -WorkingDirectory $AppDir
$TrayAction = New-ScheduledTaskAction -Execute $ExecutePath -Argument "--tray" -WorkingDirectory $AppDir
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

# Service: S4U + boot trigger so no desktop logon is required.
$LogonMode = "boot"
try {
    $Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType S4U -RunLevel Limited
    Register-ScheduledTask -TaskName $ServiceTask -Action $ServiceAction `
        -Trigger (New-ScheduledTaskTrigger -AtStartup) `
        -Principal $Principal -Settings $Settings -Force -ErrorAction Stop | Out-Null
} catch {
    $Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $ServiceTask -Action $ServiceAction `
        -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $UserId) `
        -Principal $Principal -Settings $Settings -Force -ErrorAction Stop | Out-Null
    $LogonMode = "logon-interactive"
}

# Tray: notification-area icons only exist inside an interactive session.
try {
    $TrayPrincipal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $TrayTask -Action $TrayAction `
        -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $UserId) `
        -Principal $TrayPrincipal -Settings $Settings -Force -ErrorAction Stop | Out-Null
    $TrayMode = "registered"
} catch {
    $TrayMode = "failed"
}

# 清理旧版本写入的 Startup .vbs 自启项，避免双启动冲突
$LegacyVbs = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\XLikesMediaArchiver.vbs"
if (Test-Path $LegacyVbs) {
    Remove-Item $LegacyVbs -Force
}

Start-ScheduledTask -TaskName $ServiceTask
if ($TrayMode -eq "registered") { Start-ScheduledTask -TaskName $TrayTask -ErrorAction SilentlyContinue }
Write-Host "已注册任务计划 '$ServiceTask'（$LogonMode）与 '$TrayTask'（$TrayMode）；浏览器访问 http://127.0.0.1:8765"

try {
    if (-not (Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule `
            -DisplayName $FirewallRuleName `
            -Direction Inbound `
            -Action Allow `
            -Protocol TCP `
            -LocalPort 8765 `
            -Profile Private,Domain `
            -Description "允许局域网访问 X 点赞媒体归档器 Web 控制台（TCP 8765）" | Out-Null
    }
    Write-Host "已放行专有/域网络的 TCP 8765 入站访问。"
} catch {
    Write-Warning "任务已启动，但未能创建局域网防火墙规则。以管理员身份重新运行此脚本可自动重试。"
}
