#Requires -RunAsAdministrator
# Removes the service. Files stay, unless -DeleteFiles is used (this also deletes the lead list and token).
param([string]$InstallDir = 'C:\RLA\LeadPoller', [switch]$DeleteFiles)
$ErrorActionPreference = 'Stop'
$Service = 'RLALeadPoller'

$existing = Get-Service $Service -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.Status -ne 'Stopped') {
        Stop-Service $Service
        $existing.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(60))
    }
    & "$InstallDir\$Service.exe" uninstall
    if ($LASTEXITCODE -ne 0) { throw "Uninstall failed (exit code $LASTEXITCODE)." }
}
if ($DeleteFiles) {
    # Only delete a folder that is really ours.
    if (-not (Test-Path "$InstallDir\$Service.xml")) { throw "$InstallDir is not a lead poller folder." }
    Remove-Item $InstallDir -Recurse -Force -Confirm:$false
}
Write-Host 'Done.'
