# workstation_agent/tests/test_fingerprint_repair.py
"""Regression tests for the DigitalPersona 4500 repair.

These run on any OS with fake vendor libraries. They prove the binding shape,
readiness rules, single-owner capture, quality handling, and enrolment flow.
They do NOT prove a physical scan; that requires the Windows hardware gate in
HARDWARE_VERIFICATION.md.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT_DIR))

import dp_sdk  # noqa: E402
from agent_core import (  # noqa: E402
    AgentError, ReaderAgentCore, STATE_READY, STATE_SDK_UNAVAILABLE, STATE_NOT_CONNECTED,
)
from agent_store import AgentPaths, AgentStore  # noqa: E402


class VendorAbiTests(unittest.TestCase):
    def test_device_info_is_a_contiguous_array_not_pointer_array(self):
        # The C header declares DPFPDD_DEV_INFO dev_infos[]; the old binding
        # used POINTER(POINTER(...)) and corrupted enumeration.
        self.assertEqual(dp_sdk._DPFPDD_DEV_INFO._fields_[0][0], "size")
        self.assertEqual(dp_sdk._DPFPDD_DEV_INFO._fields_[1][1], ctypes.c_char * 1024)
        sdk = dp_sdk.DpSdk()

        class FakeDD:
            def dpfpdd_query_devices(self, count_ptr, array_ptr):
                if array_ptr is None:
                    count_ptr._obj.value = 1
                    return dp_sdk.DPFPDD_OK
                info = array_ptr[0]
                info.size = ctypes.sizeof(dp_sdk._DPFPDD_DEV_INFO)
                info.name = b"\\\\?\\usb#vid_05ba&pid_000a#reader"
                info.descr.vendor_name = b"DigitalPersona"
                info.descr.product_name = b"U.are.U 4500"
                info.descr.serial_num = b"SER-4500"
                info.id.vendor_id = 0x05BA
                info.id.product_id = 0x000A
                info.ver.fw_ver.major = 1
                info.ver.fw_ver.minor = 3
                return dp_sdk.DPFPDD_OK

        sdk._dd = FakeDD()
        devices = sdk.query_devices()
        self.assertEqual(len(devices), 1)
        self.assertTrue(devices[0].is_4500)
        self.assertEqual(devices[0].serial, "SER-4500")
        self.assertEqual(devices[0].firmware, "1.3.0")

    def test_quality_bits_match_vendor_header(self):
        self.assertEqual(dp_sdk.DPFPDD_QUALITY_TIMED_OUT, 1)
        self.assertEqual(dp_sdk.DPFPDD_QUALITY_CANCELED, 1 << 1)
        self.assertEqual(dp_sdk.DPFPDD_QUALITY_NO_FINGER, 1 << 2)
        self.assertIn("no finger", dp_sdk._quality_message(dp_sdk.DPFPDD_QUALITY_NO_FINGER))
        self.assertIn("cleaning", dp_sdk._quality_message(1 << 15))

    def test_open_uses_exclusive_priority_when_available(self):
        sdk = dp_sdk.DpSdk()
        calls = {}

        class FakeDD:
            def dpfpdd_open_ext(self, name, priority, pdev):
                calls["priority"] = int(priority.value)
                pdev._obj.value = 123
                return dp_sdk.DPFPDD_OK

            def dpfpdd_close(self, dev):
                return dp_sdk.DPFPDD_OK

            def dpfpdd_set_parameter(self, dev, parm, size, buf):
                calls["finger_detect_parm"] = int(parm.value)
                return dp_sdk.DPFPDD_OK

        sdk._dd = FakeDD()
        sdk.status = lambda: {"status": dp_sdk.DPFPDD_STATUS_READY, "finger_detected": False, "rc": 0}
        sdk.capabilities = lambda: {"can_capture_image": True, "resolutions": [500], "rc": 0}
        report = dp_sdk.SdkReport(sdk_available=True)
        device = dp_sdk.DeviceInfo(name="reader", vendor_id=0x05BA, product_id=0x000A)
        sdk._try_open(device, report)
        self.assertEqual(calls["priority"], dp_sdk.DPFPDD_PRIORITY_EXCLUSIVE)
        self.assertEqual(calls["finger_detect_parm"], dp_sdk.DPFPDD_PARMID_FINGERDETECT_ENABLE)
        self.assertTrue(report.reader_open)
        self.assertTrue(report.reader_ready)


def _callback_data(*, success=1, quality=0, image=b"\x11" * 16, width=4, height=4, dpi=500, bpp=8, error=0):
    data = dp_sdk._DPFPDD_CAPTURE_CALLBACK_DATA_0()
    data.size = ctypes.sizeof(data)
    data.error = error
    data.capture_parm.size = ctypes.sizeof(dp_sdk._DPFPDD_CAPTURE_PARAM)
    data.capture_result.size = ctypes.sizeof(dp_sdk._DPFPDD_CAPTURE_RESULT)
    data.capture_result.success = success
    data.capture_result.quality = quality
    data.capture_result.info.size = ctypes.sizeof(dp_sdk._DPFPDD_IMAGE_INFO)
    data.capture_result.info.width = width
    data.capture_result.info.height = height
    data.capture_result.info.res = dpi
    data.capture_result.info.bpp = bpp
    buf = ctypes.create_string_buffer(image, len(image))
    data.image_size = len(image)
    data.image_data = ctypes.cast(buf, ctypes.c_void_p)
    data._keep_image = buf  # keep alive for the callback
    return data


class FakeAsyncDD:
    def __init__(self, data):
        self.data = data
        self.cancelled = 0

    def dpfpdd_capture_async(self, dev, param, context, callback):
        callback(None, 0, ctypes.sizeof(self.data), ctypes.byref(self.data))
        return dp_sdk.DPFPDD_OK

    def dpfpdd_cancel(self, dev):
        self.cancelled += 1
        return dp_sdk.DPFPDD_OK


class CaptureTests(unittest.TestCase):
    def _sdk(self, data):
        sdk = dp_sdk.DpSdk()
        sdk._dd = FakeAsyncDD(data)
        sdk._dev = ctypes.c_void_p(1)
        sdk.status = lambda: {"status": dp_sdk.DPFPDD_STATUS_READY, "finger_detected": False, "rc": 0}
        return sdk

    def test_single_pass_async_capture_returns_image_only_after_success(self):
        sdk = self._sdk(_callback_data())
        phases = []
        capture = sdk.capture(timeout_ms=1000, on_phase=phases.append)
        self.assertEqual(capture.width, 4)
        self.assertEqual(capture.height, 4)
        self.assertEqual(capture.dpi, 500)
        self.assertEqual(len(capture.image), 16)
        self.assertIn("waiting_finger", phases)
        self.assertIn("captured", phases)

    def test_no_finger_quality_is_timeout_not_success(self):
        sdk = self._sdk(_callback_data(success=0, quality=dp_sdk.DPFPDD_QUALITY_NO_FINGER, image=b""))
        with self.assertRaises(dp_sdk.SdkError) as caught:
            sdk.capture(timeout_ms=1000)
        self.assertEqual(caught.exception.status, "capture_timeout")

    def test_bad_quality_is_rejected_even_if_success_flag_is_wrong(self):
        sdk = self._sdk(_callback_data(success=1, quality=1 << 15))
        with self.assertRaises(dp_sdk.SdkError) as caught:
            sdk.capture(timeout_ms=1000)
        self.assertEqual(caught.exception.status, "capture_quality")
        self.assertIn("cleaning", caught.exception.message)

    def test_invalid_image_buffer_is_not_a_capture(self):
        sdk = self._sdk(_callback_data(image=b"\x00", width=4, height=4))
        with self.assertRaises(dp_sdk.SdkError) as caught:
            sdk.capture(timeout_ms=1000)
        self.assertEqual(caught.exception.code, "CAPTURE_FAILED")

    def test_second_concurrent_capture_is_busy(self):
        sdk = self._sdk(_callback_data())
        self.assertTrue(sdk._capture_lock.acquire(blocking=False))
        try:
            with self.assertRaises(dp_sdk.SdkError) as caught:
                sdk.capture(timeout_ms=1000)
            self.assertEqual(caught.exception.status, "busy")
        finally:
            sdk._capture_lock.release()


class FakeFj:
    def __init__(self):
        self.enrollment = []
        self.started = False
        self.finished = False

    def dpfj_identify(self, fmd1_type, fmd1, fmd1_size, view, fmds_type, count, fmds, sizes,
                      threshold, candidate_cnt, candidates):
        # Return the second gallery entry as the only candidate.
        candidate_cnt._obj.value = 1
        candidates[0].size = ctypes.sizeof(dp_sdk._DPFJ_CANDIDATE)
        candidates[0].fmd_idx = 1
        candidates[0].view_idx = 0
        return dp_sdk.DPFJ_SUCCESS

    def dpfj_compare(self, *args):
        args[-1]._obj.value = 900_000
        return dp_sdk.DPFJ_SUCCESS

    def dpfj_start_enrollment(self, fmt):
        self.started = True
        return dp_sdk.DPFJ_SUCCESS

    def dpfj_add_to_enrollment(self, fmt, fmd, size, view):
        self.enrollment.append(bytes(fmd[: int(size.value)]))
        return dp_sdk.DPFJ_SUCCESS if len(self.enrollment) >= 3 else dp_sdk.DPFJ_E_MORE_DATA

    def dpfj_create_enrollment_fmd(self, buffer, size_ptr):
        payload = b"E" * 200
        ctypes.memmove(buffer, payload, len(payload))
        size_ptr._obj.value = len(payload)
        return dp_sdk.DPFJ_SUCCESS

    def dpfj_finish_enrollment(self):
        self.finished = True
        return dp_sdk.DPFJ_SUCCESS


class MatcherAndEnrollmentTests(unittest.TestCase):
    def test_identify_maps_vendor_candidate_index_to_staff_and_score(self):
        sdk = dp_sdk.DpSdk()
        sdk._fj = FakeFj()
        gallery = [(10, b"A" * 100), (20, b"B" * 100), (30, b"C" * 100)]
        matches = sdk.identify(b"probe", gallery, threshold=2_147_483)
        self.assertEqual(matches, [(20, 900_000)])

    def test_incremental_enrollment_stops_when_vendor_says_ready(self):
        sdk = dp_sdk.DpSdk()
        fj = FakeFj()
        sdk._fj = fj
        fmd = sdk.enrollment_fmd([b"1" * 100, b"2" * 100, b"3" * 100, b"4" * 100])
        self.assertEqual(len(fj.enrollment), 3)
        self.assertTrue(fj.finished)
        self.assertEqual(len(fmd), 200)


class ReadinessStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jone-repair-test-")
        self.addCleanup(self.tmp.cleanup)
        os.environ["JONE_AGENT_ALLOW_PLAIN_STATE"] = "1"
        self.addCleanup(os.environ.pop, "JONE_AGENT_ALLOW_PLAIN_STATE", None)
        self.paths = AgentPaths(Path(self.tmp.name)).ensure()
        self.store = AgentStore(self.paths)
        self.logger = logging.getLogger("jone.reader.agent.repair-test")
        self.logger.addHandler(logging.NullHandler())

    def _core(self, sdk):
        core = ReaderAgentCore(store=self.store, sdk_factory=lambda: sdk, logger=self.logger)
        core.provision(reference="RAG-1", signing_key="ab" * 32, api_base="https://api.test")
        return core

    def test_usb_or_enumerated_device_alone_is_not_ready(self):
        class Report:
            sdk_available = True
            usb_present = True
            devices = [object()]
            reader_ready = False
            reader_open = False
            reader_initialized = True
            driver_mode = "UNKNOWN"
            detail = "SDK enumerated the reader but could not open it."
            init_rc = 0

            def as_dict(self):
                return {"sdk_available": True, "usb_present": True, "reader_ready": False,
                        "reader_open": False, "driver_mode": "UNKNOWN"}

        class Sdk:
            report = Report()
            def load(self): return self.report
            def refresh_status(self): return self.report
            def close(self): pass

        core = self._core(Sdk())
        state = core.device_state()
        self.assertNotEqual(state["device_status"], STATE_READY)
        self.assertFalse(state["reader_ready"])
        with self.assertRaises(AgentError):
            core.ensure_ready()

    def test_missing_sdk_is_reported_as_sdk_unavailable_not_driver_mismatch(self):
        class Sdk:
            def load(self):
                raise dp_sdk.SdkError("SDK_UNAVAILABLE", "dpfpdd.dll/dpfj.dll not found", status="sdk_unavailable")

        core = self._core(Sdk())
        state = core.device_state()
        self.assertEqual(state["device_status"], STATE_SDK_UNAVAILABLE)

    def test_disconnect_resets_sdk_and_reconnect_can_become_ready(self):
        class Report:
            def __init__(self, connected):
                self.sdk_available = True
                self.usb_present = connected
                self.devices = [dp_sdk.DeviceInfo(name="r", serial="S", product="U.are.U 4500",
                                                  vendor_id=0x05BA, product_id=0x000A)] if connected else []
                self.reader_ready = connected
                self.reader_open = connected
                self.reader_initialized = connected
                self.driver_mode = "LEGACY_SDK" if connected else "UNKNOWN"
                self.detail = "ready" if connected else "unplugged"
                self.init_rc = 0

            def as_dict(self):
                return {"sdk_available": True, "usb_present": self.usb_present,
                        "reader_ready": self.reader_ready, "reader_open": self.reader_open,
                        "driver_mode": self.driver_mode}

        class Sdk:
            def __init__(self):
                self.connected = True
                self.closed = False
                self.report = Report(True)
            def load(self): return self.report
            def refresh_status(self):
                self.report = Report(self.connected)
                return self.report
            def close(self): self.closed = True
            def shutdown(self): self.closed = True

        sdk = Sdk()
        core = self._core(sdk)
        self.assertEqual(core.device_state()["device_status"], STATE_READY)
        sdk.connected = False
        self.assertEqual(core.device_state()["device_status"], STATE_NOT_CONNECTED)
        self.assertTrue(sdk.closed)
        sdk.connected = True
        self.assertEqual(core.device_state()["device_status"], STATE_READY)


class InstallerContractTests(unittest.TestCase):
    """Static guards for the installer failures found in the root-cause audit."""

    def setUp(self):
        self.installer = (AGENT_DIR / "install_reader_agent.ps1").read_text(encoding="utf-8")
        self.bat = (AGENT_DIR / "install_reader_agent.bat").read_text(encoding="utf-8")

    def test_installer_never_claims_background_success_unconditionally(self):
        self.assertNotIn("Reader agent is running in the background", self.installer)
        self.assertIn("reader_ready", self.installer)
        self.assertIn("exit 3", self.installer)
        self.assertIn("INSTALL INCOMPLETE", self.installer)

    def test_installer_does_not_select_python_3_14_and_prefers_isolated_runtime(self):
        self.assertIn("$probe.minor -gt 13", self.installer)
        self.assertIn("python-3.12.10-embed-amd64.zip", self.installer)
        self.assertIn("runtime", self.installer)
        self.assertIn("SHA-256 mismatch", self.installer)

    def test_installer_verifies_vendor_packages_and_never_uses_unofficial_dlls(self):
        self.assertIn("Get-AuthenticodeSignature", self.installer)
        self.assertIn("HID|DigitalPersona|Crossmatch", self.installer)
        self.assertIn("AcceptVendorLicense", self.installer)
        self.assertIn("RepairDriver", self.installer)
        self.assertNotIn("mediafire", self.installer.lower())
        self.assertNotIn("treexy", self.installer.lower())
        self.assertNotIn("driverpack.io", self.installer.lower())

    def test_bat_propagates_installer_exit_code(self):
        self.assertIn("%ERRORLEVEL%", self.bat)
        self.assertIn("NOT confirmed ready", self.bat)


if __name__ == "__main__":
    unittest.main()
