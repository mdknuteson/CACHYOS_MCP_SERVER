#!/usr/bin/env bash
# aios_tailscale_serve.sh - Turnkey Tailscale HTTPS Serve for AI_OS Mission Control (:8110) & Browser noVNC (:6080)
#
# Security model:
#   - Exposes Mission Control (:8110) on https://<magicdns>/ (protected by Web Console auth token/cookie)
#   - Exposes aios-browser noVNC (:6080) on https://<magicdns>:8443/ (Tailscale-only WireGuard+HTTPS;
#     keeps host 127.0.0.1:6080 closed to raw LAN!)
#   - Never enables Tailscale Funnel (public internet stays closed).
set -euo pipefail

ACTION="${1:-status}"

ts_json() {
    tailscale status --json 2>/dev/null || echo '{}'
}

check_online() {
    python3 -c '
import json, sys
d = json.loads(sys.stdin.read() or "{}")
s = d.get("Self") or {}
dns = (s.get("DNSName") or "").rstrip(".")
online = bool(s.get("Online"))
state = d.get("BackendState") or "Unknown"
print(f"{state}|{online}|{dns}")
' <<< "$(ts_json)"
}

IFS='|' read -r STATE ONLINE DNS_NAME <<< "$(check_online)"

case "$ACTION" in
    status)
        echo "Tailscale BackendState : ${STATE}"
        echo "Online                 : ${ONLINE}"
        echo "MagicDNS Hostname      : ${DNS_NAME:-<not authenticated>}"
        echo ""
        echo "=== Tailscale Serve Config ==="
        tailscale serve status 2>&1 || true
        if [[ "$STATE" != "Running" || -z "$DNS_NAME" ]]; then
            echo ""
            echo "Tailscale is not logged in yet. To authenticate once (human approval):"
            echo "  sudo tailscale up --operator=arkan"
            echo "Then enable private Tailscale HTTPS Serve with:"
            echo "  /home/mknuteson/AI_OS/aios_tailscale_serve.sh enable"
        fi
        ;;
    enable)
        if [[ "$STATE" != "Running" || -z "$DNS_NAME" ]]; then
            echo "Tailscale is not logged in (BackendState=${STATE})." >&2
            echo "Run once as human operator:" >&2
            echo "  sudo tailscale up --operator=arkan" >&2
            exit 1
        fi
        echo "Configuring private Tailscale HTTPS & TCP Serve on ${DNS_NAME}..."
        tailscale serve --bg --https=443 http://127.0.0.1:8110
        tailscale serve --bg --https=10000 http://127.0.0.1:8100
        tailscale serve --bg --https=8443 http://127.0.0.1:6080
        tailscale serve --bg --tcp=5001 tcp://127.0.0.1:5001
        echo ""
        echo "AI_OS Private Tailscale Endpoints (tailnet-only, zero Funnel/LAN exposure):"
        echo "  Mission Control    : https://${DNS_NAME}/"
        echo "  AI_OS Cockpit      : https://${DNS_NAME}:10000/"
        echo "  CrowPanel HMI Web  : https://${DNS_NAME}:10000/hmi"
        echo "  CrowPanel HMI TCP  : tcp://${DNS_NAME}:5001"
        echo "  Live Browser VM    : https://${DNS_NAME}:8443/vnc.html?autoconnect=1&resize=scale"
        echo ""
        tailscale serve status
        ;;
    disable)
        tailscale serve reset
        echo "Tailscale Serve rules cleared."
        ;;
    *)
        echo "Usage: $0 <status|enable|disable>" >&2
        exit 2
        ;;
esac
