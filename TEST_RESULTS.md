# Tests performed and results

Environment: Python 3.13.18, Django 5.2.19, SQLite test database, `config.settings.development`.

## 1. New feature tests

```
python manage.py test tests.test_monthly_scheduling tests.test_attendance_alternatives
```

| Suite | Tests | Result |
|---|---|---|
| `tests.test_monthly_scheduling` | 10 | **PASS** |
| `tests.test_attendance_alternatives` | 7 | **PASS** |

Covers: 2-on/1-off, 3-on/1-off, 5-on/2-off and custom WORK/OFF cycles; monthly generation; per-staff pattern
precedence over the department pattern; explicit `pattern_id`/`template_id` generation; unknown pattern rejected;
manual overrides preserved on regeneration (and replaced only on request); public-holiday days; publish
materialising shifts with overlap prevention; `attendance_status_for_day()` returning present/late/off/leave/
absent/missing-check-out; self-attendance gating on the settings switch; GPS inside/outside radius and
enforcement; manager recording with mandatory reason + idempotent replay; corrections preserving the original
record; Supervisor/Laundry capability boundaries; administrator-only settings write; dashboard output.

## 2. Regression sweep — 123 tests, all passing

```
python manage.py test tests.test_monthly_scheduling tests.test_attendance_alternatives \
  tests.test_staff_operations tests.test_staff_operations_api \
  tests.test_attendance_workstation_policy tests.test_attendance_off_desk_management \
  tests.test_attendance_code_and_visibility tests.test_staff_face_verification \
  tests.test_capabilities tests.test_approved_11_departments_consolidation
```

```
Ran 123 tests in 98.518s
OK
```

Additionally exercised green: `tests.test_dashboard_role_access`, `tests.test_audit_capability_revocation`,
`tests.test_attendance_code_persistence`, `tests.test_auto_checkout` (43 tests, 2 pre-existing skips),
`tests.test_auth` (20), `tests.test_staff`, `tests.test_fingerprint_staff_management`,
`tests.test_staff_self_profile`, `tests.test_terminal_staff_identifier`, `tests.test_batch07_staff_approvals`,
`tests.test_payroll_staff_names` (95 tests, **1 pre-existing failure**, see below).

## 3. Fresh-clone apply test

The patch folder was copied onto a **pristine `git clone` of the upstream repository** (no local database, no
local changes) using the commands in `INSTALLATION.md`:

```
cp -r JONE-HOTEL-SYSTEM-FIXES/backend/.  /tmp/apply-test/backend/
cp -r JONE-HOTEL-SYSTEM-FIXES/frontend/. /tmp/apply-test/frontend/

python manage.py migrate --plan   → accounts.0039, staff_operations.0021, staff_operations.0022
python manage.py migrate          → all three applied OK
python manage.py check            → no issues
python manage.py makemigrations --check --dry-run → No changes detected
```

Fresh database after migration: **13 departments** (including `SUPERVISOR`, `LAUNDRY`), both new role choices
present, attendance-settings singleton created, no nested `backend/backend` directory.

```
python manage.py test tests.test_monthly_scheduling tests.test_attendance_alternatives \
  tests.test_staff_operations tests.test_staff_operations_api tests.test_attendance_workstation_policy \
  tests.test_attendance_off_desk_management tests.test_attendance_code_and_visibility \
  tests.test_staff_face_verification tests.test_capabilities \
  tests.test_approved_11_departments_consolidation tests.test_auth tests.test_dashboard_role_access
```

```
Ran 148 tests in 96.5s
OK
```

## 4. Live end-to-end smoke test (running development server)

Performed against a real administrator session and real data, not mocks:

| Step | Result |
|---|---|
| `GET /attendance-settings/` | 200, defaults returned (grace 10 min, fingerprint on, others off) |
| Create 2-on/1-off pattern | 201, `cycle` = WORK, WORK, OFF |
| Create custom pattern (`WORK, WORK, OFF`) | 201, sequence stored |
| Create public holiday | 201 |
| Create shift template | 201 |
| Create monthly schedule (Dec 2026, Housekeeping) | 201, `DRAFT` |
| Generate with `pattern_id` + `template_id` | 200, `created: 31` |
| Calendar | 200, 31 days; 1–3 Dec = WORK 08:00, 3 Dec = OFF… (2/1 confirmed) |
| Publish | 200, `created: 20, conflicts: 0` |
| Export CSV (`?export=csv`) | 200 `text/csv`, correct header + 20 rows |
| Export Excel (`?export=xlsx`) | 200, valid `.xlsx` (openpyxl re-opened it), correct header row |
| Attendance dashboard | 200, schedule-linked statuses (`ABSENT` for a missed scheduled day, `OFF_DUTY` for unscheduled staff) |
| Self clock-in with the switch on | 201, record stamped `verification_method = SELF`; **the same staff member is refused sign-in from a normal browser** — the desktop policy is intact |
| Manager records a Laundry clock-in | 201, `method = MANUAL`, `recorded_by` stamped, `is_manual = true` |
| Same idempotency key replayed | 200 "Existing manual attendance returned" — no duplicate record |
| Second check-in attempt | 400 "Clock out the current attendance record before clocking in again." |
| Correction applied | 201; history preserves `before` and `after` values plus the correcting account |
| GPS 15 m from the hotel | `within_radius: true` |
| GPS 10.2 km from the hotel | `within_radius: false` → clock refused with 400 when enforcement is on |

## 5. Static checks

```
python manage.py check                → System check identified no issues (0 silenced).
node --check frontend/js/dashboard.js → OK
node --check frontend/js/config.js    → OK
inline <script> of workforce.html     → OK (syntax-checked with node --check)
```

Migration check: `makemigrations --check` reports no pending model changes after 0022.

## 6. Pre-existing issue (not caused by this patch)

`tests.test_staff_self_profile::test_salary_monthly_history_shows_work_leave_missed_and_part_payment` fails with
`scheduled_days` 1 ≠ 3. It was reproduced on an **unmodified clone of the upstream repository**, so it is a stale
test (it creates a future-dated shift that the view correctly excludes), not a regression from this work. It was
left untouched because it is outside the scope of these requirements.
