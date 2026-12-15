#!/usr/bin/env bash
# ==============================================================================
# setup_network_bonjour.sh — Subnet-Only Firewall (192.168.0.0/16 + Tailscale)
# and Complete Avahi/Bonjour Service Advertisements for CachyOS AI_OS.
#
# Usage:
#   sudo bash services/ai_os/setup_network_bonjour.sh
# ==============================================================================
set -euo pipefail

LAN_IFACE="${AIOS_LAN_IFACE:-enp0s25}"
TS_IFACE="${AIOS_TS_IFACE:-tailscale0}"
LAN_V4="192.168.0.0/16"
LAN_V6_ULA="fdba:bac3:3a9a:aa6a::/64"
LAN_V6_LL="fe80::/10"
TS_V4="100.64.0.0/10"
TS_V6="fd7a:115c:a1e0::/48"

if [[ $EUID -ne 0 ]]; then
  echo "ERROR: run as root (sudo)." >&2
  exit 1
fi

echo "=== 1. Configuring UFW strictly for ${LAN_V4}, LAN IPv6, and Tailscale (${TS_V4} / ${TS_V6}) ==="
ufw default deny incoming
ufw default allow outgoing

# Remove overly broad 'Anywhere' app rules & old /24 rules cleanly by resetting ruleset
ufw --force reset

ufw default deny incoming
ufw default allow outgoing

# Tailscale WireGuard direct NAT traversal + Tailscale subnet peers only on tailscale0
ufw allow 41641/udp comment "Tailscale WireGuard direct"
ufw allow in on "${TS_IFACE}" from "${TS_V4}" comment "Tailscale IPv4 subnet (100.64.0.0/10)"
ufw allow in on "${TS_IFACE}" from "${TS_V6}" comment "Tailscale IPv6 ULA subnet"

# mDNS / Bonjour (multicast + LAN unicast on enp0s25)
ufw allow in on "${LAN_IFACE}" to 224.0.0.251 port 5353 proto udp comment "mDNS/Bonjour IPv4 multicast"
ufw allow in on "${LAN_IFACE}" to ff02::fb port 5353 proto udp comment "mDNS/Bonjour IPv6 multicast"
ufw allow in on "${LAN_IFACE}" from "${LAN_V4}" to any port 5353 proto udp comment "mDNS/Bonjour LAN IPv4"
ufw allow in on "${LAN_IFACE}" from "${LAN_V6_ULA}" to any port 5353 proto udp comment "mDNS/Bonjour LAN IPv6 ULA"
ufw allow in on "${LAN_IFACE}" from "${LAN_V6_LL}" to any port 5353 proto udp comment "mDNS/Bonjour LAN IPv6 LL"

allow_lan_port() {
  local port="$1"
  local proto="$2"
  local comment="$3"
  ufw allow in on "${LAN_IFACE}" from "${LAN_V4}" to any port "${port}" proto "${proto}" comment "${comment} (192.168/16)"
  ufw allow in on "${LAN_IFACE}" from "${LAN_V6_ULA}" to any port "${port}" proto "${proto}" comment "${comment} (LAN v6)"
}

# Matter (Google Home + Apple Home operational & commissioning — needs link-local IPv6 too)
for proto in udp tcp; do
  ufw allow in on "${LAN_IFACE}" from "${LAN_V4}" to any port 5540 proto "${proto}" comment "Matter ${proto^^} (192.168/16)"
  ufw allow in on "${LAN_IFACE}" from "${LAN_V6_ULA}" to any port 5540 proto "${proto}" comment "Matter ${proto^^} (LAN v6)"
  ufw allow in on "${LAN_IFACE}" from "${LAN_V6_LL}" to any port 5540 proto "${proto}" comment "Matter ${proto^^} (LL v6)"
done

# Core AI_OS & Host Services (strictly 192.168.0.0/16 + LAN IPv6; Tailscale covered above)
allow_lan_port "22"        "tcp" "SSH"
allow_lan_port "3389"      "tcp" "KDE RDP"
ufw allow in on "${LAN_IFACE}" from "${LAN_V6_LL}" to any port 3389 proto tcp comment "KDE RDP (LL v6)"
allow_lan_port "3390"      "tcp" "AI_OS VM RDP Proxy"
allow_lan_port "4153"      "tcp" "Stash AI Overhaul Server"
allow_lan_port "5001"      "tcp" "CrowPanel HMI Bridge"
allow_lan_port "5004:5006" "udp" "AI_OS Wireless MIDI"
allow_lan_port "8099"      "tcp" "AI_OS LLM Router v2"
allow_lan_port "8100"      "tcp" "AI_OS Cockpit + Matter Console"
allow_lan_port "8105"      "tcp" "AI_OS Mesh Bridge"
allow_lan_port "8109"      "tcp" "AI_OS Unified MCP Server v3"
allow_lan_port "8110"      "tcp" "Antigravity Web Console"
allow_lan_port "8113"      "tcp" "Mack Cloud Chat"
allow_lan_port "8115"      "tcp" "Personal Mind"
allow_lan_port "8118"      "tcp" "Poor Mans GitHub"
allow_lan_port "9999"      "tcp" "Stash Media Server"
allow_lan_port "9999"      "udp" "Tendril UDP"

# Desktop LAN apps restricted strictly to 192.168.0.0/16 + LAN IPv6 (no longer Anywhere!)
allow_lan_port "1714:1764" "tcp" "KDE Connect TCP"
allow_lan_port "1714:1764" "udp" "KDE Connect UDP"
allow_lan_port "53317"     "tcp" "LocalSend TCP"
allow_lan_port "53317"     "udp" "LocalSend UDP"

ufw --force enable
ufw reload

echo "=== 2. Installing Bonjour / Avahi Service Advertisements in /etc/avahi/services/ ==="
mkdir -p /etc/avahi/services

write_avahi() {
  local filename="$1"
  local body="$2"
  printf '%s\n' "${body}" > "/etc/avahi/services/${filename}"
  chmod 0644 "/etc/avahi/services/${filename}"
}

write_avahi "aios-cockpit.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h AI_OS Cockpit (MU-TH-UR)</name>
  <service>
    <type>_http._tcp</type>
    <port>8100</port>
    <txt-record>path=/</txt-record>
    <txt-record>service=aios-cockpit</txt-record>
  </service>
</service-group>'

write_avahi "aios-matter-console.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Matter Smart Home Console</name>
  <service>
    <type>_http._tcp</type>
    <port>8100</port>
    <txt-record>path=/matter</txt-record>
    <txt-record>service=aios-matter-console</txt-record>
    <txt-record>ecosystems=google,apple,matter,thread</txt-record>
  </service>
  <service>
    <type>_aios-matter._tcp</type>
    <port>8100</port>
    <txt-record>path=/matter</txt-record>
    <txt-record>matter_port=5540</txt-record>
  </service>
</service-group>'

write_avahi "aios-mcp.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h AI_OS MCP Server v3</name>
  <service>
    <type>_http._tcp</type>
    <port>8109</port>
    <txt-record>path=/mcp</txt-record>
    <txt-record>service=aios-mcp</txt-record>
    <txt-record>version=3.0.0</txt-record>
  </service>
  <service>
    <type>_mcp._tcp</type>
    <port>8109</port>
    <txt-record>path=/mcp</txt-record>
  </service>
</service-group>'

write_avahi "aios-web-console.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Antigravity Web Console</name>
  <service>
    <type>_http._tcp</type>
    <port>8110</port>
    <txt-record>path=/</txt-record>
    <txt-record>service=antigravity-web-console</txt-record>
  </service>
</service-group>'

write_avahi "aios-router.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h AI_OS LLM Router v2</name>
  <service>
    <type>_http._tcp</type>
    <port>8099</port>
    <txt-record>path=/health</txt-record>
    <txt-record>service=aios-router</txt-record>
  </service>
</service-group>'

write_avahi "aios-poormans-github.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Poor Mans GitHub</name>
  <service>
    <type>_http._tcp</type>
    <port>8118</port>
    <txt-record>path=/</txt-record>
    <txt-record>service=aios-poormans-github</txt-record>
  </service>
</service-group>'

write_avahi "aios-stash.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Stash Media Server</name>
  <service>
    <type>_http._tcp</type>
    <port>9999</port>
    <txt-record>path=/</txt-record>
    <txt-record>service=aios-stash</txt-record>
  </service>
</service-group>'

write_avahi "aios-bridge.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h AI_OS Mesh Bridge</name>
  <service>
    <type>_http._tcp</type>
    <port>8105</port>
    <txt-record>path=/health</txt-record>
    <txt-record>service=aios-bridge</txt-record>
  </service>
  <service>
    <type>_aios-bridge._tcp</type>
    <port>8105</port>
  </service>
</service-group>'

write_avahi "aios-hmi.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h CrowPanel HMI Bridge</name>
  <service>
    <type>_aios-hmi._tcp</type>
    <port>5001</port>
    <txt-record>service=aios-hmi</txt-record>
  </service>
</service-group>'

write_avahi "aios-personal-mind.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Personal Mind</name>
  <service>
    <type>_http._tcp</type>
    <port>8115</port>
    <txt-record>path=/</txt-record>
    <txt-record>service=aios-grok-personal</txt-record>
  </service>
</service-group>'

write_avahi "aios-cloud-chat.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Mack Cloud Chat</name>
  <service>
    <type>_http._tcp</type>
    <port>8113</port>
    <txt-record>path=/</txt-record>
    <txt-record>service=aios-cloud-chat</txt-record>
  </service>
</service-group>'

write_avahi "aios-midi.service" '<?xml version="1.0" standalone='\''no'\''?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h Wireless MIDI (AppleMIDI)</name>
  <service>
    <type>_apple-midi._udp</type>
    <port>5004</port>
    <txt-record>service=aios-wireless-midi</txt-record>
  </service>
</service-group>'

systemctl enable --now avahi-daemon.service
systemctl restart avahi-daemon.service
echo "=== DONE: Subnet firewall (192.168.0.0/16 + Tailscale) & 14 Bonjour services active ==="
