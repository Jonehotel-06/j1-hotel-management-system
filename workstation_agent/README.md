# J-ONE Reader Agent (Windows) — DigitalPersona U.are.U 4500

The native Windows component that owns the DigitalPersona 4500 (`VID_05BA&PID_000A`) for J-ONE fingerprint attendance. It runs zero local HTTP servers or sockets (`127.0.0.1:8787` is retired) and communicates only over outbound HTTPS using HMAC-SHA256 signed requests.

## Three-tier driver & biometric architecture (zero paid SDK by default)

1. **`WINUSB` (Primary, zero paid SDK)**: Direct pure-Python `winusb.dll` + SetupAPI `uru4000` wire driver (`dp_winusb.py`) using Microsoft's signed inbox `%SystemRoot%\INF\winusb.inf`, paired with J-ONE's stdlib pure-Python minutiae extractor, ISO/IEC 19794-2:2005 FMR encoder, Hough/Procrustes matcher, and multi-scan enrollment engine (`open_biometrics.py`).
2. **`LEGACY_SDK` (Optional, when already installed)**: If an authorized HID U.are.U SDK (`dpfpdd.dll` + `dpfj.dll`) and non-WBF HID driver are installed, `dp_sdk.py` supports them automatically unless the device is bound to `WinUSB`.
3. **`WBF` (Optional raw fallback)**: `dp_wbf.py` attempts `winbio.dll` `WinBioCaptureSample(WINBIO_DATA_FLAG_RAW)` if the reader is on `WUDFRd`; when denied for standard users (`E_ACCESSDENIED`), it fails fast into `DRIVER_MODE_MISMATCH` with one-step WinUSB migration guidance.

Readiness is **always proven**, never assumed from a running Python process or USB detection alone.

## Files

| File | Role |
|---|---|
| `jone_reader_agent.py` | CLI (`--diagnose`, `--self-test-capture`, `--bind-winusb`, `--revert-winusb`), supervised loop, `jone-reader:` URI handler |
| `agent_core.py` | Honest device state machine, signed HTTPS protocol client, identify/enrol flows |
| `agent_store.py` | DPAPI-protected config + gallery cache, request spool, log, mutex, local liveness |
| `dp_sdk.py` | 3-tier hardware/biometric orchestrator (`dp_sdk` / `winusb` / `wbf` + `open_biometrics`) and vendor ctypes ABI |
| `dp_winusb.py` | Pure-Python WinUSB ctypes driver, `uru4000` LFSR frame decoder, elevated inbox `winusb.inf` binder/reverter |
| `dp_wbf.py` | Optional Windows Biometric Framework (`winbio.dll`) ANSI 381 raw sample capture fallback |
| `open_biometrics.py` | Pure-Python 500 DPI ridge enhancer, Zhang-Suen thinner, Crossing Number minutiae extractor, ISO 19794-2 encoder/matcher |
| `install_reader_agent.ps1` / `.bat` | One-time installer: isolated Python 3.12.10, automatic inbox WinUSB binding, readiness proof |
| `uninstall_reader_agent.ps1` | Removal (`-Purge` removes local keys; `-RevertDriver` restores default Windows WBF driver) |

## Install (once, reception PC)

Double-click `install_reader_agent.bat` (or run from PowerShell):

```powershell
.\install_reader_agent.bat

# Optional: offline Python archive
.\install_reader_agent.bat -PythonPackage "C:\Install\python-3.12.10-embed-amd64.zip"

# Optional: authorized paid HID SDK/driver workflow
.\install_reader_agent.bat -SdkPackage "C:\Install\UareU_SDK_RTE.msi" -AcceptVendorLicense
```

Exit code **0** guarantees the agent is running **and** the reader is capture-ready. Exit code **3** indicates an unresolved USB/driver/UAC prerequisite.

## Diagnostics & verification

```powershell
python jone_reader_agent.py --diagnose --require-ready   # exit 0 only if capture-ready
python jone_reader_agent.py --self-test-capture          # capture one finger + extract FMD locally
python dp_winusb.py --probe                              # test-open WinUSB interface only
python dp_winusb.py --bind-winusb                        # Admin: bind inbox winusb.inf
python dp_winusb.py --revert-winusb                      # Admin: restore default Windows driver
```

## Automated tests (cross-platform)

```bash
python3 -m unittest discover -s workstation_agent/tests -v
```

See `docs/WINDOWS_11_FINGERPRINT_SETUP.md` for full Windows 11 physical hardware verification steps.
