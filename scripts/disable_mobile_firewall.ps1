[CmdletBinding()]
param(
    [int]$Port = 17890
)

$ErrorActionPreference = "Stop"
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    $quotedScript = '"' + $PSCommandPath + '"'
    $argLine = "-NoProfile -ExecutionPolicy Bypass -File $quotedScript -Port $Port"
    try {
        $child = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $argLine -Wait -PassThru -ErrorAction Stop
    } catch {
        Write-Error "Administrator approval was not granted. Firewall rule was not changed."
        exit 1
    }
    exit $child.ExitCode
}

$ruleName = "CodexQuotaContinue-Mobile-$Port"
$existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
if ($existing) {
    Remove-NetFirewallRule -DisplayName $ruleName
    Write-Output "Removed inbound rule $ruleName."
} else {
    Write-Output "Firewall rule $ruleName was not present."
}

