# J-ONE Reader Agent (Windows) — DigitalPersona U.are.U 4500

The native component that reads the DigitalPersona 4500 for J-ONE fingerprint
attendance. It is the only part of the integration that touches the sensor.

**What it is not:** it is not a server. There is no port, no `127.0.0.1:8787`,
no bridge, no browser extension, no service to start every morning, and no
PowerShell step for the receptionist. It only makes outbound HTTPS calls to the
J-ONE API.

## Readiness is proven, never assumed

The agent reports `ready` only after all of these are true:

1. `dpfpdd.dll` and `dpfj.dll` load in the **same architecture** as Python.
2. `dpfpdd_init()` succeeds.
3. `dpfpdd_query_devices()` enumerates a DigitalPersona 4500 (`VID_05BA&PID_000A`).
4. The reader is opened **exclusively** (`dpfpdd_open` / `dpfpdd_open_ext`).
5. `dpfpdd_get_device_status()` reports `READY` (or `NEED_CALIBRATION`) and the
   device capabilities allow image capture.

A running Python process, a scheduled task, or `usb_present: true` is **not**
readiness. If any step fails, the agent reports the exact state:
`sdk_unavailable`, `sdk_incompatible`, `service_unavailable`, `not_connected`,
`driver_mode_mismatch`, `busy`, or `error`.

## How it is started (both automatic)

1. **At logon** — the installer registers a per-user scheduled task
   (`J-ONE Reader Agent`) with restart-on-failure, plus an `HKCU\...\Run`
   fallback.
2. **On demand** — the dashboard hands
   `jone-reader:capture?session=…&api=…&action=…` to Windows; the registered
   URL-scheme handler launches the agent. If an agent is already running, the
   new launch drops the request in the spool folder and exits (single instance).

The supervisor restarts the run loop with backoff after a crash; the scheduled
task also restarts it. The reader handle is closed and reopened on
disconnect/reconnect. Only one capture runs at a time.

## Files

| File | Role |
|---|---|
| `jone_reader_agent.py` | CLI + supervised run loop + `jone-reader:` URI handling |
| `agent_core.py` | honest device state machine, signed protocol client, identify/enrol flows |
| `agent_store.py` | DPAPI-protected config + gallery cache, request spool, log, mutex, local liveness |
| `dp_sdk.py` | vendor `dpfpdd.dll` / `dpfj.dll` ctypes bindings (contiguous device array, exclusive open, async capture, FMD, identify, enrolment) |
| `install_reader_agent.ps1` / `.bat` | one-time installer with prerequisite verification |
| `uninstall_reader_agent.ps1` | removal (leaves vendor SDK/driver and J-ONE records alone) |
| `prerequisites/vendor-manifest.example.json` | template for authorized vendor package paths/hashes |

## Prerequisites (one-time, IT)

The vendor SDK/RTE and driver are proprietary. They are **not** bundled in this
repository and are never downloaded from unofficial DLL sites.

* DigitalPersona 4500 **legacy (non-WBF)** driver, e.g. HID driver 4.1.1.221
  (`SFW-02580-DP4500 Fingerprint Reader Driver (Legacy)`). The WBF/Windows Hello
  driver cannot be used by the U.are.U SDK.
* Authorized DigitalPersona **U.are.U SDK / RTE for Windows** providing
  `dpfpdd.dll` and `dpfj.dll` with the C API. Match x64/x86 to the agent Python.
* Python 3.10–3.13 with matching bitness. The installer prefers an isolated
  Python 3.12.10 embeddable runtime under
  `%LOCALAPPDATA%\JONE\ReaderAgent\runtime` and never changes the system Python.
  Python 3.14 is not selected by this installer.

Provide the vendor packages through `-SdkPackage` / `-DriverPackage`, or place
them in `workstation_agent\prerequisites` and review
`prerequisites\vendor-manifest.json` (copy the example). The installer verifies
SHA-256 (when supplied) and Authenticode signer before running a vendor
installer. Driver repair requires `-RepairDriver -DriverPackage ...` and admin
rights; it never swaps to WinUSB/Zadig.

## Install (once, IT)

From the `workstation_agent` folder on the reception PC:

```powershell
# Detect/verify an already-installed SDK/RTE and driver, install the agent,
# register startup, and verify the reader is capture-ready.
.\install_reader_agent.bat

# If the SDK/RTE is not installed yet (authorized vendor package):
.\install_reader_agent.bat -SdkPackage "C:\Install\UareU_SDK_RTE.msi" -AcceptVendorLicense

# If the reader is bound to the WBF/Windows Hello driver and must be repaired:
.\install_reader_agent.bat -RepairDriver -DriverPackage "C:\Install\DP4500_Legacy_Driver.zip" -AcceptVendorLicense

# Isolated Python (official python.org embeddable package):
.\install_reader_agent.bat -PythonPackage "C:\Install\python-3.12.10-embed-amd64.zip"
# or allow the installer to download it from python.org:
.\install_reader_agent.bat -AllowPythonDownload
```

The installer exits **0 only when the agent is alive and the reader is
capture-ready**. Exit code **3** means the agent may be installed but the
SDK/driver/reader prerequisite is not satisfied; it prints the exact diagnostic.
It never prints an unconditional "Reader agent is running in the background".

Then, in the dashboard on that PC: **Workforce → Fingerprint reader → Set up
fingerprint reader on this computer** (one click; it provisions this PC's key).
Existing valid workstation keys are reused, not rotated, unless you deliberately
choose the re-key control.

## Support / verification commands

Run these with the agent's Python (the installer prints the selected path):

```powershell
python jone_reader_agent.py --diagnose --require-ready   # exit 0 only if capture-ready
python jone_reader_agent.py --status                     # current device state JSON
python jone_reader_agent.py --self-test-capture          # read one finger, send nothing
python jone_reader_agent.py --run                        # foreground run (diagnostics)
```

State and logs: `%LOCALAPPDATA%\JONE\ReaderAgent\` (`config.bin`, `gallery.bin`,
`agent_status.json`, `logs\agent.log`). Config and gallery are DPAPI-protected to
the Windows user; the log contains no images and no templates.

## Data handling

* Fingerprint **images** are never written to disk, logged, or sent to the
  browser. They live in memory just long enough for `dpfj_create_fmd_from_raw`.
* Only an ISO/IEC 19794-2:2005 FMD (~1 KB) is sent, over HTTPS, to the J-ONE API.
  The gallery cache is DPAPI-protected locally so identification does not need a
  round trip per scan.
* The agent reports **measurements** (which template matched, vendor
  dissimilarity score). The API applies the threshold, staff eligibility,
  workstation rules, and the existing attendance state machine. The browser
  never receives an image or template and cannot assert success.

## Tests

```powershell
python -m unittest discover -s tests -v   # unit + repair regression tests, no hardware
```

Hardware acceptance is a separate, explicit gate. See
`JONE_FINGERPRINT_FINAL_REPAIR/HARDWARE_VERIFICATION.md`. Mocked tests are not
proof of a physical scan.
