#!/usr/bin/env bash
#
# selftest.sh — non-privileged validation of the image-build tooling.
#
# Everything here runs without root, loop devices, or qemu, so it works in a
# plain sandbox and as a fast CI gate (the real build needs all three). It
# checks the things that actually break image builds in practice:
#
#   * the scripts are valid shell (bash -n, and shellcheck if present),
#   * the pinned base-image URL resolves and the checksum line is well formed,
#   * every apt package provision.sh installs really exists for the target,
#   * the overlay + the files provision.sh expects are present,
#   * git archive ships the repo-root modules vasili.py imports.
#
# Pass --offline to skip the network checks.
#
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/.." && pwd)"
# shellcheck source=image/config.env
source "$HERE/config.env"

OFFLINE=0
[ "${1:-}" = "--offline" ] && OFFLINE=1
# Target Ubuntu series for the apt-package existence check (base image series).
SERIES="${SERIES:-noble}"

fail=0
pass() { printf '  \033[0;32mok\033[0m   %s\n' "$*"; }
bad()  { printf '  \033[0;31mFAIL\033[0m %s\n' "$*"; fail=$((fail + 1)); }
warn() { printf '  \033[0;33mwarn\033[0m %s\n' "$*"; }
head() { printf '\n== %s ==\n' "$*"; }

# HTTP status for a URL, retried a few times so a flaky mirror (504/000) does
# not fail CI. Prints the last status code seen; 200/404 are definitive and
# stop early, anything else is retried with a short backoff.
http_status() {
    local url="$1" tries="${2:-4}" code=""
    for ((i = 1; i <= tries; i++)); do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -L "$url" || true)"
        case "$code" in 200|404) break ;; esac
        sleep $((i * 2))
    done
    printf '%s' "$code"
}

# --------------------------------------------------------------------------
head "shell syntax"
for s in "$HERE/build.sh" "$HERE/provision.sh" "$HERE/selftest.sh" "$HERE/config.env"; do
    if bash -n "$s" 2>/dev/null; then pass "bash -n $(basename "$s")"; else bad "bash -n $(basename "$s")"; fi
done
if command -v shellcheck >/dev/null; then
    for s in "$HERE/build.sh" "$HERE/provision.sh" "$HERE/selftest.sh"; do
        if shellcheck -x -S warning "$s"; then pass "shellcheck $(basename "$s")"; else bad "shellcheck $(basename "$s")"; fi
    done
else
    printf '  (shellcheck not installed — skipped)\n'
fi

# --------------------------------------------------------------------------
head "repo files provision.sh depends on"
for f in requirements.txt vasili.service vasili.py config.yaml; do
    [ -f "$REPO_ROOT/$f" ] && pass "$f present" || bad "$f missing"
done
[ -f "$HERE/overlay/etc/cloud/cloud.cfg.d/99-vasili.cfg" ] \
    && pass "overlay cloud.cfg present" || bad "overlay cloud.cfg missing"

# --------------------------------------------------------------------------
head "git archive ships the runtime modules vasili.py imports"
# These are the repo-root modules imported by vasili.py; the image must contain
# them (deploy.sh historically missed them). git archive HEAD must include each.
tracked="$(git -C "$REPO_ROOT" ls-files)"
for m in $(grep -oE '^(import|from) [a-z_]+' "$REPO_ROOT/vasili.py" | awk '{print $2}' | sort -u); do
    [ -f "$REPO_ROOT/$m.py" ] || continue
    if grep -qx "$m.py" <<<"$tracked"; then pass "tracked: $m.py"; else bad "NOT tracked (won't ship): $m.py"; fi
done

# --------------------------------------------------------------------------
head "apt package list"
# Extract the packages from provision.sh's install block (the lines of the
# first `apt-get install ... \` continuation that follows --no-install-recommends).
pkgs="$(awk '
    /apt-get install -y -qq --no-install-recommends/ {grab=1; next}
    grab {
        line=$0; gsub(/\\/,"",line);
        n=split(line, a, /[ \t]+/);
        for (i=1;i<=n;i++) if (a[i] != "") print a[i];
        if ($0 !~ /\\[ \t]*$/) exit
    }' "$HERE/provision.sh")"
pkgcount="$(wc -w <<<"$pkgs")"
[ "$pkgcount" -ge 10 ] && pass "parsed $pkgcount packages from provision.sh" \
    || bad "only parsed $pkgcount packages (parser drift?)"

if [ "$OFFLINE" -eq 0 ]; then
    head "apt packages exist in $SERIES"
    # Only a definitive 404 means the package is really missing; 504/000/etc.
    # are mirror hiccups (packages.ubuntu.com is flaky) and must not fail CI.
    for p in $pkgs; do
        code="$(http_status "https://packages.ubuntu.com/$SERIES/$p")"
        case "$code" in
            200) pass "$p" ;;
            404) bad  "$p not found in $SERIES (HTTP 404)" ;;
            *)   warn "$p — could not verify (HTTP $code, mirror flaky); skipping" ;;
        esac
    done

    head "base image is reachable + checksum pin is sane"
    code="$(http_status "$BASE_IMAGE_URL")"
    case "$code" in
        200) pass "base image URL HTTP 200" ;;
        404) bad  "base image URL HTTP 404 — pin is wrong" ;;
        *)   warn "base image URL — could not verify (HTTP $code); skipping" ;;
    esac
    [[ "$BASE_IMAGE_SHA256" =~ ^[0-9a-f]{64}$ ]] && pass "sha256 pin well-formed" || bad "sha256 pin malformed"
else
    printf '\n(offline mode — skipped network checks)\n'
fi

# --------------------------------------------------------------------------
printf '\n'
if [ "$fail" -eq 0 ]; then
    printf '\033[0;32mSELFTEST PASSED\033[0m\n'; exit 0
else
    printf '\033[0;31mSELFTEST FAILED: %d problem(s)\033[0m\n' "$fail"; exit 1
fi
