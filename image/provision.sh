#!/usr/bin/env bash
#
# provision.sh — runs INSIDE the arm64 Raspberry Pi rootfs (under qemu, via the
# chroot set up by build.sh). It installs everything a vasili device needs and
# enables the services, mirroring deploy.sh's remote steps but for a first-boot
# image instead of a live SSH target.
#
# Args: $1 = install dir (e.g. /opt/vasili)   $2 = hostname (e.g. vasili)
#
# "Best-effort" components (MongoDB, Playwright/Chromium) are wrapped so a
# failure to install them never fails the image build — vasili degrades
# gracefully without the history DB or the captive-portal browser fallback.
#
set -euo pipefail

VASILI_DIR="${1:-/opt/vasili}"
HOSTNAME_WANT="${2:-vasili}"
export DEBIAN_FRONTEND=noninteractive

log()  { printf '\033[0;36m[provision]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[provision:warn]\033[0m %s\n' "$*"; }

# --------------------------------------------------------------------------
# System packages (same set as deploy.sh)
# --------------------------------------------------------------------------
log "apt-get update"
apt-get update -qq

log "installing system packages"
apt-get install -y -qq --no-install-recommends \
    python3 python3-pip python3-dev python3-venv pipx \
    wireless-tools network-manager iptables dnsmasq iw \
    iodine wireguard-tools \
    build-essential libnetfilter-queue-dev \
    bluez python3-dbus python3-gi gir1.2-glib-2.0 \
    gnupg curl ca-certificates \
    git rsync cloud-guest-utils dosfstools e2fsprogs parted

# NetworkManager must own the WiFi devices (the stock server image uses
# netplan/networkd). vasili drives connections through nmcli.
systemctl enable NetworkManager.service || true
systemctl enable bluetooth.service || true

# --------------------------------------------------------------------------
# MongoDB (best-effort) — optional history store
# --------------------------------------------------------------------------
log "installing MongoDB (best-effort)"
if (
    set -e
    # MongoDB 7.0 has arm64 packages; use the jammy repo (closest with arm64
    # binaries that install cleanly) — vasili only needs a local mongod.
    curl -fsSL https://pgp.mongodb.com/server-7.0.asc \
        | gpg --dearmor -o /usr/share/keyrings/mongodb-server-7.0.gpg
    echo "deb [ arch=arm64 signed-by=/usr/share/keyrings/mongodb-server-7.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/7.0 multiverse" \
        > /etc/apt/sources.list.d/mongodb-org-7.0.list
    apt-get update -qq
    apt-get install -y -qq mongodb-org
    mkdir -p /var/lib/mongodb /var/log/mongodb
    cat > /etc/mongod.conf <<'MONGOCONF'
storage:
  dbPath: /var/lib/mongodb
systemLog:
  destination: file
  logAppend: true
  path: /var/log/mongodb/mongod.log
net:
  port: 27017
  bindIp: 127.0.0.1
processManagement:
  timeZoneInfo: /usr/share/zoneinfo
MONGOCONF
    systemctl enable mongod.service
); then
    log "MongoDB installed and enabled"
else
    warn "MongoDB install failed — shipping without it (vasili runs fine; history DB disabled)"
    rm -f /etc/apt/sources.list.d/mongodb-org-7.0.list
fi

# --------------------------------------------------------------------------
# Python environment
# --------------------------------------------------------------------------
log "creating venv + installing Python deps"
# --system-site-packages so the distro python3-dbus / python3-gi satisfy the
# BLE + D-Bus requirements without compiling dbus-python / PyGObject here.
python3 -m venv --system-site-packages "$VASILI_DIR/venv"
# --no-compile is critical here: this install runs under qemu-user emulation,
# where byte-compiling the thousands of .py files pulled in by ansible (a
# transitive dep of pyarchops-dnsmasq) takes *longer than the entire CI job*.
# The .pyc files are only a startup cache — Python regenerates them lazily on
# the real device on first run — so skipping them just makes the build finish.
"$VASILI_DIR/venv/bin/pip" install --no-cache-dir --no-compile --upgrade pip
"$VASILI_DIR/venv/bin/pip" install --no-cache-dir --no-compile -r "$VASILI_DIR/requirements.txt"

# --------------------------------------------------------------------------
# Playwright / Chromium captive-portal fallback (best-effort)
# --------------------------------------------------------------------------
if [ "${SKIP_PLAYWRIGHT:-0}" = "1" ]; then
    warn "SKIP_PLAYWRIGHT=1 — skipping Chromium install (captive-portal browser fallback disabled)"
else
log "installing Playwright Chromium (best-effort)"
export PLAYWRIGHT_BROWSERS_PATH="$VASILI_DIR/.playwright"
# Hard-capped with `timeout`: this runs under qemu-user emulation, where a
# wedged download or a browser self-check can stall indefinitely. It is
# best-effort, so a timeout (exit 124) degrades to a warning like any other
# failure rather than hanging the whole image build.
if timeout 1200 "$VASILI_DIR/venv/bin/python" -m playwright install chromium; then
    timeout 900 "$VASILI_DIR/venv/bin/python" -m playwright install-deps chromium \
        || warn "playwright install-deps failed/timed out — browser fallback degrades until deps present"
    log "Playwright Chromium ready"
else
    rc=$?
    [ "$rc" -eq 124 ] \
        && warn "playwright install chromium timed out (20m) — captive-portal browser fallback disabled" \
        || warn "playwright install chromium failed — captive-portal browser fallback disabled"
fi
fi

# --------------------------------------------------------------------------
# systemd service
# --------------------------------------------------------------------------
log "installing + enabling vasili.service"
# The unit already points at /opt/vasili; rewrite only if a different dir.
sed "s|/opt/vasili|$VASILI_DIR|g" "$VASILI_DIR/vasili.service" \
    > /etc/systemd/system/vasili.service
systemctl enable vasili.service

# --------------------------------------------------------------------------
# Identity + first-boot hygiene
# --------------------------------------------------------------------------
log "setting hostname to $HOSTNAME_WANT"
echo "$HOSTNAME_WANT" > /etc/hostname
sed -i "s/127.0.1.1.*/127.0.1.1\t$HOSTNAME_WANT/" /etc/hosts 2>/dev/null \
    || echo "127.0.1.1 $HOSTNAME_WANT" >> /etc/hosts

# A fresh, unique machine-id is generated on first boot (empty file = "first
# boot" to systemd), so every flashed card is distinct.
: > /etc/machine-id
rm -f /var/lib/dbus/machine-id
ln -s /etc/machine-id /var/lib/dbus/machine-id

# --------------------------------------------------------------------------
# Trim the image
# --------------------------------------------------------------------------
log "cleaning apt caches"
apt-get clean
rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

log "provision complete"
