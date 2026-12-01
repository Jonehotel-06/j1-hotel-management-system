# Modified files (13)

> Every path preserves the original repository structure. Nothing outside this list was touched.

| # | File | Why it was modified |
|---|------|---------------------|
| 1 | `backend/apps/accounts/models.py` | Added `SUPERVISOR` and `LAUNDRY` to `User.Role` and `Workstation.Department` (11 → 13). Choices only — no existing record changes. |
| 2 | `backend/apps/accounts/departments.py` | Mapped the two new roles into `DEPARTMENT_ROLES`, alias normalisation and `department_role_choices()` so validation, filters and staff forms accept them. |
| 3 | `backend/apps/accounts/capabilities.py` | Added least-privilege capability rows for `SUPERVISOR` (view staff, clock, manage attendance, request leave — **no** admin, payroll, approval, settings or shift-management rights) and `LAUNDRY`. Department ≠ permissions. |
| 4 | `backend/apps/staff_operations/models.py` | `ShiftAssignment.monthly_schedule` FK; `AttendanceRecord` verification-method, recorder, manual flag and GPS evidence fields (all nullable/additive); imported the new model modules. `StaffProfile.shift_pattern` FK so one staff member can run a different cycle from their department. |
| 5 | `backend/apps/staff_operations/serializers.py` | Attendance list now reports verification method, manual/GPS evidence and schedule-linked `attendance_status`; new serializers for patterns, holidays, monthly schedules, entries, settings, manual attendance and corrections; generator accepts `pattern_id` / `template_id`; staff profiles expose `shift_pattern`. |
| 6 | `backend/apps/staff_operations/urls.py` | Registered the new endpoints. Literal routes (`attendance/manual/`, `attendance/dashboard/`) deliberately precede `attendance/<str:reference>/` so they are not captured as references. |
| 7 | `backend/apps/staff_operations/views.py` | Attendance list gained `verification_method`, `department` and `month` filters. `AttendanceClockView` now reads `AttendanceSettings` (self-attendance bypass is for the caller's **own** record only), verifies GPS when supplied, enforces the radius only when configured, and stamps the method + evidence. Staff profile create/edit accepts a validated `shift_pattern`. |
| 8 | `backend/apps/staff_operations/admin.py` | Registered the new models; settings/corrections are read-only in the admin so audit rows cannot be edited by hand. |
| 9 | `backend/tests/test_approved_11_departments_consolidation.py` | The approved-department count is now 13. Assertions updated; the consolidation guarantees themselves are unchanged. |
| 10 | `frontend/dashboard/staff.html` | Supervisor and Laundry appear in the department filter, role filter, create/edit staff form and the staff-directory query. Comment added recording that department ≠ permissions. |
| 11 | `frontend/dashboard/workforce.html` | New **Monthly schedule** tab (calendar, generate, publish with confirmation, history, CSV/Excel, shift-pattern and public-holiday cards), **Attendance dashboard** tab (schedule-linked KPIs, filters, correct/record actions), **Attendance settings** tab, **My schedule** tab, and the manager recording card. Page-scoped CSS only — the shared design system is untouched. |
| 12 | `frontend/js/config.js` | Added endpoint entries for the new API routes (additive). |
| 13 | `frontend/js/dashboard.js` | `workforce.html` role list now includes `supervisor` and `laundry` so those staff can open their own attendance page. No capability is granted by this list. |

## New files (11)

| # | File | Purpose |
|---|------|---------|
| 1 | `backend/apps/staff_operations/scheduling_models.py` | `ShiftPattern`, `PublicHoliday`, `MonthlySchedule`, `MonthlyScheduleEntry`. |
| 2 | `backend/apps/staff_operations/attendance_settings_models.py` | `AttendanceSettings` singleton (method switches, grace period, hotel coordinates/radius) and append-only `AttendanceCorrection`. |
| 3 | `backend/apps/staff_operations/services/monthly_schedule_service.py` | Generation (per-staff → department → hotel-wide pattern precedence), publish/materialisation through the existing `create_shift_assignment` (so overlap and leave checks are reused), manual-day editing, holiday/leave marking, and `attendance_status_for_day()`. |
| 4 | `backend/apps/staff_operations/services/attendance_alternatives_service.py` | GPS haversine verification, manager-recorded attendance (reason + recorder + idempotency) and audited corrections that preserve the original values. |
| 5 | `backend/apps/staff_operations/views_scheduling.py` | Scheduling API: patterns, holidays, monthly schedules (list/create/detail/generate/publish/calendar/export), entry editing, my-schedule. |
| 6 | `backend/apps/staff_operations/views_attendance_alternatives.py` | Settings (read for staff, **administrator-only** write), manual attendance, correction list/create, schedule-linked attendance dashboard. |
| 7 | `backend/apps/accounts/migrations/0039_add_supervisor_laundry_roles.py` | Adds the role choices and seeds capability rows (reversible). |
| 8 | `backend/apps/staff_operations/migrations/0021_monthly_scheduling_and_attendance_alternatives.py` | New tables + additive attendance columns + seeds the Supervisor/Laundry department registry rows and the attendance-settings singleton (reversible). |
| 9 | `backend/apps/staff_operations/migrations/0022_add_staff_profile_shift_pattern.py` | `StaffProfile.shift_pattern` FK. |
| 10 | `backend/tests/test_monthly_scheduling.py` | 10 tests: 2/1, 3/1, 5/2, custom cycles, generation, manual override preservation, holidays, publish, status calculation, per-staff pattern precedence, generator overrides. |
| 11 | `backend/tests/test_attendance_alternatives.py` | 7 tests: self-attendance gating, GPS in/out and enforcement, manual recording + idempotency, corrections preserving originals, Supervisor/Laundry privilege boundaries, admin-only settings, dashboard. |
