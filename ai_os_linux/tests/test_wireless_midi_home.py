#!/mnt/nvme-fast/venvs/compute/bin/python
"""Unit & loopback integration tests for Wireless MIDI Bridge and Google Home Matter Orchestrator.

Run: /mnt/nvme-fast/venvs/compute/bin/python -m unittest tests.test_wireless_midi_home -v
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/home/mknuteson/AI_OS")

import aios_home_orchestrator as home  # noqa: E402
import aios_wireless_midi as wmidi  # noqa: E402


def _free_udp_triplet() -> tuple[int, int]:
    """Find a free (control_port, udp_port) where control_port and control_port+1 are both unbound."""
    for base in range(38100, 39900, 4):
        socks = []
        try:
            for p in (base, base + 1, base + 2):
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.bind(("127.0.0.1", p))
                socks.append(s)
            return base, base + 2
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("No free UDP ports found")


class TestWirelessMidiCodec(unittest.TestCase):
    def test_unescape_avahi_utf8(self):
        self.assertEqual(wmidi.unescape_avahi(r"Matthew\226\128\153s\032Office"), "Matthew\u2019s Office")
        self.assertEqual(wmidi.unescape_avahi(r"Google\032Nest\032Hub"), "Google Nest Hub")

    def test_applemidi_control_roundtrip(self):
        inv = wmidi.build_applemidi_invitation(wmidi.CMD_INVITATION, 0x11223344, 0xAABBCCDD, "Studio-Node")
        parsed = wmidi.parse_applemidi_control(inv)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["cmd"], "IN")
        self.assertEqual(parsed["token"], 0x11223344)
        self.assertEqual(parsed["ssrc"], 0xAABBCCDD)
        self.assertEqual(parsed["name"], "Studio-Node")

        ck = wmidi.build_applemidi_sync(0x12345678, 1, 1000, 1050, 0)
        ckp = wmidi.parse_applemidi_control(ck)
        self.assertEqual(ckp["cmd"], "CK")
        self.assertEqual(ckp["count"], 1)
        self.assertEqual(ckp["ts1"], 1000)
        self.assertEqual(ckp["ts2"], 1050)

    def test_rtpmidi_short_and_long_packets(self):
        # Short header (<16 bytes)
        msgs = [bytes([0x90, 60, 100]), bytes([0x90, 64, 96])]
        pkt = wmidi.build_rtpmidi_packet(42, 99999, 0xCAFEBABE, msgs)
        dec = wmidi.parse_rtpmidi_packet(pkt)
        self.assertEqual(dec["seq"], 42)
        self.assertEqual(dec["ssrc"], 0xCAFEBABE)
        self.assertEqual(dec["messages"], msgs)

        # Long header (>=16 bytes)
        chord = [bytes([0x90, 48 + i, 80]) for i in range(8)]
        pkt_long = wmidi.build_rtpmidi_packet(43, 100000, 0xCAFEBABE, chord)
        dec_long = wmidi.parse_rtpmidi_packet(pkt_long)
        self.assertEqual(dec_long["messages"], chord)

    def test_raw_midi_running_status_parser(self):
        # Running status 0x90 followed by two notes, plus realtime clock 0xF8 interleaved
        stream = bytes([0x90, 60, 90, 0xF8, 64, 85, 0xB0, 64, 127])
        msgs = wmidi.parse_raw_midi_bytes(stream)
        self.assertEqual(msgs, [bytes([0x90, 60, 90]), bytes([0x90, 64, 85]), bytes([0xB0, 64, 127])])


class TestWirelessMidiLoopbackSession(unittest.TestCase):
    def test_two_peer_rtpmidi_handshake_and_bidirectional_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1_ctrl, p1_udp = _free_udp_triplet()
            p2_ctrl, p2_udp = _free_udp_triplet()
            if p2_ctrl == p1_ctrl:
                p2_ctrl += 4
                p2_udp += 4

            b1 = wmidi.WirelessMidiBridge("Peer-A", p1_ctrl, p1_udp, Path(tmp) / "a.json", enable_mdns=False)
            b2 = wmidi.WirelessMidiBridge("Peer-B", p2_ctrl, p2_udp, Path(tmp) / "b.json", enable_mdns=False)
            rx_a: list[bytes] = []
            rx_b: list[bytes] = []
            ev_b = threading.Event()
            ev_a = threading.Event()
            b1.register_inbound_callback(lambda m, _meta: (rx_a.append(m), ev_a.set()))
            b2.register_inbound_callback(lambda m, _meta: (rx_b.append(m), ev_b.set()))

            try:
                self.assertTrue(b1.start()["ok"])
                self.assertTrue(b2.start()["ok"])
                res = b1.connect_rtp_peer("127.0.0.1", p2_ctrl, name="Peer-B")
                self.assertTrue(res["ok"])

                # Wait for 2-stage IN/OK handshake on control + data ports
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    st1 = b1.get_status()
                    st2 = b2.get_status()
                    if st1["rtp_peers"] and st1["rtp_peers"][0]["ready"] and st2["rtp_peers"] and st2["rtp_peers"][0]["ready"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(b1.get_status()["rtp_peers"][0]["ready"])
                self.assertTrue(b2.get_status()["rtp_peers"][0]["ready"])

                # Peer-A -> Peer-B Note On
                sent = b1.broadcast_midi(bytes([0x90, 60, 104]))
                self.assertEqual(sent, 1)
                self.assertTrue(ev_b.wait(timeout=2.0))
                self.assertIn(bytes([0x90, 60, 104]), rx_b)

                # Peer-B -> Peer-A Sustain CC 64
                sent2 = b2.broadcast_midi(bytes([0xB0, 64, 127]))
                self.assertEqual(sent2, 1)
                self.assertTrue(ev_a.wait(timeout=2.0))
                self.assertIn(bytes([0xB0, 64, 127]), rx_a)
            finally:
                b1.stop()
                b2.stop()

    def test_pico2w_raw_udp_hello_and_midi(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, udp_port = _free_udp_triplet()
            bridge = wmidi.WirelessMidiBridge("Hub", ctrl, udp_port, Path(tmp) / "u.json", enable_mdns=False)
            rx: list[tuple[bytes, dict]] = []
            got = threading.Event()
            bridge.register_inbound_callback(lambda m, meta: (rx.append((m, meta)), got.set()))
            client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            client.settimeout(2.0)
            try:
                self.assertTrue(bridge.start()["ok"])
                hello = b"AIOS-MIDI-HELLO:" + json.dumps({"name": "Pico2W-Test", "board": "pico2w"}).encode("utf-8")
                client.sendto(hello, ("127.0.0.1", udp_port))
                ack, _ = client.recvfrom(512)
                self.assertTrue(ack.startswith(b"AIOS-MIDI-ACK:"))

                client.sendto(bytes([0x90, 67, 88]), ("127.0.0.1", udp_port))
                self.assertTrue(got.wait(timeout=2.0))
                self.assertEqual(rx[0][0], bytes([0x90, 67, 88]))
                self.assertEqual(rx[0][1]["peer"], "Pico2W-Test")

                # Broadcast back to Pico 2 W
                self.assertEqual(bridge.broadcast_midi(bytes([0x80, 67, 0])), 1)
                back, _ = client.recvfrom(512)
                self.assertEqual(back, bytes([0x80, 67, 0]))
            finally:
                client.close()
                bridge.stop()


class TestMatterAndCastCodecs(unittest.TestCase):
    def test_matter_standard_manual_code_34970112332(self):
        # Matter 1.0 specification standard example manual pairing code
        d = home.decode_matter_setup_code("3497-011-2332")
        self.assertTrue(d["ok"])
        self.assertEqual(d["kind"], "manual")
        self.assertTrue(d["checksum_valid"])
        self.assertEqual(d["passcode"], 20202021)
        self.assertEqual(d["short_discriminator"], 15)

    def test_matter_standard_qr_code(self):
        # Matter specification standard QR example (VID=0xFFF1, PID=0x8000, Disc=3840, Passcode=20202021)
        d = home.decode_matter_setup_code("MT:Y.K9042C00KA0648G00")
        self.assertTrue(d["ok"])
        self.assertEqual(d["kind"], "qr")
        self.assertEqual(d["vendor_id"], 0xFFF1)
        self.assertEqual(d["product_id"], 0x8000)
        self.assertEqual(d["discriminator"], 3840)
        self.assertEqual(d["passcode"], 20202021)

    def test_matter_bad_code_rejected(self):
        self.assertFalse(home.decode_matter_setup_code("not-a-code")["ok"])

    def test_cast_v2_protobuf_roundtrip(self):
        framed = home.encode_cast_message(
            "sender-test",
            "receiver-0",
            "urn:x-cast:com.google.cast.receiver",
            {"type": "GET_STATUS", "requestId": 7},
        )
        length = int.from_bytes(framed[:4], "big")
        self.assertEqual(length, len(framed) - 4)
        dec = home.decode_cast_message(framed[4:])
        self.assertEqual(dec["source_id"], "sender-test")
        self.assertEqual(dec["destination_id"], "receiver-0")
        self.assertEqual(dec["namespace"], "urn:x-cast:com.google.cast.receiver")
        self.assertEqual(dec["payload"]["requestId"], 7)


class TestHomeOrchestratorLogic(unittest.TestCase):
    def test_scenes_crud_execution_and_midi_triggers(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch = home.HomeOrchestrator(state_path=Path(tmp) / "state.json", clips_dir=Path(tmp) / "clips")
            # Scene upsert & list
            up = orch.upsert_scene(
                {
                    "id": "test-scene",
                    "name": "Test Scene",
                    "steps": [{"type": "cast_volume", "target": "192.168.8.129", "level": 40}],
                }
            )
            self.assertTrue(up["ok"])
            self.assertTrue(any(s["id"] == "test-scene" for s in orch.list_scenes()))

            # Execute scene with mocked Cast call
            with mock.patch.object(home, "cast_set_volume", return_value={"ok": True, "volume_pct": 40, "muted": False}) as mvol:
                res = orch.run_scene("test-scene")
                self.assertTrue(res["ok"])
                mvol.assert_called_once()

            # MIDI trigger rule: disabled by default -> no fire; enable -> fires once & respects cooldown
            trig = orch.update_midi_trigger(
                "trig-test",
                {"name": "Test Trigger", "enabled": False, "match": {"type": "cc", "control": 16, "min_value": 64}, "scene_id": "test-scene", "cooldown_sec": 60},
            )
            self.assertTrue(trig["ok"])
            self.assertEqual(orch.handle_midi_event({"type": "cc", "control": 16, "value": 127}), [])

            orch.update_midi_trigger("trig-test", {"enabled": True})
            with mock.patch.object(orch, "run_scene", return_value={"ok": True}):
                fired1 = orch.handle_midi_event({"type": "cc", "control": 16, "value": 127})
                fired2 = orch.handle_midi_event({"type": "cc", "control": 16, "value": 127})
                self.assertEqual(fired1, ["test-scene"])
                self.assertEqual(fired2, [])  # cooldown active

            # TTS clip path traversal guard
            (Path(tmp) / "clips" / "0123456789abcdef01234567.wav").write_bytes(b"RIFF")
            self.assertIsNotNone(orch.get_tts_clip_path("0123456789abcdef01234567.wav"))
            self.assertIsNone(orch.get_tts_clip_path("../state.json"))
            self.assertIsNone(orch.get_tts_clip_path("bad.wav"))

            # Scene deletion
            self.assertTrue(orch.delete_scene("test-scene")["ok"])


if __name__ == "__main__":
    unittest.main()
