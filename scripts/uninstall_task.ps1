[CmdletBinding()]
param(
    [string]$TaskName = "CodexQuotaContinue"
)

$ErrorActionPreference = "Stop"
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Output "Scheduled task $TaskName was not found; nothing to remove."
    return
}
if ($task.State -eq "Running") {
    Stop-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 2
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Output "Removed scheduled task $TaskName; future automatic sends are stopped."
Write-Output "Codex threads, already queued messages, and reset history are kept in $(Split-Path -Parent $PSScriptRoot)\data"
