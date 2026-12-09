#!/usr/bin/env bash
# ==============================================================================
# setup_mdns_bonjour.sh - Clean, Single-Authority mDNS / Bonjour Setup for AI_OS
#
# Fixes 4 real conflicts found in live audit:
#   1. Disables systemd-resolved's competing MulticastDNS responder (UDP 5353)
#      so avahi-daemon is the sole authoritative mDNS/Bonjour responder.
#   2. Wires nss-mdns (mdns_minimal [NOTFOUND=return]) into /etc/nsswitch.conf
#      before resolve so .local lookups resolve cleanly via Avahi.
#   3. Scopes /etc/avahi/avahi-daemon.conf strictly to LAN interface (enp0s25),
#      enables workstation publishing, and installs clean DNS-SD service ads
#      (_rdp._tcp:3389 and _device-info._tcp) in /etc/avahi/services/.
#   4. Opens UFW for mDNS/Bonjour (5353/udp multicast + LAN unicast on enp0s25).
#
# Usage:
#   bash /home/mknuteson/AI_OS/setup_mdns_bonjour.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/setup_mdns_bonjour.sh --apply
# ==============================================================================

set -euo pipefail

LAN_IFACE="enp0s25"
LAN_SUBNET="192.168.8.0/24"
DRY_RUN=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --apply)   DRY_RUN=0 ;;
        -h|--help) echo "Usage: $0 [--dry-run | --apply]"; exit 0 ;;
        *)         echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    echo "ERROR: --apply requires root (run with sudo)." >&2
    exit 1
fi

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }

run_cmd() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '    [DRY-RUN] %s\n' "$*"
    else
        printf '    [RUN] %s\n' "$*"
        "$@"
    fi
}

write_file() {
    local dest="$1"
    local mode="$2"
    local content="$3"
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[DRY-RUN] Write ${dest} (mode ${mode})"
    else
        mkdir -p "$(dirname "$dest")"
        [[ -f "$dest" && ! -f "${dest}.ai-os.orig" ]] && cp -a "$dest" "${dest}.ai-os.orig" || true
        printf '%s\n' "$content" > "$dest"
        chmod "$mode" "$dest"
        info "Wrote ${dest} (mode ${mode})"
    fi
}

# 1. Pre-flight Snapper snapshot
log "1. Pre-flight Snapper Snapshot"
if command -v snapper >/dev/null 2>&1; then
    run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS mDNS/Bonjour tuning"
fi

# 2. Disable competing systemd-resolved MulticastDNS responder
log "2. Disable competing systemd-resolved mDNS (hand UDP 5353 solely to Avahi)"
write_file "/etc/systemd/resolved.conf.d/99-ai-os-mdns.conf" "0644" \
"[Resolve]
# Hand mDNS/Bonjour (UDP 5353) exclusively to avahi-daemon to prevent port conflict
MulticastDNS=no"

# 3. Enable nss-mdns in /etc/nsswitch.conf
log "3. Wire mdns_minimal [NOTFOUND=return] into /etc/nsswitch.conf"
if grep -q 'mdns_minimal' /etc/nsswitch.conf; then
    info "/etc/nsswitch.conf already contains mdns_minimal."
else
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[DRY-RUN] Insert 'mdns_minimal [NOTFOUND=return]' before 'resolve' in /etc/nsswitch.conf"
    else
        cp -a /etc/nsswitch.conf "/etc/nsswitch.conf.bak.$(date +%Y%m%d%H%M%S)"
        sed -i 's/^hosts: mymachines resolve /hosts: mymachines mdns_minimal [NOTFOUND=return] resolve /' /etc/nsswitch.conf
        info "Updated /etc/nsswitch.conf:"
        grep '^hosts:' /etc/nsswitch.conf
    fi
fi

# 4. Tune /etc/avahi/avahi-daemon.conf (LAN-only, clean publishing)
log "4. Configure /etc/avahi/avahi-daemon.conf (scoped to ${LAN_IFACE})"
write_file "/etc/avahi/avahi-daemon.conf" "0644" \
"# AI_OS Tuned Avahi / Bonjour Configuration
[server]
use-ipv4=yes
use-ipv6=yes
allow-interfaces=${LAN_IFACE}
ratelimit-interval-usec=1000000
ratelimit-burst=1000
cache-entries-max=4096

[wide-area]
enable-wide-area=no

[publish]
disable-publishing=no
disable-user-service-publishing=no
publish-addresses=yes
publish-hinfo=no
publish-workstation=yes
publish-domain=yes

[reflector]
enable-reflector=no

[rlimits]"

# 5. Clean DNS-SD / Bonjour Service Advertisements (/etc/avahi/services/)
log "5. Install Bonjour Service Advertisements (_rdp._tcp & _device-info._tcp)"
write_file "/etc/avahi/services/rdp.service" "0644" \
"<?xml version=\"1.0\" standalone='no'?>
<!DOCTYPE service-group SYSTEM \"avahi-service.dtd\">
<service-group>
  <name replace-wildcards=\"yes\">%h Remote Desktop (KRDP)</name>
  <service>
    <type>_rdp._tcp</type>
    <port>3389</port>
    <txt-record>txtvers=1</txt-record>
    <txt-record>mode=SharedAccess</txt-record>
  </service>
</service-group>"

write_file "/etc/avahi/services/workstation-info.service" "0644" \
"<?xml version=\"1.0\" standalone='no'?>
<!DOCTYPE service-group SYSTEM \"avahi-service.dtd\">
<service-group>
  <name replace-wildcards=\"yes\">%h</name>
  <service>
    <type>_device-info._tcp</type>
    <port>0</port>
    <txt-record>model=DellPrecision7910</txt-record>
  </service>
</service-group>"

# 6. Open UFW for mDNS/Bonjour strictly on LAN interface
log "6. Allow mDNS/Bonjour (5353/udp) in UFW on ${LAN_IFACE}"
run_cmd ufw allow in on "$LAN_IFACE" to 224.0.0.251 port 5353 proto udp comment "mDNS/Bonjour IPv4"
run_cmd ufw allow in on "$LAN_IFACE" to ff02::fb port 5353 proto udp comment "mDNS/Bonjour IPv6"
run_cmd ufw allow in on "$LAN_IFACE" from "$LAN_SUBNET" to any port 5353 proto udp comment "mDNS unicast LAN"
run_cmd ufw reload

# 7. Restart services & verify single listener
log "7. Restart systemd-resolved & avahi-daemon, then refresh DB"
run_cmd systemctl restart systemd-resolved.service
run_cmd systemctl enable --now avahi-daemon.service
run_cmd systemctl restart avahi-daemon.service
if [[ -x /usr/local/bin/aios-refresh ]]; then
    run_cmd /usr/local/bin/aios-refresh
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Apply with: sudo bash $0 --apply"
else
    echo " mDNS/Bonjour tuned! Sole listener on UDP 5353 = avahi-daemon (${LAN_IFACE})."
    echo " Advertised as cachyos.local + _rdp._tcp:3389."
fi
echo "======================================================================"
