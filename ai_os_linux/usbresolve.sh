#!/usr/bin/env bash
# PoC resolver for review amendments B1/B2/B3.
# Resolves a kernel USB name (5-1.4) -> port dir, device dir, owning PCI function.
# Walks the topology instead of assuming root-hub layout.
set -euo pipefail

name="${1:?usage: usbresolve.sh <bus-port[.port...]>}"
[[ "$name" =~ ^([0-9]+)-([0-9]+(\.[0-9]+)*)$ ]] || { echo "bad name: $name" >&2; exit 2; }
bus="${BASH_REMATCH[1]}"
path="${BASH_REMATCH[2]}"

# Split hops: 1.4 -> parent device 5-1, final port 4
if [[ "$path" == *.* ]]; then
    parent_dev="${bus}-${path%.*}"
    port="${path##*.}"
else
    parent_dev="usb${bus}"
    port="$path"
fi

# The port dir lives under the PARENT's :1.0 interface dir, never the root hub.
if [[ "$parent_dev" == usb* ]]; then
    iface_dir="/sys/bus/usb/devices/${parent_dev}/${bus}-0:1.0"
else
    iface_dir="/sys/bus/usb/devices/${parent_dev}:1.0"
fi
port_dir="${iface_dir}/${parent_dev}-port${port}"

echo "kernel name : $name"
echo "parent dev  : $parent_dev"
echo "port dir    : $port_dir"
[[ -d "$port_dir" ]] && echo "port dir    : EXISTS" || { echo "port dir    : MISSING" >&2; exit 1; }

# Device dir is the full name; may be absent when the device is wedged.
dev_dir="/sys/bus/usb/devices/${name}"
if [[ -d "$dev_dir" ]]; then
    echo "device dir  : $dev_dir (present)"
    echo "  authorized: $(cat "$dev_dir/authorized" 2>/dev/null || echo n/a)"
    echo "  idVendor  : $(cat "$dev_dir/idVendor" 2>/dev/null || echo n/a)"
    echo "  idProduct : $(cat "$dev_dir/idProduct" 2>/dev/null || echo n/a)"
else
    echo "device dir  : $dev_dir (ABSENT - wedged / not enumerated)"
fi

# B3: disable lives on the PORT dir, not the device dir.
echo "  disable   : $(cat "$port_dir/disable" 2>/dev/null || echo n/a)  [port dir]"
echo "  state     : $(cat "$port_dir/state" 2>/dev/null || echo n/a)  [port dir]"

# B2: owning PCI function resolved per bus, never hardcoded.
pci="$(readlink -f "/sys/bus/usb/devices/usb${bus}" | grep -oE '[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9]' | tail -1)"
echo "  pci parent: ${pci:-UNRESOLVED}  [for --hard unbind]"
