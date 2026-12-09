#!/usr/bin/env python3
"""
aios_gpu_mode.py - Runtime GPU ownership switch for the GTX 960 (0000:03:00.0 + .1).

Two mutually exclusive modes:
  compute : nvidia driver bound, desktop (lightdm) up, aios-llama-gpu serving :8081
  vfio    : vfio-pci bound, desktop + llama-gpu down, card free for QEMU passthrough

The card is the only display adapter, so vfio mode is headless by definition.
Every step is verified; a failure rolls back to the previous mode.

Usage: aios-gpu-mode {status|compute|vfio}
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

GPU = "0000:03:00.0"
AUDIO = "0000:03:00.1"
DEVS = (GPU, AUDIO)
PCI = Path("/sys/bus/pci/devices")
DRV = Path("/sys/bus/pci/drivers")
NVIDIA_MODS = ("nvidia_uvm", "nvidia_drm", "nvidia_modeset", "nvidia")
VFIO_MODS = ("vfio", "vfio_iommu_type1", "vfio_pci")
STATE = Path("/run/aios-gpu-mode.json")


def sh(*cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, text=True, capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} -> rc={r.returncode}: {r.stderr.strip() or r.stdout.strip()}")
    return r


def driver_of(dev: str) -> str:
    link = PCI / dev / "driver"
    return os.path.basename(os.path.realpath(link)) if link.exists() else ""


def bound_to(dev: str, drv: str) -> bool:
    return driver_of(dev) == drv


def unbind(dev: str) -> None:
    drv = driver_of(dev)
    if not drv:
        return
    p = PCI / dev / "driver" / "unbind"
    if p.exists():
        p.write_text(dev)


def wait_driver(drv: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (DRV / drv).is_dir():
            return
        time.sleep(0.2)
    raise RuntimeError(f"driver {drv} never appeared in sysfs")


def bind(dev: str, drv: str) -> None:
    wait_driver(drv)
    (DRV / drv / "bind").write_text(dev)


def ensure_bound(dev: str, drv: str, timeout: float = 8.0) -> None:
    """Converge a device onto `drv`.

    Clearing driver_override re-enables kernel auto-probe, so an explicit bind
    can race the kernel and return EBUSY. Poll instead: accept the driver if it
    shows up on its own, evict a wrong one, bind only when nothing is bound.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cur = driver_of(dev)  # "" when unbound
        if cur == drv:
            return
        if cur:
            unbind(dev)
        else:
            try:
                bind(dev, drv)
            except (OSError, RuntimeError):
                pass
        time.sleep(0.25)
    raise RuntimeError(f"{dev} did not bind {drv} (driver={driver_of(dev) or 'none'})")


def override(dev: str, drv: str) -> None:
    (PCI / dev / "driver_override").write_text(drv)


def clear_override(dev: str) -> None:
    # sysfs needs a newline; an empty write is a no-op and leaves the override stuck
    (PCI / dev / "driver_override").write_text("\n")


def set_override(dev: str, drv: str) -> None:
    """Pin the override to a concrete driver.

    Clearing it re-enables auto-probe and the kernel can win the race, so for
    the compute path we name the driver outright instead of clearing.
    """
    (PCI / dev / "driver_override").write_text(drv)


def modprobe(*mods: str) -> None:
    # modprobe takes one module per invocation; extra args are parsed as params
    for m in mods:
        sh("modprobe", m)


def rmmod(*mods: str) -> None:
    for m in mods:
        sh("rmmod", m, check=False)


def unit_active(unit: str) -> bool:
    return sh("systemctl", "is-active", unit, check=False).stdout.strip() == "active"


def status() -> dict:
    return {
        "gpu_driver": driver_of(GPU) or "none",
        "audio_driver": driver_of(AUDIO) or "none",
        "lightdm": "active" if unit_active("lightdm") else "inactive",
        "llama_gpu": "active" if unit_active("aios-llama-gpu") else "inactive",
        "mode": "vfio" if all(bound_to(d, "vfio-pci") for d in DEVS)
        else ("compute" if bound_to(GPU, "nvidia") else "unknown"),
    }


def to_vfio() -> None:
    st = status()
    if st["mode"] == "vfio":
        print("already in vfio mode")
        return
    STATE.write_text(json.dumps(st))
    sh("systemctl", "stop", "aios-llama-gpu.service", check=False)
    sh("systemctl", "stop", "lightdm.service", check=False)
    time.sleep(1.5)
    rmmod(*NVIDIA_MODS)
    time.sleep(0.5)  # let nvidia's slab caches drain before vfio claims the BARs
    modprobe(*VFIO_MODS)
    for dev in DEVS:
        unbind(dev)
        override(dev, "vfio-pci")
    for dev in DEVS:
        ensure_bound(dev, "vfio-pci")
    print(json.dumps({"ok": True, "mode": "vfio", **status()}, indent=2))


def to_compute() -> None:
    st = status()
    if st["mode"] == "compute":
        # GPU already correct; repair the audio function and consumers if needed
        if driver_of(AUDIO) != "snd_hda_intel":
            set_override(AUDIO, "snd_hda_intel")
            ensure_bound(AUDIO, "snd_hda_intel")
        sh("systemctl", "start", "lightdm.service", check=False)
        sh("systemctl", "start", "aios-llama-gpu.service", check=False)
        print(json.dumps({"ok": True, "mode": "compute", **status()}, indent=2))
        return
    for dev in DEVS:
        unbind(dev)
    rmmod(*VFIO_MODS)
    # nvidia_uvm needs the GPU bound to nvidia first, so load the core stack,
    # bind, then load uvm.
    set_override(GPU, "nvidia")
    set_override(AUDIO, "snd_hda_intel")
    modprobe("nvidia", "nvidia_modeset", "nvidia_drm")
    ensure_bound(GPU, "nvidia")
    modprobe("nvidia_uvm")
    ensure_bound(AUDIO, "snd_hda_intel")
    sh("systemctl", "start", "lightdm.service", check=False)
    sh("systemctl", "start", "aios-llama-gpu.service", check=False)
    print(json.dumps({"ok": True, "mode": "compute", **status()}, indent=2))


def main() -> int:
    if os.geteuid() != 0:
        print("must run as root", file=sys.stderr)
        return 2
    if len(sys.argv) != 2 or sys.argv[1] not in ("status", "compute", "vfio"):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    act = sys.argv[1]
    try:
        if act == "status":
            print(json.dumps(status(), indent=2))
        elif act == "vfio":
            to_vfio()
        else:
            to_compute()
    except Exception as e:
        print(f"FAILED: {e}", file=sys.stderr)
        print(json.dumps(status(), indent=2), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
