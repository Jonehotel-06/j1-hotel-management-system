"""Unit & integration tests for zero-paid-SDK DigitalPersona 4500 support.

Covers:
  - ``open_biometrics``: ridge extraction, ISO/IEC 19794-2 FMR encoding &
    interoperability with ``workstation_bridge.iso19794_2.parse_template``,
    rotation/shift-invariant matching, dry/wet/partial robustness, quality
    rejection, and mixed-finger enrollment rejection.
  - ``dp_winusb``: ``uru4000`` frame parsing, LFSR key update & payload
    unscrambling round-trip, polarity inversion, row reuse, truncated buffer
    errors, and no-HTTP-server security guards.
  - ``dp_wbf``: ``ANSI 381`` raw BDB header/record parsing (both packed 38+14 B
    and MSVC 8-byte aligned 40+16 B layouts).
  - ``dp_sdk`` + ``ReaderAgentCore``: 3-tier dispatch (``WINUSB`` / ``WBF`` /
    ``LEGACY_SDK``) with fake ``WinUsbUru4000`` + real ``open_biometrics``,
    end-to-end enrollment + verification through ``ReaderAgentCore``,
    automatic capture-quality retries, non-destructive heartbeat ``ping()``,
    and installer contract checks.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import random
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

AGENT_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = AGENT_DIR.parent
BRIDGE_DIR = REPO_DIR / "workstation_bridge"
sys.path.insert(0, str(AGENT_DIR))
sys.path.insert(0, str(BRIDGE_DIR))

import dp_sdk  # noqa: E402
import dp_wbf  # noqa: E402
import dp_winusb  # noqa: E402
import open_biometrics  # noqa: E402
from agent_core import (  # noqa: E402
    ReaderAgentCore,
    STATE_BUSY,
    STATE_DRIVER_MODE_MISMATCH,
    STATE_NOT_CONNECTED,
    STATE_READY,
)
from agent_store import AgentPaths, AgentStore  # noqa: E402
from iso19794_2 import parse_template  # noqa: E402


def _make_synthetic_finger(
    seed: int,
    *,
    rot_deg: float = 0.0,
    dx: float = 0.0,
    dy: float = 0.0,
    contrast: float = 1.0,
    noise_std: float = 10.0,
    mode: str = "normal",
) -> bytes:
    """Deterministic 384x290 500 DPI finger generator with topological dislocations."""
    w, h = 384, 290
    rng = random.Random(seed)
    core_x = 192.0 + rng.uniform(-16, 16)
    core_y = 145.0 + rng.uniform(-14, 14)
    freq = rng.uniform(0.58, 0.68)
    tilt = rng.uniform(-0.32, 0.32)
    disloc = []
    for _ in range(32):
        ang = rng.uniform(0, 2 * math.pi)
        rad = math.sqrt(rng.uniform(0.05, 0.85))
        px = 192.0 + rad * 112.0 * math.cos(ang)
        py = 145.0 + rad * 92.0 * math.sin(ang)
        disloc.append((px, py, rng.choice([-1.0, 1.0])))

    r_rad = math.radians(rot_deg)
    cr, sr = math.cos(r_rad), math.sin(r_rad)
    cx, cy = 192.0, 145.0
    imp_rng = random.Random(int(seed * 1000 + rot_deg * 17 + dx * 31 + dy * 43))
    warp_ax = imp_rng.uniform(-1.8, 1.8)
    warp_ay = imp_rng.uniform(-1.8, 1.8)

    buf = bytearray(w * h)
    for y in range(h):
        row = y * w
        sy = y - cy - dy
        for x in range(w):
            sx = x - cx - dx
            fx = cx + sx * cr + sy * sr + warp_ax * math.sin(y / 55.0)
            fy = cy - sx * sr + sy * cr + warp_ay * math.sin(x / 65.0)
            ex = (fx - 192.0) / 118.0
            ey = (fy - 145.0) / 104.0
            dist2 = ex * ex + ey * ey
            if dist2 > 1.0:
                val = 232.0 + imp_rng.gauss(0.0, 3.0)
            else:
                envelope = min(1.0, (1.0 - dist2) * 3.5)
                vx = fx - core_x
                vy = fy - core_y
                base_phase = freq * (
                    vx * math.cos(tilt) + vy * math.sin(tilt)
                    + 0.0014 * (vx * vx - vy * vy)
                )
                dphase = 0.0
                for px, py, ch in disloc:
                    dphase += ch * math.atan2(fy - py, fx - px)
                ridge = math.cos(base_phase + dphase)
                val = 152.0 - 66.0 * contrast * envelope * ridge + imp_rng.gauss(0.0, noise_std)
                if mode == "dry":
                    val = 218.0 - (218.0 - val) * 0.44 + (22.0 if imp_rng.random() < 0.04 else 0.0)
                elif mode == "wet":
                    val = 124.0 - (210.0 - val) * 0.62
            buf[row + x] = max(0, min(255, int(round(val))))
    return bytes(buf)


class OpenBiometricsTests(unittest.TestCase):
    def test_iso_19794_2_roundtrip_and_bridge_parser_compat(self):
        raw = _make_synthetic_finger(101)
        minutiae = open_biometrics.extract_minutiae(raw)
        self.assertGreaterEqual(len(minutiae), 18)
        fmd = open_biometrics.encode_iso19794_2_fmd(minutiae, finger_position=2)
        self.assertTrue(fmd.startswith(b"FMR\x00 20\x00"))
        decoded = open_biometrics.decode_fmd(fmd)
        self.assertEqual(len(decoded), len(minutiae))

        bridge_parsed = parse_template(fmd, standard="ISO")
        self.assertGreaterEqual(len(bridge_parsed), 18)
        self.assertEqual(len(bridge_parsed), len(decoded))

    def test_genuine_rotated_and_variant_impressions_vs_impostors(self):
        enroll_scans = [
            open_biometrics.encode_iso19794_2_fmd(
                open_biometrics.extract_minutiae(
                    _make_synthetic_finger(200, rot_deg=deg, dx=dx, dy=dy)
                )
            )
            for deg, dx, dy in [(-6.0, -4.0, -3.0), (0.0, 0.0, 0.0), (6.0, 4.0, 2.0), (11.0, -3.0, 5.0)]
        ]
        template_a = open_biometrics.merge_enrollment_fmds(enroll_scans)
        template_b = open_biometrics.encode_iso19794_2_fmd(
            open_biometrics.extract_minutiae(_make_synthetic_finger(300))
        )
        template_c = open_biometrics.encode_iso19794_2_fmd(
            open_biometrics.extract_minutiae(_make_synthetic_finger(400))
        )

        # Unseen +22 deg rotated genuine probe & dry/wet/partial variants must match
        for kwargs in (
            {"rot_deg": 22.0, "dx": 9.0, "dy": -7.0, "contrast": 0.80},
            {"mode": "dry"},
            {"mode": "wet"},
            {"rot_deg": 6.0, "dx": 45.0, "dy": 26.0},
        ):
            probe = open_biometrics.encode_iso19794_2_fmd(
                open_biometrics.extract_minutiae(_make_synthetic_finger(200, **kwargs))
            )
            s_gen = open_biometrics.compare_fmds(probe, template_a)
            self.assertLessEqual(s_gen, 2_147_483, f"genuine probe {kwargs} failed with score {s_gen}")

            hits = open_biometrics.identify_fmd(probe, [template_b, template_a, template_c], max_threshold=2_147_483)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][0], 1)

    def test_blank_and_smudge_rejected_with_capture_quality(self):
        blank = bytes([245] * (384 * 290))
        with self.assertRaises(open_biometrics.BiometricCaptureError) as ctx:
            open_biometrics.extract_minutiae(blank)
        self.assertEqual(ctx.exception.code, "CAPTURE_QUALITY")

        smudge = bytearray([245] * (384 * 290))
        for y in range(130, 175):
            for x in range(170, 215):
                smudge[y * 384 + x] = 90 if ((x + y) % 8 < 4) else 220
        with self.assertRaises(open_biometrics.BiometricCaptureError) as ctx2:
            open_biometrics.extract_minutiae(bytes(smudge))
        self.assertEqual(ctx2.exception.code, "CAPTURE_QUALITY")

    def test_mixed_finger_enrollment_rejected_while_3_of_4_succeeds(self):
        scans_a = [
            open_biometrics.encode_iso19794_2_fmd(
                open_biometrics.extract_minutiae(_make_synthetic_finger(500, rot_deg=k * 4 - 4))
            )
            for k in range(3)
        ]
        scans_b = [
            open_biometrics.encode_iso19794_2_fmd(
                open_biometrics.extract_minutiae(_make_synthetic_finger(600, rot_deg=k * 4 - 4))
            )
            for k in range(2)
        ]
        for mixed in (
            [scans_a[0], scans_a[1], scans_b[0], scans_b[1]],
            [scans_a[0], scans_b[0], scans_a[1]],
        ):
            with self.assertRaises(open_biometrics.BiometricCaptureError) as ctx:
                open_biometrics.merge_enrollment_fmds(mixed)
            self.assertEqual(ctx.exception.code, "ENROLL_NOT_READY")

        merged = open_biometrics.merge_enrollment_fmds([scans_a[0], scans_a[1], scans_b[0], scans_a[2]])
        self.assertTrue(merged.startswith(b"FMR\x00 20\x00"))


class WinUsbWireAndSecurityTests(unittest.TestCase):
    def test_decode_uru4000_scrambled_frame_roundtrip(self):
        w, h = dp_winusb.IMAGE_WIDTH, dp_winusb.IMAGE_HEIGHT
        expected_pixels = bytearray((x * 3 + y * 5) & 0xFF for y in range(h) for x in range(w))
        # Last byte of an encrypted block is zeroed in uru4000 hardware shift (255-0 = 255)
        expected_pixels[200 * w - 1] = 255
        expected_pixels[h * w - 1] = 255
        # Sensor produces inverted brightness (255 - expected_pixels) before scrambling
        raw_sensor = bytearray(255 - p for p in expected_pixels)

        keys = {1: 0x13572468, 2: 0xCAFEBABE}
        payload = bytearray(raw_sensor)

        def _xorbyte(k: int) -> int:
            return (
                (((k >> 4) & 1) << 0)
                | (((k >> 8) & 1) << 1)
                | (((k >> 11) & 1) << 2)
                | (((k >> 14) & 1) << 3)
                | (((k >> 18) & 1) << 4)
                | (((k >> 21) & 1) << 5)
                | (((k >> 24) & 1) << 6)
                | (((k >> 29) & 1) << 7)
            )

        def _shift_encrypt(plain: bytearray, out: bytearray, start: int, length: int, key: int) -> int:
            end = start + length
            out[start] = 0x5A
            for idx in range(start, end - 1):
                xb = _xorbyte(key)
                key = dp_winusb.lfsr_update_key(key)
                out[idx + 1] = (plain[idx] ^ xb) & 0xFF
            return dp_winusb.lfsr_update_key(key)

        k = _shift_encrypt(raw_sensor, payload, 0, 200 * w, keys[1])
        for _ in range(10 * w):
            k = dp_winusb.lfsr_update_key(k)
        _shift_encrypt(raw_sensor, payload, 210 * w, 80 * w, keys[2])

        header = bytearray(dp_winusb.HEADER_SIZE)
        struct.pack_into("<H", header, 4, h)
        header[6] = 1  # initial key_number at offset 6
        blocks = [
            (dp_winusb.BLOCKF_ENCRYPTED, 200),
            (0x00, 10),
            (dp_winusb.BLOCKF_CHANGE_KEY | dp_winusb.BLOCKF_ENCRYPTED, 80),
        ]
        for i, (flg, nl) in enumerate(blocks):
            header[16 + i * 2] = flg
            header[17 + i * 2] = nl

        decoded = dp_winusb.decode_uru4000_frame(
            bytes(header) + bytes(payload),
            exchange_key=lambda kn: keys[kn],
            invert_polarity=True,
            flip_180=False,
        )
        self.assertEqual(decoded, bytes(expected_pixels))

    def test_decode_uru4000_not_present_block_reuses_source_lines(self):
        w, h = dp_winusb.IMAGE_WIDTH, dp_winusb.IMAGE_HEIGHT
        num_src_lines = 280
        raw_sensor = bytearray([200] * (num_src_lines * w))
        # Vary rows cleanly inside source lines (beyond row0/row1 so dev2 stays < 5000)
        for y in range(2, num_src_lines):
            for x in range(w):
                raw_sensor[y * w + x] = (x + y * 3) & 0xFF
        header = bytearray(dp_winusb.HEADER_SIZE)
        struct.pack_into("<H", header, 4, num_src_lines)
        blocks = [
            (dp_winusb.BLOCKF_NOT_PRESENT | dp_winusb.BLOCKF_NO_KEY_UPDATE, 10),
            (dp_winusb.BLOCKF_NO_KEY_UPDATE, 200),
            (dp_winusb.BLOCKF_NO_KEY_UPDATE, 80),
        ]
        for i, (flg, nl) in enumerate(blocks):
            header[16 + i * 2] = flg
            header[17 + i * 2] = nl
        decoded = dp_winusb.decode_uru4000_frame(
            bytes(header) + bytes(raw_sensor),
            exchange_key=lambda _kn: 0,
            invert_polarity=True,
        )
        self.assertEqual(len(decoded), w * h)
        self.assertEqual(decoded[:10 * w], decoded[10 * w:20 * w])

    def test_decode_rejects_short_or_corrupt_buffers(self):
        with self.assertRaises(dp_winusb.WinUsbError) as ctx:
            dp_winusb.decode_uru4000_frame(b"short", exchange_key=lambda _kn: 0)
        self.assertEqual(ctx.exception.status, "capture_quality")

        bad_hdr = bytearray(dp_winusb.HEADER_SIZE)
        struct.pack_into("<H", bad_hdr, 4, 290)
        with self.assertRaises(dp_winusb.WinUsbError) as ctx2:
            dp_winusb.decode_uru4000_frame(bytes(bad_hdr) + b"\x00" * 100, exchange_key=lambda _kn: 0)
        self.assertEqual(ctx2.exception.status, "capture_quality")

    def test_no_http_servers_or_sockets_in_new_agent_modules(self):
        forbidden = ("http.server", "socketserver", "BaseHTTPRequestHandler", "socket.socket(", ".listen(", ".bind((")
        for name in ("dp_winusb.py", "dp_wbf.py", "open_biometrics.py"):
            source = (AGENT_DIR / name).read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, source, f"{name} must never expose {token}")


class WbfParserTests(unittest.TestCase):
    def test_parse_ansi_381_aligned_and_packed_layouts(self):
        w, h, dpi = 384, 290, 500
        pixels = bytes((i * 13) & 0xFF for i in range(w * h))

        # 1) Standard Windows SDK MSVC 8-byte aligned layout (40 + 16 = 56 bytes header)
        aligned_hdr = struct.pack(
            "<QIIHHHHHHHHBBBBH",
            56 + len(pixels), 0x46495200, 0x30313000,
            0, 0, 0, 0,
            dpi, dpi, dpi, dpi,
            1, 1, 8, 0, 0,
        ).ljust(40, b"\x00")
        aligned_rec = struct.pack("<IHHBBBBBB", 16 + len(pixels), w, h, 2, 1, 1, 80, 0, 0).ljust(16, b"\x00")
        out_px, out_w, out_h, out_dpi = dp_wbf.parse_ansi_381_standard_block(aligned_hdr + aligned_rec + pixels)
        self.assertEqual((out_w, out_h, out_dpi), (w, h, dpi))
        self.assertEqual(out_px, pixels)

        # 2) Tight-packed record layout (40 + 14 bytes) with ScaleUnits=2 (ppcm = 197 -> ~500 dpi)
        ppcm_hdr = struct.pack(
            "<QIIHHHHHHHHBBBBH",
            54 + len(pixels), 0x46495200, 0x30313000,
            0, 0, 0, 0,
            197, 197, 197, 197,
            1, 2, 8, 0, 0,
        ).ljust(40, b"\x00")
        packed_rec14 = struct.pack("<IHHBBBBBB", 14 + len(pixels), w, h, 2, 1, 1, 80, 0, 0)
        out_px2, out_w2, out_h2, out_dpi2 = dp_wbf.parse_ansi_381_standard_block(ppcm_hdr + packed_rec14 + pixels)
        self.assertEqual((out_w2, out_h2, out_dpi2), (w, h, 500))
        self.assertEqual(out_px2, pixels)

        with self.assertRaises(dp_wbf.WbfError):
            dp_wbf.parse_ansi_381_standard_block(b"NOT_FIR")


class ZeroSdkIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict("os.environ", {"JONE_AGENT_ALLOW_PLAIN_STATE": "1"})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()

    def _provisioned_core(self, tmp: Path, sdk_factory, calls: list):
        store = AgentStore(AgentPaths(tmp))
        key_hex = "ab" * 32

        class FakeHttp:
            def __init__(self, _base):
                pass

            def post_json(self, path, body, headers):
                calls.append((path, json.loads(body.decode("utf-8"))))
                if path.endswith("/heartbeat/"):
                    return 200, {"success": True, "data": {"gallery_etag": "g1", "match_threshold": 2_147_483}}
                if path.endswith("/gallery/"):
                    return 200, {"success": True, "data": {"etag": "g1", "templates": self_gallery}}
                return 200, {"success": True, "data": {"verified": True, "staff_id": 7}}

        self_gallery = []
        core = ReaderAgentCore(store=store, sdk_factory=sdk_factory, http_factory=FakeHttp)
        core.provision(reference="RAG-WINUSB", signing_key=key_hex, api_base="https://api.test")
        return core, self_gallery

    def test_dp_sdk_zero_sdk_winusb_enroll_and_identify_end_to_end(self):
        scans = [
            _make_synthetic_finger(777, rot_deg=deg, dx=dx, dy=dy)
            for deg, dx, dy in [(-5.0, -3.0, -2.0), (0.0, 0.0, 0.0), (5.0, 3.0, 2.0), (9.0, -2.0, 4.0)]
        ]
        probe_scan = _make_synthetic_finger(777, rot_deg=21.0, dx=8.0, dy=-6.0, contrast=0.82)
        queue = list(scans) + [bytes([245] * (384 * 290)), probe_scan]  # includes 1 blank retry during identify!

        class FakeWinUsb:
            def __init__(self):
                self.descriptor = dp_winusb.WinUsbDeviceDescriptor(
                    interface_path=r"\\?\usb#vid_05ba&pid_000a#demo",
                    vendor_id=0x05BA,
                    product_id=0x000A,
                    serial="SN-WINUSB-4500",
                    firmware="0103/001a",
                )
                self._open = True
                self.pings = 0

            def is_open(self):
                return self._open

            def ping(self):
                self.pings += 1
                return self._open

            def finger_detected(self):
                return False

            def capture(self, *, timeout_ms=15000, on_phase=None):
                if on_phase:
                    on_phase("waiting_finger")
                    on_phase("finger_detected")
                    on_phase("captured")
                return queue.pop(0)

            def close(self):
                self._open = False

        fake_dev = FakeWinUsb()
        calls = []

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dp_sdk, "IS_WINDOWS", True), \
             mock.patch.object(dp_sdk, "_load_sdk_libraries", return_value=(None, None, "", ["dpfpdd.dll", "dpfj.dll"], "missing", None)), \
             mock.patch.object(dp_sdk, "inspect_usb_and_services", return_value={
                 "usb_present": True, "instances": ["USB\\VID_05BA&PID_000A\\SN1"],
                 "driver_service": "WinUSB", "service_running": True, "service_name": "WinUSB", "problem_code": 0,
             }), \
             mock.patch.object(dp_winusb.WinUsbUru4000, "open_first", return_value=(fake_dev, "")):
            core, gallery = self._provisioned_core(Path(td), dp_sdk.DpSdk, calls)
            st = core.device_state()
            self.assertEqual(st["device_status"], STATE_READY)
            self.assertEqual(st["driver_mode"], "WINUSB")
            self.assertTrue(st["reader_ready"])
            self.assertEqual(st["device_serial"], "SN-WINUSB-4500")

            # Subsequent heartbeat uses ping() without reopening
            core.device_state()
            self.assertGreaterEqual(fake_dev.pings, 1)

            # Enroll 4 scans via real open_biometrics merger
            res_enroll = core.enroll(session_token="S-ENROLL", staff_id=7, finger_position="RIGHT_INDEX")
            self.assertTrue(res_enroll["verified"])
            enroll_call = [p for path, p in calls if path.endswith("/enroll/")][0]
            enrolled_fmd = base64.b64decode(enroll_call["fmd"])
            self.assertTrue(enrolled_fmd.startswith(b"FMR\x00 20\x00"))
            self.assertEqual(enroll_call["views"], 4)

            # Put enrolled template into server gallery and run identify (which first hits 1 blank -> retries -> matches!)
            gallery.append({"staff_id": 7, "template_id": 99, "fmd": enroll_call["fmd"]})
            res_id = core.identify(session_token="S-ID", action="CLOCK_IN")
            self.assertTrue(res_id["verified"])
            id_call = [p for path, p in calls if path.endswith("/identify/")][0]
            self.assertEqual(len(id_call["candidates"]), 1)
            self.assertEqual(id_call["candidates"][0]["staff_id"], 7)
            self.assertLessEqual(id_call["candidates"][0]["score"], 2_147_483)
            core.close()

    def test_wbf_fallback_denied_maps_to_driver_mode_mismatch(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dp_sdk, "IS_WINDOWS", True), \
             mock.patch.object(dp_sdk, "_load_sdk_libraries", return_value=(None, None, "", ["dpfpdd.dll", "dpfj.dll"], "missing", None)), \
             mock.patch.object(dp_sdk, "inspect_usb_and_services", return_value={
                 "usb_present": True, "instances": ["USB\\VID_05BA&PID_000A\\SN1"],
                 "driver_service": "WUDFRd", "service_running": True, "service_name": "WbioSrvc", "problem_code": 0,
             }), \
             mock.patch.object(dp_wbf.WbfCaptureDevice, "try_open", return_value=(None, "WBF denied raw capture (E_ACCESSDENIED). Switch to WinUSB.")):
            core, _ = self._provisioned_core(Path(td), dp_sdk.DpSdk, [])
            st = core.device_state()
            self.assertEqual(st["device_status"], STATE_DRIVER_MODE_MISMATCH)
            self.assertEqual(st["driver_mode"], "WBF")
            self.assertFalse(st["reader_ready"])
            self.assertTrue(st["sdk_available"])
            self.assertIn("WinUSB", st["detail"])
            core.close()

    def test_winusb_busy_and_unplug_states(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dp_sdk, "IS_WINDOWS", True), \
             mock.patch.object(dp_sdk, "_load_sdk_libraries", return_value=(None, None, "", ["dpfpdd.dll", "dpfj.dll"], "missing", None)), \
             mock.patch.object(dp_sdk, "inspect_usb_and_services", return_value={
                 "usb_present": True, "instances": ["USB\\VID_05BA&PID_000A\\SN1"],
                 "driver_service": "WinUSB", "service_running": True, "service_name": "WinUSB", "problem_code": 0,
             }), \
             mock.patch.object(dp_winusb.WinUsbUru4000, "open_first", return_value=(None, "The DigitalPersona 4500 is held open by another process.")):
            core, _ = self._provisioned_core(Path(td), dp_sdk.DpSdk, [])
            st = core.device_state()
            self.assertEqual(st["device_status"], STATE_BUSY)
            self.assertFalse(st["reader_ready"])
            core.close()

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dp_sdk, "IS_WINDOWS", True), \
             mock.patch.object(dp_sdk, "_load_sdk_libraries", return_value=(None, None, "", ["dpfpdd.dll", "dpfj.dll"], "missing", None)), \
             mock.patch.object(dp_sdk, "inspect_usb_and_services", return_value={
                 "usb_present": False, "instances": [], "driver_service": "", "service_running": None, "service_name": "", "problem_code": None,
             }):
            core, _ = self._provisioned_core(Path(td), dp_sdk.DpSdk, [])
            st = core.device_state()
            self.assertEqual(st["device_status"], STATE_NOT_CONNECTED)
            self.assertFalse(st["reader_ready"])
            self.assertTrue(st["sdk_available"])
            core.close()

    def test_installer_copies_all_zero_sdk_modules_and_binds_winusb(self):
        ps1 = (AGENT_DIR / "install_reader_agent.ps1").read_text(encoding="utf-8")
        for mod in ("dp_winusb.py", "dp_wbf.py", "open_biometrics.py", "dp_sdk.py", "agent_core.py"):
            self.assertIn(mod, ps1)
        self.assertIn("--bind-winusb", ps1)
        self.assertIn("--result-file", ps1)
        self.assertIn("*._pth", ps1)
        bat = (AGENT_DIR / "install_reader_agent.bat").read_text(encoding="utf-8")
        self.assertIn("-AllowPythonDownload", bat)
        uninst = (AGENT_DIR / "uninstall_reader_agent.ps1").read_text(encoding="utf-8")
        self.assertIn("--revert-winusb", uninst)

    def test_dp_winusb_cli_writes_result_file_on_failure(self):
        with tempfile.TemporaryDirectory() as td:
            res_path = Path(td) / "result.json"
            rc = dp_winusb.main(["--bind-winusb", "--result-file", str(res_path)])
            self.assertEqual(rc, 1)
            payload = json.loads(res_path.read_text(encoding="utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "SDK_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
