# J-ONE Hotel Management System — scheduling, departments and alternative attendance

A patch for the existing J-ONE Hotel Management System. It is **not** a rebuild: 24 files, applied over your
current project, with additive database migrations. Nothing in this folder overwrites your `.env`, your database or
any unrelated module.

## What it adds

### 1. Flexible shift patterns
Work/rest cycles are now data, not code: 2-on/1-off, 3-on/1-off, 4-on/2-off, 5-on/2-off, 6-on/1-off, 7-on/2-off,
or any custom `WORK/WORK/OFF/...` sequence. A pattern can belong to one department or to the whole hotel, and an
individual staff member can be given their own cycle on the staff profile, which wins over the department default.
Nothing forces every employee onto the same pattern.

### 2. Monthly scheduling
A new **Monthly schedule** tab in Workforce: pick a month and department, create the schedule, generate it, review
it on a month calendar, edit individual days, then publish.

- **Generate** — choose the cycle and shift type for the run (or keep each person's own), leave manual edits alone
  unless you tick the box.
- **Calendar** — every day shows who works, who is off, leave and public holidays; each day opens a panel to edit
  one staff member's day. Manual edits are marked.
- **Publish** — asks for confirmation first, then materialises planned shifts using the existing
  `create_shift_assignment` command, so overlap prevention and approved-leave checks apply exactly as before.
- **History** — every month is kept; earlier months are viewable without editing them.
- **Export** — Excel (`?export=xlsx`) and CSV.

### 3. Supervisor and Laundry departments
Added alongside the existing 11 without renaming or deleting anything: staff form, filters, scheduling,
attendance and reports all offer them. **A Supervisor is a department, not an administrator** — the capability
matrix gives that role staff viewing, attendance management and leave requests, and nothing else. Only an
administrator can grant more.

### 4. Attendance that does not depend on the fingerprint reader

| Method | Status |
|---|---|
| **A — Facial verification** | **Not implemented and not claimed.** The repository has descriptor storage and a verification service but no camera-capture/liveness pipeline; shipping a fake check would be worse than none. The switch exists and defaults off. |
| **B — Authenticated self attendance** | Implemented. Signed-in staff clock themselves in/out; identity comes from the session, the timestamp from the server, duplicates and invalid check-outs are refused, and the record is stamped `SELF`. |
| **C — GPS / location evidence** | Implemented. Hotel coordinates and radius are configured by an administrator; the position, accuracy and in/out-of-radius result are stored with the event. Enforcement is a separate switch and off by default. |
| **D — Manager / supervisor recording** | Implemented. Reason mandatory, recorder named, record flagged manual, idempotent, audited. |
| **E — Administrator-approved corrections** | Implemented. Append-only correction records keep the original values, the corrected values, the reason, the account and the timestamp. |

Fingerprint attendance is **untouched** and keeps working through the existing reader agent and Reception
Biometric Terminal.

### 5. Attendance settings
One administrator-only page for the method switches (fingerprint, face, self, GPS, manager recording), the grace
period, and the hotel position/radius. Staff can read the settings but only an Administrator can change them.

### 6. Attendance dashboard
Present / late / absent / off duty / on approved leave / missing check-out / present-without-a-shift, measured
against the published schedule and the configured grace period. Off days and approved leave are never counted as
absences. Filters: date or whole month, department, staff member, attendance status, verification method; with
per-status counters and total hours worked.

## What this patch deliberately does not do

- Does not claim facial recognition works.
- Does not change authentication, the Receptionist Desktop policy, or the fingerprint stack.
- Does not remove or alter any existing endpoint, table or record.
- Does not add external services, paid APIs or new dependencies.

## Apply it

See **`INSTALLATION.md`** — copy the files, run `python manage.py migrate`, restart, then configure
**Attendance settings**. Nothing is shown to staff until you press **Publish** on a month.

## Documents in this folder

| File | Contents |
|---|---|
| `FILE_LIST.md` | Every new and modified file |
| `MODIFIED_FILES.md` | Why each of the 13 modified files changed |
| `INSTALLATION.md` | Apply, verify and rollback instructions |
| `TEST_RESULTS.md` | Tests run and their results |
| `API_REFERENCE.md` | Every endpoint added, with payloads |
| `SECURITY_NOTES.md` | Permissions, biometrics, audit and data-protection notes |
| `acceptance-checklist.md` | Each acceptance criterion → implementation → evidence |

## Honest limitations

- Facial verification is not available (see above).
- PDF schedule export is not offered; Excel and CSV are.
- Enabling self attendance lets an **already signed-in** staff member clock from their own device; it does not open
  a new personal-device sign-in channel, because that would be an authentication change outside this patch's scope.
