$ErrorActionPreference = 'Stop'

$TaskName = "XLikesMediaArchiverService"
$FirewallRuleName = "XLikesMediaArchiver-WebUI-8765"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已停止并卸载任务计划 '$TaskName'"
} else {
    Write-Host "任务计划 '$TaskName' 不存在"
}

if (Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue) {
    try {
        Remove-NetFirewallRule -DisplayName $FirewallRuleName
        Write-Host "已移除防火墙规则 '$FirewallRuleName'"
    } catch {
        Write-Warning "任务已卸载，但未能移除防火墙规则。请以管理员身份重新执行此脚本。"
    }
}
