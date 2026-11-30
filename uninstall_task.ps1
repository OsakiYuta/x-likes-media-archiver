$ErrorActionPreference = 'Stop'

$ServiceTask = "XLikesMediaArchiverService"
$TrayTask = "XLikesMediaArchiverTray"
$FirewallRuleName = "XLikesMediaArchiver-WebUI-8765"

foreach ($Name in @($ServiceTask, $TrayTask)) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "已停止并卸载任务计划 '$Name'"
    } else {
        Write-Host "任务计划 '$Name' 不存在"
    }
}

if (Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue) {
    Remove-NetFirewallRule -DisplayName $FirewallRuleName
    Write-Host "已移除防火墙规则 '$FirewallRuleName'"
}
