# Acceptance criteria — requirement → implementation → evidence

| # | Requirement | Implemented in | Evidence |
|---|---|---|---|
| 1 | Managers create flexible patterns with multiple consecutive working and rest days | `ShiftPattern` (SIMPLE N/M + CUSTOM sequence), `shift-patterns/` API, *Shift patterns* card on the Monthly schedule tab | tests: 2/1, 3/1, 5/2, custom; live smoke: `cycle = WORK, WORK, OFF` |
| 2 | Different patterns per staff member and per department | `StaffProfile.shift_pattern` (individual) → department pattern → hotel-wide fallback | `test_staff_profile_pattern_overrides_department_pattern` |
| 3 | Generate, edit and publish monthly schedules | `generate/`, `publish/` with confirmation dialog, `monthly-schedule-entries/<id>/` day editing, calendar | 10 scheduling tests; live smoke generate → publish (20 shifts) |
| 4 | Previous schedules remain accessible | `MonthlySchedule` history list (DRAFT/PUBLISHED/ARCHIVED), *View* opens a saved month | `loadHistory()` / `viewSchedule()`; list API filtered for non-managers |
| 5 | Supervisor and Laundry exist as departments without breaking the existing ones | 13-role/department choices, registry seed, staff form + filters, capability rows | `test_approved_11_departments_consolidation` (updated to 13, passing); live: 13 departments present |
| 6 | Staff record attendance without the fingerprint reader | Self attendance (B) gated by settings, GPS evidence (C), manager recording (D), corrections (E) | 7 attendance tests; live self clock-in recorded as `SELF` |
| 7 | Facial verification only if genuinely reliable | Not claimed. No camera/liveness pipeline exists in this repository, so it is documented as unavailable and left off | `SECURITY_NOTES.md`; face switch defaults off |
| 8 | Attendance connected to the schedule | `attendance_status_for_day()` derives status from the published/planned shift + grace period; both the attendance list and the dashboard use it | tests for OFF_DUTY / LATE; live dashboard showed `ABSENT` for a missed scheduled day and `OFF_DUTY` for an unscheduled staff member |
| 9 | Managers monitor attendance across departments | Attendance dashboard with date/month, department, staff, status and method filters, KPI counters | live API + UI wiring |
| 10 | Staff and administrator permissions stay separated | Capability matrix, admin-only settings write, `attendance.manage` for recording, `shift.manage` for scheduling | `test_attendance_alternatives` boundary tests; live 403 on staff save-attempt path |
| 11 | Existing fingerprint code and unrelated features intact | No fingerprint file modified; all new work is additive | `git status` list; 123-test regression sweep green |
| 12 | Existing functionality preserved | Additive migrations, no drops/renames, no endpoint removals | regression sweep; `migrate --plan` empty after apply; upstream-behaviour check on desktop policy |
| 13 | Application passes its available tests | 123 tests passing in the sweep, 17 new feature tests, static checks clean | `TEST_RESULTS.md` |
| 14 | Only necessary files delivered in a separate folder | `JONE-HOTEL-SYSTEM-FIXES/` with 24 files (13 modified, 11 new) + documentation | `FILE_LIST.md` |

## Known limitations (stated honestly)

- **Facial verification** is not implemented. The repository has descriptor storage and a verification service but
  no camera-capture or liveness UI, and shipping a half-working face check would be worse than none. Methods B–E
  cover attendance in the meantime.
- **PDF schedule export** is not offered because the project only ships CSV/XLSX report exports for this data; Excel
  and CSV are provided (requirement allowed "PDF or Excel where supported").
- Staff sign-in from a personal device still follows the existing Receptionist Desktop policy. Enabling
  *Staff account attendance* lets an **already signed-in** staff member clock from wherever they are, but it does not
  create a new sign-in channel. Opening self-service sign-in for personal phones would be an authentication change
  and was deliberately left out of scope.
