"""DigitalPersona U.are.U 4500 driver & biometric abstraction for J-ONE Reader Agent.

Supports three capture/biometric backends in priority order:
  1. ``dp_sdk`` (optional paid DigitalPersona U.are.U SDK ``dpfpdd.dll`` +
     ``dpfj.dll`` when installed and bound to the legacy HID kernel driver).
  2. ``winusb`` (zero-paid-SDK direct USB driver via Windows built-in
     ``winusb.dll`` + ``dp_winusb.py`` + pure-Python ``open_biometrics.py``
     ISO/IEC 19794-2:2005 minutiae extractor and 1:N matcher).
  3. ``wbf`` (optional Windows Biometric Framework ``winbio.dll`` raw-image
     fallback via ``dp_wbf.py`` when running with raw WBF privileges and a
     raw-capable driver; otherwise fails fast with an actionable WinUSB hint).

A reader is reported ready only after the active backend opens the physical
reader and proves it is capture-ready. Raw fingerprint images stay strictly in
memory long enough for ISO 19794-2 feature extraction; they are never written
to disk, logged, or sent to the browser.
"""
from __future__ import annotations

import ctypes
import os
import platform
import re
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

_AGENT_DIR = str(Path(__file__).resolve().parent)
if _AGENT_DIR not in sys.path:
    sys.path.insert(0, _AGENT_DIR)

import dp_wbf
import dp_winusb
import open_biometrics

IS_WINDOWS = platform.system() == "Windows"
DIGITALPERSONA_VID = 0x05BA
DIGITALPERSONA_4500_PID = 0x000A
_VID_PID_RE = re.compile(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})", re.IGNORECASE)

FINGER_POSITIONS: dict[str, int] = {
    "UNKNOWN": 0, "RIGHT_THUMB": 1, "RIGHT_INDEX": 2, "RIGHT_MIDDLE": 3,
    "RIGHT_RING": 4, "RIGHT_LITTLE": 5, "LEFT_THUMB": 6, "LEFT_INDEX": 7,
    "LEFT_MIDDLE": 8, "LEFT_RING": 9, "LEFT_LITTLE": 10,
}

DPFPDD_OK = 0x00000000
DPFPDD_E_FAILURE = 0x05BA000B
DPFPDD_E_NO_DATA = 0x05BA000C
DPFPDD_E_MORE_DATA = 0x05BA000D
DPFPDD_E_INVALID_PARAMETER = 0x05BA0014
DPFPDD_E_INVALID_DEVICE = 0x05BA0015
DPFPDD_E_DEVICE_BUSY = 0x05BA001E
DPFPDD_E_DEVICE_FAILURE = 0x05BA001F
DPFPDD_E_NOT_IMPLEMENTED = 0x05BA000A

DPFJ_SUCCESS = 0x00000000
DPFJ_E_FAILURE = 0x05BA000B
DPFJ_E_NO_DATA = 0x05BA000C
DPFJ_E_MORE_DATA = 0x05BA000D
DPFJ_E_INVALID_PARAMETER = 0x05BA0014
DPFJ_E_INVALID_FID = 0x05BA0065
DPFJ_E_TOO_SMALL_AREA = 0x05BA0066
DPFJ_E_INVALID_FMD = 0x05BA00C9
DPFJ_E_ENROLLMENT_IN_PROGRESS = 0x05BA012D
DPFJ_E_ENROLLMENT_NOT_STARTED = 0x05BA012E
DPFJ_E_ENROLLMENT_NOT_READY = 0x05BA012F
DPFJ_E_ENROLLMENT_INVALID_SET = 0x05BA0130

DPFPDD_STATUS_READY = 0
DPFPDD_STATUS_BUSY = 1
DPFPDD_STATUS_NEED_CALIBRATION = 2
DPFPDD_STATUS_FAILURE = 3

DPFPDD_IMG_FMT_PIXEL_BUFFER = 0
DPFPDD_IMG_PROC_DEFAULT = 0
DPFPDD_IMG_RES_500 = 500
DPFPDD_QUALITY_GOOD = 0
DPFPDD_QUALITY_TIMED_OUT = 1
DPFPDD_QUALITY_CANCELED = 1 << 1
DPFPDD_QUALITY_NO_FINGER = 1 << 2
DPFPDD_PRIORITY_EXCLUSIVE = 4
DPFPDD_PARMID_FINGERDETECT_ENABLE = 0x104

DPFJ_FMD_ISO_19794_2_2005 = 0x01010001
DPFJ_PROBABILITY_ONE = 0x7FFFFFFF
DPFJ_POSITION_UNKNOWN = 0
DPFJ_POSITION_RINDEX = 2
MAX_FMD_SIZE = 26 + 4 + 255 * 6 + 2

DEVICE_GONE_CODES = {DPFPDD_E_INVALID_DEVICE, DPFPDD_E_DEVICE_FAILURE, DPFPDD_E_NOT_IMPLEMENTED}
# Exact DPFPDD_QUALITY bit meanings from the vendor dpfpdd.h. Do not invent
# quality reasons: the operator must be told what the reader actually reported.
QUALITY_FLAGS = {
    DPFPDD_QUALITY_TIMED_OUT: "the capture timed out",
    DPFPDD_QUALITY_CANCELED: "the capture was cancelled",
    DPFPDD_QUALITY_NO_FINGER: "no finger was detected on the sensor",
    1 << 3: "a fake finger was detected",
    1 << 4: "the finger is too far left on the reader",
    1 << 5: "the finger is too far right on the reader",
    1 << 6: "the finger is too high on the reader",
    1 << 7: "the finger is too low on the reader",
    1 << 8: "the finger is not centred on the reader",
    1 << 9: "the scan is skewed too much",
    1 << 10: "the scan is too short",
    1 << 11: "the scan is too long",
    1 << 12: "the finger moved too slowly",
    1 << 13: "the finger moved too fast",
    1 << 14: "the finger moved in the wrong direction",
    1 << 15: "the reader needs cleaning",
}


class SdkError(Exception):
    def __init__(self, code: str, message: str, *, status: str = "error", retry: bool = True, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry = retry
        self.detail = detail


class _DPFPDD_VER_INFO(ctypes.Structure):
    _fields_ = [("major", ctypes.c_int), ("minor", ctypes.c_int), ("maintenance", ctypes.c_int)]


class _DPFPDD_VERSION(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("lib_ver", _DPFPDD_VER_INFO), ("api_ver", _DPFPDD_VER_INFO)]


class _DPFJ_VERSION(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("lib_ver", _DPFPDD_VER_INFO), ("api_ver", _DPFPDD_VER_INFO)]


class _DPFPDD_HW_VERSION(ctypes.Structure):
    _fields_ = [("hw_ver", _DPFPDD_VER_INFO), ("fw_ver", _DPFPDD_VER_INFO), ("bcd_rev", ctypes.c_uint16)]


class _DPFPDD_DEV_DESCR(ctypes.Structure):
    _fields_ = [("vendor_name", ctypes.c_char * 128), ("product_name", ctypes.c_char * 128),
                ("serial_num", ctypes.c_char * 128)]


class _DPFPDD_DEV_ID(ctypes.Structure):
    _fields_ = [("vendor_id", ctypes.c_uint16), ("product_id", ctypes.c_uint16)]


class _DPFPDD_DEV_INFO(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("name", ctypes.c_char * 1024), ("descr", _DPFPDD_DEV_DESCR),
                ("id", _DPFPDD_DEV_ID), ("ver", _DPFPDD_HW_VERSION), ("modality", ctypes.c_uint),
                ("technology", ctypes.c_uint)]


class _DPFPDD_DEV_STATUS(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("status", ctypes.c_uint), ("finger_detected", ctypes.c_int),
                ("data", ctypes.c_ubyte * 1)]


class _DPFPDD_DEV_CAPS(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("can_capture_image", ctypes.c_int),
                ("can_stream_image", ctypes.c_int), ("can_extract_features", ctypes.c_int),
                ("can_match", ctypes.c_int), ("can_identify", ctypes.c_int),
                ("has_fp_storage", ctypes.c_int), ("indicator_type", ctypes.c_uint),
                ("has_pwr_mgmt", ctypes.c_int), ("has_calibration", ctypes.c_int),
                ("piv_compliant", ctypes.c_int), ("resolution_cnt", ctypes.c_uint),
                ("resolutions", ctypes.c_uint * 1)]


class _DPFPDD_CAPTURE_PARAM(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("image_fmt", ctypes.c_uint),
                ("image_proc", ctypes.c_uint), ("image_res", ctypes.c_uint)]


class _DPFPDD_IMAGE_INFO(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("width", ctypes.c_uint), ("height", ctypes.c_uint),
                ("res", ctypes.c_uint), ("bpp", ctypes.c_uint)]


class _DPFPDD_CAPTURE_RESULT(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("success", ctypes.c_int), ("quality", ctypes.c_uint),
                ("score", ctypes.c_uint), ("info", _DPFPDD_IMAGE_INFO)]


class _DPFPDD_CAPTURE_CALLBACK_DATA_0(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("error", ctypes.c_int),
                ("capture_parm", _DPFPDD_CAPTURE_PARAM), ("capture_result", _DPFPDD_CAPTURE_RESULT),
                ("image_size", ctypes.c_uint), ("image_data", ctypes.c_void_p)]


class _DPFJ_CANDIDATE(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("fmd_idx", ctypes.c_uint), ("view_idx", ctypes.c_uint)]


if IS_WINDOWS and hasattr(ctypes, "WINFUNCTYPE"):
    _CAPTURE_CALLBACK = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p)
else:  # pragma: no cover - test doubles on non-Windows
    _CAPTURE_CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p)


@dataclass
class DeviceInfo:
    name: str
    vendor: str = ""
    product: str = ""
    serial: str = ""
    vendor_id: int = 0
    product_id: int = 0
    firmware: str = ""
    modality: int = 0
    technology: int = 0

    @property
    def is_4500(self) -> bool:
        text = f"{self.vendor} {self.product} {self.name}".lower()
        return self.vendor_id == DIGITALPERSONA_VID and (
            self.product_id == DIGITALPERSONA_4500_PID or "4500" in text
        )


@dataclass
class Capture:
    image: bytes
    width: int
    height: int
    dpi: int
    quality: int
    finger_detected: bool = True


@dataclass
class SdkReport:
    sdk_available: bool = False
    sdk_version: str = ""
    sdk_dir: str = ""
    missing: list[str] = field(default_factory=list)
    usb_present: bool = False
    usb_instances: list[str] = field(default_factory=list)
    driver_mode: str = "UNKNOWN"
    driver_service: str = ""
    service_running: bool | None = None
    service_name: str = ""
    problem_code: int | None = None
    devices: list[DeviceInfo] = field(default_factory=list)
    detail: str = ""
    python_arch: int = 0
    sdk_arch: int = 0
    os_arch: str = ""
    reader_open: bool = False
    reader_initialized: bool = False
    reader_ready: bool = False
    device_status: int | None = None
    finger_detected: bool = False
    can_capture_image: bool | None = None
    resolutions: list[int] = field(default_factory=list)
    load_error: str = ""
    init_rc: int | None = None
    open_rc: int | None = None
    status_rc: int | None = None

    def as_dict(self) -> dict:
        return {
            "sdk_available": self.sdk_available, "sdk_version": self.sdk_version,
            "sdk_dir": self.sdk_dir, "missing_libraries": list(self.missing),
            "usb_present": self.usb_present, "usb_instances": list(self.usb_instances),
            "driver_mode": self.driver_mode, "driver_service": self.driver_service,
            "service_running": self.service_running, "service_name": self.service_name,
            "problem_code": self.problem_code,
            "devices": [{"name": d.name, "vendor": d.vendor, "product": d.product, "serial": d.serial,
                         "vendor_id": d.vendor_id, "product_id": d.product_id, "firmware": d.firmware}
                        for d in self.devices],
            "detail": self.detail, "python_arch": self.python_arch, "sdk_arch": self.sdk_arch,
            "os_arch": self.os_arch, "reader_open": self.reader_open,
            "reader_initialized": self.reader_initialized, "reader_ready": self.reader_ready,
            "device_status": self.device_status, "finger_detected": self.finger_detected,
            "can_capture_image": self.can_capture_image, "resolutions": list(self.resolutions),
            "load_error": self.load_error, "init_rc": self.init_rc, "open_rc": self.open_rc,
            "status_rc": self.status_rc,
        }


def _decode(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()


def running_python_bits() -> int:
    return 64 if sys.maxsize > 2**32 else 32


def os_architecture() -> str:
    return os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine() or ""


def _candidate_dirs(explicit: str | None) -> list[Path]:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    for env in ("JONE_DP_SDK_DIR", "JONE_DPFP_DLL_DIR", "JONE_DIGITALPERSONA_DLL_DIR"):
        value = os.environ.get(env)
        if value:
            candidates.append(Path(value))
    here = Path(__file__).resolve().parent
    is_64 = running_python_bits() == 64
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    x64_dirs = [
        Path(program_files) / "DigitalPersona" / "U.are.U SDK" / "Windows" / "Lib" / "x64",
        Path(program_files) / "HID Global" / "DigitalPersona" / "U.are.U SDK" / "Windows" / "Lib" / "x64",
        Path(program_files) / "DigitalPersona" / "Bin",
        Path(program_files) / "HID Global" / "Authentication" / "Bin",
        Path(system_root) / "System32",
    ]
    x86_dirs = [
        Path(program_files_x86) / "DigitalPersona" / "U.are.U SDK" / "Windows" / "Lib" / "win32",
        Path(program_files) / "DigitalPersona" / "U.are.U SDK" / "Windows" / "Lib" / "win32",
        Path(program_files_x86) / "HID Global" / "DigitalPersona" / "U.are.U SDK" / "Windows" / "Lib" / "win32",
        Path(program_files_x86) / "DigitalPersona" / "Bin",
        Path(system_root) / "SysWOW64" if is_64 else Path(system_root) / "System32",
    ]
    candidates.extend([here / "lib", here])
    candidates.extend(x64_dirs if is_64 else x86_dirs)
    seen, unique = set(), []
    for path in candidates:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _pe_machine(path: Path) -> int | None:
    try:
        with path.open("rb") as stream:
            dos = stream.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            offset = struct.unpack_from("<I", dos, 60)[0]
            stream.seek(offset)
            header = stream.read(6)
            if len(header) < 6 or header[:4] != b"PE\x00\x00":
                return None
            return struct.unpack_from("<H", header, 4)[0]
    except OSError:
        return None


def _machine_bits(machine: int | None) -> int | None:
    if machine == 0x8664:
        return 64
    if machine == 0x014C:
        return 32
    if machine == 0xAA64:
        return 64
    return None


def _find_all_dlls(name: str, dirs: Sequence[Path]) -> list[Path]:
    found = []
    for directory in dirs:
        candidate = Path(directory) / name
        try:
            if candidate.is_file():
                found.append(candidate)
        except OSError:
            continue
    return found


def _load_library(path: Path):
    if IS_WINDOWS and hasattr(ctypes, "WinDLL"):
        return ctypes.WinDLL(str(path), use_last_error=True)
    return ctypes.CDLL(str(path))  # pragma: no cover - non-Windows test doubles


def _load_sdk_libraries(dirs: Sequence[Path]):
    dd_candidates = _find_all_dlls("dpfpdd.dll", dirs)
    fj_candidates = _find_all_dlls("dpfj.dll", dirs)
    missing = [name for name, items in (("dpfpdd.dll", dd_candidates), ("dpfj.dll", fj_candidates)) if not items]
    python_bits = running_python_bits()
    if missing:
        return None, None, "", missing, "", None
    fj_by_dir = {str(p.parent).lower(): p for p in fj_candidates}
    ordered = []
    for dd_path in dd_candidates:
        paired = fj_by_dir.get(str(dd_path.parent).lower())
        if paired is not None:
            ordered.append((dd_path, paired))
    for dd_path in dd_candidates:
        for fj_path in fj_candidates:
            if (dd_path, fj_path) not in ordered:
                ordered.append((dd_path, fj_path))
    last_error = ""
    last_arch = None
    for dd_path, fj_path in ordered:
        dd_machine = _pe_machine(dd_path)
        fj_machine = _pe_machine(fj_path)
        dd_bits = _machine_bits(dd_machine)
        fj_bits = _machine_bits(fj_machine)
        last_arch = dd_bits
        if dd_bits is not None and dd_bits != python_bits:
            last_error = f"{dd_path} is {dd_bits}-bit but Python is {python_bits}-bit."
            continue
        if fj_bits is not None and fj_bits != python_bits:
            last_error = f"{fj_path} is {fj_bits}-bit but Python is {python_bits}-bit."
            continue
        if dd_bits is not None and fj_bits is not None and dd_bits != fj_bits:
            last_error = "dpfpdd.dll and dpfj.dll have different architectures."
            continue
        try:
            if IS_WINDOWS and hasattr(os, "add_dll_directory"):
                os.add_dll_directory(str(dd_path.parent))
                if fj_path.parent != dd_path.parent:
                    os.add_dll_directory(str(fj_path.parent))
            dd = _load_library(dd_path)
            fj = _load_library(fj_path)
            return dd, fj, str(dd_path.parent), [], "", dd_bits or python_bits
        except OSError as exc:
            last_error = f"{dd_path.name}/{fj_path.name}: {exc}"
            continue
    return None, None, "", [], last_error, last_arch


class DpSdk:
    """One vendor SDK instance per process. The reader is opened exclusively."""

    accepts_phase_callback = True

    def __init__(self, dll_dir: str | None = None, *, log=None):
        self.dll_dir = dll_dir
        self._dd = None
        self._fj = None
        self._backend_mode: str | None = None  # "dp_sdk" | "winusb" | "wbf" | None
        self._winusb: dp_winusb.WinUsbUru4000 | None = None
        self._wbf: dp_wbf.WbfCaptureDevice | None = None
        self._wbf_last_error: str = ""
        self._open_enroll_fmds: list[bytes] = []
        self._open_enroll_ready_fmd: bytes | None = None
        self._initialized = False
        self._dev = ctypes.c_void_p(0)
        self._dev_name = ""
        self._log = log or (lambda *_a, **_k: None)
        self.report = SdkReport(python_arch=running_python_bits(), os_arch=os_architecture())
        self._capture_lock = threading.Lock()
        self._async_event = threading.Event()
        self._async_data: dict | None = None
        self._callback_ref = None
        self._last_finger_detected = False

    def load(self) -> SdkReport:
        report = SdkReport(python_arch=running_python_bits(), os_arch=os_architecture(),
                           sdk_dir=str(self.dll_dir or ""))
        if not IS_WINDOWS:
            report.detail = "The DigitalPersona reader runtime is a Windows component; this computer is not Windows."
            self.report = report
            raise SdkError("SDK_UNAVAILABLE", report.detail, status="sdk_unavailable", retry=False)

        usb_info = inspect_usb_and_services()
        driver_service = str(usb_info.get("driver_service") or "").lower()
        forced_backend = os.environ.get("JONE_READER_BACKEND", "").strip().lower()

        dd = fj = None
        sdk_dir = ""
        missing: list[str] = []
        load_error = ""
        sdk_arch = None
        if forced_backend != "winusb" and driver_service != "winusb":
            dd, fj, sdk_dir, missing, load_error, sdk_arch = _load_sdk_libraries(_candidate_dirs(self.dll_dir))

        if dd is not None and fj is not None:
            self._dd = dd
            self._fj = fj
            self._backend_mode = "dp_sdk"
            report.missing = missing
            report.sdk_arch = sdk_arch or 0
            report.load_error = load_error
            report.sdk_dir = sdk_dir
            report.sdk_available = True
            try:
                self._declare_prototypes()
            except SdkError as exc:
                report.detail = exc.message
                report.sdk_available = False
                self.report = report
                raise
            report.sdk_version = self._version()
            self.report = report
            return self.refresh_status()

        # Zero-paid-SDK open backend (WinUSB direct uru4000 + optional WBF fallback + open_biometrics)
        self._dd = None
        self._fj = None
        self._backend_mode = "winusb"
        report.missing = missing
        report.sdk_arch = running_python_bits()
        report.load_error = load_error
        report.sdk_dir = str(Path(__file__).resolve().parent)
        report.sdk_available = True
        report.sdk_version = "Open-URU4000 (WinUSB + ISO-19794-2) 1.0"
        self.report = report
        return self.refresh_status()

    def _version(self) -> str:
        try:
            ver = _DPFPDD_VERSION()
            ver.size = ctypes.sizeof(_DPFPDD_VERSION)
            if int(self._dd.dpfpdd_version(ctypes.byref(ver))) & 0xFFFFFFFF != DPFPDD_OK:
                return ""
            lib, api = ver.lib_ver, ver.api_ver
            return f"{lib.major}.{lib.minor}.{lib.maintenance} (api {api.major}.{api.minor}.{api.maintenance})"
        except Exception:
            return ""

    def _require_exports(self, lib, names: Sequence[str], library: str) -> None:
        missing = [name for name in names if not hasattr(lib, name)]
        if missing:
            raise SdkError("SDK_INCOMPATIBLE",
                           f"The loaded {library} does not export required U.are.U functions: {', '.join(missing)}. "
                           "Install the U.are.U SDK/RTE version that provides the dpfpdd/dpfj C API.",
                           status="sdk_incompatible", retry=False)

    def _declare_prototypes(self) -> None:
        dd, fj = self._dd, self._fj
        void_p, uint, int_ = ctypes.c_void_p, ctypes.c_uint, ctypes.c_int
        self._require_exports(dd, ["dpfpdd_version", "dpfpdd_init", "dpfpdd_exit", "dpfpdd_query_devices",
                                   "dpfpdd_open", "dpfpdd_close", "dpfpdd_capture_async", "dpfpdd_cancel",
                                   "dpfpdd_get_device_status", "dpfpdd_get_device_capabilities"], "dpfpdd.dll")
        self._require_exports(fj, ["dpfj_create_fmd_from_raw", "dpfj_identify", "dpfj_compare",
                                   "dpfj_start_enrollment", "dpfj_add_to_enrollment",
                                   "dpfj_create_enrollment_fmd", "dpfj_finish_enrollment"], "dpfj.dll")
        dd.dpfpdd_version.argtypes = [ctypes.POINTER(_DPFPDD_VERSION)]
        dd.dpfpdd_version.restype = int_
        dd.dpfpdd_init.argtypes = []
        dd.dpfpdd_init.restype = int_
        dd.dpfpdd_exit.argtypes = []
        dd.dpfpdd_exit.restype = int_
        # dpfpdd_query_devices(unsigned int *dev_cnt, DPFPDD_DEV_INFO *dev_infos)
        # The second argument is a contiguous array, NOT an array of pointers.
        dd.dpfpdd_query_devices.argtypes = [ctypes.POINTER(uint), ctypes.POINTER(_DPFPDD_DEV_INFO)]
        dd.dpfpdd_query_devices.restype = int_
        dd.dpfpdd_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(void_p)]
        dd.dpfpdd_open.restype = int_
        if hasattr(dd, "dpfpdd_open_ext"):
            dd.dpfpdd_open_ext.argtypes = [ctypes.c_char_p, uint, ctypes.POINTER(void_p)]
            dd.dpfpdd_open_ext.restype = int_
        if hasattr(dd, "dpfpdd_set_parameter"):
            dd.dpfpdd_set_parameter.argtypes = [void_p, uint, uint, ctypes.c_char_p]
            dd.dpfpdd_set_parameter.restype = int_
        dd.dpfpdd_close.argtypes = [void_p]
        dd.dpfpdd_close.restype = int_
        dd.dpfpdd_capture_async.argtypes = [void_p, ctypes.POINTER(_DPFPDD_CAPTURE_PARAM), void_p, _CAPTURE_CALLBACK]
        dd.dpfpdd_capture_async.restype = int_
        dd.dpfpdd_cancel.argtypes = [void_p]
        dd.dpfpdd_cancel.restype = int_
        dd.dpfpdd_get_device_status.argtypes = [void_p, ctypes.POINTER(_DPFPDD_DEV_STATUS)]
        dd.dpfpdd_get_device_status.restype = int_
        dd.dpfpdd_get_device_capabilities.argtypes = [void_p, ctypes.POINTER(_DPFPDD_DEV_CAPS)]
        dd.dpfpdd_get_device_capabilities.restype = int_
        if hasattr(dd, "dpfpdd_reset"):
            dd.dpfpdd_reset.argtypes = [void_p]
            dd.dpfpdd_reset.restype = int_
        fj.dpfj_create_fmd_from_raw.argtypes = [ctypes.c_char_p, uint, uint, uint, uint, uint, uint, uint,
                                                void_p, ctypes.POINTER(uint)]
        fj.dpfj_create_fmd_from_raw.restype = int_
        fj.dpfj_identify.argtypes = [uint, ctypes.c_char_p, uint, uint, uint, uint,
                                     ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(uint), uint,
                                     ctypes.POINTER(uint), ctypes.POINTER(_DPFJ_CANDIDATE)]
        fj.dpfj_identify.restype = int_
        fj.dpfj_compare.argtypes = [uint, ctypes.c_char_p, uint, uint, uint, ctypes.c_char_p, uint, uint,
                                    ctypes.POINTER(uint)]
        fj.dpfj_compare.restype = int_
        fj.dpfj_start_enrollment.argtypes = [uint]
        fj.dpfj_start_enrollment.restype = int_
        fj.dpfj_add_to_enrollment.argtypes = [uint, ctypes.c_char_p, uint, uint]
        fj.dpfj_add_to_enrollment.restype = int_
        fj.dpfj_create_enrollment_fmd.argtypes = [void_p, ctypes.POINTER(uint)]
        fj.dpfj_create_enrollment_fmd.restype = int_
        fj.dpfj_finish_enrollment.argtypes = []
        fj.dpfj_finish_enrollment.restype = int_
        if hasattr(fj, "dpfj_version"):
            fj.dpfj_version.argtypes = [ctypes.POINTER(_DPFJ_VERSION)]
            fj.dpfj_version.restype = int_

    def refresh_status(self) -> SdkReport:
        usb_info = inspect_usb_and_services()
        driver_service = str(usb_info.get("driver_service") or "").lower()
        use_open = (self._dd is None and self._backend_mode in ("winusb", "wbf")) or driver_service == "winusb"
        report = SdkReport(
            sdk_available=bool(use_open or (self._dd is not None and self._fj is not None)),
            sdk_version=self.report.sdk_version, sdk_dir=self.report.sdk_dir,
            missing=list(self.report.missing), python_arch=running_python_bits(),
            sdk_arch=self.report.sdk_arch, os_arch=os_architecture(),
            load_error=self.report.load_error,
        )
        report.usb_present = bool(usb_info.get("usb_present"))
        report.usb_instances = list(usb_info.get("instances") or [])
        report.driver_service = str(usb_info.get("driver_service") or "")
        report.service_running = usb_info.get("service_running")
        report.service_name = str(usb_info.get("service_name") or "")
        report.problem_code = usb_info.get("problem_code")

        if use_open:
            self._refresh_open_backend(report)
            self.report = report
            return report

        if self._dd is not None:
            if not self._initialized:
                try:
                    rc = int(self._dd.dpfpdd_init()) & 0xFFFFFFFF
                    report.init_rc = rc
                    self._initialized = rc == DPFPDD_OK
                except Exception as exc:
                    report.load_error = str(exc)
                    self._initialized = False
            if self._initialized:
                try:
                    report.devices = self.query_devices()
                except SdkError as exc:
                    report.detail = exc.message
                target = self._select_4500(report.devices)
                if target is not None:
                    self._try_open(target, report)
                elif report.devices:
                    report.detail = ("A DigitalPersona reader is visible to the SDK, but it is not a U.are.U 4500. "
                                     "Connect the supported 4500 reader.")
                elif report.usb_present:
                    report.detail = ("The reader is present on USB but the DigitalPersona SDK did not enumerate it. "
                                     "Check the driver mode and runtime installation.")
                else:
                    report.detail = "No DigitalPersona reader is connected to this computer."
            else:
                report.detail = ("The DigitalPersona device interface did not initialise (dpfpdd_init returned "
                                 f"0x{(report.init_rc or 0):08X}). Check the U.are.U runtime/driver service.")
            report.driver_mode = self._driver_mode(report)
            if not report.detail:
                report.detail = self._report_detail(report)
            self.report = report
            return report

        report.driver_mode = self._driver_mode(report)
        if not report.detail:
            report.detail = self._report_detail(report)
        self.report = report
        return report

    def _refresh_open_backend(self, report: SdkReport) -> None:
        svc = (report.driver_service or "").lower()
        # Keep existing WinUSB handle if alive; close immediately on USB disconnect/service switch
        if self._winusb is not None:
            if not report.usb_present or (svc and svc != "winusb") or not self._winusb.ping():
                try:
                    self._winusb.close()
                except Exception:
                    pass
                self._winusb = None

        if self._wbf is not None:
            if not report.usb_present or svc == "winusb" or not self._wbf.ping():
                try:
                    self._wbf.close()
                except Exception:
                    pass
                self._wbf = None

        if not report.usb_present:
            report.driver_mode = "UNKNOWN"
            report.reader_open = False
            report.reader_ready = False
            report.detail = ("No DigitalPersona 4500 reader is connected. Plug the reader into USB "
                             "(zero-SDK WinUSB biometric engine is ready).")
            return

        if report.problem_code:
            report.driver_mode = "WINUSB" if svc == "winusb" else ("WBF" if svc in {"wudfrd", "wbiosrvc", "wudf"} else "UNKNOWN")
            report.reader_open = False
            report.reader_ready = False
            report.detail = (f"The reader is plugged in but Windows Device Manager reported problem code "
                             f"{report.problem_code}. Re-run install_reader_agent.bat as Administrator and replug the reader.")
            return

        # Preferred zero-SDK path: direct WinUSB (works for standard non-admin receptionists)
        if svc == "winusb":
            self._backend_mode = "winusb"
            report.driver_mode = "WINUSB"
            report.sdk_version = "Open-URU4000 (WinUSB + ISO-19794-2) 1.0"
            if self._winusb is None:
                dev, err = dp_winusb.WinUsbUru4000.open_first()
                if dev is None:
                    report.reader_open = False
                    report.reader_ready = False
                    report.detail = err or "Could not open the WinUSB DigitalPersona reader."
                    low_err = report.detail.lower()
                    if any(tok in low_err for tok in ("another process", "in use", "busy", "access denied")):
                        report.device_status = DPFPDD_STATUS_BUSY
                        report.open_rc = DPFPDD_E_DEVICE_BUSY
                    return
                self._winusb = dev
            desc = self._winusb.descriptor
            report.devices = [DeviceInfo(
                name=desc.interface_path,
                vendor="DigitalPersona",
                product="U.are.U 4500",
                serial=desc.serial,
                vendor_id=desc.vendor_id,
                product_id=desc.product_id,
                firmware=desc.firmware,
            )]
            report.reader_initialized = True
            report.reader_open = True
            report.reader_ready = True
            report.can_capture_image = True
            report.resolutions = [500]
            report.device_status = DPFPDD_STATUS_READY
            report.finger_detected = self._winusb.finger_detected()
            report.detail = (
                f"DigitalPersona 4500 ({desc.serial or 'WinUSB'}) is open and ready for fingerprint acquisition "
                "(open WinUSB engine)."
            )
            return

        # Windows Biometric Framework (WBF / Windows Hello inbox driver)
        if svc in {"wudfrd", "wbiosrvc", "wudf"} or "wbf" in svc:
            report.driver_mode = "WBF"
            if self._wbf is None:
                wbf_dev, err = dp_wbf.WbfCaptureDevice.try_open()
                if wbf_dev is None:
                    self._wbf_last_error = err
                    report.reader_open = False
                    report.reader_ready = False
                    report.detail = err
                    return
                self._wbf = wbf_dev
            self._backend_mode = "wbf"
            report.sdk_version = "Open-URU4000 (WBF Raw + ISO-19794-2) 1.0"
            report.devices = [DeviceInfo(
                name="wbf://system/fingerprint",
                vendor="DigitalPersona",
                product="U.are.U 4500 (WBF)",
                vendor_id=DIGITALPERSONA_VID,
                product_id=DIGITALPERSONA_4500_PID,
            )]
            report.reader_initialized = True
            report.reader_open = True
            report.reader_ready = True
            report.can_capture_image = True
            report.resolutions = [500]
            report.device_status = DPFPDD_STATUS_READY
            report.detail = "DigitalPersona 4500 is open via WBF raw session and ready for acquisition."
            return

        if any(token in svc for token in ("dpersona", "dpfpdd", "dphost", "digitalpersona", "dpusb")):
            report.driver_mode = "LEGACY_SDK"
            report.reader_open = False
            report.reader_ready = False
            report.detail = (
                "The DigitalPersona 4500 is using the proprietary legacy HID driver without the paid U.are.U SDK DLLs "
                "(dpfpdd.dll/dpfj.dll). Run workstation_agent\\install_reader_agent.bat as Administrator to switch to "
                "Windows' built-in WinUSB driver for SDK-free capture."
            )
            return

        report.driver_mode = "UNKNOWN"
        report.reader_open = False
        report.reader_ready = False
        report.detail = (
            "The DigitalPersona 4500 is plugged in without a WinUSB driver binding. Run "
            "workstation_agent\\install_reader_agent.bat as Administrator once to bind Windows' built-in WinUSB driver."
        )

    def _select_4500(self, devices: Sequence[DeviceInfo]) -> DeviceInfo | None:
        for device in devices:
            if device.is_4500:
                return device
        return None

    def _try_open(self, device: DeviceInfo, report: SdkReport) -> None:
        if self._dev and self._dev.value and self._dev_name == device.name:
            self._validate_open_device(report)
            return
        self.close()
        dev = ctypes.c_void_p(0)
        name = device.name.encode("utf-8")
        try:
            # dpfpdd_open is already exclusive; open_ext makes that explicit on
            # SDK versions that export it. Never open cooperatively: two owners
            # would race for the same sensor and produce phantom captures.
            if hasattr(self._dd, "dpfpdd_open_ext"):
                rc = int(self._dd.dpfpdd_open_ext(name, ctypes.c_uint(DPFPDD_PRIORITY_EXCLUSIVE),
                                                  ctypes.byref(dev))) & 0xFFFFFFFF
            else:
                rc = int(self._dd.dpfpdd_open(name, ctypes.byref(dev))) & 0xFFFFFFFF
        except Exception as exc:
            report.open_rc = DPFPDD_E_FAILURE
            report.detail = f"dpfpdd_open raised {exc}."
            return
        report.open_rc = rc
        if rc != DPFPDD_OK or not dev.value:
            report.reader_open = False
            report.reader_ready = False
            report.detail = (f"The reader could not be opened exclusively (dpfpdd_open returned 0x{rc:08X}). "
                             "Another program may be holding it, or the driver is not compatible.")
            return
        self._dev = dev
        self._dev_name = device.name
        report.reader_open = True
        self._enable_finger_detection()
        self._validate_open_device(report)

    def _enable_finger_detection(self) -> None:
        """Best-effort vendor finger-detect switch; unsupported readers ignore it."""
        if not (self._dd is not None and self._dev and self._dev.value and hasattr(self._dd, "dpfpdd_set_parameter")):
            return
        try:
            value = ctypes.create_string_buffer(ctypes.sizeof(ctypes.c_uint))
            ctypes.cast(value, ctypes.POINTER(ctypes.c_uint)).contents.value = 1
            self._dd.dpfpdd_set_parameter(self._dev, ctypes.c_uint(DPFPDD_PARMID_FINGERDETECT_ENABLE),
                                          ctypes.c_uint(ctypes.sizeof(ctypes.c_uint)), value)
        except Exception:
            pass

    def _validate_open_device(self, report: SdkReport) -> None:
        report.reader_initialized = True
        st = self.status()
        report.status_rc = st.get("rc", DPFPDD_OK)
        report.device_status = st.get("status")
        report.finger_detected = bool(st.get("finger_detected"))
        if st.get("rc", DPFPDD_OK) != DPFPDD_OK:
            report.reader_ready = False
            report.detail = f"The opened reader did not report status (0x{st.get('rc', 0):08X})."
            return
        if st.get("status") == DPFPDD_STATUS_FAILURE and hasattr(self._dd, "dpfpdd_reset"):
            try:
                self._dd.dpfpdd_reset(self._dev)
            except Exception:
                pass
            st = self.status()
            report.device_status = st.get("status")
            report.finger_detected = bool(st.get("finger_detected"))
        caps = self.capabilities()
        report.can_capture_image = caps.get("can_capture_image")
        report.resolutions = caps.get("resolutions", [])
        status = st.get("status")
        if status in (DPFPDD_STATUS_READY, DPFPDD_STATUS_NEED_CALIBRATION) and caps.get("can_capture_image") is not False:
            report.reader_ready = True
            report.detail = (f"{self._dev_name or 'DigitalPersona 4500'} is open and ready for fingerprint acquisition"
                             + (" (calibration recommended)." if status == DPFPDD_STATUS_NEED_CALIBRATION else "."))
        elif status == DPFPDD_STATUS_BUSY:
            report.reader_ready = False
            report.detail = "The reader is busy with another operation."
        else:
            report.reader_ready = False
            report.detail = f"The reader is open but not capture-ready (device status {status})."

    def _driver_mode(self, report: SdkReport) -> str:
        if report.devices and report.reader_open:
            return "WINUSB" if self._winusb is not None else "LEGACY_SDK"
        if report.usb_present:
            svc = (report.driver_service or "").lower()
            if svc == "winusb":
                return "WINUSB"
            if svc in {"wudfrd", "wbiosrvc", "wudf"} or "wbf" in svc:
                return "WBF"
            if any(token in svc for token in ("dpersona", "dpfpdd", "dphost", "digitalpersona", "dpusb")):
                return "LEGACY_SDK"
        return "UNKNOWN"

    def _report_detail(self, report: SdkReport) -> str:
        if report.reader_ready:
            return "Reader ready for fingerprint acquisition."
        if report.usb_present and report.problem_code:
            return (f"The reader is plugged in but Windows Device Manager reported problem code "
                    f"{report.problem_code}. Repair the DigitalPersona 4500 driver and replug the reader.")
        if report.driver_mode == "WBF":
            return ("The reader is using a Windows Biometric Framework / Windows Hello driver (WUDFRd). "
                    "Run install_reader_agent.bat as Administrator to switch to Windows' built-in WinUSB driver "
                    "(or install the legacy driver + U.are.U SDK).")
        if report.usb_present:
            return "The reader is on the USB bus but did not open cleanly for fingerprint capture."
        return "No DigitalPersona reader is connected to this computer."

    def query_devices(self) -> list[DeviceInfo]:
        if self._dd is None:
            return []
        count = ctypes.c_uint(0)
        rc = int(self._dd.dpfpdd_query_devices(ctypes.byref(count), None)) & 0xFFFFFFFF
        if rc not in (DPFPDD_OK, DPFPDD_E_MORE_DATA):
            raise SdkError("SDK_ENUMERATION_FAILED", f"dpfpdd_query_devices sizing failed (0x{rc:08X}).")
        if count.value == 0:
            return []
        if count.value > 64:
            raise SdkError("SDK_ENUMERATION_FAILED", "dpfpdd_query_devices returned an implausible device count.")
        for _attempt in range(2):
            array = (_DPFPDD_DEV_INFO * count.value)()
            for info in array:
                info.size = ctypes.sizeof(_DPFPDD_DEV_INFO)
            rc = int(self._dd.dpfpdd_query_devices(ctypes.byref(count), array)) & 0xFFFFFFFF
            if rc == DPFPDD_OK:
                devices = []
                for info in array[: count.value]:
                    fw = f"{info.ver.fw_ver.major}.{info.ver.fw_ver.minor}.{info.ver.fw_ver.maintenance}"
                    devices.append(DeviceInfo(
                        name=_decode(info.name), vendor=_decode(info.descr.vendor_name),
                        product=_decode(info.descr.product_name), serial=_decode(info.descr.serial_num),
                        vendor_id=int(info.id.vendor_id), product_id=int(info.id.product_id),
                        firmware=fw, modality=int(info.modality), technology=int(info.technology),
                    ))
                return devices
            if rc != DPFPDD_E_MORE_DATA or count.value == 0 or count.value > 64:
                raise SdkError("SDK_ENUMERATION_FAILED", f"dpfpdd_query_devices failed (0x{rc:08X}).")
        raise SdkError("SDK_ENUMERATION_FAILED", "dpfpdd_query_devices kept requesting a larger device array.")

    def initialize(self) -> list[DeviceInfo]:
        if self._dd is None:
            raise SdkError("SDK_UNAVAILABLE", "The DigitalPersona SDK is not loaded.", status="sdk_unavailable")
        rc = int(self._dd.dpfpdd_init()) & 0xFFFFFFFF
        self.report.init_rc = rc
        if rc != DPFPDD_OK:
            self._initialized = False
            raise SdkError("SERVICE_UNAVAILABLE",
                           f"The DigitalPersona device interface did not initialise (dpfpdd_init returned 0x{rc:08X}).",
                           status="service_unavailable")
        self._initialized = True
        return self.query_devices()

    def open(self, device: DeviceInfo) -> None:
        report = self.report
        self._try_open(device, report)
        self.report = report
        if not report.reader_ready:
            code = "READER_BUSY" if report.open_rc == DPFPDD_E_DEVICE_BUSY else "DEVICE_OPEN_FAILED"
            raise SdkError(code, report.detail or "The reader could not be opened.",
                           status="busy" if code == "READER_BUSY" else "error")

    def close(self) -> None:
        if self._winusb is not None:
            try:
                self._winusb.close()
            except Exception:
                pass
            self._winusb = None
        if self._wbf is not None:
            try:
                self._wbf.close()
            except Exception:
                pass
            self._wbf = None
        try:
            if self._dev and self._dev.value and self._dd is not None:
                if self._async_event is not None and not self._async_event.is_set():
                    try:
                        self._dd.dpfpdd_cancel(self._dev)
                    except Exception:
                        pass
                self._dd.dpfpdd_close(self._dev)
        except Exception:
            pass
        self._dev = ctypes.c_void_p(0)
        self._dev_name = ""
        self.report.reader_open = False
        self.report.reader_ready = False

    def status(self) -> dict:
        if self._winusb is not None:
            return {
                "status": DPFPDD_STATUS_READY if self._winusb.is_open() else DPFPDD_STATUS_FAILURE,
                "finger_detected": self._winusb.finger_detected() if self._winusb.is_open() else False,
                "rc": DPFPDD_OK if self._winusb.is_open() else DPFPDD_E_INVALID_DEVICE,
            }
        if self._wbf is not None:
            return {
                "status": DPFPDD_STATUS_READY if self._wbf.is_open() else DPFPDD_STATUS_FAILURE,
                "finger_detected": False,
                "rc": DPFPDD_OK if self._wbf.is_open() else DPFPDD_E_INVALID_DEVICE,
            }
        if not (self._dev and self._dev.value):
            return {"status": DPFPDD_STATUS_FAILURE, "finger_detected": False, "rc": DPFPDD_E_INVALID_DEVICE}
        size = 1024
        for _attempt in range(2):
            buffer = ctypes.create_string_buffer(size)
            st = ctypes.cast(buffer, ctypes.POINTER(_DPFPDD_DEV_STATUS)).contents
            st.size = size
            rc = int(self._dd.dpfpdd_get_device_status(self._dev, ctypes.byref(st))) & 0xFFFFFFFF
            if rc == DPFPDD_E_MORE_DATA and st.size > size and st.size <= 65536:
                size = int(st.size)
                continue
            if rc != DPFPDD_OK:
                return {"status": DPFPDD_STATUS_FAILURE, "finger_detected": False, "rc": rc}
            return {"status": int(st.status), "finger_detected": bool(st.finger_detected), "rc": DPFPDD_OK}
        return {"status": DPFPDD_STATUS_FAILURE, "finger_detected": False, "rc": DPFPDD_E_MORE_DATA}

    def capabilities(self) -> dict:
        if not (self._dev and self._dev.value):
            return {}
        size = 1024
        for _attempt in range(2):
            buffer = ctypes.create_string_buffer(size)
            caps = ctypes.cast(buffer, ctypes.POINTER(_DPFPDD_DEV_CAPS)).contents
            caps.size = size
            rc = int(self._dd.dpfpdd_get_device_capabilities(self._dev, ctypes.byref(caps))) & 0xFFFFFFFF
            if rc == DPFPDD_E_MORE_DATA and caps.size > size and caps.size <= 65536:
                size = int(caps.size)
                continue
            if rc != DPFPDD_OK:
                return {"rc": rc}
            count = min(int(caps.resolution_cnt), 16)
            resolutions = [int(caps.resolutions[i]) for i in range(count)]
            return {"can_capture_image": bool(caps.can_capture_image), "resolutions": resolutions, "rc": DPFPDD_OK}
        return {"rc": DPFPDD_E_MORE_DATA}

    def _capture_callback(self, context, reserved, data_size, data_ptr):
        try:
            if not data_ptr or data_size < ctypes.sizeof(_DPFPDD_CAPTURE_CALLBACK_DATA_0):
                self._async_data = {"error": DPFPDD_E_FAILURE, "image": b"", "result": None}
                return
            data = ctypes.cast(data_ptr, ctypes.POINTER(_DPFPDD_CAPTURE_CALLBACK_DATA_0)).contents
            image = b""
            if data.image_data and data.image_size:
                image = ctypes.string_at(data.image_data, int(data.image_size))
            result = data.capture_result
            self._async_data = {
                "error": int(data.error) & 0xFFFFFFFF,
                "image": image,
                "result": {
                    "success": int(result.success), "quality": int(result.quality), "score": int(result.score),
                    "width": int(result.info.width), "height": int(result.info.height),
                    "dpi": int(result.info.res), "bpp": int(result.info.bpp),
                },
            }
        except Exception:
            self._async_data = {"error": DPFPDD_E_FAILURE, "image": b"", "result": None}
        finally:
            self._async_event.set()

    def capture(self, timeout_ms: int = 15000, on_phase: Callable[[str], None] | None = None) -> Capture:
        if self._winusb is not None:
            if not self._capture_lock.acquire(blocking=False):
                raise SdkError("READER_BUSY", "The reader is busy with another capture.", status="busy")
            try:
                raw = self._winusb.capture(timeout_ms=timeout_ms, on_phase=on_phase)
                return Capture(
                    image=raw,
                    width=dp_winusb.IMAGE_WIDTH,
                    height=dp_winusb.IMAGE_HEIGHT,
                    dpi=DPFPDD_IMG_RES_500,
                    quality=DPFPDD_QUALITY_GOOD,
                )
            except dp_winusb.WinUsbError as exc:
                if exc.status == "not_connected":
                    self.close()
                raise SdkError(exc.code, exc.message, status=exc.status, retry=exc.retry)
            finally:
                self._capture_lock.release()

        if self._wbf is not None:
            if not self._capture_lock.acquire(blocking=False):
                raise SdkError("READER_BUSY", "The reader is busy with another capture.", status="busy")
            try:
                pixels, width, height, dpi = self._wbf.capture(timeout_ms=timeout_ms, on_phase=on_phase)
                return Capture(image=pixels, width=width, height=height, dpi=dpi, quality=DPFPDD_QUALITY_GOOD)
            except dp_wbf.WbfError as exc:
                raise SdkError(exc.code, exc.message, status=exc.status, retry=exc.retry)
            finally:
                self._capture_lock.release()

        if not (self._dev and self._dev.value):
            raise SdkError("READER_NOT_OPEN", "The reader is not open.", status="not_connected")
        if not self._capture_lock.acquire(blocking=False):
            raise SdkError("READER_BUSY", "The reader is busy with another capture.", status="busy")
        try:
            return self._capture_locked(timeout_ms, on_phase)
        finally:
            self._capture_lock.release()

    def _capture_locked(self, timeout_ms: int, on_phase: Callable[[str], None] | None) -> Capture:
        timeout_ms = max(500, min(int(timeout_ms), 60000))
        param = _DPFPDD_CAPTURE_PARAM()
        param.size = ctypes.sizeof(_DPFPDD_CAPTURE_PARAM)
        param.image_fmt = DPFPDD_IMG_FMT_PIXEL_BUFFER
        param.image_proc = DPFPDD_IMG_PROC_DEFAULT
        param.image_res = DPFPDD_IMG_RES_500
        self._async_event.clear()
        self._async_data = None
        self._last_finger_detected = False
        self._callback_ref = _CAPTURE_CALLBACK(self._capture_callback)
        rc = int(self._dd.dpfpdd_capture_async(self._dev, ctypes.byref(param), None, self._callback_ref)) & 0xFFFFFFFF
        if rc != DPFPDD_OK:
            raise self._capture_error(rc)
        self._phase(on_phase, "waiting_finger")
        deadline = time.monotonic() + timeout_ms / 1000.0
        last_status_poll = 0.0
        while not self._async_event.is_set():
            now = time.monotonic()
            if now >= deadline:
                self._cancel_pending()
                raise SdkError("CAPTURE_TIMEOUT", "No usable fingerprint was read before the capture timeout.",
                               status="capture_timeout")
            if now - last_status_poll >= 0.2:
                last_status_poll = now
                st = self.status()
                if st.get("rc") in DEVICE_GONE_CODES:
                    self._cancel_pending()
                    raise SdkError("READER_GONE", "The reader stopped responding during capture.", status="not_connected")
                detected = bool(st.get("finger_detected"))
                if detected and not self._last_finger_detected:
                    self._last_finger_detected = True
                    self._phase(on_phase, "finger_detected")
                elif not detected:
                    self._last_finger_detected = False
            self._async_event.wait(0.1)
        data = self._async_data or {}
        error = int(data.get("error") or 0) & 0xFFFFFFFF
        if error != DPFPDD_OK:
            raise self._capture_error(error)
        result = data.get("result") or {}
        image = data.get("image") or b""
        quality = int(result.get("quality") or 0)
        if not int(result.get("success") or 0):
            if quality & (DPFPDD_QUALITY_TIMED_OUT | DPFPDD_QUALITY_NO_FINGER):
                raise SdkError("CAPTURE_TIMEOUT", "No finger was detected before the capture timeout.",
                               status="capture_timeout")
            if quality & DPFPDD_QUALITY_CANCELED:
                raise SdkError("CAPTURE_TIMEOUT", "The capture was cancelled before a fingerprint was read.",
                               status="capture_timeout")
            raise SdkError("CAPTURE_QUALITY", _quality_message(quality), status="capture_quality")
        if quality != DPFPDD_QUALITY_GOOD:
            raise SdkError("CAPTURE_QUALITY", _quality_message(quality), status="capture_quality")
        width, height = int(result.get("width") or 0), int(result.get("height") or 0)
        bpp = int(result.get("bpp") or 8)
        if not image or width <= 0 or height <= 0 or bpp != 8 or len(image) != width * height:
            raise SdkError("CAPTURE_FAILED", "The reader returned an invalid fingerprint image buffer.", status="error")
        self._phase(on_phase, "captured")
        return Capture(image=image, width=width, height=height,
                       dpi=int(result.get("dpi") or DPFPDD_IMG_RES_500), quality=quality)

    def _phase(self, on_phase: Callable[[str], None] | None, phase: str) -> None:
        if on_phase is None:
            return
        try:
            on_phase(phase)
        except Exception:
            pass

    def _cancel_pending(self) -> None:
        try:
            self._dd.dpfpdd_cancel(self._dev)
        except Exception:
            pass
        self._async_event.wait(1.0)

    def _capture_error(self, rc: int) -> SdkError:
        if rc == DPFPDD_E_DEVICE_BUSY:
            return SdkError("READER_BUSY", "The reader is busy with another capture.", status="busy")
        if rc in DEVICE_GONE_CODES:
            return SdkError("READER_GONE", "The reader stopped responding; it may have been unplugged.",
                            status="not_connected")
        if rc == DPFPDD_E_INVALID_PARAMETER:
            return SdkError("CAPTURE_FAILED", "The reader rejected the capture parameters (500 dpi raw image).",
                            status="error")
        return SdkError("CAPTURE_FAILED", f"The reader could not capture a fingerprint (code 0x{rc:08X}).")

    def fmd_from_capture(self, capture: Capture, finger_position: int = DPFJ_POSITION_RINDEX) -> bytes:
        if self._fj is None:
            try:
                minutiae = open_biometrics.extract_minutiae(
                    capture.image, width=capture.width, height=capture.height
                )
                return open_biometrics.encode_iso19794_2_fmd(
                    minutiae,
                    width=capture.width,
                    height=capture.height,
                    dpi=capture.dpi or DPFPDD_IMG_RES_500,
                    finger_position=finger_position,
                )
            except open_biometrics.BiometricCaptureError as exc:
                raise SdkError(
                    exc.code,
                    exc.message,
                    status="capture_quality" if exc.code in ("CAPTURE_QUALITY", "CAPTURE_TOO_SMALL", "FMD_FAILED") else "error",
                )
        size = ctypes.c_uint(MAX_FMD_SIZE)
        buffer = ctypes.create_string_buffer(MAX_FMD_SIZE)
        rc = int(self._fj.dpfj_create_fmd_from_raw(
            capture.image, ctypes.c_uint(len(capture.image)), ctypes.c_uint(capture.width),
            ctypes.c_uint(capture.height), ctypes.c_uint(capture.dpi), ctypes.c_uint(finger_position),
            ctypes.c_uint(0), ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), buffer, ctypes.byref(size),
        )) & 0xFFFFFFFF
        if rc == DPFJ_E_MORE_DATA:
            needed = max(int(size.value), MAX_FMD_SIZE)
            buffer = ctypes.create_string_buffer(needed)
            size = ctypes.c_uint(needed)
            rc = int(self._fj.dpfj_create_fmd_from_raw(
                capture.image, ctypes.c_uint(len(capture.image)), ctypes.c_uint(capture.width),
                ctypes.c_uint(capture.height), ctypes.c_uint(capture.dpi), ctypes.c_uint(finger_position),
                ctypes.c_uint(0), ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), buffer, ctypes.byref(size),
            )) & 0xFFFFFFFF
        if rc == DPFJ_E_TOO_SMALL_AREA:
            raise SdkError("CAPTURE_TOO_SMALL", "Place the whole fingertip flat on the sensor.", status="capture_quality")
        if rc != DPFJ_SUCCESS or int(size.value) == 0:
            raise SdkError("FMD_FAILED", f"Fingerprint features could not be extracted (code 0x{rc:08X}).")
        return bytes(buffer.raw[: int(size.value)])

    def identify(self, probe_fmd: bytes, gallery: Sequence[tuple[int, bytes]], *,
                 threshold: int, max_candidates: int = 5) -> list[tuple[int, int]]:
        if not gallery:
            return []
        if self._fj is None:
            try:
                raw_hits = open_biometrics.identify_fmd(
                    probe_fmd,
                    [fmd for _idx, fmd in gallery],
                    max_threshold=threshold,
                )
            except open_biometrics.BiometricCaptureError as exc:
                raise SdkError("IDENTIFY_FAILED", exc.message)
            results = [(gallery[g_idx][0], score) for g_idx, score in raw_hits[:max_candidates]]
            return results
        buffers = [ctypes.c_char_p(fmd) for _idx, fmd in gallery]
        sizes = (ctypes.c_uint * len(gallery))(*[len(fmd) for _idx, fmd in gallery])
        array = (ctypes.c_char_p * len(gallery))(*buffers)
        candidates = (_DPFJ_CANDIDATE * max_candidates)()
        count = ctypes.c_uint(max_candidates)
        for candidate in candidates:
            candidate.size = ctypes.sizeof(_DPFJ_CANDIDATE)
        rc = int(self._fj.dpfj_identify(
            ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), probe_fmd, ctypes.c_uint(len(probe_fmd)), ctypes.c_uint(0),
            ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), ctypes.c_uint(len(gallery)), array, sizes,
            ctypes.c_uint(threshold), ctypes.byref(count), candidates,
        )) & 0xFFFFFFFF
        if rc != DPFJ_SUCCESS:
            raise SdkError("IDENTIFY_FAILED", f"The fingerprint could not be compared (code 0x{rc:08X}).")
        results = []
        for candidate in candidates[: count.value]:
            idx = int(candidate.fmd_idx)
            if idx >= len(gallery):
                continue
            score = self.compare(probe_fmd, gallery[idx][1], view_index=int(candidate.view_idx))
            results.append((gallery[idx][0], score))
        results.sort(key=lambda item: item[1])
        return results

    def compare(self, fmd1: bytes, fmd2: bytes, *, view_index: int = 0) -> int:
        if self._fj is None:
            try:
                return open_biometrics.compare_fmds(fmd1, fmd2)
            except open_biometrics.BiometricCaptureError as exc:
                raise SdkError("COMPARE_FAILED", exc.message)
        score = ctypes.c_uint(0)
        rc = int(self._fj.dpfj_compare(
            ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), fmd1, ctypes.c_uint(len(fmd1)), ctypes.c_uint(0),
            ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), fmd2, ctypes.c_uint(len(fmd2)), ctypes.c_uint(view_index),
            ctypes.byref(score),
        )) & 0xFFFFFFFF
        if rc != DPFJ_SUCCESS:
            raise SdkError("COMPARE_FAILED", f"The fingerprints could not be compared (code 0x{rc:08X}).")
        return int(score.value)

    def start_enrollment(self) -> None:
        if self._fj is None:
            self._open_enroll_fmds = []
            self._open_enroll_ready_fmd = None
            return
        rc = int(self._fj.dpfj_start_enrollment(ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005))) & 0xFFFFFFFF
        if rc != DPFJ_SUCCESS:
            raise SdkError("ENROLL_FAILED", f"Enrolment could not start (code 0x{rc:08X}).")

    def add_to_enrollment(self, fmd: bytes) -> str:
        if self._fj is None:
            try:
                _ = open_biometrics.decode_fmd(fmd)
            except open_biometrics.BiometricCaptureError as exc:
                raise SdkError("ENROLL_FAILED", exc.message)
            self._open_enroll_fmds.append(fmd)
            if len(self._open_enroll_fmds) < 4:
                return "more_data"
            try:
                self._open_enroll_ready_fmd = open_biometrics.merge_enrollment_fmds(self._open_enroll_fmds)
                return "ready"
            except open_biometrics.BiometricCaptureError:
                return "more_data"
        rc = int(self._fj.dpfj_add_to_enrollment(
            ctypes.c_uint(DPFJ_FMD_ISO_19794_2_2005), fmd, ctypes.c_uint(len(fmd)), ctypes.c_uint(0),
        )) & 0xFFFFFFFF
        if rc == DPFJ_SUCCESS:
            return "ready"
        if rc == DPFJ_E_MORE_DATA:
            return "more_data"
        raise SdkError("ENROLL_FAILED", f"An enrolment impression was rejected (code 0x{rc:08X}).")

    def create_enrollment_fmd(self) -> bytes:
        if self._fj is None:
            if self._open_enroll_ready_fmd is not None:
                return self._open_enroll_ready_fmd
            try:
                return open_biometrics.merge_enrollment_fmds(self._open_enroll_fmds)
            except open_biometrics.BiometricCaptureError as exc:
                raise SdkError(exc.code, exc.message)
        size = ctypes.c_uint(MAX_FMD_SIZE)
        buffer = ctypes.create_string_buffer(MAX_FMD_SIZE)
        rc = int(self._fj.dpfj_create_enrollment_fmd(buffer, ctypes.byref(size))) & 0xFFFFFFFF
        if rc == DPFJ_E_MORE_DATA:
            needed = max(int(size.value), MAX_FMD_SIZE)
            buffer = ctypes.create_string_buffer(needed)
            size = ctypes.c_uint(needed)
            rc = int(self._fj.dpfj_create_enrollment_fmd(buffer, ctypes.byref(size))) & 0xFFFFFFFF
        if rc == DPFJ_E_ENROLLMENT_NOT_READY:
            raise SdkError("ENROLL_NOT_READY", "More fingerprint impressions are needed for enrolment.")
        if rc != DPFJ_SUCCESS or int(size.value) == 0:
            raise SdkError("ENROLL_FAILED", f"The enrolment template could not be created (code 0x{rc:08X}).")
        return bytes(buffer.raw[: int(size.value)])

    def finish_enrollment(self) -> None:
        if self._fj is None:
            self._open_enroll_fmds = []
            self._open_enroll_ready_fmd = None
            return
        try:
            if self._fj is not None:
                self._fj.dpfj_finish_enrollment()
        except Exception:
            pass

    def enrollment_fmd(self, fmds: Iterable[bytes]) -> bytes:
        self.start_enrollment()
        added = 0
        try:
            for fmd in fmds:
                state = self.add_to_enrollment(fmd)
                added += 1
                if state == "ready":
                    break
            if not added:
                raise SdkError("ENROLL_FAILED", "No enrolment impression was accepted.")
            return self.create_enrollment_fmd()
        finally:
            self.finish_enrollment()

    def shutdown(self) -> None:
        self.close()
        try:
            if self._dd is not None and self._initialized:
                self._dd.dpfpdd_exit()
        except Exception:
            pass
        self._initialized = False
        self.report.reader_initialized = False
        self.report.reader_ready = False


def _quality_message(quality: int) -> str:
    reasons = [text for flag, text in QUALITY_FLAGS.items() if quality & flag]
    if reasons:
        return "Fingerprint not accepted: " + "; ".join(reasons) + ". Place the fingertip flat and still, then try again."
    return f"Fingerprint capture quality was rejected (0x{quality:08X}). Place the finger flat and try again."


def _query_windows_dp_service() -> tuple[bool | None, str]:
    if not IS_WINDOWS:  # pragma: no cover
        return None, ""
    try:
        from ctypes import wintypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    except (OSError, AttributeError):
        return None, ""

    class _SERVICE_STATUS(ctypes.Structure):
        _fields_ = [("dwServiceType", wintypes.DWORD), ("dwCurrentState", wintypes.DWORD),
                    ("dwControlsAccepted", wintypes.DWORD), ("dwWin32ExitCode", wintypes.DWORD),
                    ("dwServiceSpecificExitCode", wintypes.DWORD), ("dwCheckPoint", wintypes.DWORD),
                    ("dwWaitHint", wintypes.DWORD)]

    SC_MANAGER_CONNECT = 0x0001
    SERVICE_QUERY_STATUS = 0x0004
    SERVICE_RUNNING = 0x00000004
    advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.OpenSCManagerW.restype = ctypes.c_void_p
    advapi32.OpenServiceW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.OpenServiceW.restype = ctypes.c_void_p
    advapi32.QueryServiceStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SERVICE_STATUS)]
    advapi32.QueryServiceStatus.restype = wintypes.BOOL
    advapi32.CloseServiceHandle.argtypes = [ctypes.c_void_p]
    advapi32.CloseServiceHandle.restype = wintypes.BOOL
    scm = advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not scm:
        return None, ""
    try:
        for name in ("DpHost", "DpHostW", "DigitalPersona Authentication Service", "WbioSrvc"):
            svc = advapi32.OpenServiceW(scm, name, SERVICE_QUERY_STATUS)
            if not svc:
                continue
            try:
                st = _SERVICE_STATUS()
                if advapi32.QueryServiceStatus(svc, ctypes.byref(st)):
                    return st.dwCurrentState == SERVICE_RUNNING, name
            finally:
                advapi32.CloseServiceHandle(svc)
        return None, ""
    finally:
        advapi32.CloseServiceHandle(scm)


def inspect_usb_and_services() -> dict:
    """Detect currently connected DigitalPersona USB hardware via SetupAPI/CfgMgr32."""
    if not IS_WINDOWS:  # pragma: no cover
        return {"usb_present": False, "instances": [], "driver_service": "", "service_running": None,
                "service_name": "", "problem_code": None}
    instances: list[str] = []
    driver_service = ""
    first_problem: int | None = None
    svc_running, svc_name = _query_windows_dp_service()
    try:
        from ctypes import wintypes
        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)
    except (OSError, AttributeError):  # pragma: no cover
        return {"usb_present": False, "instances": [], "driver_service": "", "service_running": svc_running,
                "service_name": svc_name, "problem_code": None}
    DIGCF_PRESENT = 0x00000002
    DIGCF_ALLCLASSES = 0x00000004
    SPDRP_HARDWAREID = 0x00000001
    SPDRP_SERVICE = 0x00000004
    DN_HAS_PROBLEM = 0x00000400

    class _SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", ctypes.c_ubyte * 16),
                    ("DevInst", wintypes.DWORD), ("Reserved", ctypes.c_size_t)]

    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_SP_DEVINFO_DATA)]
    setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA),
                                                         wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL
    cfgmgr32.CM_Get_DevNode_Status.argtypes = [ctypes.POINTER(wintypes.ULONG), ctypes.POINTER(wintypes.ULONG),
                                               wintypes.DWORD, wintypes.ULONG]
    cfgmgr32.CM_Get_DevNode_Status.restype = wintypes.DWORD
    invalid_handle = ctypes.c_void_p(-1).value
    hdev = setupapi.SetupDiGetClassDevsW(None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if not hdev or hdev == invalid_handle:
        return {"usb_present": False, "instances": [], "driver_service": "", "service_running": svc_running,
                "service_name": svc_name, "problem_code": None}

    def _get_prop(dev_info, prop_id: int) -> str:
        buf = ctypes.create_unicode_buffer(1024)
        req = wintypes.DWORD(0)
        ok = setupapi.SetupDiGetDeviceRegistryPropertyW(hdev, ctypes.byref(dev_info), prop_id, None,
                                                        buf, ctypes.sizeof(buf), ctypes.byref(req))
        if not ok:
            return ""
        raw = ctypes.wstring_at(buf, max(0, (req.value // 2) - 1))
        return raw.replace("\x00", " ").strip()

    try:
        idx = 0
        dev_info = _SP_DEVINFO_DATA()
        dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
        while setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(dev_info)):
            idx += 1
            hw_id = _get_prop(dev_info, SPDRP_HARDWAREID)
            if not hw_id:
                continue
            match = _VID_PID_RE.search(hw_id)
            if not match or int(match.group(1), 16) != DIGITALPERSONA_VID:
                continue
            svc = _get_prop(dev_info, SPDRP_SERVICE)
            if svc and not driver_service:
                driver_service = svc
            status_flags = wintypes.ULONG(0)
            problem_num = wintypes.ULONG(0)
            cm_rc = cfgmgr32.CM_Get_DevNode_Status(ctypes.byref(status_flags), ctypes.byref(problem_num),
                                                   dev_info.DevInst, 0)
            if cm_rc == 0 and bool(status_flags.value & DN_HAS_PROBLEM) and first_problem is None:
                first_problem = int(problem_num.value)
            first_hwid = hw_id.split(" ")[0]
            instances.append(f"{first_hwid} ({svc or 'no-driver'})")
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return {"usb_present": bool(instances), "instances": instances, "driver_service": driver_service,
            "service_running": svc_running, "service_name": svc_name, "problem_code": first_problem}


def usb_reader_present() -> tuple[bool, list[str]]:
    info = inspect_usb_and_services()
    return bool(info.get("usb_present")), list(info.get("instances") or [])
