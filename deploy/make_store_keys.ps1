# Create a private store CA, server TLS certificates, and IDC keys on Windows.
# Requires openssl.exe in PATH (for example via Git for Windows or winget install ShiningLight.OpenSSL.Light).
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

$CaDir = Join-Path $OutDir "ca-offline"
New-Item -ItemType Directory -Force -Path $CaDir | Out-Null
$CaKey = Join-Path $CaDir "ca.key"
$CaCrt = Join-Path $CaDir "ca.crt"

if (-not (Test-Path $CaKey)) {
    & openssl genrsa -out $CaKey 2048
    if ($LASTEXITCODE -ne 0) { throw "Failed to generate CA key" }
    & openssl req -x509 -new -nodes -key $CaKey -sha256 -days 3650 -subj "/CN=MeridianPOS Store CA" -out $CaCrt
    if ($LASTEXITCODE -ne 0) { throw "Failed to generate CA certificate" }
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
        "subjectAltName=$($SanEntries -join ',')" | Set-Content -Path $ExtFile -Encoding ASCII

        & openssl genrsa -out $ServerKey 2048
        & openssl req -new -key $ServerKey -subj "/CN=$Name" -out $ServerCsr
        & openssl x509 -req -in $ServerCsr -CA $CaCrt -CAkey $CaKey -CAcreateserial -out $ServerCrt -days 825 -sha256 -extfile $ExtFile
        Remove-Item -Force $ServerCsr, $ExtFile
    }
}

Write-Host "Store keys created in $OutDir"
