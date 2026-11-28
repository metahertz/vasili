# Vasili SD-card image builder

Build a **ready-to-flash Raspberry Pi image** with vasili and all of its
dependencies baked in — flash it, boot it, and the device comes up running
vasili with no SSH install step. This is the turnkey alternative to
`deploy.sh` (which installs vasili onto an already-running Ubuntu Pi).

## What you get

- **Base:** Ubuntu Server 24.04 LTS (arm64) for Raspberry Pi — the stock
  Ubuntu kernel, bootloader, firmware and cloud-init, untouched. Works on
  Pi 3 / 4 / 5.
- **Baked in:** vasili + the systemd unit (enabled), all system packages
  (NetworkManager, bluez, iodine, wireguard-tools, dnsmasq, …), the Python
  venv with `requirements.txt`, and — best-effort — MongoDB and the
  Playwright/Chromium captive-portal fallback.
- **First boot:** cloud-init expands the root filesystem to fill the card and
  generates a unique machine-id; the hostname is `vasili` (reachable at
  `vasili.local` over mDNS); vasili, NetworkManager and Bluetooth start
  automatically.
- **Default login:** Ubuntu's stock `ubuntu` / `ubuntu` (you are forced to
  change the password on first login). SSH is enabled.
- **In-UI maintenance:** the device is provisioned as a **git checkout**
  (origin = `GIT_REMOTE_URL`, tracking `VASILI_BRANCH`), so the web UI's
  **System** page can update it from git (fetch + reset + pip + restart) and
  **clone the running card to an attached NVMe/USB/SATA disk**. Cloning makes a
  distinct bootable disk (fresh machine-id + new PARTUUIDs, cmdline/fstab
  rewritten). On Raspberry Pi, *booting* from NVMe/USB may still need a one-time
  firmware boot-order change (the clone step prints a reminder).

"Best-effort" means the build never fails just because MongoDB or Chromium
could not be installed on the target arch — vasili degrades gracefully (no
history DB / no browser fallback) and logs it.

## Getting an image

**From CI (recommended).** The `Build SD-card image` GitHub Actions workflow
(`.github/workflows/build-image.yml`) builds it:

- **On demand:** Actions tab → *Build SD-card image* → *Run workflow*. The
  image is uploaded as a build artifact (`vasili-raspi-image`).
- **On release:** push a `v*` tag and the image is attached to that GitHub
  Release as `vasili-raspi-arm64-<version>.img.xz` (+ `.sha256`).

It is deliberately **not** part of per-PR CI — an emulated arm64 build takes
20–45 minutes.

**Locally** (needs an x86_64 Linux host with root, loop devices and
`qemu-user-static` + binfmt registered):

```bash
sudo apt-get install -y qemu-user-static binfmt-support \
    cloud-guest-utils e2fsprogs dosfstools gdisk zerofree xz-utils curl parted
sudo ./image/build.sh                 # writes dist/vasili-raspi-arm64-<ver>.img.xz
```

Useful knobs (env vars, also workflow inputs): `GROW_MB`, `VASILI_HOSTNAME`,
`BASE_IMAGE_URL` + `BASE_IMAGE_SHA256`, and `SKIP_PLAYWRIGHT=1` (skip the slow
best-effort Chromium install — the captive-portal browser fallback). See
`image/config.env`.

## Flashing

```bash
xz -dc vasili-raspi-arm64-<ver>.img.xz | sudo dd of=/dev/sdX bs=4M status=progress conv=fsync
# or use Raspberry Pi Imager / balenaEtcher and point it at the .img.xz
```

Then boot the Pi, log in (`ubuntu`/`ubuntu`) or just browse to
`http://vasili.local:5000`. See the repo `README.md` for configuring the
helper connection and enabling modules.

## How it works

`build.sh` (host, x86_64) downloads and checksum-verifies the Ubuntu base
image, grows its root filesystem, loop-mounts it, stages the tracked vasili
tree into `/opt/vasili`, then `chroot`s into the arm64 rootfs (transparently
emulated via binfmt + `qemu-aarch64-static`) and runs `provision.sh` to
install everything and enable the services. It then zero-fills free space and
compresses to `.img.xz`. The OS itself is never rebuilt — only vasili is added
on top — so the result boots exactly like a stock Ubuntu Pi image.

## Validating the tooling

`image/selftest.sh` runs the unprivileged checks (shell syntax + shellcheck,
the pinned base-image URL/checksum, that every apt package really exists for
the target series, and that `git archive` ships every repo-root module
`vasili.py` imports). The CI `selftest` job runs it before the heavy build;
run it yourself with `bash image/selftest.sh` (`--offline` to skip the network
checks).

## Files

| File | Role |
|---|---|
| `build.sh` | Host orchestrator (root): download → grow → mount → chroot → compress. |
| `provision.sh` | Runs inside the arm64 rootfs: installs deps, enables services. |
| `config.env` | Pinned base-image URL + checksum and build knobs. |
| `overlay/` | Files copied verbatim into the image (e.g. cloud-init hostname). |
| `selftest.sh` | Unprivileged validation of all of the above. |
