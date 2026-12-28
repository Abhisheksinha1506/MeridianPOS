# Create a private store CA, server TLS certificates, and IDC keys on Windows.
# Requires openssl.exe in PATH (for example via Git for Windows or winget install ShiningLight.OpenSSL.Light).
#
# The output folder must be new, or made by this script: only you, SYSTEM and Administrators can use it.
#
# Usage: .\deploy\make_store_keys.ps1 -OutDir C:\keys POS01=127.0.0.1 POS02=192.0.2.12 KVS01=192.0.2.21
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$OutDir,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Terminals
)

$ErrorActionPreference = "Stop"

if (-not $Terminals -or $Terminals.Count -eq 0) {
    throw "Pass at least one terminal specification such as POS01=127.0.0.1"
}
if (-not (Get-Command openssl -ErrorAction SilentlyContinue)) {
    throw "openssl.exe was not found in PATH."
}

# Only you, SYSTEM and Administrators may use the keys. SIDs work in every Windows language.
$AllowedSids = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, "S-1-5-18", "S-1-5-32-544")

function Protect-Folder([string]$Path) {
    $Acl = New-Object Security.AccessControl.DirectorySecurity
    $Acl.SetOwner((New-Object Security.Principal.SecurityIdentifier $AllowedSids[0]))
    $Acl.SetAccessRuleProtection($true, $false)
    foreach ($Sid in $AllowedSids) {
        $Acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            (New-Object Security.Principal.SecurityIdentifier $Sid),
            "FullControl", "ContainerInherit, ObjectInherit", "None", "Allow")))
    }
    Set-Acl -LiteralPath $Path -AclObject $Acl
}

function Assert-Private([string]$Path) {
    $SidType = [Security.Principal.SecurityIdentifier]
    foreach ($Item in @(Get-Item -LiteralPath $Path -Force) + @(Get-ChildItem -LiteralPath $Path -Recurse -Force)) {
        $Acl = Get-Acl -LiteralPath $Item.FullName
        $Accounts = @($Acl.GetOwner($SidType).Value) +
            @($Acl.GetAccessRules($true, $true, $SidType) | Where-Object { $_.AccessControlType -eq "Allow" } |
                ForEach-Object { $_.IdentityReference.Value })
        if ($Accounts | Where-Object { $_ -notin $AllowedSids }) {
            throw "Other users can access $($Item.FullName). Its keys may be known. Create new keys in a new folder."
        }
    }
}

if (Test-Path -LiteralPath $OutDir) {
    Assert-Private $OutDir
} else {
    New-Item -ItemType Directory -Path $OutDir | Out-Null
    Protect-Folder $OutDir
}

$CaDir = Join-Path $OutDir "ca-offline"
New-Item -ItemType Directory -Force -Path $CaDir | Out-Null
$CaKey = Join-Path $CaDir "ca.key"
$CaCrt = Join-Path $CaDir "ca.crt"

if (-not (Test-Path $CaKey)) {
    & openssl genrsa -out $CaKey 2048
    if ($LASTEXITCODE -ne 0) { throw "Failed to generate CA key" }
    # The same extensions as in make_store_keys.sh. Python 3.13 and newer refuse a CA without them.
    $CaConfig = Join-Path $CaDir "ca.cnf"
    @"
[req]
prompt = no
distinguished_name = name
x509_extensions = ca
[name]
CN = MeridianPOS Store CA
[ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
"@ | Set-Content -Path $CaConfig -Encoding ASCII
    & openssl req -x509 -new -nodes -key $CaKey -sha256 -days 3650 -config $CaConfig -out $CaCrt
    if ($LASTEXITCODE -ne 0) { throw "Failed to generate CA certificate" }
    Remove-Item -Force $CaConfig
}

$PythonCmd = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "py" }

foreach ($Spec in $Terminals) {
    $Parts = $Spec -split "=", 2
    if ($Parts.Count -ne 2 -or -not $Parts[0] -or -not $Parts[1]) {
        throw "Invalid terminal specification '$Spec'; expected NAME=IP_OR_HOST"
    }
    $Name = $Parts[0]
    $Hosts = $Parts[1] -split ","
    $TermDir = Join-Path $OutDir $Name
    if (Test-Path $TermDir) {
        throw "Directory already exists for terminal $Name ($TermDir)"
    }
    New-Item -ItemType Directory -Force -Path $TermDir | Out-Null
    Copy-Item -Force $CaCrt (Join-Path $TermDir "ca.crt")

    if ($Name -like "POS*") {
        $IdcHex = & $PythonCmd -c "import secrets; print(secrets.token_hex(32))"
        Set-Content -Path (Join-Path $TermDir "idc.key") -Value $IdcHex.Trim() -Encoding ASCII

        $ServerKey = Join-Path $TermDir "server.key"
        $ServerCsr = Join-Path $TermDir "server.csr"
        $ServerCrt = Join-Path $TermDir "server.crt"
        $ExtFile = Join-Path $TermDir "san.ext"

        $SanEntries = @()
        foreach ($H in $Hosts) {
            $IpObj = $null
            if ([System.Net.IPAddress]::TryParse($H, [ref]$IpObj)) {
                $SanEntries += "IP:$H"
            } else {
                $SanEntries += "DNS:$H"
            }
        }
        @"
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = $($SanEntries -join ',')
"@ | Set-Content -Path $ExtFile -Encoding ASCII

        & openssl genrsa -out $ServerKey 2048
        if ($LASTEXITCODE -ne 0) { throw "openssl failed to create the key for $Name. Remove $TermDir, then try again." }
        & openssl req -new -key $ServerKey -subj "/CN=$Name" -out $ServerCsr
        if ($LASTEXITCODE -ne 0) { throw "openssl failed to create the request for $Name. Remove $TermDir, then try again." }
        & openssl x509 -req -in $ServerCsr -CA $CaCrt -CAkey $CaKey -CAcreateserial -out $ServerCrt -days 825 -sha256 -extfile $ExtFile
        if ($LASTEXITCODE -ne 0) { throw "openssl failed to create the certificate for $Name. Remove $TermDir, then try again." }
        Remove-Item -Force $ServerCsr, $ExtFile
    }
}

Write-Host "Store keys created in $OutDir"
