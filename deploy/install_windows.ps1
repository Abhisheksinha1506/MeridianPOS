# Install or upgrade MeridianPOS on Windows (PowerShell 5.1+ / 7+, Administrator).
# Running it again is safe: it adds a new release, updates scheduled tasks, and keeps config, keys, and data.
#
# Usage: .\deploy\install_windows.ps1 [-NoStart] [-WheelDir <folder>]
# The timezone data comes from PyPI. Without internet, pass a folder that holds the .whl file
# named in requirements-windows.txt with -WheelDir.
[CmdletBinding()]
param(
    [switch]$NoStart,
    [string]$WheelDir
)

$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script from an elevated Administrator PowerShell prompt."
}

# The scheduled tasks run Python as SYSTEM, so ordinary users must not be able to change it. Only an all-users
# installation is listed under HKLM, and only administrators can write there or to Program Files.
$ProgramFilesPrefix = $env:ProgramFiles.TrimEnd("\") + "\"
$PythonExe = $null
$NewestMinor = 10
foreach ($Key in Get-ChildItem "HKLM:\SOFTWARE\Python\PythonCore" -ErrorAction SilentlyContinue) {
    if ($Key.PSChildName -notmatch '^3\.(\d+)(-arm64)?$') { continue }
    $Minor = [int]$Matches[1]
    $InstallKey = Get-Item -LiteralPath (Join-Path $Key.PSPath "InstallPath") -ErrorAction SilentlyContinue
    if (-not $InstallKey -or -not $InstallKey.GetValue("ExecutablePath")) { continue }
    $Candidate = [System.IO.Path]::GetFullPath($InstallKey.GetValue("ExecutablePath"))
    if ($Minor -gt $NewestMinor -and (Test-Path -LiteralPath $Candidate) -and
        $Candidate.StartsWith($ProgramFilesPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        $PythonExe = $Candidate
        $NewestMinor = $Minor
    }
}
if (-not $PythonExe) {
    throw "No 64-bit Python 3.11 or newer is installed for all users under $env:ProgramFiles. Install it from python.org with 'Install Python for all users'."
}
Write-Host "Using $PythonExe"

& $PythonExe -I -c "import sys; sys.exit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) {
    throw "$PythonExe does not work or is older than Python 3.11."
}

$Source = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not (Test-Path (Join-Path $Source "meridian_pos\__main__.py"))) {
    throw "Program files are missing in $Source"
}

$AppDir = Join-Path $env:ProgramFiles "MeridianPOS"
$ReleasesDir = Join-Path $AppDir "releases"
$CurrentDir = Join-Path $AppDir "app"
$BinDir = Join-Path $AppDir "bin"
$BaseDataDir = Join-Path $env:ProgramData "MeridianPOS"
$ConfigDir = Join-Path $BaseDataDir "config"
$DataDir = Join-Path $BaseDataDir "data"

New-Item -ItemType Directory -Force -Path $AppDir, $ReleasesDir, $BinDir | Out-Null

# Only SYSTEM and Administrators may use the config, keys, and sales data. SIDs work in every Windows language.
$SystemSid = New-Object Security.Principal.SecurityIdentifier "S-1-5-18"
$AdminsSid = New-Object Security.Principal.SecurityIdentifier "S-1-5-32-544"

function Get-OwnerSid([string]$Path) {
    (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value
}

function Protect-Folder([string]$Path) {
    # A new access list replaces every earlier entry, and the owner can no longer be an ordinary user.
    $Acl = New-Object Security.AccessControl.DirectorySecurity
    $Acl.SetOwner($AdminsSid)
    $Acl.SetAccessRuleProtection($true, $false)
    foreach ($Sid in $SystemSid, $AdminsSid) {
        $Acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $Sid, "FullControl", "ContainerInherit, ObjectInherit", "None", "Allow")))
    }
    Set-Acl -LiteralPath $Path -AclObject $Acl
}

function Test-Protected([string]$Path) {
    (Test-Path -LiteralPath $Path) -and (Get-Acl -LiteralPath $Path).AreAccessRulesProtected -and
        ((Get-OwnerSid $Path) -eq $AdminsSid.Value)
}

# Any user can create folders and files in ProgramData, so a key or config found there may be planted.
# The config and data folders are protected last: they show that an earlier run finished this check.
$TrustedOwners = $SystemSid.Value, $AdminsSid.Value, [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Checked = (Test-Protected $ConfigDir) -and (Test-Protected $DataDir)
if ((Test-Path -LiteralPath $BaseDataDir) -and ((Get-OwnerSid $BaseDataDir) -notin $TrustedOwners)) {
    throw "$BaseDataDir belongs to an untrusted user. Check its content and remove it, then run this script again."
}
New-Item -ItemType Directory -Force -Path $BaseDataDir | Out-Null
Protect-Folder $BaseDataDir
if (-not $Checked) {
    foreach ($Item in Get-ChildItem -LiteralPath $BaseDataDir -Recurse -Force) {
        if ((Get-OwnerSid $Item.FullName) -notin $TrustedOwners) {
            throw "$($Item.FullName) belongs to an untrusted user. Check and remove it, then run this script again."
        }
    }
}
New-Item -ItemType Directory -Force -Path $ConfigDir, $DataDir | Out-Null
Protect-Folder $ConfigDir
Protect-Folder $DataDir

$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$Release = Join-Path $ReleasesDir "$Stamp-$PID"
New-Item -ItemType Directory -Force -Path $Release | Out-Null
Copy-Item -Recurse -Force (Join-Path $Source "meridian_pos") (Join-Path $Release "meridian_pos")

# Add the timezone data and check it. After a failure the installed version stays in place.
$PipArgs = @(
    "-I", "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", "--only-binary=:all:", "--require-hashes",
    "--target", $Release, "-r", (Join-Path $Source "deploy\requirements-windows.txt")
)
if ($WheelDir) { $PipArgs += @("--no-index", "--find-links", (Resolve-Path $WheelDir).Path) }
& $PythonExe @PipArgs
if ($LASTEXITCODE -ne 0) { throw "Could not install the timezone data. Without internet, use -WheelDir." }
& $PythonExe -I -c "import sys; sys.path.insert(0, sys.argv[1]); import zoneinfo; zoneinfo.ZoneInfo('Asia/Kolkata')" $Release
if ($LASTEXITCODE -ne 0) { throw "The timezone data in $Release does not work." }

$TempApp = Join-Path $AppDir "app.next"
if (Test-Path $TempApp) { Remove-Item -Recurse -Force $TempApp }
Copy-Item -Recurse -Force $Release $TempApp
if (Test-Path $CurrentDir) { Remove-Item -Recurse -Force $CurrentDir }
Rename-Item -Path $TempApp -NewName "app"

$StoreIni = Join-Path $ConfigDir "store.ini"
if (-not (Test-Path $StoreIni)) {
    $DefaultIni = Get-Content -Raw -Encoding UTF8 (Join-Path $Source "config\store_default.ini")
    $DataPrefix = ($DataDir.TrimEnd("\") + "\").Replace("\", "/")
    $ManifestPath = (Join-Path $ConfigDir "manifest.key").Replace("\", "/")
    $DefaultIni = $DefaultIni.Replace("= data/manifest.key", "= $ManifestPath").Replace("= data/", "= $DataPrefix")
    # Set-Content -Encoding UTF8 would add a byte-order mark in PowerShell 5.1.
    [System.IO.File]::WriteAllText($StoreIni, $DefaultIni, (New-Object System.Text.UTF8Encoding($false)))
}

$ManifestKey = Join-Path $ConfigDir "manifest.key"
if (-not (Test-Path $ManifestKey)) {
    $Hex = & $PythonExe -I -c "import secrets; print(secrets.token_hex(32))"
    Set-Content -Path $ManifestKey -Value $Hex.Trim() -Encoding ASCII
}

$WayStationEnv = Join-Path $ConfigDir "waystation.env"
if (-not (Test-Path $WayStationEnv)) {
    @"
# Only this machine can connect. For other machines, use TLS, for example:
# WAYSTATION_ARGS=--host 0.0.0.0 --port 8443 --tls-cert C:\ProgramData\MeridianPOS\config\server.crt --tls-key C:\ProgramData\MeridianPOS\config\server.key
WAYSTATION_ARGS=--host 127.0.0.1 --port 8080
"@ | Set-Content -Path $WayStationEnv -Encoding UTF8
}

$Wrapper = Join-Path $BinDir "meridian-pos.bat"
$DbPath = Join-Path $DataDir "meridian_pos.db"
@"
@echo off
setlocal
set PYTHONSAFEPATH=1
set PYTHONPATH=$CurrentDir
set PYTHONDONTWRITEBYTECODE=1
"$PythonExe" -m meridian_pos --config "$StoreIni" --db "$DbPath" %*
"@ | Set-Content -Path $Wrapper -Encoding ASCII

$MachinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
if ($MachinePath -notlike "*$BinDir*") {
    [Environment]::SetEnvironmentVariable("Path", "$MachinePath;$BinDir", "Machine")
}

$ActionPrincipal = New-ScheduledTaskPrincipal -UserId "NT AUTHORITY\SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$StartupTrigger = New-ScheduledTaskTrigger -AtStartup
$DailyTrigger = New-ScheduledTaskTrigger -Daily -At "03:00"

$WayStationAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Wrapper`" waystation --host 127.0.0.1 --port 8080"
Register-ScheduledTask -TaskName "MeridianWayStation" -Action $WayStationAction -Trigger $StartupTrigger -Principal $ActionPrincipal -Force | Out-Null

$BackupAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Wrapper`" backup"
Register-ScheduledTask -TaskName "MeridianBackup" -Action $BackupAction -Trigger $DailyTrigger -Principal $ActionPrincipal -Force | Out-Null

$ResumeAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Wrapper`" provision-resume --apply-os"
Register-ScheduledTask -TaskName "MeridianProvisionResume" -Action $ResumeAction -Trigger $StartupTrigger -Principal $ActionPrincipal -Force | Out-Null

if (-not $NoStart) {
    Start-ScheduledTask -TaskName "MeridianWayStation"
}

Write-Host "MeridianPOS is installed."
Write-Host "Edit $StoreIni, then create the first admin:"
Write-Host "  meridian-pos user-add --username <name> --role admin"
