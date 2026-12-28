#!/bin/sh
# Create the private CA, TLS certificates, and IDC keys for the terminals of one store.
# Run it on a secure office computer, not on a terminal. It never overwrites a file and never prints a key.
#
# Usage: make_store_keys.sh --out <folder> <TERMINAL>=<IPv4>[,<DNS name>] ...
#   make_store_keys.sh --out /secure/store-00101 POS01=192.0.2.11 KVS01=192.0.2.21 ORB01=192.0.2.31
#
# <folder>/ca-offline/      CA key and certificate. Keep this folder offline; it can sign for any name.
# <folder>/POS01/           server.crt, server.key, idc.key, ca.crt: for this terminal only.
# <folder>/KVS01, ORB01/    ca.crt only: these are browsers that connect to a POS.
# Run it again with the same folder to add terminals later.
set -eu
umask 077

CA_DAYS=3650
CERT_DAYS=825

fail() {
    echo "Error: $*" >&2
    exit 1
}

valid_ipv4() {
    printf '%s\n' "$1" | awk -F. 'NF != 4 { exit 1 } { for (i = 1; i <= 4; i++) if ($i !~ /^[0-9][0-9]?[0-9]?$/ || $i > 255) exit 1 }'
}

[ "${1:-}" = --out ] && [ -n "${2:-}" ] || fail "usage: make_store_keys.sh --out <folder> <TERMINAL>=<IPv4>[,<DNS name>] ..."
OUT=$2
shift 2
[ $# -gt 0 ] || fail "name at least one terminal, for example POS01=192.0.2.11"
command -v openssl >/dev/null || fail "openssl is not installed"

# Keys inside the project could be copied into a Docker image or an archive.
PROJECT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
PARENT=$(CDPATH='' cd -- "$(dirname -- "$OUT")" 2>/dev/null && pwd -P) || fail "the parent folder of $OUT does not exist"
[ ! -L "$OUT" ] || fail "$OUT is a symbolic link"
NAME=$(basename -- "$OUT")
case $NAME in . | ..) fail "give the output folder by name" ;; esac
OUT="${PARENT%/}/$NAME"
case "$OUT/" in "$PROJECT"/*) fail "the output folder must be outside the project" ;; esac

# Check every argument before anything is created.
SEEN=" "
for entry in "$@"; do
    terminal=${entry%%=*}
    value=${entry#*=}
    case $terminal in
        POS[0-9][0-9] | KVS[0-9][0-9] | ORB[0-9][0-9] | CSO[0-9][0-9]) ;;
        *) fail "terminal '$terminal' is not valid; use a role and two digits, such as POS01" ;;
    esac
    [ "$value" != "$entry" ] || fail "$terminal has no address"
    valid_ipv4 "${value%%,*}" || fail "$terminal has no valid IPv4 address"
    case $value in
        *,*)
            dns=${value#*,}
            case $dns in "" | -* | .* | *[!A-Za-z0-9.-]*) fail "$terminal has no valid DNS name" ;; esac
            ;;
    esac
    case $SEEN in *" $terminal "*) fail "$terminal is given twice" ;; esac
    SEEN="$SEEN$terminal "
    [ ! -e "$OUT/$terminal" ] || fail "$OUT/$terminal exists already; nothing was changed"
done

CA="$OUT/ca-offline"
if [ -e "$CA" ]; then
    [ -f "$CA/ca.key" ] && [ -f "$CA/ca.crt" ] || fail "$CA is incomplete; put the offline CA files back first"
else
    mkdir -p "$OUT"
    # Work in a temporary folder, so an interrupted run leaves no half-made CA or terminal.
    work=$(mktemp -d "$OUT/.new.XXXXXX")
    cat >"$work/ca.cnf" <<'CONF'
[req]
prompt = no
distinguished_name = name
x509_extensions = ca
[name]
CN = MeridianPOS store CA
[ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
CONF
    openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days "$CA_DAYS" -config "$work/ca.cnf" \
        -keyout "$work/ca.key" -out "$work/ca.crt" 2>/dev/null || fail "openssl could not create the CA"
    rm "$work/ca.cnf"
    mv "$work" "$CA"
fi

for entry in "$@"; do
    terminal=${entry%%=*}
    value=${entry#*=}
    work=$(mktemp -d "$OUT/.new.XXXXXX")
    cp "$CA/ca.crt" "$work/ca.crt"
    case $terminal in
        POS*)
            names="IP:${value%%,*}"
            case $value in *,*) names="$names,DNS:${value#*,}" ;; esac
            cat >"$work/cert.cnf" <<CONF
[req]
prompt = no
distinguished_name = name
[name]
CN = $terminal
[server]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = $names
CONF
            openssl req -new -newkey rsa:2048 -nodes -sha256 -config "$work/cert.cnf" \
                -keyout "$work/server.key" -out "$work/server.csr" 2>/dev/null || fail "openssl could not create a key"
            openssl x509 -req -sha256 -days "$CERT_DAYS" -in "$work/server.csr" -CA "$CA/ca.crt" -CAkey "$CA/ca.key" \
                -set_serial "0x01$(openssl rand -hex 15)" -extfile "$work/cert.cnf" -extensions server \
                -out "$work/server.crt" 2>/dev/null || fail "openssl could not sign a certificate"
            openssl rand -hex 32 >"$work/idc.key"
            rm "$work/cert.cnf" "$work/server.csr"
            ;;
    esac
    mv "$work" "$OUT/$terminal"
    echo "Created $OUT/$terminal"
done

echo "Certificates are valid for $CERT_DAYS days."
echo "Move $CA offline now. Copy each other folder only to its own terminal."
