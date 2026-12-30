[CmdletBinding()]
param(
    [int]$Port = 17890,
    [string]$PythonwPath = ""
)

$ErrorActionPreference = "Stop"
if (-not $PythonwPath) {
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $python) { throw "python.exe was not found. Pass -PythonwPath explicitly." }
    $PythonwPath = Join-Path (Split-Path -Parent $python.Source) "pythonw.exe"
}
if (-not (Test-Path -LiteralPath $PythonwPath -PathType Leaf)) { throw "pythonw.exe does not exist: $PythonwPath" }
if ($Port -lt 1024 -or $Port -gt 65535) { throw "Port must be between 1024 and 65535." }

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    $quotedScript = '"' + $PSCommandPath + '"'
    $quotedPython = '"' + $PythonwPath + '"'
    $argLine = "-NoProfile -ExecutionPolicy Bypass -File $quotedScript -Port $Port -PythonwPath $quotedPython"
    try {
        $child = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $argLine -Wait -PassThru -ErrorAction Stop
    } catch {
        Write-Error "Administrator approval was not granted. Firewall rule was not changed."
        exit 1
    }
    if ($child.ExitCode -ne 0) { Write-Error "Elevated firewall setup failed with exit code $($child.ExitCode)."; exit $child.ExitCode }
    Write-Output "Firewall rule is configured for TCP $Port on Private/local-subnet networks."
    exit 0
}

$ruleName = "CodexQuotaContinue-Mobile-$Port"
$existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
if ($existing) { Remove-NetFirewallRule -DisplayName $ruleName }
New-NetFirewallRule `
    -DisplayName $ruleName `
    -Description "Allow only the password-protected Codex quota workbench on private local-subnet TCP $Port." `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort $Port `
    -Program $PythonwPath `
    -Profile Private `
    -RemoteAddress LocalSubnet `
    -Enabled True | Out-Null
Write-Output "Created inbound rule $ruleName (Private, LocalSubnet, TCP $Port, $PythonwPath)."

