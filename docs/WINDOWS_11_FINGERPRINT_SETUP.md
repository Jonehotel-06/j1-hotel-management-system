# Windows 10/11 fingerprint setup — DigitalPersona U.are.U 4500 (Zero Paid SDK)

**Audience:** IT / front-desk supervisor setting up a reception workstation.
**Applies to:** J-ONE reception terminals on Windows 10/11 using the DigitalPersona U.are.U 4500 (`VID_05BA&PID_000A`).
**Update:** Zero-paid-SDK WinUSB + ISO/IEC 19794-2 engine. No $500/yr HID U.are.U SDK license, no third-party Zadig/mirror downloads, and no `127.0.0.1:8787` loopback bridge are needed.

---

## 1. Architecture (zero paid SDK, no bridge, no loopback)

The U.are.U 4500 is a USB device attached to the reception PC. A hosted web page cannot open it directly. The **J-ONE Reader Agent** is a native Windows component on that PC that uses:

1. **Primary path (Zero Paid SDK — `WINUSB`)**: Pure-Python `winusb.dll` + SetupAPI (`dp_winusb.py`) talking directly to the DigitalPersona 4500 over USB using Microsoft's signed inbox `%SystemRoot%\INF\winusb.inf`, paired with J-ONE's built-in pure-Python ISO/IEC 19794-2:2005 minutiae extractor and matcher (`open_biometrics.py`).
2. **Legacy paid SDK path (`LEGACY_SDK`, optional)**: If an authorized HID U.are.U SDK (`dpfpdd.dll` + `dpfj.dll`) and non-WBF HID driver are already installed, `dp_sdk.py` continues to support them automatically.
3. **Optional WBF probe (`WBF`)**: When Windows Update installs `WUDFRd` (Windows Biometric Framework / Windows Hello), `dp_wbf.py` checks if raw capture is permitted (`winbio.dll`); standard Windows users get an immediate `DRIVER_MODE_MISMATCH` prompt guiding `install_reader_agent.bat` to bind Microsoft's inbox WinUSB driver once.

```
reception PC                                         data centre
┌────────────────────────────────┐   HTTPS    ┌──────────────────────────────┐
│ Chrome / Edge                  │ ─────────► │ api.jonehotels.com           │
│  js/reader-agent.js            │            │  /reader-agent/...           │
│        │ jone-reader: URI      │            │  sessions / heartbeat /      │
│        ▼                       │            │  identify / enroll           │
│ J-ONE Reader Agent (pythonw)   │ ─────────► │  HMAC-signed agent calls     │
│  dp_winusb + open_biometrics   │            └──────────────────────────────┘
│        │ winusb.sys (inbox)    │
│        ▼                       │
│ U.are.U 4500 (USB 05BA:000A)   │
└────────────────────────────────┘
```

There is **no inbound port**, no `127.0.0.1:8787`, no browser extension, no Local Network Access prompt, and no manual terminal command for reception staff. Raw fingerprint images and templates never reach the browser and are never written to disk.

---

## 2. Hardware & software prerequisites

| Item | Requirement |
|------|-------------|
| Reader | HID Global / DigitalPersona **U.are.U 4500** (`VID_05BA&PID_000A`, or 4000/4000B `0007`/`0008`) |
| Port | USB port directly on the PC (avoid unpowered hubs/KVMs) |
| PC | Windows 10 or Windows 11 (x64 or x86) |
| Paid HID SDK | **Not required** (uses Windows' inbox `%SystemRoot%\INF\winusb.inf`) |
| Python | Built-in isolated Python 3.12.10 (`%LOCALAPPDATA%\JONE\ReaderAgent\runtime`, auto-installed if missing) |
| Browser & Network | Chrome or Edge reaching the J-ONE API over HTTPS |

---

## 3. One-time install on the reception PC

1. Plug the DigitalPersona 4500 directly into a USB port on the Windows 10/11 PC.
2. Open the `workstation_agent` folder and **double-click `install_reader_agent.bat`** (or run from PowerShell).
3. If the reader is still on Windows Update's `WUDFRd` (Windows Hello / WBF) driver or DigitalPersona's free HID driver without `dpfpdd.dll`, Windows will display **one** Administrator UAC prompt solely to bind Microsoft's signed inbox `%SystemRoot%\INF\winusb.inf` and set `DeviceInterfaceGUIDs` (`HKLM`), keeping the agent itself installed in the reception user's `%LOCALAPPDATA%\JONE\ReaderAgent` profile.

What the installer verifies before exiting `0`:

* Stops any old agent or legacy `J-ONE Fingerprint Bridge` task.
* Selects or installs isolated Python 3.10–3.13 (SHA-256 verified official `python-3.12.10-embed-amd64.zip`, never Python 3.14).
* Copies all 7 agent modules (`jone_reader_agent.py`, `agent_core.py`, `agent_store.py`, `dp_sdk.py`, `dp_winusb.py`, `dp_wbf.py`, `open_biometrics.py`).
* Binds `%SystemRoot%\INF\winusb.inf` via SetupAPI (`dp_winusb.py --bind-winusb`) if needed.
* Runs `jone_reader_agent.py --diagnose --require-ready` to **prove** `driver_mode: "WINUSB"` (or `"LEGACY_SDK"`), `reader_open: true`, and `reader_ready: true`.
* Registers `jone-reader:` URL handler + logon scheduled task + starts the hidden background agent.

**Exit code 0** means the agent is alive **and** the reader is capture-ready.
**Exit code 3** means installation is incomplete (for example, USB unplugged or UAC declined) with the exact reason printed.

4. Next, sign into the J-ONE dashboard on that PC (with an account that has `attendance.manage`) and open **Workforce -> Fingerprint reader -> Set up fingerprint reader on this computer** once to provision the PC's HMAC key.

> **Note on optional paid U.are.U SDK**: If your workstation already uses an authorized paid HID U.are.U SDK + legacy driver, pass `-KeepWbfDriver` or `-SdkPackage "..." -AcceptVendorLicense`; the installer validates Authenticode signatures and SHA-256 before running vendor installers.

---

## 4. Physical hardware verification checklist (Windows 11)

Run these steps with the agent's Python (`%LOCALAPPDATA%\JONE\ReaderAgent\runtime\python.exe`):

```powershell
# 1. Confirm WinUSB binding + reader open (must return exit code 0)
python jone_reader_agent.py --diagnose --require-ready
```

Expected JSON excerpt:

```json
{
  "reader_ready": true,
  "backend_mode": "winusb",
  "sdk": {
    "sdk_available": true,
    "driver_mode": "WINUSB",
    "reader_open": true,
    "reader_ready": true,
    "usb_present": true,
    "python_arch": 64
  }
}
```

```powershell
# 2. Capture & ISO 19794-2 FMR extraction self-test (sends nothing anywhere)
python jone_reader_agent.py --self-test-capture
```

Place a finger flat on the sensor: the red optical LED lights up for the scan, returns `"ok": true`, `"image": "384x290@500"`, and `"fmd_bytes": 150..260`, then turns the optical LED back off cleanly.

3. **Dashboard UI acceptance**:
   * Open **Workforce** or **Terminals** on the reception PC.
   * Confirm the panel displays **Reader ready** and chips `Agent: running`, `Reader: connected`, `SDK: available`, `Driver: WINUSB`, `Ready: yes`.
   * Enroll a staff member (4 touches of the same finger, lifting briefly between scans), approve the template from a second supervisor account, and verify **Clock in** / **Clock out** / **Issue 6-digit code** all succeed end-to-end.
   * Negative tests: unplugging USB updates the panel to `Reader not connected` cleanly without stalling; touching a wrong finger during enrollment rejects mixed-finger scans.

---

## 5. Troubleshooting matrix

| State | Meaning | Action |
|-------|---------|--------|
| `ready` | WinUSB (or legacy SDK) open & capture-ready | Nothing — capture works |
| `not_provisioned` | PC has no J-ONE agent HMAC key yet | Press **Set up fingerprint reader on this computer** once |
| `agent_missing` / offline | No fresh agent heartbeat | Press **Start reader agent**, or rerun `install_reader_agent.bat` |
| `driver_mode_mismatch` | Reader is bound to `WBF` (`WUDFRd`), missing `DeviceInterfaceGUIDs`, or on HID driver without SDK | Right-click `install_reader_agent.bat` -> **Run as administrator** (or accept UAC prompt) to bind Windows inbox `winusb.inf` |
| `not_connected` | No `VID_05BA` device detected on USB | Plug the 4500 firmly into a PC USB port; check Device Manager |
| `busy` | Another process/app holds the WinUSB handle | Close competing fingerprint apps or wait for current capture |
| `capture_timeout` | No finger placed within timeout | Place fingertip flat and still after clicking the action |
| `capture_quality` | Smudge, dry/partial press, or too few ridges | Wipe glass gently, press flat over center of platen, retry |

---

## 6. Removing or reverting the WinUSB driver

* Standard uninstall (keeps enrollment/workstation key): `uninstall_reader_agent.ps1`
* Full uninstall + revoke local key: `uninstall_reader_agent.ps1 -Purge`
* Revert the 4500 back to Windows Update's default WBF/Windows Hello driver:

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall_reader_agent.ps1 -RevertDriver
# or directly (as Administrator):
python dp_winusb.py --revert-winusb
```
