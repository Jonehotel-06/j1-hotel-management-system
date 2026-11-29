"""Pure-Python WinUSB driver + uru4000 hardware protocol for DigitalPersona 4500.

Communicates directly with DigitalPersona U.are.U 4000 / 4000B / 4500 USB
readers (VID 0x05BA, PID 0x000A / 0x0007 / 0x0008) over Microsoft's built-in
``winusb.dll`` without paid DigitalPersona SDK DLLs (``dpfpdd.dll`` / ``dpfj.dll``)
or unofficial downloads.

Also includes an elevated one-shot helper (``bind_winusb_driver``) that binds
Microsoft's inbox signed ``%SystemRoot%\\INF\\winusb.inf`` to the reader via
SetupAPI + ``DiInstallDevice`` and registers ``DeviceInterfaceGUIDs`` so
standard non-admin Windows reception accounts can open and capture from the
reader directly.

Protocol & frame decoding follow the documented uru4000 USB wire behavior:
  - Vendor control request 0x04 (0x40 write / 0xC0 read) for registers:
    0x07 HWSTAT, 0x33 SCRAMBLE_DATA_INDEX, 0x34 SCRAMBLE_DATA_KEY,
    0x4E MODE (0x10 wait finger, 0x12 wait removal, 0x20 capture, 0x70 off),
    0xF0 DEVICE_INFO (16 bytes).
  - Interrupt IN endpoint 0x81: 56AA (scan power ready), 0101 (finger on),
    0200 (finger off), 0800 (failed-scan warning).
  - Bulk IN endpoint 0x82: 64-byte header + up to 384x290 8-bit grayscale
    samples with optional LFSR de-scrambling and 255-p ridge polarity
    standardization (dark ridges on bright valleys).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import ctypes
import os
from pathlib import Path
import platform
import re
import secrets
import struct
import sys
import threading
import time
from typing import Callable, List, Optional, Sequence, Tuple

IS_WINDOWS = platform.system() == "Windows"

DIGITALPERSONA_VID = 0x05BA
SUPPORTED_PIDS = (0x000A, 0x0007, 0x0008)  # 4500/4000B first, then 4000/kbd
_VID_PID_RE = re.compile(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})", re.IGNORECASE)

# Canonical DeviceInterfaceGUID registered by J-ONE's inbox WinUSB installer
JONE_WINUSB_GUID_STR = "{A7F8D6A1-4B3D-4E5A-9C1F-8A2B3C4D5E6F}"
USB_DEVICE_INTERFACE_GUID_STR = "{A5DCBF10-6530-11D2-901F-00C04FB951ED}"

# USB / uru4000 constants
EP_INTR = 0x81
EP_DATA = 0x82

REQ_CTRL_OUT = 0x40
REQ_CTRL_IN = 0xC0
CMD_REGISTER = 0x04

REG_HWSTAT = 0x07
REG_SCRAMBLE_DATA_INDEX = 0x33
REG_SCRAMBLE_DATA_KEY = 0x34
REG_MODE = 0x4E
REG_DEVICE_INFO = 0xF0

MODE_INIT = 0x00
MODE_AWAIT_FINGER_ON = 0x10
MODE_AWAIT_FINGER_OFF = 0x12
MODE_CAPTURE = 0x20
MODE_OFF = 0x70

IRQ_SCANPWR_ON = 0x56AA
IRQ_FINGER_ON = 0x0101
IRQ_FINGER_OFF = 0x0200
IRQ_DEATH = 0x0800

IMAGE_WIDTH = 384
IMAGE_HEIGHT = 290
HEADER_SIZE = 64
TOTAL_IMAGE_BUFFER_SIZE = HEADER_SIZE + (IMAGE_WIDTH * IMAGE_HEIGHT)

BLOCKF_CHANGE_KEY = 0x80
BLOCKF_NO_KEY_UPDATE = 0x04
BLOCKF_ENCRYPTED = 0x02
BLOCKF_NOT_PRESENT = 0x01


class WinUsbError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: str = "error", retry: bool = True):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry = retry


@dataclass
class WinUsbDeviceDescriptor:
    interface_path: str
    vendor_id: int
    product_id: int
    instance_id: str = ""
    serial: str = ""
    firmware: str = ""
    driver_service: str = ""


# ---------------------------------------------------------------------------
# Pure-Python uru4000 LFSR De-Scrambling & Frame Parser (platform-independent)
# ---------------------------------------------------------------------------
def lfsr_update_key(key: int) -> int:
    """Advance 32-bit uru4000 LFSR stream state (taps 0x9248144d)."""
    bit = key & 0x9248144D
    bit ^= (bit << 16) & 0xFFFFFFFF
    bit ^= (bit << 8) & 0xFFFFFFFF
    bit ^= (bit << 4) & 0xFFFFFFFF
    bit ^= (bit << 2) & 0xFFFFFFFF
    bit ^= (bit << 1) & 0xFFFFFFFF
    return ((bit & 0x80000000) | ((key >> 1) & 0x7FFFFFFF)) & 0xFFFFFFFF


def lfsr_decode_block(data: bytearray, start: int, length: int, key: int) -> int:
    """Decrypt ``length`` bytes in-place inside ``data[start:start+length]``."""
    end = start + length
    if length <= 0 or end > len(data):
        return key
    for i in range(start, end - 1):
        xorbyte = (
            (((key >> 4) & 1) << 0)
            | (((key >> 8) & 1) << 1)
            | (((key >> 11) & 1) << 2)
            | (((key >> 14) & 1) << 3)
            | (((key >> 18) & 1) << 4)
            | (((key >> 21) & 1) << 5)
            | (((key >> 24) & 1) << 6)
            | (((key >> 29) & 1) << 7)
        )
        key = lfsr_update_key(key)
        data[i] = (data[i + 1] ^ xorbyte) & 0xFF
    data[end - 1] = 0
    return lfsr_update_key(key)


def _is_frame_scrambled(raw_pixels: Sequence[int], num_lines: int) -> bool:
    """Heuristic from libfprint/uru4000: row0/row1 variance >= 5000 indicates scrambling."""
    if num_lines < 2 or len(raw_pixels) < IMAGE_WIDTH * 2:
        return False
    row0 = raw_pixels[0:IMAGE_WIDTH]
    row1 = raw_pixels[IMAGE_WIDTH:IMAGE_WIDTH * 2]
    mean = (sum(row0) + sum(row1)) / (IMAGE_WIDTH * 2)
    dev2 = sum((x - mean) ** 2 for x in row0) / IMAGE_WIDTH
    return dev2 >= 5000.0


def decode_uru4000_frame(
    raw_buffer: bytes,
    *,
    exchange_key: Callable[[int], int],
    invert_polarity: bool = True,
    flip_180: bool = False,
) -> bytes:
    """Validate, optionally LFSR-descramble, expand blocks, and normalize a frame.

    Returns 384x290 8-bit grayscale bytes (dark ridges on bright background when
    ``invert_polarity=True``).
    """
    if len(raw_buffer) < HEADER_SIZE:
        raise WinUsbError("CAPTURE_FAILED", f"Short uru4000 frame ({len(raw_buffer)} bytes).", status="capture_quality")

    num_lines = struct.unpack_from("<H", raw_buffer, 4)[0]
    key_number = raw_buffer[6]
    if num_lines == 0 or num_lines > IMAGE_HEIGHT:
        raise WinUsbError(
            "CAPTURE_FAILED",
            f"Invalid uru4000 line count {num_lines} in capture header.",
            status="capture_quality",
        )

    needed = HEADER_SIZE + num_lines * IMAGE_WIDTH
    if len(raw_buffer) < needed:
        raise WinUsbError(
            "CAPTURE_FAILED",
            f"Truncated uru4000 frame: got {len(raw_buffer)} bytes, expected at least {needed}.",
            status="capture_quality",
        )

    descriptors: List[Tuple[int, int]] = []
    consumed_src_lines = 0
    total_out_lines = 0
    for b in range(15):
        off = 16 + b * 2
        flags = raw_buffer[off]
        n_lines = raw_buffer[off + 1]
        if n_lines == 0 or consumed_src_lines >= num_lines:
            break
        if total_out_lines + n_lines > IMAGE_HEIGHT:
            raise WinUsbError("CAPTURE_FAILED", "uru4000 block descriptors exceed canvas height.", status="capture_quality")
        descriptors.append((flags, n_lines))
        total_out_lines += n_lines
        if (flags & BLOCKF_NOT_PRESENT) == 0:
            consumed_src_lines += n_lines

    if not descriptors:
        descriptors.append((0, num_lines))
    elif consumed_src_lines > num_lines:
        raise WinUsbError("CAPTURE_FAILED", "uru4000 descriptors exceed declared source lines.", status="capture_quality")

    src = bytearray(raw_buffer[HEADER_SIZE:needed])
    scrambled = _is_frame_scrambled(src, num_lines)
    if scrambled:
        key = exchange_key(key_number)
        src_line = 0
        for flags, n_lines in descriptors:
            if src_line >= num_lines:
                break
            if flags & BLOCKF_CHANGE_KEY:
                key_number = (key_number + 1) & 0xFF
                key = exchange_key(key_number)
            block_bytes = IMAGE_WIDTH * n_lines
            mode_bits = flags & (BLOCKF_NO_KEY_UPDATE | BLOCKF_ENCRYPTED)
            if mode_bits == BLOCKF_ENCRYPTED:
                key = lfsr_decode_block(src, src_line * IMAGE_WIDTH, block_bytes, key)
            elif mode_bits == 0:
                for _ in range(block_bytes):
                    key = lfsr_update_key(key)
            if (flags & BLOCKF_NOT_PRESENT) == 0:
                src_line += n_lines

    # Expand blocks into 384x290 output canvas (handling BLOCKF_NOT_PRESENT row reuse)
    canvas = bytearray(IMAGE_WIDTH * IMAGE_HEIGHT)
    src_line = 0
    out_line = 0
    for flags, n_lines in descriptors:
        if src_line >= num_lines or out_line >= IMAGE_HEIGHT:
            break
        copy_lines = min(n_lines, num_lines - src_line, IMAGE_HEIGHT - out_line)
        s0 = src_line * IMAGE_WIDTH
        d0 = out_line * IMAGE_WIDTH
        byte_len = copy_lines * IMAGE_WIDTH
        canvas[d0:d0 + byte_len] = src[s0:s0 + byte_len]
        out_line += copy_lines
        if (flags & BLOCKF_NOT_PRESENT) == 0:
            src_line += copy_lines

    if invert_polarity:
        for i in range(len(canvas)):
            canvas[i] = 255 - canvas[i]

    if flip_180:
        canvas.reverse()

    return bytes(canvas)


# ---------------------------------------------------------------------------
# Windows SetupAPI / WinUSB / NewDev ctypes layer
# ---------------------------------------------------------------------------
if IS_WINDOWS:
    from ctypes import wintypes

    _PTR_SIZE = ctypes.sizeof(ctypes.c_void_p)
    _SETUPAPI_PACK = 8 if _PTR_SIZE == 8 else 1

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _SP_DEVINFO_DATA(ctypes.Structure):
        _pack_ = _SETUPAPI_PACK
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("ClassGuid", _GUID),
            ("DevInst", wintypes.DWORD),
            ("Reserved", ctypes.c_size_t),
        ]

    class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _pack_ = _SETUPAPI_PACK
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InterfaceClassGuid", _GUID),
            ("Flags", wintypes.DWORD),
            ("Reserved", ctypes.c_size_t),
        ]

    class _SP_DEVINSTALL_PARAMS_W(ctypes.Structure):
        _pack_ = _SETUPAPI_PACK
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("Flags", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
            ("hwndParent", wintypes.HWND),
            ("InstallMsgHandler", ctypes.c_void_p),
            ("InstallMsgHandlerContext", ctypes.c_void_p),
            ("FileQueue", ctypes.c_void_p),
            ("ClassInstallReserved", ctypes.c_size_t),
            ("Reserved", wintypes.DWORD),
            ("DriverPath", wintypes.WCHAR * 260),
        ]

    class _SP_DRVINFO_DATA_V2_W(ctypes.Structure):
        _pack_ = _SETUPAPI_PACK
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("DriverType", wintypes.DWORD),
            ("Reserved", ctypes.c_size_t),
            ("Description", wintypes.WCHAR * 256),
            ("MfgName", wintypes.WCHAR * 256),
            ("ProviderName", wintypes.WCHAR * 256),
            ("DriverDate", ctypes.c_uint64),
            ("DriverVersion", ctypes.c_uint64),
        ]

    class _SP_CLASSINSTALL_HEADER(ctypes.Structure):
        _pack_ = _SETUPAPI_PACK
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InstallFunction", wintypes.DWORD),
        ]

    class _SP_PROPCHANGE_PARAMS(ctypes.Structure):
        _pack_ = _SETUPAPI_PACK
        _fields_ = [
            ("ClassInstallHeader", _SP_CLASSINSTALL_HEADER),
            ("StateChange", wintypes.DWORD),
            ("Scope", wintypes.DWORD),
            ("HwProfile", wintypes.DWORD),
        ]

    class _WINUSB_SETUP_PACKET(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("RequestType", ctypes.c_ubyte),
            ("Request", ctypes.c_ubyte),
            ("Value", ctypes.c_uint16),
            ("Index", ctypes.c_uint16),
            ("Length", ctypes.c_uint16),
        ]

    class _USB_INTERFACE_DESCRIPTOR(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("bLength", ctypes.c_ubyte),
            ("bDescriptorType", ctypes.c_ubyte),
            ("bInterfaceNumber", ctypes.c_ubyte),
            ("bAlternateSetting", ctypes.c_ubyte),
            ("bNumEndpoints", ctypes.c_ubyte),
            ("bInterfaceClass", ctypes.c_ubyte),
            ("bInterfaceSubClass", ctypes.c_ubyte),
            ("bInterfaceProtocol", ctypes.c_ubyte),
            ("iInterface", ctypes.c_ubyte),
        ]

    class _WINUSB_PIPE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PipeType", ctypes.c_int),
            ("PipeId", ctypes.c_ubyte),
            ("MaximumPacketSize", ctypes.c_uint16),
            ("Interval", ctypes.c_ubyte),
        ]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    def _parse_guid(guid_str: str) -> _GUID:
        clean = guid_str.strip().strip("{}")
        parts = clean.split("-")
        if len(parts) != 5:
            raise ValueError(f"Invalid GUID string: {guid_str!r}")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        d4_bytes = bytes.fromhex(parts[3] + parts[4])
        g = _GUID()
        g.Data1 = d1
        g.Data2 = d2
        g.Data3 = d3
        g.Data4 = (ctypes.c_ubyte * 8)(*d4_bytes)
        return g


def _win32_libs():
    if not IS_WINDOWS:
        raise WinUsbError("SDK_UNAVAILABLE", "WinUSB is only supported on Windows.", status="sdk_unavailable", retry=False)
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    winusb = ctypes.WinDLL("winusb", use_last_error=True)

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.CancelIoEx.restype = wintypes.BOOL
    kernel32.IsWow64Process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel32.IsWow64Process.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_SP_DEVINFO_DATA)]
    setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_GUID),
        wintypes.DWORD, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA), ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_SP_DEVINFO_DATA),
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    setupapi.SetupDiOpenDevRegKey.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    ]
    setupapi.SetupDiOpenDevRegKey.restype = wintypes.HKEY
    setupapi.SetupDiCreateDevRegKeyW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
    ]
    setupapi.SetupDiCreateDevRegKeyW.restype = wintypes.HKEY
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    advapi32.RegQueryValueExW.argtypes = [
        wintypes.HKEY, wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.RegQueryValueExW.restype = wintypes.LONG
    advapi32.RegSetValueExW.argtypes = [
        wintypes.HKEY, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD,
    ]
    advapi32.RegSetValueExW.restype = wintypes.LONG
    advapi32.RegCloseKey.argtypes = [wintypes.HKEY]
    advapi32.RegCloseKey.restype = wintypes.LONG

    winusb.WinUsb_Initialize.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    winusb.WinUsb_Initialize.restype = wintypes.BOOL
    winusb.WinUsb_Free.argtypes = [ctypes.c_void_p]
    winusb.WinUsb_Free.restype = wintypes.BOOL
    winusb.WinUsb_QueryInterfaceSettings.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.POINTER(_USB_INTERFACE_DESCRIPTOR),
    ]
    winusb.WinUsb_QueryInterfaceSettings.restype = wintypes.BOOL
    winusb.WinUsb_QueryPipe.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.POINTER(_WINUSB_PIPE_INFORMATION),
    ]
    winusb.WinUsb_QueryPipe.restype = wintypes.BOOL
    winusb.WinUsb_SetPipePolicy.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
    ]
    winusb.WinUsb_SetPipePolicy.restype = wintypes.BOOL
    winusb.WinUsb_ControlTransfer.argtypes = [
        ctypes.c_void_p, _WINUSB_SETUP_PACKET, ctypes.c_void_p,
        wintypes.ULONG, ctypes.POINTER(wintypes.ULONG), ctypes.c_void_p,
    ]
    winusb.WinUsb_ControlTransfer.restype = wintypes.BOOL
    winusb.WinUsb_ReadPipe.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p,
        wintypes.ULONG, ctypes.POINTER(wintypes.ULONG), ctypes.c_void_p,
    ]
    winusb.WinUsb_ReadPipe.restype = wintypes.BOOL
    winusb.WinUsb_AbortPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
    winusb.WinUsb_AbortPipe.restype = wintypes.BOOL
    winusb.WinUsb_ResetPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
    winusb.WinUsb_ResetPipe.restype = wintypes.BOOL
    winusb.WinUsb_FlushPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
    winusb.WinUsb_FlushPipe.restype = wintypes.BOOL
    winusb.WinUsb_GetDescriptor.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_uint16,
        ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
    ]
    winusb.WinUsb_GetDescriptor.restype = wintypes.BOOL
    winusb.WinUsb_GetOverlappedResult.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG), wintypes.BOOL,
    ]
    winusb.WinUsb_GetOverlappedResult.restype = wintypes.BOOL

    return kernel32, setupapi, advapi32, winusb


def _read_dev_multi_sz(advapi32, hkey, value_name: str) -> List[str]:
    from ctypes import wintypes
    reg_type = wintypes.DWORD(0)
    size = wintypes.DWORD(0)
    rc = advapi32.RegQueryValueExW(hkey, value_name, None, ctypes.byref(reg_type), None, ctypes.byref(size))
    if rc != 0 or size.value < 2:
        return []
    buf = ctypes.create_string_buffer(size.value)
    rc = advapi32.RegQueryValueExW(hkey, value_name, None, ctypes.byref(reg_type), buf, ctypes.byref(size))
    if rc != 0:
        return []
    text = buf.raw[: size.value].decode("utf-16-le", errors="ignore")
    return [part.strip() for part in text.split("\x00") if part.strip()]


def _enumerate_interface_paths_for_guid(setupapi, guid_str: str) -> List[Tuple[str, int, int]]:
    """Return [(interface_path, vid, pid), ...] matching DigitalPersona USB devices."""
    from ctypes import wintypes

    DIGCF_PRESENT = 0x00000002
    DIGCF_DEVICEINTERFACE = 0x00000010
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    cb_detail = 8 if _PTR_SIZE == 8 else 6

    guid = _parse_guid(guid_str)
    hdev = setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if not hdev or hdev == INVALID_HANDLE:
        return []

    found: List[Tuple[str, int, int]] = []
    try:
        idx = 0
        if_data = _SP_DEVICE_INTERFACE_DATA()
        if_data.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
        while setupapi.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), idx, ctypes.byref(if_data)):
            idx += 1
            req = wintypes.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(if_data), None, 0, ctypes.byref(req), None)
            if req.value < cb_detail + 2:
                continue
            buf = ctypes.create_string_buffer(req.value)
            struct.pack_into("<I", buf, 0, cb_detail)
            dev_info = _SP_DEVINFO_DATA()
            dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(if_data), buf, req.value, None, ctypes.byref(dev_info)
            ):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            m = _VID_PID_RE.search(path)
            if not m:
                continue
            vid, pid = int(m.group(1), 16), int(m.group(2), 16)
            if vid != DIGITALPERSONA_VID or pid not in SUPPORTED_PIDS:
                continue
            found.append((path, vid, pid))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return found


def discover_winusb_devices() -> Tuple[List[WinUsbDeviceDescriptor], List[str]]:
    """Discover DigitalPersona WinUSB interfaces and report missing GUID issues."""
    if not IS_WINDOWS:
        return [], []
    from ctypes import wintypes

    _kernel32, setupapi, advapi32, _winusb = _win32_libs()
    DIGCF_PRESENT = 0x00000002
    DIGCF_ALLCLASSES = 0x00000004
    SPDRP_HARDWAREID = 0x00000001
    SPDRP_SERVICE = 0x00000004
    DICS_FLAG_GLOBAL = 0x00000001
    DIREG_DEV = 0x00000001
    KEY_READ = 0x00020019
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    INVALID_HKEY = ctypes.c_void_p(-1).value

    candidate_guids: List[str] = [JONE_WINUSB_GUID_STR]
    missing_guid_instances: List[str] = []

    hdev = setupapi.SetupDiGetClassDevsW(None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if hdev and hdev != INVALID_HANDLE:
        def _prop(dev_info, prop_id: int) -> str:
            buf = ctypes.create_unicode_buffer(1024)
            req = wintypes.DWORD(0)
            if not setupapi.SetupDiGetDeviceRegistryPropertyW(
                hdev, ctypes.byref(dev_info), prop_id, None, buf, ctypes.sizeof(buf), ctypes.byref(req)
            ):
                return ""
            return ctypes.wstring_at(buf, max(0, (req.value // 2) - 1)).replace("\x00", " ").strip()

        try:
            idx = 0
            dev_info = _SP_DEVINFO_DATA()
            dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            while setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(dev_info)):
                idx += 1
                hw_id = _prop(dev_info, SPDRP_HARDWAREID)
                m = _VID_PID_RE.search(hw_id or "")
                if not m or int(m.group(1), 16) != DIGITALPERSONA_VID:
                    continue
                svc = (_prop(dev_info, SPDRP_SERVICE) or "").strip()
                if svc.lower() != "winusb":
                    continue
                hkey = setupapi.SetupDiOpenDevRegKey(hdev, ctypes.byref(dev_info), DICS_FLAG_GLOBAL, 0, DIREG_DEV, KEY_READ)
                guids: List[str] = []
                if hkey and hkey != INVALID_HKEY:
                    try:
                        guids = _read_dev_multi_sz(advapi32, hkey, "DeviceInterfaceGUIDs")
                        if not guids:
                            single = _read_dev_multi_sz(advapi32, hkey, "DeviceInterfaceGUID")
                            guids.extend(single)
                    finally:
                        advapi32.RegCloseKey(hkey)
                if not guids:
                    missing_guid_instances.append(hw_id.split(" ")[0])
                else:
                    for g in guids:
                        if g not in candidate_guids:
                            candidate_guids.append(g)
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)

    if USB_DEVICE_INTERFACE_GUID_STR not in candidate_guids:
        candidate_guids.append(USB_DEVICE_INTERFACE_GUID_STR)

    seen_paths = set()
    devices: List[WinUsbDeviceDescriptor] = []
    for guid_str in candidate_guids:
        try:
            matches = _enumerate_interface_paths_for_guid(setupapi, guid_str)
        except Exception:
            continue
        for path, vid, pid in matches:
            norm = path.lower()
            if norm in seen_paths:
                continue
            seen_paths.add(norm)
            devices.append(WinUsbDeviceDescriptor(
                interface_path=path,
                vendor_id=vid,
                product_id=pid,
                driver_service="WinUSB",
            ))

    # Prefer PID 0x000A (4500/4000B) first
    devices.sort(key=lambda d: SUPPORTED_PIDS.index(d.product_id) if d.product_id in SUPPORTED_PIDS else 99)
    return devices, missing_guid_instances


# ---------------------------------------------------------------------------
# WinUsbUru4000 Hardware Session
# ---------------------------------------------------------------------------
class WinUsbUru4000:
    """Exclusive WinUSB handle + uru4000 state machine for DigitalPersona 4500."""

    def __init__(self, descriptor: WinUsbDeviceDescriptor):
        self.descriptor = descriptor
        self._file_handle = None
        self._usb_handle = None
        self._kernel32 = None
        self._winusb = None
        self._lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._finger_still_on = False
        self._initialized = False
        self._is_encrypted_profile = descriptor.product_id == 0x000A

    @classmethod
    def open_first(cls) -> Tuple[Optional["WinUsbUru4000"], str]:
        """Discover and initialize the first connected WinUSB DigitalPersona reader."""
        devices, missing_guids = discover_winusb_devices()
        if not devices:
            if missing_guids:
                return None, (
                    "WinUSB is bound to the DigitalPersona 4500, but its DeviceInterfaceGUIDs registry key is missing. "
                    "Run workstation_agent\\install_reader_agent.bat as Administrator to complete WinUSB interface setup."
                )
            return None, "No DigitalPersona WinUSB interface found."

        last_err = ""
        for desc in devices:
            dev = cls(desc)
            try:
                dev.open()
                return dev, ""
            except WinUsbError as exc:
                last_err = exc.message
                dev.close()
        return None, last_err or "Could not open the WinUSB DigitalPersona reader."

    def is_open(self) -> bool:
        return bool(self._usb_handle and self._file_handle)

    def open(self) -> None:
        if self.is_open():
            return
        from ctypes import wintypes

        kernel32, _setupapi, _advapi32, winusb = _win32_libs()
        self._kernel32 = kernel32
        self._winusb = winusb

        GENERIC_READ_WRITE = 0xC0000000
        FILE_SHARE_READ_WRITE = 0x00000003
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x00000080
        FILE_FLAG_OVERLAPPED = 0x40000000
        INVALID_HANDLE = ctypes.c_void_p(-1).value

        # Exclusive share=0 ensures two agents never race for the sensor; fallback share=R/W if needed by WinUSB
        handle = kernel32.CreateFileW(
            self.descriptor.interface_path,
            GENERIC_READ_WRITE,
            0,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OVERLAPPED,
            None,
        )
        if not handle or handle == INVALID_HANDLE:
            err = ctypes.get_last_error()
            if err in (5, 32):
                raise WinUsbError(
                    "READER_BUSY",
                    "The DigitalPersona 4500 is held open by another process. Close any competing fingerprint software and retry.",
                    status="busy",
                )
            # Some WinUSB drivers require FILE_SHARE_READ | FILE_SHARE_WRITE
            handle = kernel32.CreateFileW(
                self.descriptor.interface_path,
                GENERIC_READ_WRITE,
                FILE_SHARE_READ_WRITE,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OVERLAPPED,
                None,
            )
        if not handle or handle == INVALID_HANDLE:
            err = ctypes.get_last_error()
            raise WinUsbError(
                "DEVICE_OPEN_FAILED",
                f"CreateFileW failed on WinUSB reader interface (Win32 error {err}).",
                status="error",
            )

        usb_handle = ctypes.c_void_p(0)
        if not winusb.WinUsb_Initialize(handle, ctypes.byref(usb_handle)) or not usb_handle.value:
            err = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            if err in (5, 32):
                raise WinUsbError(
                    "READER_BUSY",
                    "Another process currently holds the DigitalPersona 4500 WinUSB interface.",
                    status="busy",
                )
            raise WinUsbError(
                "DEVICE_OPEN_FAILED",
                f"WinUsb_Initialize failed (Win32 error {err}).",
                status="error",
            )

        self._file_handle = handle
        self._usb_handle = usb_handle

        try:
            self._verify_interface_and_configure_pipes()
            self._read_usb_strings()
            self._init_hardware(leave_low_power=True)
            self._initialized = True
        except Exception:
            self.close()
            raise

    def _verify_interface_and_configure_pipes(self) -> None:
        from ctypes import wintypes

        iface = _USB_INTERFACE_DESCRIPTOR()
        if not self._winusb.WinUsb_QueryInterfaceSettings(self._usb_handle, 0, ctypes.byref(iface)):
            raise WinUsbError("DEVICE_OPEN_FAILED", "Could not query WinUSB interface descriptor.")
        if iface.bInterfaceClass != 0xFF or iface.bNumEndpoints < 2:
            raise WinUsbError(
                "DEVICE_OPEN_FAILED",
                f"Unexpected USB interface class 0x{iface.bInterfaceClass:02X} / endpoints {iface.bNumEndpoints}.",
            )

        found_intr = False
        found_bulk = False
        for i in range(iface.bNumEndpoints):
            pipe = _WINUSB_PIPE_INFORMATION()
            if not self._winusb.WinUsb_QueryPipe(self._usb_handle, 0, i, ctypes.byref(pipe)):
                continue
            if pipe.PipeId == EP_INTR:
                found_intr = True
            elif pipe.PipeId == EP_DATA:
                found_bulk = True
        if not (found_intr and found_bulk):
            raise WinUsbError("DEVICE_OPEN_FAILED", "Reader is missing expected EP 0x81 / EP 0x82 endpoints.")

        PIPE_TRANSFER_TIMEOUT = 0x03
        AUTO_CLEAR_STALL = 0x02

        intr_timeout = wintypes.ULONG(250)
        bulk_timeout = wintypes.ULONG(1500)
        auto_clear = ctypes.c_ubyte(1)
        self._winusb.WinUsb_SetPipePolicy(self._usb_handle, EP_INTR, PIPE_TRANSFER_TIMEOUT, 4, ctypes.byref(intr_timeout))
        self._winusb.WinUsb_SetPipePolicy(self._usb_handle, EP_DATA, PIPE_TRANSFER_TIMEOUT, 4, ctypes.byref(bulk_timeout))
        self._winusb.WinUsb_SetPipePolicy(self._usb_handle, EP_INTR, AUTO_CLEAR_STALL, 1, ctypes.byref(auto_clear))
        self._winusb.WinUsb_SetPipePolicy(self._usb_handle, EP_DATA, AUTO_CLEAR_STALL, 1, ctypes.byref(auto_clear))

    def _read_usb_strings(self) -> None:
        from ctypes import wintypes

        dev_desc = ctypes.create_string_buffer(18)
        xfer = wintypes.ULONG(0)
        if self._winusb.WinUsb_GetDescriptor(self._usb_handle, 0x01, 0, 0, dev_desc, 18, ctypes.byref(xfer)) and xfer.value >= 18:
            i_serial = dev_desc.raw[16]
            if i_serial:
                sbuf = ctypes.create_string_buffer(256)
                sxfer = wintypes.ULONG(0)
                if self._winusb.WinUsb_GetDescriptor(self._usb_handle, 0x03, i_serial, 0x0409, sbuf, 256, ctypes.byref(sxfer)):
                    slen = min(int(sxfer.value), sbuf.raw[0] if sxfer.value else 0)
                    if slen > 2:
                        self.descriptor.serial = sbuf.raw[2:slen].decode("utf-16-le", errors="ignore").strip("\x00 ")

    def _finish_overlapped(self, ok: bool, ov, xfer, wait_ms: int) -> Tuple[int, bool]:
        """Resolve an async WinUSB I/O call safely; returns (bytes_transferred, timed_out)."""
        if ok:
            return int(xfer.value), False
        err = ctypes.get_last_error()
        if err != 997:  # not ERROR_IO_PENDING
            if err in (121, 995):
                return 0, True
            if err in (1167, 31, 22, 2):
                raise WinUsbError("READER_GONE", f"USB reader disconnected during transfer (error {err}).", status="not_connected")
            raise WinUsbError("CAPTURE_FAILED", f"WinUSB transfer failed (Win32 error {err}).")

        wait_rc = int(self._kernel32.WaitForSingleObject(ov.hEvent, max(50, int(wait_ms))))
        if wait_rc == 0:  # WAIT_OBJECT_0
            if self._winusb.WinUsb_GetOverlappedResult(self._usb_handle, ctypes.byref(ov), ctypes.byref(xfer), False):
                return int(xfer.value), False
            err2 = ctypes.get_last_error()
            if err2 in (121, 995):
                return 0, True
            if err2 in (1167, 31, 22, 2):
                raise WinUsbError("READER_GONE", f"USB reader disconnected (error {err2}).", status="not_connected")
            raise WinUsbError("CAPTURE_FAILED", f"WinUsb_GetOverlappedResult failed (Win32 error {err2}).")

        # Cancel pending IRP and wait synchronously before returning so buffer cannot be freed early
        self._kernel32.CancelIoEx(self._file_handle, ctypes.byref(ov))
        self._winusb.WinUsb_GetOverlappedResult(self._usb_handle, ctypes.byref(ov), ctypes.byref(xfer), True)
        return 0, True

    def _ctrl_read(self, reg: int, length: int = 1) -> bytes:
        from ctypes import wintypes

        pkt = _WINUSB_SETUP_PACKET(REQ_CTRL_IN, CMD_REGISTER, reg & 0xFFFF, 0, length & 0xFFFF)
        buf = ctypes.create_string_buffer(max(1, length))
        xfer = wintypes.ULONG(0)
        ov = _OVERLAPPED()
        ov.hEvent = self._kernel32.CreateEventW(None, True, False, None)
        if not ov.hEvent:
            raise WinUsbError("CAPTURE_FAILED", "CreateEventW failed for WinUSB control read.")
        try:
            ok = bool(self._winusb.WinUsb_ControlTransfer(self._usb_handle, pkt, buf, length, ctypes.byref(xfer), ctypes.byref(ov)))
            count, timed_out = self._finish_overlapped(ok, ov, xfer, 1500)
            if timed_out:
                raise WinUsbError("CAPTURE_FAILED", f"USB control read reg 0x{reg:02X} timed out.")
            return buf.raw[:count]
        finally:
            self._kernel32.CloseHandle(ov.hEvent)

    def _ctrl_write(self, reg: int, data: bytes) -> None:
        from ctypes import wintypes

        pkt = _WINUSB_SETUP_PACKET(REQ_CTRL_OUT, CMD_REGISTER, reg & 0xFFFF, 0, len(data) & 0xFFFF)
        buf = ctypes.create_string_buffer(data, len(data))
        xfer = wintypes.ULONG(0)
        ov = _OVERLAPPED()
        ov.hEvent = self._kernel32.CreateEventW(None, True, False, None)
        if not ov.hEvent:
            raise WinUsbError("CAPTURE_FAILED", "CreateEventW failed for WinUSB control write.")
        try:
            ok = bool(self._winusb.WinUsb_ControlTransfer(self._usb_handle, pkt, buf, len(data), ctypes.byref(xfer), ctypes.byref(ov)))
            _count, timed_out = self._finish_overlapped(ok, ov, xfer, 1500)
            if timed_out:
                raise WinUsbError("CAPTURE_FAILED", f"USB control write reg 0x{reg:02X} timed out.")
        finally:
            self._kernel32.CloseHandle(ov.hEvent)

    def _read_pipe(self, pipe_id: int, size: int, timeout_ms: int | None = None) -> Tuple[bytes, bool]:
        """Read from pipe_id with safe OVERLAPPED handling. Returns (data, timed_out)."""
        from ctypes import wintypes

        wait_ms = max(50, int(timeout_ms)) if timeout_ms is not None else 1500
        if timeout_ms is not None:
            PIPE_TRANSFER_TIMEOUT = 0x03
            val = wintypes.ULONG(wait_ms)
            self._winusb.WinUsb_SetPipePolicy(self._usb_handle, pipe_id, PIPE_TRANSFER_TIMEOUT, 4, ctypes.byref(val))

        buf = ctypes.create_string_buffer(size)
        xfer = wintypes.ULONG(0)
        ov = _OVERLAPPED()
        ov.hEvent = self._kernel32.CreateEventW(None, True, False, None)
        if not ov.hEvent:
            raise WinUsbError("CAPTURE_FAILED", "CreateEventW failed for WinUSB pipe read.")
        try:
            ok = bool(self._winusb.WinUsb_ReadPipe(self._usb_handle, pipe_id, buf, size, ctypes.byref(xfer), ctypes.byref(ov)))
            count, timed_out = self._finish_overlapped(ok, ov, xfer, wait_ms + 100)
            if timed_out:
                return b"", True
            return buf.raw[:count], False
        finally:
            self._kernel32.CloseHandle(ov.hEvent)

    def _drain_interrupts(self, max_reads: int = 4) -> None:
        self._winusb.WinUsb_FlushPipe(self._usb_handle, EP_INTR)
        for _ in range(max_reads):
            data, timed_out = self._read_pipe(EP_INTR, 64, timeout_ms=40)
            if timed_out or not data:
                break

    def _read_hwstat(self) -> int:
        raw = self._ctrl_read(REG_HWSTAT, 1)
        if not raw:
            raise WinUsbError("READER_GONE", "Reader returned empty HWSTAT.")
        return raw[0]

    def _set_mode(self, mode: int) -> None:
        self._ctrl_write(REG_MODE, bytes([mode & 0xFF]))

    def _init_hardware(self, *, leave_low_power: bool = False) -> None:
        """Power-up handshake and diagnostic register verification."""
        self._drain_interrupts()
        hwstat = self._read_hwstat()

        # Recovery if bits 7 & 2 are stuck set (uru4000 rebootpwr state machine)
        if (hwstat & 0x84) == 0x84:
            for _ in range(100):
                self._ctrl_write(REG_HWSTAT, bytes([hwstat & 0x0F]))
                hwstat = self._read_hwstat()
                if hwstat & 0x01:
                    break
                time.sleep(0.01)

        if (hwstat & 0x80) == 0:
            self._ctrl_write(REG_HWSTAT, bytes([hwstat | 0x80]))
            time.sleep(0.015)

        powered = False
        for _attempt in range(3):
            self._drain_interrupts(max_reads=2)
            hwstat = self._read_hwstat()
            for _ in range(100):
                self._ctrl_write(REG_HWSTAT, bytes([hwstat & 0x0F]))
                hwstat = self._read_hwstat()
                if (hwstat & 0x80) == 0:
                    break
                time.sleep(0.01)

            deadline = time.monotonic() + 0.40
            while time.monotonic() < deadline:
                irq, timed_out = self._read_pipe(EP_INTR, 64, timeout_ms=150)
                if not timed_out and len(irq) >= 2:
                    irq_type = (irq[0] << 8) | irq[1]
                    if irq_type == IRQ_SCANPWR_ON:
                        powered = True
                        break
            if powered:
                break
            # Cycle low-power before retry
            self._ctrl_write(REG_HWSTAT, bytes([hwstat | 0x80]))
            time.sleep(0.02)

        if not powered and (self._read_hwstat() & 0x80) != 0:
            raise WinUsbError("DEVICE_OPEN_FAILED", "DigitalPersona 4500 scan power did not initialize (56AA missing).")

        info = self._ctrl_read(REG_DEVICE_INFO, 16)
        if len(info) >= 12:
            self.descriptor.firmware = f"{info[10]:02x}{info[11]:02x}/{info[4]:02x}{info[5]:02x}"

        self._set_mode(MODE_OFF)
        if leave_low_power:
            self._ctrl_write(REG_HWSTAT, bytes([0x80]))

    def ping(self) -> bool:
        """Non-destructive liveness check (no LED flash) for heartbeats."""
        if not self.is_open():
            return False
        with self._lock:
            try:
                _ = self._read_hwstat()
                return True
            except WinUsbError:
                return False

    def finger_detected(self) -> bool:
        """Poll removal status so multi-scan enrollment waits for finger lift."""
        if not self.is_open():
            return False
        if not self._finger_still_on:
            return False
        with self._lock:
            try:
                if self._read_hwstat() & 0x80:
                    self._init_hardware(leave_low_power=False)
                self._set_mode(MODE_AWAIT_FINGER_OFF)
                irq, timed_out = self._read_pipe(EP_INTR, 64, timeout_ms=140)
                if not timed_out and len(irq) >= 2 and ((irq[0] << 8) | irq[1]) == IRQ_FINGER_OFF:
                    self._finger_still_on = False
                    return False
                return self._finger_still_on
            except WinUsbError:
                self._finger_still_on = False
                return False
            finally:
                try:
                    self._set_mode(MODE_OFF)
                    self._ctrl_write(REG_HWSTAT, bytes([0x80]))
                except Exception:
                    pass

    def capture(self, *, timeout_ms: int = 15000, on_phase: Optional[Callable[[str], None]] = None) -> bytes:
        """Wait for finger placement, capture a 384x290 500 DPI frame, and normalize polarity."""
        if not self.is_open():
            raise WinUsbError("READER_NOT_OPEN", "The WinUSB reader is not open.", status="not_connected")
        if not self._capture_lock.acquire(blocking=False):
            raise WinUsbError("READER_BUSY", "The reader is busy with another capture.", status="busy")
        try:
            return self._capture_locked(timeout_ms=timeout_ms, on_phase=on_phase)
        finally:
            self._capture_lock.release()

    def _emit(self, cb: Optional[Callable[[str], None]], phase: str) -> None:
        if cb is not None:
            try:
                cb(phase)
            except Exception:
                pass

    def _exchange_scramble_key(self, key_index: int) -> int:
        seed = secrets.randbits(31)
        payload = struct.pack("<BI", key_index & 0xFF, seed)
        self._ctrl_write(REG_SCRAMBLE_DATA_INDEX, payload)
        resp = self._ctrl_read(REG_SCRAMBLE_DATA_KEY, 4)
        if len(resp) < 4:
            raise WinUsbError("CAPTURE_FAILED", "Short scramble key response from reader.")
        return (struct.unpack("<I", resp[:4])[0] ^ seed) & 0xFFFFFFFF

    def _capture_locked(self, *, timeout_ms: int, on_phase: Optional[Callable[[str], None]]) -> bytes:
        deadline = time.monotonic() + max(0.5, min(float(timeout_ms) / 1000.0, 60.0))
        with self._lock:
            try:
                # Ensure sensor power is awake
                if self._read_hwstat() & 0x80:
                    self._init_hardware(leave_low_power=False)

                # If a previous capture just ended, confirm finger lift before arming next read
                if self._finger_still_on:
                    self._set_mode(MODE_AWAIT_FINGER_OFF)
                    lift_deadline = min(deadline, time.monotonic() + 2.5)
                    while time.monotonic() < lift_deadline:
                        irq, timed_out = self._read_pipe(EP_INTR, 64, timeout_ms=150)
                        if not timed_out and len(irq) >= 2 and ((irq[0] << 8) | irq[1]) == IRQ_FINGER_OFF:
                            self._finger_still_on = False
                            break
                    self._finger_still_on = False

                self._drain_interrupts()
                self._emit(on_phase, "waiting_finger")
                self._set_mode(MODE_AWAIT_FINGER_ON)

                # Wait for IRQ_FINGER_ON (0x0101)
                finger_on = False
                while time.monotonic() < deadline:
                    irq, timed_out = self._read_pipe(EP_INTR, 64, timeout_ms=200)
                    if timed_out or len(irq) < 2:
                        continue
                    irq_type = (irq[0] << 8) | irq[1]
                    if irq_type == IRQ_FINGER_ON:
                        finger_on = True
                        break
                    if irq_type == IRQ_DEATH:
                        raise WinUsbError("CAPTURE_FAILED", "Sensor reported transient 0x0800 state.", status="capture_quality")

                if not finger_on:
                    raise WinUsbError(
                        "CAPTURE_TIMEOUT",
                        "No finger was detected before the capture timeout.",
                        status="capture_timeout",
                    )

                self._emit(on_phase, "finger_detected")
                self._emit(on_phase, "capturing")

                self._winusb.WinUsb_FlushPipe(self._usb_handle, EP_DATA)
                self._set_mode(MODE_CAPTURE)

                raw_buffer = bytearray()
                read_deadline = min(deadline + 2.0, time.monotonic() + 3.0)
                while len(raw_buffer) < TOTAL_IMAGE_BUFFER_SIZE and time.monotonic() < read_deadline:
                    # Read in large single transfer first (short transfer ends frame cleanly!)
                    chunk, timed_out = self._read_pipe(EP_DATA, TOTAL_IMAGE_BUFFER_SIZE - len(raw_buffer), timeout_ms=1200)
                    if chunk:
                        raw_buffer.extend(chunk)
                        if len(chunk) < (TOTAL_IMAGE_BUFFER_SIZE - (len(raw_buffer) - len(chunk))):
                            # Short USB bulk transfer signals end of sensor frame
                            if len(raw_buffer) >= HEADER_SIZE:
                                num_lines = struct.unpack_from("<H", raw_buffer, 4)[0]
                                if 0 < num_lines <= IMAGE_HEIGHT and len(raw_buffer) >= HEADER_SIZE + num_lines * IMAGE_WIDTH:
                                    break
                    if timed_out:
                        break

                # Immediately request removal detection & check if finger lifted right away
                self._finger_still_on = True
                self._set_mode(MODE_AWAIT_FINGER_OFF)
                irq_after, timed_out_after = self._read_pipe(EP_INTR, 64, timeout_ms=60)
                if not timed_out_after and len(irq_after) >= 2 and ((irq_after[0] << 8) | irq_after[1]) == IRQ_FINGER_OFF:
                    self._finger_still_on = False

                image = decode_uru4000_frame(
                    bytes(raw_buffer),
                    exchange_key=self._exchange_scramble_key,
                    invert_polarity=True,
                    flip_180=not self._is_encrypted_profile,
                )
                self._emit(on_phase, "captured")
                return image
            finally:
                try:
                    self._set_mode(MODE_OFF)
                    self._ctrl_write(REG_HWSTAT, bytes([0x80]))
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._usb_handle and self._winusb is not None:
                try:
                    self._set_mode(MODE_OFF)
                    self._ctrl_write(REG_HWSTAT, bytes([0x80]))
                except Exception:
                    pass
                try:
                    self._winusb.WinUsb_AbortPipe(self._usb_handle, EP_INTR)
                    self._winusb.WinUsb_AbortPipe(self._usb_handle, EP_DATA)
                except Exception:
                    pass
                try:
                    self._winusb.WinUsb_Free(self._usb_handle)
                except Exception:
                    pass
            if self._file_handle and self._kernel32 is not None:
                try:
                    self._kernel32.CloseHandle(self._file_handle)
                except Exception:
                    pass
            self._usb_handle = None
            self._file_handle = None
            self._initialized = False
            self._finger_still_on = False


# ---------------------------------------------------------------------------
# Elevated One-Click Inbox winusb.inf SetupAPI Binder (Zero Downloads/Certs)
# ---------------------------------------------------------------------------
def bind_winusb_driver(*, guid_str: str = JONE_WINUSB_GUID_STR, force: bool = False) -> dict:
    """Bind Microsoft's inbox ``%SystemRoot%\\INF\\winusb.inf`` to VID_05BA readers.

    Requires Administrator privileges and a native (non-WoW64) Python process.
    Does not download drivers, generate self-signed certificates, or touch
    third-party INF packages.
    """
    if not IS_WINDOWS:
        raise WinUsbError("SDK_UNAVAILABLE", "bind_winusb_driver only runs on Windows.", retry=False)

    from ctypes import wintypes

    kernel32, setupapi, advapi32, _winusb = _win32_libs()
    newdev = ctypes.WinDLL("newdev", use_last_error=True)

    # Check WoW64 (32-bit process on 64-bit Windows cannot call DiInstallDevice)
    is_wow64 = wintypes.BOOL(0)
    if kernel32.IsWow64Process(kernel32.GetCurrentProcess(), ctypes.byref(is_wow64)) and is_wow64.value:
        raise WinUsbError(
            "WINUSB_WOW64",
            "Driver binding must run from 64-bit Python on 64-bit Windows (ERROR_IN_WOW64).",
            retry=False,
        )

    setupapi.SetupDiGetDeviceInstallParamsW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_SP_DEVINSTALL_PARAMS_W),
    ]
    setupapi.SetupDiGetDeviceInstallParamsW.restype = wintypes.BOOL
    setupapi.SetupDiSetDeviceInstallParamsW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_SP_DEVINSTALL_PARAMS_W),
    ]
    setupapi.SetupDiSetDeviceInstallParamsW.restype = wintypes.BOOL
    setupapi.SetupDiBuildDriverInfoList.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
    ]
    setupapi.SetupDiBuildDriverInfoList.restype = wintypes.BOOL
    setupapi.SetupDiEnumDriverInfoW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_SP_DRVINFO_DATA_V2_W),
    ]
    setupapi.SetupDiEnumDriverInfoW.restype = wintypes.BOOL
    setupapi.SetupDiSetSelectedDriverW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_SP_DRVINFO_DATA_V2_W),
    ]
    setupapi.SetupDiSetSelectedDriverW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDriverInfoList.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
    ]
    setupapi.SetupDiDestroyDriverInfoList.restype = wintypes.BOOL
    setupapi.SetupDiSetClassInstallParamsW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.c_void_p, wintypes.DWORD,
    ]
    setupapi.SetupDiSetClassInstallParamsW.restype = wintypes.BOOL
    setupapi.SetupDiCallClassInstaller.argtypes = [
        wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA),
    ]
    setupapi.SetupDiCallClassInstaller.restype = wintypes.BOOL

    newdev.DiInstallDevice.argtypes = [
        wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA),
        ctypes.POINTER(_SP_DRVINFO_DATA_V2_W), wintypes.DWORD, ctypes.POINTER(wintypes.BOOL),
    ]
    newdev.DiInstallDevice.restype = wintypes.BOOL

    DIGCF_PRESENT = 0x00000002
    DIGCF_ALLCLASSES = 0x00000004
    SPDRP_HARDWAREID = 0x00000001
    SPDRP_SERVICE = 0x00000004
    DI_ENUMSINGLEINF = 0x00010000
    DI_QUIETINSTALL = 0x00800000
    DI_FLAGSEX_ALLOWEXCLUDEDDRVS = 0x00000800
    SPDIT_CLASSDRIVER = 0x00000001
    DICS_FLAG_GLOBAL = 0x00000001
    DIREG_DEV = 0x00000001
    REG_MULTI_SZ = 7
    DIF_PROPERTYCHANGE = 0x00000012
    DICS_PROPCHANGE = 0x00000003
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    INVALID_HKEY = ctypes.c_void_p(-1).value

    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    winusb_inf = os.path.join(system_root, "INF", "winusb.inf")
    if not os.path.isfile(winusb_inf):
        raise WinUsbError("WINUSB_INF_MISSING", f"Windows inbox driver file not found: {winusb_inf}", retry=False)

    hdev = setupapi.SetupDiGetClassDevsW(None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if not hdev or hdev == INVALID_HANDLE:
        raise WinUsbError("SETUPAPI_FAILED", f"SetupDiGetClassDevsW failed (error {ctypes.get_last_error()}).")

    def _get_prop(dev_info, prop_id: int) -> str:
        buf = ctypes.create_unicode_buffer(1024)
        req = wintypes.DWORD(0)
        if not setupapi.SetupDiGetDeviceRegistryPropertyW(
            hdev, ctypes.byref(dev_info), prop_id, None, buf, ctypes.sizeof(buf), ctypes.byref(req)
        ):
            return ""
        return ctypes.wstring_at(buf, max(0, (req.value // 2) - 1)).replace("\x00", " ").strip()

    bound: List[dict] = []
    reboot_required = False
    try:
        idx = 0
        dev_info = _SP_DEVINFO_DATA()
        dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
        while setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(dev_info)):
            idx += 1
            hw_id = _get_prop(dev_info, SPDRP_HARDWAREID)
            m = _VID_PID_RE.search(hw_id or "")
            if not m or int(m.group(1), 16) != DIGITALPERSONA_VID or int(m.group(2), 16) not in SUPPORTED_PIDS:
                continue

            current_svc = (_get_prop(dev_info, SPDRP_SERVICE) or "").strip()
            already_winusb = current_svc.lower() == "winusb"

            if not already_winusb or force:
                params = _SP_DEVINSTALL_PARAMS_W()
                params.cbSize = ctypes.sizeof(_SP_DEVINSTALL_PARAMS_W)
                if not setupapi.SetupDiGetDeviceInstallParamsW(hdev, ctypes.byref(dev_info), ctypes.byref(params)):
                    raise WinUsbError("SETUPAPI_FAILED", f"SetupDiGetDeviceInstallParamsW failed (error {ctypes.get_last_error()}).")
                params.Flags |= DI_ENUMSINGLEINF | DI_QUIETINSTALL
                params.FlagsEx |= DI_FLAGSEX_ALLOWEXCLUDEDDRVS
                params.DriverPath = winusb_inf
                if not setupapi.SetupDiSetDeviceInstallParamsW(hdev, ctypes.byref(dev_info), ctypes.byref(params)):
                    raise WinUsbError("SETUPAPI_FAILED", f"SetupDiSetDeviceInstallParamsW failed (error {ctypes.get_last_error()}).")

                if not setupapi.SetupDiBuildDriverInfoList(hdev, ctypes.byref(dev_info), SPDIT_CLASSDRIVER):
                    raise WinUsbError("SETUPAPI_FAILED", f"SetupDiBuildDriverInfoList failed (error {ctypes.get_last_error()}).")

                selected_drv = None
                try:
                    drv_idx = 0
                    drv_info = _SP_DRVINFO_DATA_V2_W()
                    drv_info.cbSize = ctypes.sizeof(_SP_DRVINFO_DATA_V2_W)
                    while setupapi.SetupDiEnumDriverInfoW(hdev, ctypes.byref(dev_info), SPDIT_CLASSDRIVER, drv_idx, ctypes.byref(drv_info)):
                        drv_idx += 1
                        desc = (drv_info.Description or "").lower()
                        if "winusb" in desc:
                            selected_drv = _SP_DRVINFO_DATA_V2_W()
                            ctypes.memmove(ctypes.byref(selected_drv), ctypes.byref(drv_info), ctypes.sizeof(_SP_DRVINFO_DATA_V2_W))
                            break
                    if selected_drv is None:
                        raise WinUsbError("WINUSB_DRIVER_NOT_FOUND", "Windows inbox winusb.inf did not enumerate a WinUsb Device driver.")

                    if not setupapi.SetupDiSetSelectedDriverW(hdev, ctypes.byref(dev_info), ctypes.byref(selected_drv)):
                        raise WinUsbError("SETUPAPI_FAILED", f"SetupDiSetSelectedDriverW failed (error {ctypes.get_last_error()}).")

                    need_reboot = wintypes.BOOL(0)
                    if not newdev.DiInstallDevice(None, hdev, ctypes.byref(dev_info), ctypes.byref(selected_drv), 0, ctypes.byref(need_reboot)):
                        err = ctypes.get_last_error()
                        if err == 5:
                            raise WinUsbError("ADMIN_REQUIRED", "Administrator privileges are required to bind the WinUSB driver.", retry=False)
                        raise WinUsbError("DIINSTALL_FAILED", f"DiInstallDevice(winusb.inf) failed (Win32 error 0x{err:08X}).")
                    if need_reboot.value:
                        reboot_required = True
                finally:
                    setupapi.SetupDiDestroyDriverInfoList(hdev, ctypes.byref(dev_info), SPDIT_CLASSDRIVER)

            # Write DeviceInterfaceGUIDs to Device Parameters so WinUSB exposes the interface to standard users
            hkey = setupapi.SetupDiCreateDevRegKeyW(hdev, ctypes.byref(dev_info), DICS_FLAG_GLOBAL, 0, DIREG_DEV, None, None)
            if not hkey or hkey == INVALID_HKEY:
                err = ctypes.get_last_error()
                raise WinUsbError("REGISTRY_WRITE_FAILED", f"SetupDiCreateDevRegKeyW failed (Win32 error {err}).")
            try:
                multi_sz = (guid_str + "\x00\x00").encode("utf-16-le")
                buf = ctypes.create_string_buffer(multi_sz, len(multi_sz))
                rc = advapi32.RegSetValueExW(hkey, "DeviceInterfaceGUIDs", 0, REG_MULTI_SZ, buf, len(multi_sz))
                if rc != 0:
                    raise WinUsbError("REGISTRY_WRITE_FAILED", f"RegSetValueExW(DeviceInterfaceGUIDs) failed (error {rc}).")
            finally:
                advapi32.RegCloseKey(hkey)

            # Restart only this USB device node so winusb.sys loads the new DeviceInterfaceGUIDs immediately
            prop_params = _SP_PROPCHANGE_PARAMS()
            prop_params.ClassInstallHeader.cbSize = ctypes.sizeof(_SP_CLASSINSTALL_HEADER)
            prop_params.ClassInstallHeader.InstallFunction = DIF_PROPERTYCHANGE
            prop_params.StateChange = DICS_PROPCHANGE
            prop_params.Scope = DICS_FLAG_GLOBAL
            prop_params.HwProfile = 0
            if setupapi.SetupDiSetClassInstallParamsW(
                hdev, ctypes.byref(dev_info), ctypes.byref(prop_params), ctypes.sizeof(_SP_PROPCHANGE_PARAMS)
            ):
                if not setupapi.SetupDiCallClassInstaller(DIF_PROPERTYCHANGE, hdev, ctypes.byref(dev_info)):
                    err = ctypes.get_last_error()
                    # 0x0BC2 = ERROR_SUCCESS_REBOOT_REQUIRED
                    if err == 0x0BC2:
                        reboot_required = True

            bound.append({
                "hardware_id": hw_id.split(" ")[0],
                "previous_service": current_svc or "none",
                "new_service": "WinUSB",
                "guid": guid_str,
            })
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)

    if not bound:
        raise WinUsbError(
            "READER_NOT_CONNECTED",
            "No DigitalPersona 4500 USB device (VID_05BA) is plugged in. Plug in the reader and re-run as Administrator.",
            status="not_connected",
        )
    return {"bound": bound, "reboot_required": reboot_required, "inf": winusb_inf}


def revert_winusb_driver() -> dict:
    """Remove WinUSB binding on VID_05BA devices and rescan so Windows restores its default driver."""
    if not IS_WINDOWS:
        raise WinUsbError("SDK_UNAVAILABLE", "revert_winusb_driver only runs on Windows.", retry=False)
    import subprocess
    from ctypes import wintypes

    _kernel32, setupapi, _advapi32, _winusb = _win32_libs()
    DIGCF_PRESENT = 0x00000002
    DIGCF_ALLCLASSES = 0x00000004
    SPDRP_HARDWAREID = 0x00000001
    SPDRP_SERVICE = 0x00000004
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    setupapi.SetupDiGetDeviceInstanceIdW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA),
        wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    setupapi.SetupDiGetDeviceInstanceIdW.restype = wintypes.BOOL

    hdev = setupapi.SetupDiGetClassDevsW(None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if not hdev or hdev == INVALID_HANDLE:
        raise WinUsbError("SETUPAPI_FAILED", f"SetupDiGetClassDevsW failed (error {ctypes.get_last_error()}).")

    targets: List[str] = []
    try:
        idx = 0
        dev_info = _SP_DEVINFO_DATA()
        dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
        while setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(dev_info)):
            idx += 1
            buf = ctypes.create_unicode_buffer(1024)
            req = wintypes.DWORD(0)
            if not setupapi.SetupDiGetDeviceRegistryPropertyW(
                hdev, ctypes.byref(dev_info), SPDRP_HARDWAREID, None, buf, ctypes.sizeof(buf), ctypes.byref(req)
            ):
                continue
            hw_id = ctypes.wstring_at(buf, max(0, (req.value // 2) - 1)).replace("\x00", " ").strip()
            m = _VID_PID_RE.search(hw_id)
            if not m or int(m.group(1), 16) != DIGITALPERSONA_VID or int(m.group(2), 16) not in SUPPORTED_PIDS:
                continue
            sbuf = ctypes.create_unicode_buffer(256)
            sreq = wintypes.DWORD(0)
            svc = ""
            if setupapi.SetupDiGetDeviceRegistryPropertyW(
                hdev, ctypes.byref(dev_info), SPDRP_SERVICE, None, sbuf, ctypes.sizeof(sbuf), ctypes.byref(sreq)
            ):
                svc = ctypes.wstring_at(sbuf, max(0, (sreq.value // 2) - 1)).replace("\x00", "").strip().lower()
            if svc != "winusb":
                continue
            ibuf = ctypes.create_unicode_buffer(512)
            if setupapi.SetupDiGetDeviceInstanceIdW(hdev, ctypes.byref(dev_info), ibuf, 512, ctypes.byref(req)):
                targets.append(ibuf.value)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)

    reverted: List[str] = []
    for inst_id in targets:
        proc = subprocess.run(["pnputil", "/remove-device", inst_id], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise WinUsbError("REVERT_FAILED", f"pnputil /remove-device failed: {(proc.stderr or proc.stdout).strip()}")
        reverted.append(inst_id)
    if reverted:
        subprocess.run(["pnputil", "/scan-devices"], capture_output=True, text=True, timeout=20)
    return {"reverted": reverted}


def main(argv: Optional[Sequence[str]] = None) -> int:
    import json

    parser = argparse.ArgumentParser(description="J-ONE DigitalPersona WinUSB utility")
    parser.add_argument("--bind-winusb", action="store_true", help="Bind Windows inbox winusb.inf to VID_05BA&PID_000A (requires Admin)")
    parser.add_argument("--revert-winusb", action="store_true", help="Remove WinUSB binding and let Windows restore default driver")
    parser.add_argument("--force", action="store_true", help="Rebind even if already on WinUSB")
    parser.add_argument("--probe", action="store_true", help="Discover and test-open the DigitalPersona WinUSB device")
    parser.add_argument("--result-file", default="", help="Optional path to write JSON outcome (for UAC callers)")
    args = parser.parse_args(argv)

    def _emit_result(payload: dict, *, is_error: bool = False) -> None:
        text = json.dumps(payload, indent=2)
        if args.result_file:
            try:
                Path(args.result_file).parent.mkdir(parents=True, exist_ok=True)
                Path(args.result_file).write_text(text, encoding="utf-8")
            except OSError:
                pass
        print(text, file=sys.stderr if is_error else sys.stdout)

    try:
        if args.bind_winusb:
            res = bind_winusb_driver(force=args.force)
            _emit_result({"ok": True, **res})
            return 0
        if args.revert_winusb:
            res = revert_winusb_driver()
            _emit_result({"ok": True, **res})
            return 0
        if args.probe:
            dev, err = WinUsbUru4000.open_first()
            if dev is None:
                _emit_result({"ok": False, "error": err})
                return 2
            try:
                _emit_result({
                    "ok": True,
                    "interface_path": dev.descriptor.interface_path,
                    "serial": dev.descriptor.serial,
                    "firmware": dev.descriptor.firmware,
                    "vid": f"0x{dev.descriptor.vendor_id:04X}",
                    "pid": f"0x{dev.descriptor.product_id:04X}",
                })
                return 0
            finally:
                dev.close()
        devices, missing = discover_winusb_devices()
        _emit_result({
            "devices": [d.__dict__ for d in devices],
            "missing_guids": missing,
        })
        return 0
    except WinUsbError as exc:
        _emit_result({"ok": False, "code": exc.code, "error": exc.message}, is_error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
