"""USCSS Nostromo // MU-TH-UR 6000 — Main Server Loader & HTTP Runtime."""

from __future__ import annotations

import argparse
import http.server
import socket
import sys

import aios_wireless_midi

from muthur import CORP, DECK_MANIFEST, INTERFACE_CODE, MAINFRAME, VESSEL
from muthur.core.router import CockpitHandler, route_inventory_by_deck
from muthur.core.runtime import auth

_LOADED = False


def load_all_decks() -> list[str]:
    """Import every MU-TH-UR operational deck module to register all HTTP routes."""
    global _LOADED
    if _LOADED:
        return [d["id"] for d in DECK_MANIFEST]

    # Order matters only for explicit helper imports (comms & crew_studio before bridge)
    import muthur.core.routes  # noqa: F401
    import muthur.comms.routes  # noqa: F401
    import muthur.crew_studio.routes  # noqa: F401
    import muthur.bridge.routes  # noqa: F401
    import muthur.pty_console.routes  # noqa: F401
    import muthur.cargo_stash.routes  # noqa: F401
    import muthur.lab_rea.routes  # noqa: F401
    import muthur.synth_piano.routes  # noqa: F401
    import muthur.habitat_iot.routes  # noqa: F401
    import muthur.telemetry_hmi.routes  # noqa: F401
    import muthur.media_forge.routes  # noqa: F401
    import muthur.cloud_google.routes  # noqa: F401

    _LOADED = True
    return [d["id"] for d in DECK_MANIFEST]


class DualStackHTTPServer(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class V4Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main(argv: list[str] | None = None) -> int:
    load_all_decks()
    p = argparse.ArgumentParser(description=f"{VESSEL} // {MAINFRAME} ({INTERFACE_CODE}) Server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8100)
    args = p.parse_args(argv)

    # Start Wireless MIDI Bridge (RTP-MIDI UDP :5004/:5005 + Raw UDP :5006 + Avahi _apple-midi._udp)
    try:
        import aios_home_orchestrator

        wmidi = aios_wireless_midi.get_bridge(auto_start=True)
        wmidi.register_inbound_callback(
            lambda raw, _meta: aios_home_orchestrator.get_orchestrator().handle_midi_event(
                aios_wireless_midi.decode_midi_event(raw) or {}
            )
        )
    except Exception as exc:
        print(f"[muthur] Wireless MIDI bridge startup warning: {exc}", file=sys.stderr, flush=True)

    srv_cls = DualStackHTTPServer if ":" in args.host else V4Server
    srv = srv_cls((args.host, args.port), CockpitHandler)
    shown_host = f"[{args.host}]" if ":" in args.host else args.host
    inv = route_inventory_by_deck()
    total_routes = sum(len(v) for v in inv.values())
    print(
        f"[{VESSEL} // {MAINFRAME} // {CORP}] online at http://{shown_host}:{args.port} "
        f"(decks={len(DECK_MANIFEST)}, routes={total_routes}, lan_policy={auth.LAN_POLICY}, "
        f"service_token={'set' if auth.SERVICE_TOKEN else 'unset'})",
        flush=True,
    )
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
