"""Optional Windows Biometric Framework (winbio.dll) raw capture helper.

Windows 11 binds the DigitalPersona 4500 to Microsoft's inbox WBF driver
(WUDFRd / uruwbf) by default. Under standard non-administrator desktop
accounts, ``WinBioOpenSession(..., WINBIO_FLAG_RAW)`` returns ``E_ACCESSDENIED``
(0x80070005), which is why J-ONE's installer binds Windows' inbox ``WinUSB``
driver by default.

When running with raw WBF access (for example under an Administrator session or
LocalSystem service) AND a sensor driver that populates ANSI 381-2004
``StandardDataBlock`` pixels, this module provides a clean raw-capture fallback.
Otherwise it fails fast and honestly so the agent tells the operator to run
``install_reader_agent.bat`` as Administrator to bind ``WinUSB``.
"""
from __future__ import annotations

import ctypes
import platform
import struct
import threading
from typing import Callable, Optional, Tuple

IS_WINDOWS = platform.system() == "Windows"

WINBIO_TYPE_FINGERPRINT = 0x00000008
WINBIO_POOL_SYSTEM = 0x00000001
WINBIO_FLAG_RAW = 0x00000001
WINBIO_NO_PURPOSE_AVAILABLE = 0x00
WINBIO_DATA_FLAG_RAW = 0x20
WINBIO_DB_DEFAULT = ctypes.c_void_p(1)

WINBIO_E_CANCELED = 0x80098003
WINBIO_E_NO_CAPTURE = 0x80098004
WINBIO_E_BAD_CAPTURE = 0x80098008
WINBIO_E_CONFIGURATION_FAILURE = 0x80098026
WINBIO_E_UNSUPPORTED_DATA_FORMAT = 0x8009800C
E_ACCESSDENIED = 0x80070005
E_NOTIMPL = 0x80004001


class WbfError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: str = "driver_mode_mismatch", retry: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry = retry


if IS_WINDOWS:
    from ctypes import wintypes

    class _WINBIO_BIR_DATA(ctypes.Structure):
        _fields_ = [
            ("Size", wintypes.ULONG),
            ("Offset", wintypes.ULONG),
        ]

    class _WINBIO_BIR(ctypes.Structure):
        _fields_ = [
            ("HeaderBlock", _WINBIO_BIR_DATA),
            ("StandardDataBlock", _WINBIO_BIR_DATA),
            ("VendorDataBlock", _WINBIO_BIR_DATA),
            ("SignatureBlock", _WINBIO_BIR_DATA),
        ]

    class _WINBIO_REGISTERED_FORMAT(ctypes.Structure):
        _fields_ = [
            ("Owner", wintypes.USHORT),
            ("Type", wintypes.USHORT),
        ]

    class _WINBIO_BDB_ANSI_381_HEADER(ctypes.Structure):
        _fields_ = [
            ("RecordLength", ctypes.c_uint64),
            ("FormatIdentifier", wintypes.ULONG),
            ("VersionNumber", wintypes.ULONG),
            ("ProductId", _WINBIO_REGISTERED_FORMAT),
            ("CaptureDeviceId", wintypes.USHORT),
            ("ImageAcquisitionLevel", wintypes.USHORT),
            ("HorizontalScanResolution", wintypes.USHORT),
            ("VerticalScanResolution", wintypes.USHORT),
            ("HorizontalImageResolution", wintypes.USHORT),
            ("VerticalImageResolution", wintypes.USHORT),
            ("ElementCount", ctypes.c_ubyte),
            ("ScaleUnits", ctypes.c_ubyte),
            ("PixelDepth", ctypes.c_ubyte),
            ("ImageCompressionAlg", ctypes.c_ubyte),
            ("Reserved", wintypes.USHORT),
        ]

    class _WINBIO_BDB_ANSI_381_RECORD(ctypes.Structure):
        _fields_ = [
            ("BlockLength", wintypes.ULONG),
            ("HorizontalLineLength", wintypes.USHORT),
            ("VerticalLineLength", wintypes.USHORT),
            ("Position", ctypes.c_ubyte),
            ("CountOfViews", ctypes.c_ubyte),
            ("ViewNumber", ctypes.c_ubyte),
            ("ImageQuality", ctypes.c_ubyte),
            ("ImpressionType", ctypes.c_ubyte),
            ("Reserved", ctypes.c_ubyte),
        ]


def parse_ansi_381_standard_block(block: bytes) -> Tuple[bytes, int, int, int]:
    """Extract (pixels, width, height, dpi) from a WINBIO StandardDataBlock."""
    if not block or len(block) < 54:
        raise WbfError("CAPTURE_FAILED", "WBF StandardDataBlock is empty or truncated.", status="capture_quality")

    # Standard WINBIO_BDB_ANSI_381_HEADER + WINBIO_BDB_ANSI_381_RECORD (supports both MSVC 40+16 and packed 38+14)
    if IS_WINDOWS:
        hdr_size = ctypes.sizeof(_WINBIO_BDB_ANSI_381_HEADER)
        rec_size = ctypes.sizeof(_WINBIO_BDB_ANSI_381_RECORD)
        hdr = _WINBIO_BDB_ANSI_381_HEADER.from_buffer_copy(block[:hdr_size])
        rec = _WINBIO_BDB_ANSI_381_RECORD.from_buffer_copy(block[hdr_size:hdr_size + rec_size])
        width = int(rec.HorizontalLineLength)
        height = int(rec.VerticalLineLength)
        h_res = int(hdr.HorizontalImageResolution)
        scale = int(hdr.ScaleUnits)
        pixel_depth = int(hdr.PixelDepth)
        comp = int(hdr.ImageCompressionAlg)
        block_len = int(rec.BlockLength)
    else:
        hdr_size = 40
        rec_size = 16
        h_res = struct.unpack_from("<H", block, 28)[0]
        scale = block[33]
        pixel_depth = block[34]
        comp = block[35]
        block_len, width, height = struct.unpack_from("<IHH", block, hdr_size)

    if comp != 0 or pixel_depth != 8 or width < 64 or height < 64:
        raise WbfError(
            "CAPTURE_FAILED",
            f"Unsupported WBF image format (depth={pixel_depth}, compression={comp}, {width}x{height}).",
            status="driver_mode_mismatch",
        )

    dpi = int(round(h_res * 2.54)) if scale == 2 and h_res else (h_res or 500)
    needed = width * height
    pixel_start = hdr_size + rec_size
    if len(block) < pixel_start + needed and block_len >= needed:
        # Handle tight-packed ANSI 381 record offsets if any driver uses 38+14
        alt_start = hdr_size + max(14, block_len - needed)
        if len(block) >= alt_start + needed:
            pixel_start = alt_start
    if len(block) < pixel_start + needed:
        raise WbfError("CAPTURE_FAILED", "WBF ANSI 381 sample buffer is shorter than expected.", status="capture_quality")
    return bytes(block[pixel_start:pixel_start + needed]), width, height, dpi


class WbfCaptureDevice:
    """Optional raw capture session via Windows Biometric Framework (winbio.dll)."""

    def __init__(self):
        self._winbio = None
        self._session = None
        self._lock = threading.Lock()

    @classmethod
    def try_open(cls) -> Tuple[Optional["WbfCaptureDevice"], str]:
        if not IS_WINDOWS:
            return None, "WBF is only available on Windows."
        dev = cls()
        try:
            dev.open()
            return dev, ""
        except WbfError as exc:
            dev.close()
            return None, exc.message

    def is_open(self) -> bool:
        return self._session is not None

    def open(self) -> None:
        if not IS_WINDOWS:
            raise WbfError("SDK_UNAVAILABLE", "WBF is only available on Windows.")
        from ctypes import wintypes

        try:
            winbio = ctypes.WinDLL("winbio", use_last_error=True)
        except OSError as exc:
            raise WbfError("DRIVER_MODE_MISMATCH", f"winbio.dll could not be loaded: {exc}")

        winbio.WinBioOpenSession.argtypes = [
            wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG), ctypes.c_size_t, ctypes.c_void_p,
            ctypes.POINTER(wintypes.ULONG),
        ]
        winbio.WinBioOpenSession.restype = ctypes.c_uint32
        winbio.WinBioCloseSession.argtypes = [wintypes.ULONG]
        winbio.WinBioCloseSession.restype = ctypes.c_uint32
        winbio.WinBioCaptureSample.argtypes = [
            wintypes.ULONG, ctypes.c_ubyte, ctypes.c_ubyte,
            ctypes.POINTER(wintypes.ULONG), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(wintypes.ULONG),
        ]
        winbio.WinBioCaptureSample.restype = ctypes.c_uint32
        winbio.WinBioFree.argtypes = [ctypes.c_void_p]
        winbio.WinBioFree.restype = ctypes.c_uint32
        if hasattr(winbio, "WinBioAcquireFocus"):
            winbio.WinBioAcquireFocus.argtypes = []
            winbio.WinBioAcquireFocus.restype = ctypes.c_uint32
        if hasattr(winbio, "WinBioCancel"):
            winbio.WinBioCancel.argtypes = [wintypes.ULONG]
            winbio.WinBioCancel.restype = ctypes.c_uint32

        session = wintypes.ULONG(0)
        hr = int(winbio.WinBioOpenSession(
            WINBIO_TYPE_FINGERPRINT,
            WINBIO_POOL_SYSTEM,
            WINBIO_FLAG_RAW,
            None,
            0,
            WINBIO_DB_DEFAULT,
            ctypes.byref(session),
        )) & 0xFFFFFFFF

        if hr != 0:
            if hr == E_ACCESSDENIED:
                raise WbfError(
                    "DRIVER_MODE_MISMATCH",
                    "The DigitalPersona 4500 is using Windows' WBF (Windows Hello) driver (WUDFRd), which blocks "
                    "standard accounts from raw fingerprint capture (E_ACCESSDENIED). Run "
                    "workstation_agent\\install_reader_agent.bat as Administrator once to switch it to Windows' "
                    "built-in WinUSB driver — no DigitalPersona SDK purchase required.",
                )
            raise WbfError(
                "DRIVER_MODE_MISMATCH",
                f"WBF raw session failed to open (HRESULT 0x{hr:08X}). Run install_reader_agent.bat as Administrator "
                "to switch the reader to Windows' built-in WinUSB driver.",
            )

        self._winbio = winbio
        self._session = session

    def ping(self) -> bool:
        return self._session is not None

    def capture(self, *, timeout_ms: int = 15000, on_phase: Optional[Callable[[str], None]] = None) -> Tuple[bytes, int, int, int]:
        if self._session is None or self._winbio is None:
            raise WbfError("READER_NOT_OPEN", "WBF session is not open.", status="not_connected")
        from ctypes import wintypes

        with self._lock:
            if hasattr(self._winbio, "WinBioAcquireFocus"):
                self._winbio.WinBioAcquireFocus()
            if on_phase is not None:
                try:
                    on_phase("waiting_finger")
                except Exception:
                    pass

            unit_id = wintypes.ULONG(0)
            sample_ptr = ctypes.c_void_p(0)
            sample_size = ctypes.c_size_t(0)
            reject_detail = wintypes.ULONG(0)

            timer = threading.Timer(max(1.0, float(timeout_ms) / 1000.0), self._cancel_capture)
            timer.daemon = True
            timer.start()
            try:
                hr = int(self._winbio.WinBioCaptureSample(
                    self._session,
                    WINBIO_NO_PURPOSE_AVAILABLE,
                    WINBIO_DATA_FLAG_RAW,
                    ctypes.byref(unit_id),
                    ctypes.byref(sample_ptr),
                    ctypes.byref(sample_size),
                    ctypes.byref(reject_detail),
                )) & 0xFFFFFFFF
            finally:
                timer.cancel()

            try:
                if hr != 0:
                    if hr in (WINBIO_E_CANCELED, WINBIO_E_NO_CAPTURE):
                        raise WbfError("CAPTURE_TIMEOUT", "Timed out waiting for a finger on the WBF sensor.", status="capture_timeout", retry=True)
                    if hr == WINBIO_E_BAD_CAPTURE:
                        raise WbfError("CAPTURE_QUALITY", f"WBF rejected scan quality (detail {reject_detail.value}).", status="capture_quality", retry=True)
                    if hr in (E_ACCESSDENIED, E_NOTIMPL, WINBIO_E_UNSUPPORTED_DATA_FORMAT):
                        raise WbfError(
                            "DRIVER_MODE_MISMATCH",
                            f"WBF raw capture was refused by the driver (0x{hr:08X}). Switch to WinUSB via install_reader_agent.bat as Administrator.",
                            status="driver_mode_mismatch",
                        )
                    raise WbfError("CAPTURE_FAILED", f"WBF capture failed (HRESULT 0x{hr:08X}).", status="error", retry=True)

                if not sample_ptr.value or sample_size.value < ctypes.sizeof(_WINBIO_BIR):
                    raise WbfError("CAPTURE_FAILED", "WBF returned an empty biometric sample.", status="capture_quality", retry=True)

                raw_bir = ctypes.string_at(sample_ptr.value, int(sample_size.value))
                bir = _WINBIO_BIR.from_buffer_copy(raw_bir[: ctypes.sizeof(_WINBIO_BIR)])
                std_off = int(bir.StandardDataBlock.Offset)
                std_len = int(bir.StandardDataBlock.Size)
                if std_len == 0 or std_off + std_len > len(raw_bir):
                    raise WbfError(
                        "DRIVER_MODE_MISMATCH",
                        "WBF driver did not populate StandardDataBlock raw image. Switch to WinUSB via install_reader_agent.bat as Administrator.",
                        status="driver_mode_mismatch",
                    )
                if on_phase is not None:
                    try:
                        on_phase("captured")
                    except Exception:
                        pass
                return parse_ansi_381_standard_block(raw_bir[std_off:std_off + std_len])
            finally:
                if sample_ptr.value:
                    try:
                        self._winbio.WinBioFree(sample_ptr)
                    except Exception:
                        pass

    def _cancel_capture(self) -> None:
        if self._session is not None and self._winbio is not None and hasattr(self._winbio, "WinBioCancel"):
            try:
                self._winbio.WinBioCancel(self._session)
            except Exception:
                pass

    def close(self) -> None:
        if self._session is not None and self._winbio is not None:
            try:
                self._winbio.WinBioCloseSession(self._session)
            except Exception:
                pass
        self._session = None
        self._winbio = None
