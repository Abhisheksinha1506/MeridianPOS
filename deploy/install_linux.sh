#!/bin/sh
# Install or upgrade MeridianPOS on a systemd Linux machine. Run as root from any folder.
# Running it again is safe: it adds a new release, updates the units, and keeps config, keys, and data.
# Nothing is deleted. To go back, point /opt/meridian-pos/app at an older folder in releases/.
#
# Usage: install_linux.sh [--no-start]
set -eu

APP_DIR=/opt/meridian-pos
CONFIG_DIR=/etc/meridian-pos
DATA_DIR=/var/lib/meridian-pos
# State of OS provisioning, which runs as root. The service user can read it but not change it.
STATE_DIR=/var/lib/meridian-pos-provisioning
UNIT_DIR=/etc/systemd/system
SERVICE_USER=meridian
UNITS="meridian-waystation.service meridian-backup.service meridian-backup.timer meridian-provision-resume.service"

fail() {
    echo "Error: $*" >&2
    exit 1
}

START=yes
case "${1:-}" in
    "") ;;
    --no-start) START=no ;;
    *) fail "unknown option $1" ;;
esac

[ "$(uname -s)" = Linux ] || fail "this script is for Linux"
[ "$(id -u)" -eq 0 ] || fail "run this script as root"
[ -x /usr/bin/python3 ] || fail "/usr/bin/python3 is missing"
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || fail "Python 3.11 or newer is required"

SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
[ -f "$SOURCE/meridian_pos/__main__.py" ] || fail "the program files are missing in $SOURCE"

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi

install -d -m 0755 "$APP_DIR" "$APP_DIR/releases"
install -d -m 0750 -o root -g "$SERVICE_USER" "$CONFIG_DIR"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR"
install -d -m 0755 -o root -g root "$STATE_DIR"

# Copy the new release completely, then switch the link to it in one step.
RELEASE="$APP_DIR/releases/$(date +%Y%m%d-%H%M%S)-$$"
mkdir "$RELEASE"
cp -R "$SOURCE/meridian_pos" "$RELEASE/"
chown -R root:root "$RELEASE"
chmod -R u=rwX,go=rX "$RELEASE"
ln -sfn "$RELEASE" "$APP_DIR/app.next"
mv -T "$APP_DIR/app.next" "$APP_DIR/app"

if [ ! -f "$CONFIG_DIR/store.ini" ]; then
    sed -e "s#= data/manifest.key#= $CONFIG_DIR/manifest.key#" -e "s#= data/#= $DATA_DIR/#" \
        "$SOURCE/config/store_default.ini" >"$CONFIG_DIR/store.ini"
fi
if [ ! -f "$CONFIG_DIR/manifest.key" ]; then
    (umask 077 && /usr/bin/python3 -c 'import secrets; print(secrets.token_hex(32))' >"$CONFIG_DIR/manifest.key")
fi
if [ ! -f "$CONFIG_DIR/waystation.env" ]; then
    cat >"$CONFIG_DIR/waystation.env" <<'ENV'
# Only this machine can connect. For other machines, use TLS, for example:
# WAYSTATION_ARGS=--host 0.0.0.0 --port 8443 --tls-cert /etc/meridian-pos/server.crt --tls-key /etc/meridian-pos/server.key
WAYSTATION_ARGS=--host 127.0.0.1 --port 8080
ENV
fi
chown root:"$SERVICE_USER" "$CONFIG_DIR/store.ini" "$CONFIG_DIR/waystation.env"
chmod 0640 "$CONFIG_DIR/store.ini" "$CONFIG_DIR/waystation.env"
chown "$SERVICE_USER":"$SERVICE_USER" "$CONFIG_DIR/manifest.key"
chmod 0600 "$CONFIG_DIR/manifest.key"

# Command for operators. Root switches to the service user, except for OS provisioning.
cat >/usr/local/bin/meridian-pos <<'WRAPPER'
#!/bin/sh
set -eu
# The safe path keeps Python from importing code out of the current folder, which matters most for root.
export PYTHONSAFEPATH=1 PYTHONPATH=/opt/meridian-pos/app PYTHONDONTWRITEBYTECODE=1
apply_os=no
database=/var/lib/meridian-pos/meridian_pos.db
for argument in "$@"; do
    if [ "$argument" = --apply-os ]; then
        # Root must not open files in the service user's folder.
        apply_os=yes
        database=/var/lib/meridian-pos-provisioning/state.db
    fi
done
set -- /usr/bin/python3 -m meridian_pos --config /etc/meridian-pos/store.ini --db "$database" "$@"
if [ "$(id -u)" -ne 0 ]; then
    exec "$@"
fi
if [ "$apply_os" = no ]; then
    exec runuser -u meridian -- "$@"
fi
exec "$@"
WRAPPER
chmod 0755 /usr/local/bin/meridian-pos

for unit in $UNITS; do
    install -m 0644 "$SOURCE/deploy/$unit" "$UNIT_DIR/$unit"
done

if [ "$START" = yes ]; then
    systemctl daemon-reload
    systemctl enable meridian-provision-resume.service
    systemctl enable --now meridian-backup.timer
    systemctl enable meridian-waystation.service
    systemctl restart meridian-waystation.service
fi

echo "MeridianPOS is installed."
echo "Edit $CONFIG_DIR/store.ini, then create the first admin:"
echo "  meridian-pos user-add --username <name> --role admin"
echo "To receive signed files from the back office, put its key in $CONFIG_DIR/manifest.key."
