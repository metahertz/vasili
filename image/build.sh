#!/usr/bin/env bash
#
# build.sh — turn the official Ubuntu Server arm64 Raspberry Pi image into a
# ready-to-flash Vasili SD-card image.
#
# What it does (all on an x86_64 build host — a GitHub Actions ubuntu-latest
# runner, or any Linux box with root + loop devices + qemu-user-static):
#
#   1. Download + checksum-verify the pinned Ubuntu base image.
#   2. Grow its root filesystem so there is room for vasili's dependencies.
#   3. Loop-mount it and copy the vasili source tree into /opt/vasili.
#   4. chroot into the (arm64) rootfs under qemu and run provision.sh, which
#      installs every system/Python dependency and enables the services.
#   5. Zero free space, unmount, and compress to <name>.img.xz (+ .sha256).
#
# The real OS/kernel/bootloader/cloud-init all come from Ubuntu untouched; we
# only add vasili on top, so the result boots and auto-expands exactly like a
# stock Ubuntu Pi image.
#
# Usage:  sudo ./image/build.sh [--output-dir DIR] [--keep-work]
#
# Requires (install on the host first — the workflow does this):
#   qemu-user-static binfmt-support  (transparent arm64 execution in chroot)
#   cloud-guest-utils (growpart) e2fsprogs dosfstools gdisk zerofree xz-utils
#   curl
#
set -euo pipefail

# --------------------------------------------------------------------------
# Locations + options
# --------------------------------------------------------------------------
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/.." && pwd)"
# shellcheck source=image/config.env
source "$HERE/config.env"

OUTPUT_DIR="${OUTPUT_DIR:-$REPO_ROOT/dist}"
WORK_DIR="${WORK_DIR:-$(mktemp -d /tmp/vasili-image.XXXXXX)}"
CACHE_DIR="${CACHE_DIR:-$WORK_DIR/cache}"
KEEP_WORK=0

while [ $# -gt 0 ]; do
    case "$1" in
        --output-dir) OUTPUT_DIR="$2"; shift 2 ;;
        --work-dir)   WORK_DIR="$2"; shift 2 ;;
        --keep-work)  KEEP_WORK=1; shift ;;
        -h|--help)
            sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

log()  { printf '\033[0;32m[build]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[build:warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[0;31m[build:error]\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "must run as root (needs loop devices + chroot)"

mkdir -p "$OUTPUT_DIR" "$CACHE_DIR"

# Resolve a version label for the artifact name (git describe, else date).
VERSION="${VASILI_VERSION:-$(git -C "$REPO_ROOT" describe --tags --always --dirty 2>/dev/null || date +%Y%m%d)}"
OUTPUT_IMG="$OUTPUT_DIR/${OUTPUT_BASENAME}-${VERSION}.img"

# --------------------------------------------------------------------------
# Cleanup trap — always unwind mounts + loop device, even on failure.
# --------------------------------------------------------------------------
LOOP_DEV=""
MNT=""
cleanup() {
    set +e
    if [ -n "$MNT" ] && mountpoint -q "$MNT" 2>/dev/null; then
        for sub in opt/vasili/.playwright/dev dev/pts dev proc sys run boot/firmware; do
            mountpoint -q "$MNT/$sub" 2>/dev/null && umount -lf "$MNT/$sub"
        done
        umount -lf "$MNT" 2>/dev/null
    fi
    [ -n "$LOOP_DEV" ] && losetup -d "$LOOP_DEV" 2>/dev/null
    if [ "$KEEP_WORK" -eq 0 ]; then
        rm -rf "$WORK_DIR"
    else
        warn "keeping work dir: $WORK_DIR"
    fi
}
trap cleanup EXIT

# --------------------------------------------------------------------------
# 1. Download + verify the base image
# --------------------------------------------------------------------------
BASE_XZ="$CACHE_DIR/$(basename "$BASE_IMAGE_URL")"
if [ ! -f "$BASE_XZ" ]; then
    log "downloading base image: $BASE_IMAGE_URL"
    curl -fL --retry 3 --connect-timeout 30 -o "$BASE_XZ.part" "$BASE_IMAGE_URL"
    mv "$BASE_XZ.part" "$BASE_XZ"
else
    log "using cached base image: $BASE_XZ"
fi

log "verifying checksum"
echo "${BASE_IMAGE_SHA256}  ${BASE_XZ}" | sha256sum -c - \
    || die "base image checksum mismatch — refusing to build"

log "decompressing base image"
xz -dc "$BASE_XZ" > "$OUTPUT_IMG"

# --------------------------------------------------------------------------
# 2. Grow the image file + root partition
# --------------------------------------------------------------------------
log "growing image by ${GROW_MB} MiB"
truncate -s "+${GROW_MB}M" "$OUTPUT_IMG"

LOOP_DEV="$(losetup --find --show --partscan "$OUTPUT_IMG")"
log "attached $LOOP_DEV"

# The Ubuntu raspi image is two partitions: p1 = system-boot (vfat, firmware),
# p2 = writable root (ext4). Detect them by filesystem rather than assuming
# numbers, so this keeps working if the layout ever changes.
ROOT_PART=""; BOOT_PART=""
for part in "${LOOP_DEV}p"*; do
    [ -b "$part" ] || continue
    fstype="$(blkid -o value -s TYPE "$part" 2>/dev/null || true)"
    case "$fstype" in
        ext4|ext3) ROOT_PART="$part" ;;
        vfat)      BOOT_PART="$part" ;;
    esac
done
[ -n "$ROOT_PART" ] || die "could not find ext4 root partition on $LOOP_DEV"
ROOT_PARTNUM="${ROOT_PART##*p}"
log "root=$ROOT_PART (p$ROOT_PARTNUM)  boot=${BOOT_PART:-none}"

# If the table is GPT, move its backup header to the new end of disk first.
if [ "$(blkid -o value -s PTTYPE "$LOOP_DEV" 2>/dev/null)" = "gpt" ]; then
    log "GPT table — relocating backup header"
    sgdisk -e "$LOOP_DEV" >/dev/null 2>&1 || warn "sgdisk -e failed (continuing)"
fi

log "growing partition $ROOT_PARTNUM + filesystem"
growpart "$LOOP_DEV" "$ROOT_PARTNUM"
partprobe "$LOOP_DEV" 2>/dev/null || true
sleep 1
e2fsck -fy "$ROOT_PART" || true
resize2fs "$ROOT_PART"

# --------------------------------------------------------------------------
# 3. Mount + stage the vasili source
# --------------------------------------------------------------------------
MNT="$WORK_DIR/mnt"
mkdir -p "$MNT"
mount "$ROOT_PART" "$MNT"
if [ -n "$BOOT_PART" ]; then
    mkdir -p "$MNT/boot/firmware"
    mount "$BOOT_PART" "$MNT/boot/firmware" 2>/dev/null || warn "could not mount boot partition"
fi

log "cloning vasili into ${VASILI_DIR} (real git checkout → enables in-UI self-update)"
DEST="$MNT$VASILI_DIR"
mkdir -p "$DEST"
# Clone the repo at the built commit so the device is a proper git checkout
# (the System page's "update from git" needs .git + a remote). We clone the
# local workspace (works offline in CI), pin HEAD to the exact built commit on
# a branch named "$VASILI_BRANCH", then repoint origin at the public remote so
# the device fetches real updates from there.
HEAD_SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
git clone --no-local "file://$REPO_ROOT" "$DEST"
git -C "$DEST" checkout -q -B "$VASILI_BRANCH" "$HEAD_SHA"
git -C "$DEST" remote set-url origin "$GIT_REMOTE_URL"
log "  checkout: $(git -C "$DEST" rev-parse --short HEAD) on ${VASILI_BRANCH}, origin=${GIT_REMOTE_URL}"

log "applying overlay"
cp -a "$HERE/overlay/." "$MNT/"

# --------------------------------------------------------------------------
# 4. chroot (arm64 via binfmt/qemu) + provision
# --------------------------------------------------------------------------
command -v qemu-aarch64-static >/dev/null \
    || die "qemu-aarch64-static not found on host (install qemu-user-static)"
cp "$(command -v qemu-aarch64-static)" "$MNT/usr/bin/"

# Bind the kernel virtual filesystems and give the chroot working DNS.
mount -t proc  proc "$MNT/proc"
mount -t sysfs sys  "$MNT/sys"
mount --bind /dev     "$MNT/dev"
mount --bind /dev/pts "$MNT/dev/pts"
mount -t tmpfs tmpfs  "$MNT/run"
cp "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.image-build" 2>/dev/null || true
rm -f "$MNT/etc/resolv.conf"
echo "nameserver 1.1.1.1" > "$MNT/etc/resolv.conf"

install -m 0755 "$HERE/provision.sh" "$MNT/tmp/provision.sh"

log "running provision.sh inside the arm64 rootfs (this is the slow part)"
# SKIP_PLAYWRIGHT=1 skips the slow best-effort Chromium install (captive-portal
# fallback); it is inherited into the chroot environment by provision.sh.
SKIP_PLAYWRIGHT="${SKIP_PLAYWRIGHT:-0}" \
    chroot "$MNT" /bin/bash -euo pipefail /tmp/provision.sh "$VASILI_DIR" "$VASILI_HOSTNAME"

# --------------------------------------------------------------------------
# 5. Clean up the rootfs, unmount, zero free space, compress
# --------------------------------------------------------------------------
log "cleaning chroot artifacts"
rm -f "$MNT/tmp/provision.sh" "$MNT/usr/bin/qemu-aarch64-static"
rm -f "$MNT/etc/resolv.conf"
if [ -f "$MNT/etc/resolv.conf.image-build" ]; then
    mv "$MNT/etc/resolv.conf.image-build" "$MNT/etc/resolv.conf"
else
    # Restore the stock systemd-resolved stub symlink.
    ln -sf ../run/systemd/resolve/stub-resolv.conf "$MNT/etc/resolv.conf"
fi

# Unmount everything under the root mount (reverse order).
for sub in run dev/pts dev sys proc boot/firmware; do
    mountpoint -q "$MNT/$sub" 2>/dev/null && umount -lf "$MNT/$sub"
done
sync
umount "$MNT"
MNT=""

log "zero-filling free space for better compression"
e2fsck -fy "$ROOT_PART" || true
zerofree "$ROOT_PART" || warn "zerofree failed (artifact will be larger)"

losetup -d "$LOOP_DEV"; LOOP_DEV=""

log "compressing to .img.xz"
rm -f "$OUTPUT_IMG.xz"
xz -T0 -6 -v "$OUTPUT_IMG"          # produces $OUTPUT_IMG.xz, removes the raw .img
( cd "$OUTPUT_DIR" && sha256sum "$(basename "$OUTPUT_IMG").xz" > "$(basename "$OUTPUT_IMG").xz.sha256" )

log "done:"
ls -lh "$OUTPUT_IMG.xz" "$OUTPUT_IMG.xz.sha256"
