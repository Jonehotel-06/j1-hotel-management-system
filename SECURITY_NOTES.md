# Security, permissions and audit notes

## Department ≠ permissions

`Supervisor` and `Laundry` are **departments/roles**, nothing more. Adding them grants:

- `SUPERVISOR`: `staff.view`, `attendance.clock`, `attendance.manage`, `leave.request`
- `LAUNDRY`: `guest_request.manage`, `attendance.clock`, `leave.request`

Neither gets `account.manage`, `settings.manage`, `payroll.*`, `leave.approve`, `shift.manage`, `staff.manage`
or `staff.profile.manage`. Only an Administrator can grant more, through the existing per-user overrides.
Selecting "Supervisor" in the staff form never elevates an account — the capability matrix is the only source of
authority, and that is asserted in `tests.test_attendance_alternatives`.

## Attendance cannot be forged or hidden

- **Self attendance** uses the authenticated session identity. `clock_attendance()` still requires
  `actor == staff`, so nobody can record another person's attendance through this route. The settings switch only
  decides whether the caller may clock from a non-desk device; the Receptionist Desktop rule stays intact for
  everyone else and for every other action (verified: an ordinary staff account is still refused sign-in from a
  normal browser).
- **Manager recording** requires `attendance.manage`, forbids recording for yourself, demands a reason of at least
  10 characters, stores `recorded_by`, sets `is_manual = True`, stamps `verification_method = MANUAL`, and is
  idempotent so a retried request cannot create a duplicate. Each entry writes an immutable `AttendanceEvent`
  plus an audit-log row.
- **Corrections** never destroy the original. `AttendanceCorrection` keeps `before`, `after`, the reason, the
  correcting account and the timestamp (append-only; read-only in the Django admin). The record itself is updated
  to the corrected values and stamped `CORRECTION`.
- **Duplicate/late/missing** rules are enforced server-side: an open record blocks a second check-in, breaks must
  end before check-out, and status is derived from the schedule + grace period, never from the browser.

## GPS is evidence, not proof

The position is recorded with the attendance event (`gps_latitude`, `gps_longitude`, `gps_accuracy_meters`,
`location_within_radius`) together with a haversine distance. The radius is only *enforced* when an administrator
switches enforcement on, and the settings screen warns that the hotel position must be accurate first. The method
label remains available so a report never implies more certainty than the data supports.

## Biometrics

- Fingerprint integration is untouched: same reader agent, same bridge, same enrolment/verification services.
- Facial verification is **not** claimed. There is no camera-capture or liveness implementation in this patch, so
  the face switch stays off by default and the UI says so. Enabling face without a working capture pipeline does
  not create a bypass — the existing server-side face service still refuses to record attendance without a valid
  probe.
- No biometric data, images or templates are added to the repository, exported, logged or sent to any third party.

## Audit trail

Every state change writes to the existing audit log: `SHIFT_PATTERN_CREATED/UPDATED`, `PUBLIC_HOLIDAY_CREATED`,
`MONTHLY_SCHEDULE_CREATED/GENERATED/EXPORTED`, `MONTHLY_SCHEDULE_ENTRY_UPDATED`, `ATTENDANCE_SETTINGS_UPDATED`,
`ATTENDANCE_CORRECTION_APPLIED`, plus the existing attendance events with the verification method recorded.

## Data protection

All new columns are nullable and additive; no existing attendance history, staff record, department or
fingerprint template is modified or deleted. The migrations contain no `DeleteModel` / `RemoveField` operations and
are reversible.
