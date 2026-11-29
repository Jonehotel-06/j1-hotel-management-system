# Windows 10/11 fingerprint setup — DigitalPersona U.are.U 4500

**Audience:** IT / front-desk supervisor setting up a reception workstation.
**Applies to:** J-ONE reception terminals that clock staff in/out with a fingerprint.
**Repair:** 2026-11-29 — native J-ONE Reader Agent. The old loopback fingerprint
bridge (`127.0.0.1:8787`) is retired from the active attendance path.

---

## 1. Architecture (no bridge, no loopback)

The U.are.U 4500 is a USB device attached to the reception PC. A hosted web page
cannot open it directly. The **J-ONE Reader Agent** is a small native Windows
component on that PC. It owns the reader, uses the vendor U.are.U SDK, and talks
**outbound HTTPS** to the J-ONE API. The browser only hands a one-time session
token to Windows through the `jone-reader:` URL scheme and then polls the API for
the verified result.

```
reception PC                                         data centre
┌────────────────────────────────┐   HTTPS    ┌──────────────────────────────┐
│ Chrome / Edge                  │ ─────────► │ api.jonehotels.com           │
│  js/reader-agent.js            │            │  /reader-agent/...           │
│        │ jone-reader: URI      │            │  sessions / heartbeat /      │
│        ▼                       │            │  identify / enroll           │
│ J-ONE Reader Agent (pythonw)   │ ─────────► │  HMAC-signed agent calls     │
│        │ vendor SDK            │            └──────────────────────────────┘
│        ▼                       │
│ U.are.U 4500 (USB 05BA:000A)   │
└────────────────────────────────┘
```

There is **no inbound port**, no `127.0.0.1:8787`, no browser extension, no
Local Network Access prompt, and no manual terminal command for reception staff.
Raw fingerprint images and templates never reach the browser.

---

## 2. Hardware checklist

| Item | Requirement |
|------|-------------|
| Reader | HID Global / DigitalPersona **U.are.U 4500** (USB `VID_05BA&PID_000A`) |
| Port | USB port directly on the PC (avoid hubs/KVM for first verification) |
| PC | Windows 10/11, x64 or x86 matching the SDK runtime |
| Browser | Chrome or Edge (latest) |
| Network | The PC must reach the J-ONE API over HTTPS |

`VID/PID` is the identity to trust. USB detection alone is **not** proof that the
reader can capture. The agent must load the SDK, initialise, enumerate, open, and
report a capture-ready device.

---

## 3. Prerequisites (one-time, IT)

The vendor SDK/RTE and driver are proprietary. They are **not** bundled here and
must come from an authorized HID/DigitalPersona channel. Do not download DLLs
from unofficial mirror sites.

1. **Legacy (non-WBF) driver** for the 4500, e.g. HID driver 4.1.1.221
   (`SFW-02580-DP4500 Fingerprint Reader Driver (Legacy)`). The WBF/Windows Hello
   driver serves Windows Hello and cannot be used by the U.are.U SDK.
2. **U.are.U SDK / RTE for Windows** providing `dpfpdd.dll` and `dpfj.dll` with
   the C API. Match the DLL architecture to the agent Python (x64 with x64,
   x86 with x86).
3. **Python 3.10–3.13** with matching bitness. The installer can use an isolated
   official Python 3.12.10 embeddable runtime under
   `%LOCALAPPDATA%\JONE\ReaderAgent\runtime`. It does **not** change the system
   Python and does not select Python 3.14.

Place authorized packages in `workstation_agent\prerequisites` and copy
`vendor-manifest.example.json` to `vendor-manifest.json`, or pass
`-SdkPackage` / `-DriverPackage` explicitly. The installer verifies SHA-256 (when
supplied) and Authenticode signer before running a vendor installer.

---

## 4. Install the reader agent (once)

From the `workstation_agent` folder on the reception PC:

```powershell
# Verify an existing SDK/RTE + driver, install the agent, register startup,
# and verify the reader is capture-ready.
.\install_reader_agent.bat

# Install/repair the authorized SDK/RTE if missing:
.\install_reader_agent.bat -SdkPackage "C:\Install\UareU_SDK_RTE.msi" -AcceptVendorLicense

# Repair a WBF/Windows Hello driver binding to the legacy driver (admin):
.\install_reader_agent.bat -RepairDriver -DriverPackage "C:\Install\DP4500_Legacy_Driver.zip" -AcceptVendorLicense

# Isolated Python runtime:
.\install_reader_agent.bat -PythonPackage "C:\Install\python-3.12.10-embed-amd64.zip"
# or download the official package from python.org:
.\install_reader_agent.bat -AllowPythonDownload
```

The installer:

* stops the previous J-ONE agent and disables the legacy
  `J-ONE Fingerprint Bridge` scheduled task so it cannot compete for the reader;
* backs up the previous agent files/settings;
* selects a compatible Python (never 3.14, never mismatched bitness);
* copies the four agent modules;
* checks SDK loadability, architecture, init, enumeration, exclusive open, and
  capture-ready status;
* registers `jone-reader:`, a logon scheduled task with restart-on-failure, and
  an `HKCU\...\Run` fallback;
* starts the agent and verifies local liveness.

**Exit code 0** means the agent is alive **and** the reader is capture-ready.
**Exit code 3** means installation is incomplete: the exact SDK/driver/reader
problem is printed. The installer never claims success from a process start or a
USB plug alone.

Then, in the dashboard on that PC: **Workforce → Fingerprint reader → Set up
fingerprint reader on this computer**. This provisions the workstation key once.
An existing valid key is reused; re-keying is deliberate.

---

## 5. Verify the reader (the part that proves the repair)

Run the agent diagnostics with the selected Python:

```powershell
python jone_reader_agent.py --diagnose --require-ready
```

Expected on a working station:

```json
{
  "reader_ready": true,
  "sdk": {
    "sdk_available": true,
    "reader_initialized": true,
    "reader_open": true,
    "reader_ready": true,
    "usb_present": true,
    "driver_mode": "LEGACY_SDK",
    "python_arch": 64,
    "sdk_arch": 64
  }
}
```

Then a physical self-test (sends nothing anywhere):

```powershell
python jone_reader_agent.py --self-test-capture
```

Place a finger flat on the sensor. Expect `"ok": true`, an image size such as
`"320x480@500"` (actual dimensions depend on the reader), and a non-zero
`fmd_bytes`. This is the first point where a real capture is proven.

Finally, in the dashboard:

1. Open **Workforce** or **Terminals** on that PC.
2. The reader panel must show **Reader ready** and chips
   `Agent: running · Reader: connected · SDK: available · Driver: LEGACY_SDK · Ready: yes`.
3. Press **Clock in with fingerprint**, place the finger, and confirm the panel
   shows the verified staff member and attendance reference from the API.
4. Confirm **Clock out** closes the attendance record and expires workstation
   codes according to the existing rules.

If the panel shows **Start reader agent**, press it. The button verifies the
actual reader, not just the process. If the SDK/driver is missing it ends in that
exact state (for example `SDK_UNAVAILABLE`) instead of claiming readiness.

---

## 6. Troubleshooting matrix (agent states)

| State | Meaning | Action |
|-------|---------|--------|
| `ready` | SDK loaded, initialised, reader opened exclusively, capture-ready | Nothing — capture should work |
| `not_provisioned` | This PC has no J-ONE agent key | Press **Set up fingerprint reader on this computer** once |
| `agent_missing` / offline | No fresh agent heartbeat | Press **Start reader agent**; if it stays offline, rerun the installer once |
| `sdk_unavailable` | `dpfpdd.dll`/`dpfj.dll` missing or unloadable | Install/repair the authorized U.are.U SDK/RTE; the USB driver alone is not enough |
| `sdk_incompatible` | DLL architecture/API does not match the agent | Install matching x64/x86 SDK/RTE and compatible isolated Python |
| `service_unavailable` | `dpfpdd_init()` failed | Check the U.are.U runtime/driver service; replug; rerun diagnostics |
| `not_connected` | No reader enumerated | Replug the 4500 directly into the PC; check Device Manager |
| `driver_mode_mismatch` | Reader is on USB but bound to WBF/Windows Hello or not usable by the SDK | Repair with the authorized legacy driver (`-RepairDriver -DriverPackage ...`); do not use Zadig/WinUSB |
| `busy` | Another capture/operation holds the reader | Wait for the current read; close other fingerprint programs |
| `capture_timeout` | No usable finger read in time | Press the action again; place the fingertip flat and still |
| `capture_quality` | Reader rejected the image quality | Clean the platen gently; place the finger flat; retry |
| `error` | Unexpected device/SDK failure | Run `--diagnose`, check `logs\agent.log`, replug/restart the agent |

Device Manager check:

```powershell
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like "*VID_05BA&PID_000A*" } |
  Select-Object Status, Class, FriendlyName, InstanceId | Format-List
```

`Status : OK` is necessary but not sufficient. The agent diagnostic must still
show `reader_ready: true`.

---

## 7. Operating notes

* The agent runs hidden via `pythonw.exe` under the signed-in workstation user.
  It restarts automatically after a crash and at logon.
* State lives in `%LOCALAPPDATA%\JONE\ReaderAgent\`. Config/gallery are
  DPAPI-protected. Logs contain no images or templates.
* Several reception PCs each run their own agent and hold their own key. Nothing
  is shared between them, and the server cannot reach into them.
* To remove the agent: `uninstall_reader_agent.ps1`. Add `-Purge` only when the
  PC leaves service and you also revoke the agent in J-ONE. Vendor SDK/RTE and
  drivers are left unchanged.
* The legacy `workstation_bridge` and `js/biometrics.js` loopback path are not
  used by the active attendance pages. Do not reintroduce a bridge, a loopback
  port, or a browser-made fingerprint probe.
