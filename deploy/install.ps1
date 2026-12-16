#Requires -RunAsAdministrator
# Installs or updates the RLA Lead Poller Windows service. See INSTALL.md.
param(
    [string]$InstallDir = 'C:\RLA\LeadPoller',
    [string]$Python = '',
    [string]$BaseUrl = 'https://sa.roblevine.com/CaseSyncAPI'
)
$ErrorActionPreference = 'Stop'
$Service = 'RLALeadPoller'
$Account = "NT SERVICE\$Service"
$WinSWHash = '05B82D46AD331CC16BDC00DE5C6332C1EF818DF8CEEFCD49C726553209B3A0DA'
$Source = Split-Path -Parent $PSScriptRoot

function Invoke-Native([string]$What, [scriptblock]$Command) {
    & $Command | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)." }
}

# --- Checks, before anything is changed
if ($InstallDir -match '^[Dd]:') { throw 'D: is temporary storage on Azure. Use C: or a data disk.' }
if (-not $Python) {
    $found = Get-ChildItem 'C:\Program Files\Python3*\python.exe' -ErrorAction SilentlyContinue |
        Sort-Object { $_.VersionInfo.ProductVersionRaw } | Select-Object -Last 1
    if ($found) { $Python = $found.FullName }
}
if (-not $Python -or -not (Test-Path $Python)) {
    throw 'Python was not found. Install it for all users, or use -Python "C:\path\python.exe".'
}
if ($Python -like 'C:\Users\*') { throw 'This Python belongs to one user. Install Python for all users.' }
Invoke-Native 'Python 3.9 or newer check' { & $Python -c 'import sys; sys.exit(sys.version_info < (3, 9))' }

$WinSW = Join-Path $PSScriptRoot 'WinSW-x64.exe'
if (-not (Test-Path $WinSW)) { throw "Put WinSW-x64.exe (version 2.12.0) in $PSScriptRoot first." }
if ((Get-FileHash $WinSW -Algorithm SHA256).Hash -ne $WinSWHash) { throw 'WinSW-x64.exe is not the expected file.' }

# The old version keeps running if the new code fails its own tests.
Push-Location $Source
try { Invoke-Native 'Code tests' { & $Python -B -m unittest test_poller } } finally { Pop-Location }

$version = 'unknown'
if (Test-Path "$Source\.git") {
    $version = & git -C $Source rev-parse HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the code version from git.' }
}

# --- Stop the old version, if there is one
$existing = Get-Service $Service -ErrorAction SilentlyContinue
if ($existing -and $existing.Status -ne 'Stopped') {
    Stop-Service $Service
    $existing.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(60))
}

# --- Folder: administrators only, until the service account exists
foreach ($dir in $InstallDir, "$InstallDir\data", "$InstallDir\logs") {
    New-Item -ItemType Directory -Force $dir | Out-Null
}
Invoke-Native 'Folder permissions' {
    icacls $InstallDir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /Q
}

# --- Files
[IO.File]::WriteAllText("$InstallDir\version.txt", 'installing')
if (Test-Path "$InstallDir\config.json") {
    Copy-Item "$InstallDir\config.json" "$InstallDir\config.previous.json" -Force
}
foreach ($file in 'poller.py', 'rules.py', 'number_check.py', 'sa_client.py', 'config.json') {
    Copy-Item (Join-Path $Source $file) $InstallDir -Force
}
Copy-Item $WinSW "$InstallDir\$Service.exe" -Force
$xml = [IO.File]::ReadAllText("$PSScriptRoot\service.xml")
$xml = $xml.Replace('{{PYTHON}}', $Python).Replace('{{DIR}}', $InstallDir)
[IO.File]::WriteAllText("$InstallDir\$Service.xml", $xml)

# --- Access token: typed here, never shown
if (-not (Test-Path "$InstallDir\.env")) {
    $secure = Read-Host 'SmartAdvocate access token (sa_...)' -AsSecureString
    $token = (New-Object Net.NetworkCredential('', $secure)).Password.Trim()
    if ($token -notmatch '^sa_[0-9a-fA-F]{40}$') { throw 'A token is sa_ followed by 40 characters (0-9, a-f).' }
    [IO.File]::WriteAllText("$InstallDir\.env", "SA_BASE_URL=$BaseUrl`r`nSA_PAT=$token`r`n")
}
Invoke-Native 'Connection test' { & $Python -B "$InstallDir\poller.py" --check }

# --- Service, with its own low-rights account (no password to manage)
if (-not $existing) { Invoke-Native 'Service install' { & "$InstallDir\$Service.exe" install } }
Invoke-Native 'Service account' { sc.exe config $Service obj= $Account }
Invoke-Native 'Read permission' { icacls $InstallDir /grant "${Account}:(OI)(CI)RX" /Q }
foreach ($dir in 'data', 'logs') {
    Invoke-Native 'Write permission' { icacls "$InstallDir\$dir" /grant "${Account}:(OI)(CI)M" /Q }
}
Start-Service $Service

Write-Host 'Started. Waiting for the first poll (up to 5 minutes)...'
$ok = $false
foreach ($try in 1..20) {
    Start-Sleep 15
    & $Python -B "$InstallDir\poller.py" --status
    if ($LASTEXITCODE -eq 0) { $ok = $true; break }
}
if (-not $ok) { throw "The first poll did not finish. Look in $InstallDir\logs." }
[IO.File]::WriteAllText("$InstallDir\version.txt", $version)
Write-Host "Installed and polling. Version: $version"
