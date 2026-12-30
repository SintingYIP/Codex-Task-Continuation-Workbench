[CmdletBinding()]
param(
    [string]$TaskName = "CodexQuotaContinue",
    [int]$Port = 17890,
    [string]$PythonwPath = "",
    [string]$DataDir = ""
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $project "cqc.py"
if (-not $DataDir) {
    $versionRoot = Split-Path -Parent $project
    $DataDir = Join-Path $versionRoot "Runtime\data"
}
$dataDir = $DataDir

if (-not $PythonwPath) {
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $python) { throw "python.exe was not found. Pass -PythonwPath explicitly." }
    $candidate = Join-Path (Split-Path -Parent $python.Source) "pythonw.exe"
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        throw "pythonw.exe was not found. Pass -PythonwPath explicitly."
    }
    $PythonwPath = $candidate
}
if (-not (Test-Path -LiteralPath $PythonwPath -PathType Leaf)) { throw "pythonw.exe does not exist: $PythonwPath" }
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { throw "Launcher does not exist: $launcher" }

$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = "`"$launcher`" --data-dir `"$dataDir`" watch --port $Port"
$action = New-ScheduledTaskAction -Execute $PythonwPath -Argument $arguments -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$description = "Codex quota reset watcher; sends one literal Continue to configured local threads after exhausted quota recovers."

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing -and $existing.State -eq "Running") {
    Stop-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 2
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description $description `
    -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3

$task = Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo
Write-Output "Registered and started logon task: $TaskName"
Write-Output "Last run result: $($task.LastTaskResult); next run: $($task.NextRunTime)"
$urlFile = Join-Path $dataDir "dashboard.json"
if (Test-Path -LiteralPath $urlFile) {
    Write-Output ("Workbench: " + (Get-Content -LiteralPath $urlFile -Raw -Encoding UTF8 | ConvertFrom-Json).url)
}
