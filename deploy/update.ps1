#Requires -RunAsAdministrator
# Gets the latest code from GitHub and updates the service.
#   .\update.ps1                    newest version of the main branch
#   .\update.ps1 -Version 1a2b3c4   go back to an older commit
param(
    [string]$Version = 'origin/main',
    [string]$InstallDir = 'C:\RLA\LeadPoller',
    [string]$Python = ''
)
$ErrorActionPreference = 'Stop'
$Source = Split-Path -Parent $PSScriptRoot

function Invoke-Git {
    $output = & git -C $Source @args
    if ($LASTEXITCODE -ne 0) { throw "git $($args[0]) failed (exit code $LASTEXITCODE)." }
    $output
}

if (Invoke-Git status --porcelain) {
    throw "Files in $Source were changed on this server. Make changes in GitHub instead."
}
Invoke-Git fetch --quiet origin
Invoke-Git checkout --quiet --detach $Version
$new = Invoke-Git rev-parse HEAD

$versionFile = "$InstallDir\version.txt"
$current = if (Test-Path $versionFile) { [IO.File]::ReadAllText($versionFile).Trim() } else { 'none' }
if ($current -eq $new) {
    Write-Host "Already up to date ($new)."
    return
}
Write-Host "Updating from $current to $new"
& "$PSScriptRoot\install.ps1" -InstallDir $InstallDir -Python $Python
if ($current -match '^[0-9a-f]{40}$') { Write-Host "To go back: .\update.ps1 -Version $current" }
