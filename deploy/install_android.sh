#!/bin/sh
# Install or upgrade MeridianPOS on Android inside Termux (no root required).
# Running it again is safe: it adds a new release and keeps config, keys, and data.
#
# Usage: sh deploy/install_android.sh [--no-boot]
set -eu

fail() {
    echo "Error: $*" >&2
    exit 1
}

INSTALL_BOOT=yes
case "${1:-}" in
    "") ;;
    --no-boot) INSTALL_BOOT=no ;;
    *) fail "unknown option $1" ;;
esac

[ -n "${ANDROID_ROOT:-}" ] || fail "this script is for Android (Termux)"
[ -n "${PREFIX:-}" ] || fail "PREFIX is not set; run inside Termux"

if ! command -v python3 >/dev/null 2>&1; then
    command -v pkg >/dev/null 2>&1 || fail "python3 is missing and pkg is unavailable"
    pkg install -y python
fi

PYTHON_BIN=$(command -v python3)
"$PYTHON_BIN" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || fail "Python 3.11 or newer is required"

SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
[ -f "$SOURCE/meridian_pos/__main__.py" ] || fail "the program files are missing in $SOURCE"

APP_DIR="$PREFIX/opt/meridian-pos"
CONFIG_DIR="$HOME/.config/meridian-pos"
DATA_DIR="$HOME/.local/share/meridian-pos"

mkdir -p "$APP_DIR/releases" "$CONFIG_DIR" "$DATA_DIR" "$PREFIX/bin"
chmod 0700 "$CONFIG_DIR" "$DATA_DIR"

RELEASE="$APP_DIR/releases/$(date +%Y%m%d-%H%M%S)-$$"
mkdir -p "$RELEASE"
cp -R "$SOURCE/meridian_pos" "$RELEASE/"
ln -sfn "$RELEASE" "$APP_DIR/app.next"
mv -T "$APP_DIR/app.next" "$APP_DIR/app"

if [ ! -f "$CONFIG_DIR/store.ini" ]; then
    sed -e "s#= data/manifest.key#= $CONFIG_DIR/manifest.key#" -e "s#= data/#= $DATA_DIR/#" \
        "$SOURCE/config/store_default.ini" >"$CONFIG_DIR/store.ini"
    chmod 0600 "$CONFIG_DIR/store.ini"
fi
if [ ! -f "$CONFIG_DIR/manifest.key" ]; then
    (umask 077 && "$PYTHON_BIN" -c 'import secrets; print(secrets.token_hex(32))' >"$CONFIG_DIR/manifest.key")
fi
if [ ! -f "$CONFIG_DIR/waystation.env" ]; then
    cat >"$CONFIG_DIR/waystation.env" <<'ENV'
# Loopback only. For LAN access from other devices, bind with TLS, for example:
# WAYSTATION_ARGS=--host 0.0.0.0 --port 8443 --tls-cert $HOME/.config/meridian-pos/server.crt --tls-key $HOME/.config/meridian-pos/server.key
WAYSTATION_ARGS=--host 127.0.0.1 --port 8080
ENV
    chmod 0600 "$CONFIG_DIR/waystation.env"
fi

cat >"$PREFIX/bin/meridian-pos" <<WRAPPER
#!/bin/sh
set -eu
export PYTHONSAFEPATH=1 PYTHONPATH="$APP_DIR/app" PYTHONDONTWRITEBYTECODE=1
exec "$PYTHON_BIN" -m meridian_pos --config "$CONFIG_DIR/store.ini" --db "$DATA_DIR/meridian_pos.db" "\$@"
WRAPPER
chmod 0755 "$PREFIX/bin/meridian-pos"

cat >"$PREFIX/bin/meridian-waystation" <<WRAPPER
#!/bin/sh
set -eu
exec "$PREFIX/bin/meridian-pos" waystation --env-file "$CONFIG_DIR/waystation.env" "\$@"
WRAPPER
chmod 0755 "$PREFIX/bin/meridian-waystation"

if [ "$INSTALL_BOOT" = yes ] && [ -d "$HOME/.termux" ]; then
    mkdir -p "$HOME/.termux/boot"
    cat >"$HOME/.termux/boot/start-meridian-waystation.sh" <<BOOT
#!/bin/sh
termux-wake-lock >/dev/null 2>&1 || true
nohup "$PREFIX/bin/meridian-waystation" >"$DATA_DIR/waystation-boot.log" 2>&1 &
BOOT
    chmod 0700 "$HOME/.termux/boot/start-meridian-waystation.sh"
fi

echo "Installed MeridianPOS for Android (Termux)."
echo "Run 'meridian-waystation' and open http://127.0.0.1:8080/ in Chrome (Add to Home screen for kiosk mode)."
