# Fingerprint attendance — reader integration guide

**Physical-device acceptance status: NOT PERFORMED in the repair sandbox.**
The repair was built and regression-tested on Linux with mocked vendor
boundaries. No DigitalPersona 4500, Windows host, or vendor DLLs were available
here. Mocked tests are not proof of a physical scan. The explicit hardware gate
is `JONE_FINGERPRINT_FINAL_REPAIR/HARDWARE_VERIFICATION.md`.

## Active architecture: J-ONE Reader Agent (Zero Paid SDK by Default)

```
 DigitalPersona U.are.U 4500 (USB 05BA:000A)
        │ Windows inbox WinUSB (dp_winusb + open_biometrics)
        │   [or optional installed U.are.U SDK: dpfpdd.dll / dpfj.dll]
        ▼
 J-ONE Reader Agent on the reception PC (Windows, per-user)
   - exclusive device open, single-owner capture
   - ISO/IEC 19794-2 FMD extraction + 1:N identify against the ACTIVE gallery
   - HMAC-SHA256 signed HTTPS calls to the J-ONE API
        │
        ▼
 J-ONE backend (/api/admin/staff-operations/reader-agent/...)
   - verifies agent signature, nonce, timestamp, single-use session
   - applies match threshold, staff eligibility, workstation rules
   - records attendance through the existing clock_attendance state machine
   - queues enrolments for maker/checker approval
        │
        ▼
 Browser (js/reader-agent.js)
   - creates a single-use session, hands only the token to jone-reader:
   - polls the session and renders the API-verified result
   - never receives a raw image or template, never asserts success
```

There is no loopback bridge, no `127.0.0.1:8787`, no browser extension, and no
inbound port on the workstation. The legacy `workstation_bridge` /
`js/biometrics.js` path is retired from the active attendance pages.

## Readiness contract

The agent heartbeat distinguishes:

| Field | Meaning |
|---|---|
| `agent_running` / `online` | A fresh signed heartbeat was received from the agent process |
| `usb_present` | Windows sees the 4500 on USB |
| `sdk_available` | Built-in WinUSB/ISO biometric engine (or optional `dpfpdd.dll` + `dpfj.dll`) is loaded |
| `driver_mode` | `WINUSB` (primary zero-SDK), `LEGACY_SDK` (optional vendor SDK), `WBF` (Windows Hello), or `UNKNOWN` |
| `reader_initialized` | Device handshake / `dpfpdd_init()` succeeded |
| `reader_open` | The 4500 was opened exclusively |
| `reader_ready` | Device status is capture-ready and capabilities allow image capture |
| `capture_state` | `idle`, `waiting_finger`, `finger_detected`, `capturing`, `processing`, `captured`, `matched`, `not_matched`, `capture_timeout`, `failed` |

A running process or a USB plug is never reported as `reader_ready`. The
dashboard renders these granular states and the **Start reader agent** button
verifies the actual reader, not just the process.

## Agent protocol (HMAC-signed)

Canonical message:

```
jone-reader-agent-v1
<agent-reference>
<nonce>
<unix-timestamp>
<KIND>
<sha256-hex-of-body>
```

Kinds: `HEARTBEAT`, `GALLERY`, `IDENTIFY`, `ENROLL`, `SESSION_FAIL`,
`SESSION_PROGRESS`. Headers: `X-JONE-Agent-Reference`, `-Nonce`, `-Timestamp`,
`-Kind`, `-Signature`. The signing key is provisioned once per workstation,
stored DPAPI-protected on the PC, and never sent to the browser.

* `HEARTBEAT` records granular device state and returns the gallery ETag and
  match threshold.
* `GALLERY` serves only ACTIVE, unexpired templates of active staff.
* `IDENTIFY` submits measured candidates (`staff_id`, `template_id`, vendor
  dissimilarity score). The API re-checks the template, threshold, eligibility,
  session, and attendance rules. Lower score is better; the default threshold is
  `2_147_483` (HID dissimilarity scale).
* `ENROLL` submits a signed ISO/IEC 19794-2:2005 FMD. It is stored PENDING until a
  second authorised person approves it.
* `SESSION_FAIL` marks a PENDING session failed with the exact hardware/capture
  error so the browser stops waiting.
* `SESSION_PROGRESS` is additive, signed, non-authoritative capture phase
  information for the UI. It never consumes the session or records attendance.

## Security properties (preserved)

* Only a provisioned, ACTIVE agent with a valid HMAC signature may call the agent
  surface. Unsigned, wrongly signed, stale, or replayed requests are refused.
* Sessions are single-use, bound to operator/action/workstation/staff, and expire.
* Identity comes from the biometric match against an ACTIVE approved template;
  the browser cannot substitute a staff member or assert success.
* No raw fingerprint images are accepted, stored, logged, or sent to the browser.
  Only FMD templates travel between agent and API, over HTTPS.
* Attendance is recorded through the existing `clock_attendance` state machine:
  duplicate clock-ins are refused, break/out transitions are enforced, and
  workstation credentials are revoked on clock-out.
* Enrolment keeps maker/checker approval. Revocation clears the FMD and revokes
  workstation credentials.

## Legacy minutiae/device path (unchanged)

The older `services/fingerprint_device.py` / `fingerprint_service.py` contract
and its mock tests remain for the legacy minutiae-JSON device path. That path is
not the active DigitalPersona 4500 capture path. The reader-agent repair is
additive: it does not delete legacy records, change the DB schema, or weaken the
legacy validators.

## Tests

* Agent unit + repair regression:
  `python -m unittest discover -s workstation_agent/tests -v`
* Frontend reader panel:
  `node --test frontend/tests-js/test-reader-agent.js frontend/tests-js/test-reader-agent-repair.js frontend/tests-js/test-workforce-reader-wiring.js`
* Backend reader-agent + fingerprint suites:
  `python backend/manage.py test tests.test_reader_agent_integration tests.test_reader_agent_repair tests.test_fingerprint_biometrics tests.test_fingerprint_device_mock tests.test_fingerprint_staff_management tests.test_fingerprint_bridge_views tests.test_attendance_workstation_policy tests.test_workstation_key_ip_override`

All of the above are mocked/software tests. Physical acceptance must be run on a
real Windows workstation with a real 4500 and the authorized vendor SDK/RTE.
