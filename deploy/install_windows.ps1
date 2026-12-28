# Install or upgrade MeridianPOS on Windows (PowerShell 5.1+ / 7+, Administrator).
# Running it again is safe: it adds a new release, updates scheduled tasks, and keeps config, keys, and data.
#
# The web server and the daily backup run as the local standard user "meridian", which this script creates.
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
# State of OS provisioning, which runs as SYSTEM. The service account must not reach it.
$ProvisioningDir = Join-Path $BaseDataDir "provisioning"

# SIDs work in every Windows language.
$SystemSid = New-Object Security.Principal.SecurityIdentifier "S-1-5-18"
$AdminsSid = New-Object Security.Principal.SecurityIdentifier "S-1-5-32-544"

# The account of the web server and the backup. The description shows that this script made it.
$Account = "meridian"
$AccountLogon = "$env:COMPUTERNAME\$Account"
$AccountDescription = "Runs the MeridianPOS web server"

function Assert-AccountUsable {
    if ((Get-CimInstance Win32_ComputerSystem).DomainRole -ge 4) {
        throw "MeridianPOS needs a local user account, and a domain controller has none. Use another machine."
    }
    $User = Get-LocalUser -Name $Account -ErrorAction SilentlyContinue
    if (-not $User) { return }
    if ($User.Description -ne $AccountDescription) {
        throw "The local user '$Account' was not made by this script. Rename or remove that account, then run this script again."
    }
    $AdminsName = $AdminsSid.Translate([Security.Principal.NTAccount]).Value.Split("\")[-1]
    $Groups = ([ADSI]"WinNT://$env:COMPUTERNAME/$Account,user").Groups() |
        ForEach-Object { $_.GetType().InvokeMember("Name", "GetProperty", $null, $_, $null) }
    if ($Groups -contains $AdminsName) {
        throw "The local user '$Account' is an administrator. Remove it from that group, then run this script again."
    }
}

function New-RandomPassword {
    $Bytes = New-Object byte[] 24
    $Generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    $Generator.GetBytes($Bytes)
    $Generator.Dispose()
    [Convert]::ToBase64String($Bytes) + "aA1!"  # The end satisfies password rules that ask for every kind of character.
}

function Grant-BatchLogon([string]$Sid) {
    # Windows has no command for this right, without which a task cannot run under the account.
    Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;
public static class MeridianLsa {
    [StructLayout(LayoutKind.Sequential)] struct Text { public ushort Length, Maximum; public IntPtr Buffer; }
    [StructLayout(LayoutKind.Sequential)] struct Attributes { public int Length; public IntPtr Root, Name; public uint Flags; public IntPtr Security, Quality; }
    [DllImport("advapi32")] static extern uint LsaOpenPolicy(IntPtr system, ref Attributes attributes, uint access, out IntPtr policy);
    [DllImport("advapi32")] static extern uint LsaAddAccountRights(IntPtr policy, byte[] sid, Text[] rights, uint count);
    [DllImport("advapi32")] static extern uint LsaClose(IntPtr policy);
    [DllImport("advapi32")] static extern int LsaNtStatusToWinError(uint status);
    static void Check(uint status) { if (status != 0) throw new Win32Exception(LsaNtStatusToWinError(status)); }
    public static void Grant(string sid, string right) {
        var identifier = new SecurityIdentifier(sid);
        var bytes = new byte[identifier.BinaryLength];
        identifier.GetBinaryForm(bytes, 0);
        var attributes = new Attributes();
        IntPtr policy, name = Marshal.StringToHGlobalUni(right);
        try {
            Check(LsaOpenPolicy(IntPtr.Zero, ref attributes, 0x811, out policy));  // Create accounts, look up names, view.
            try {
                var text = new Text { Buffer = name, Length = (ushort)(right.Length * 2), Maximum = (ushort)(right.Length * 2 + 2) };
                Check(LsaAddAccountRights(policy, bytes, new[] { text }, 1));
            } finally { LsaClose(policy); }
        } finally { Marshal.FreeHGlobal(name); }
    }
}
"@
    [MeridianLsa]::Grant($Sid, "SeBatchLogonRight")
}

function Get-MeridianProcessIds {
    # The server's batch file comes first, because it would start Python again.
    @(Get-CimInstance Win32_Process -Filter "Name = 'cmd.exe'" |
        Where-Object { $_.CommandLine -like "*MeridianPOS*waystation*" } | ForEach-Object { $_.ProcessId })
    @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -match "-m meridian_pos .* (waystation|backup)\b" } | ForEach-Object { $_.ProcessId })
    # Whatever else the account runs could change the data folder while this script works in it.
    @(Get-Process -IncludeUserName | Where-Object { $_.UserName -eq $AccountLogon } | ForEach-Object { $_.Id })
}

function Stop-MeridianProcesses {
    # An old server would keep its old rights and program, and hold the port.
    Get-ScheduledTask -TaskName "MeridianWayStation", "MeridianBackup" -ErrorAction SilentlyContinue | Stop-ScheduledTask
    for ($Try = 0; $Try -lt 30; $Try++) {
        $Running = @(Get-MeridianProcessIds)
        if ($Running.Count -eq 0) { return }
        $Running | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 1
    }
    throw "The running MeridianPOS server could not be stopped. Restart the machine, then run this script again."
}

function Get-OwnerSid([string]$Path) {
    (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value
}

function Protect-Folder([string]$Path, [string]$AccountRights) {
    # Only SYSTEM and Administrators get access, and the service account if $AccountRights is given.
    # A new access list replaces every earlier entry, and the owner can no longer be an ordinary user.
    $Acl = New-Object Security.AccessControl.DirectorySecurity
    $Acl.SetOwner($AdminsSid)
    $Acl.SetAccessRuleProtection($true, $false)
    foreach ($Sid in $SystemSid, $AdminsSid) {
        $Acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $Sid, "FullControl", "ContainerInherit, ObjectInherit", "None", "Allow")))
    }
    if ($AccountRights) {
        $Acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            $AccountSid, $AccountRights, "ContainerInherit, ObjectInherit", "None", "Allow")))
    }
    Set-Acl -LiteralPath $Path -AclObject $Acl
}

function Test-Protected([string]$Path) {
    (Test-Path -LiteralPath $Path) -and (Get-Acl -LiteralPath $Path).AreAccessRulesProtected -and
        ((Get-OwnerSid $Path) -eq $AdminsSid.Value)
}

Assert-AccountUsable
New-Item -ItemType Directory -Force -Path $AppDir, $ReleasesDir, $BinDir | Out-Null

$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$Release = Join-Path $ReleasesDir "$Stamp-$PID"
New-Item -ItemType Directory -Force -Path $Release | Out-Null
Copy-Item -Recurse -Force (Join-Path $Source "meridian_pos") (Join-Path $Release "meridian_pos")

# Add the timezone data and check it. After a failure the installed version keeps running.
$PipArgs = @(
    "-I", "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", "--only-binary=:all:", "--require-hashes",
    "--target", $Release, "-r", (Join-Path $Source "deploy\requirements-windows.txt")
)
if ($WheelDir) { $PipArgs += @("--no-index", "--find-links", (Resolve-Path $WheelDir).Path) }
& $PythonExe @PipArgs
if ($LASTEXITCODE -ne 0) { throw "Could not install the timezone data. Without internet, use -WheelDir." }
& $PythonExe -I -c "import sys; sys.path.insert(0, sys.argv[1]); import zoneinfo; zoneinfo.ZoneInfo('Asia/Kolkata')" $Release
if ($LASTEXITCODE -ne 0) { throw "The timezone data in $Release does not work." }

Stop-MeridianProcesses

# A new password on each run. Only Task Scheduler keeps it, and nobody needs to know it.
$Password = New-RandomPassword
$SecurePassword = ConvertTo-SecureString $Password -AsPlainText -Force
if (Get-LocalUser -Name $Account -ErrorAction SilentlyContinue) {
    Set-LocalUser -Name $Account -Password $SecurePassword
} else {
    New-LocalUser -Name $Account -Password $SecurePassword -PasswordNeverExpires -UserMayNotChangePassword `
        -Description $AccountDescription | Out-Null
}
$AccountSid = (Get-LocalUser -Name $Account).SID
Grant-BatchLogon $AccountSid.Value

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
New-Item -ItemType Directory -Force -Path $ConfigDir, $DataDir, $ProvisioningDir | Out-Null
Protect-Folder $ProvisioningDir
Protect-Folder $ConfigDir "ReadAndExecute"

# The service account can change everything in the data folder, also put links there. So this script sets the
# permissions in it only once, as long as only administrators could write there. The marker says that it is done.
$MigratedMarker = Join-Path $AppDir "data-folder-account.txt"
$Migrated = $Checked -and (Test-Path -LiteralPath $MigratedMarker) -and
    ([System.IO.File]::ReadAllText($MigratedMarker).Trim() -eq $AccountSid.Value)
if (-not $Migrated) {
    foreach ($Item in @(Get-Item -LiteralPath $DataDir -Force) + @(Get-ChildItem -LiteralPath $DataDir -Recurse -Force)) {
        if ($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "$($Item.FullName) is a link. Check and remove it, then run this script again."
        }
    }
    Protect-Folder $DataDir "Modify"
    New-Item -ItemType Directory -Force -Path (@("logs", "backups", "updates", "fiscal") | ForEach-Object { Join-Path $DataDir $_ }) | Out-Null
    # Keys and backups have access lists of their own, which do not follow the folder.
    & "$env:SystemRoot\System32\icacls.exe" (Join-Path $DataDir "*") /reset /T /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "The permissions in $DataDir could not be set." }
}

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
    $EnvText = @"
# Only this machine can connect. For other machines, use TLS, for example:
# WAYSTATION_ARGS=--host 0.0.0.0 --port 8443 --tls-cert C:\ProgramData\MeridianPOS\config\server.crt --tls-key C:\ProgramData\MeridianPOS\config\server.key
WAYSTATION_ARGS=--host 127.0.0.1 --port 8080
"@
    [System.IO.File]::WriteAllText($WayStationEnv, $EnvText, (New-Object System.Text.UTF8Encoding($false)))
}

$Wrapper = Join-Path $BinDir "meridian-pos.bat"
$DbPath = Join-Path $DataDir "meridian_pos.db"
@"
@echo off
setlocal
set PYTHONSAFEPATH=1
set PYTHONPATH=$CurrentDir
set PYTHONDONTWRITEBYTECODE=1
set PYTHONNOUSERSITE=1
set "DB=$DbPath"
rem Provisioning must not open files in the data folder, which the server's account can change.
for %%A in (%*) do if "%%~A"=="--apply-os" set "DB=$ProvisioningDir\state.db"
"$PythonExe" -m meridian_pos --config "$StoreIni" --db "%DB%" %*
"@ | Set-Content -Path $Wrapper -Encoding ASCII

# Starts the server again if it stops. The log file holds the output of the latest start.
$ServerScript = Join-Path $BinDir "waystation.bat"
@"
@echo off
set "LOG=$DataDir\logs\waystation-console.log"
:start
call "$Wrapper" recover >"%LOG%" 2>&1 && call "$Wrapper" waystation --env-file "$WayStationEnv" >>"%LOG%" 2>&1
"%SystemRoot%\System32\ping.exe" -n 6 127.0.0.1 >nul
goto start
"@ | Set-Content -Path $ServerScript -Encoding ASCII

$MachinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
if ($MachinePath -notlike "*$BinDir*") {
    [Environment]::SetEnvironmentVariable("Path", "$MachinePath;$BinDir", "Machine")
}

$AsServiceAccount = @{ User = $AccountLogon; Password = $Password; RunLevel = "Limited" }
$SystemPrincipal = New-ScheduledTaskPrincipal -UserId "NT AUTHORITY\SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$StartupTrigger = New-ScheduledTaskTrigger -AtStartup
$DailyTrigger = New-ScheduledTaskTrigger -Daily -At "03:00"

# Without a limit of its own, Windows would end the server after 72 hours.
$ServerSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$WayStationAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$ServerScript`""
Register-ScheduledTask -TaskName "MeridianWayStation" -Action $WayStationAction -Trigger $StartupTrigger -Settings $ServerSettings @AsServiceAccount -Force | Out-Null

$BackupAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Wrapper`" backup"
Register-ScheduledTask -TaskName "MeridianBackup" -Action $BackupAction -Trigger $DailyTrigger @AsServiceAccount -Force | Out-Null

$ResumeAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Wrapper`" provision-resume --apply-os"
Register-ScheduledTask -TaskName "MeridianProvisionResume" -Action $ResumeAction -Trigger $StartupTrigger -Principal $SystemPrincipal -Force | Out-Null

[System.IO.File]::WriteAllText($MigratedMarker, $AccountSid.Value)

if (-not $NoStart) {
    Start-ScheduledTask -TaskName "MeridianWayStation"
    Start-Sleep -Seconds 3
    if ((Get-ScheduledTask -TaskName "MeridianWayStation").State -ne "Running") {
        $Result = "0x{0:X}" -f (Get-ScheduledTaskInfo -TaskName "MeridianWayStation").LastTaskResult
        throw "Windows did not start the server (result $Result). A company policy may keep '$Account' from 'Log on as a batch job'."
    }
}

Write-Host "MeridianPOS is installed."
Write-Host "Edit $StoreIni, then create the first admin:"
Write-Host "  meridian-pos user-add --username <name> --role admin"
