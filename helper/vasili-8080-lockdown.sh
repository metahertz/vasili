#!/usr/bin/env bash
# Drop external (eth0-ingress) access to the vasili-helper :8080 plain-HTTP
# port, so the UI is reachable from the internet only via Caddy over HTTPS
# (:443). Caddy and the other containers reach :8080 over loopback / the docker
# bridges, which are not affected by this rule.
#
# Installed on the tunnel host as /usr/local/sbin/vasili-8080-lockdown.sh and
# run at boot by vasili-8080-lockdown.service (Docker recreates an empty
# DOCKER-USER chain on daemon start, so the rule must be re-applied). Idempotent
# — it checks before inserting — so it is safe to run repeatedly.
set -e
IFACE=eth0
PORT=8080
for cmd in iptables ip6tables; do
    "$cmd" -L DOCKER-USER -n >/dev/null 2>&1 || continue
    "$cmd" -C DOCKER-USER -i "$IFACE" -p tcp --dport "$PORT" -j DROP 2>/dev/null \
        || "$cmd" -I DOCKER-USER -i "$IFACE" -p tcp --dport "$PORT" -j DROP
done
