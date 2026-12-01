# API reference — endpoints added by this patch

Base: `/api/admin/staff-operations/`. All responses use the project's standard envelope
`{"success": true, "message": "...", "data": …}` and the standard `pagination` block on lists.
Every endpoint is capability-gated on the server; the browser is never the authority.

## Shift patterns & holidays (manage: `shift.manage`)

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `shift-patterns/` | List / create work-rest cycles |
| PATCH | `shift-patterns/<id>/` | Update a cycle |
| GET/POST | `public-holidays/` | List (any clock user) / create (`shift.manage`) |

Pattern body: `{code, name, department, mode: SIMPLE|CUSTOM, work_days, rest_days, custom_sequence[], default_template, start_offset, is_active}`.
`SIMPLE` = N consecutive working days then M consecutive rest days; `CUSTOM` = an explicit WORK/OFF list (max 31).

## Monthly schedules

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `monthly-schedules/` | List / create (creation is idempotent per year+month+department) |
| GET/PATCH | `monthly-schedules/<ref>/` | Detail with entries / edit title & notes |
| POST | `monthly-schedules/<ref>/generate/` | Auto-generate the month |
| POST | `monthly-schedules/<ref>/publish/` | Publish and materialise planned shifts |
| GET | `monthly-schedules/<ref>/calendar/` | Day-by-day calendar payload |
| GET | `monthly-schedules/<ref>/export/?export=csv\|xlsx` | Download the month |
| PATCH | `monthly-schedule-entries/<id>/` | Edit one staff member's day |
| GET | `my-schedule/?year=&month=` | The caller's own **published** roster |

Generate body: `{staff_ids?: [], pattern_id?: int, template_id?: int, overwrite_manual?: bool}`.
Publish returns `{created, skipped, conflicts[], already_published}`.

> **Export note:** use `?export=`. DRF reserves `?format=` for renderer negotiation and this project ships a
> JSON renderer only, so `?format=csv` returns 404 before the view runs. `?format=` is still accepted as a
> fallback for compatibility.

## Alternative attendance

| Method | Path | Purpose |
|---|---|---|
| GET | `attendance-settings/` | Any user who can clock in may read the switches |
| PATCH | `attendance-settings/` | **Administrator only** — enable/disable methods, grace period, hotel position, radius |
| POST | `attendance/manual/` | Manager/supervisor records attendance (`attendance.manage`) |
| GET | `attendance/<ref>/corrections/` | Correction history for a record |
| POST | `attendance/<ref>/correct/` | Apply a correction (original preserved) |
| GET | `attendance/dashboard/` | Schedule-linked attendance report |
| POST | `attendance/clock/` | Existing endpoint — now honours the settings switches |

Manual body: `{staff_id, action: CLOCK_IN|CLOCK_OUT, occurred_at, reason (≥10 chars), idempotency_key}`.
Correction body: `{clock_in_at?, clock_out_at?, business_date?, reason (≥10 chars)}`.
Clock body (extended, all optional): `{action, idempotency_key, shift_reference, latitude, longitude, accuracy}`.

Dashboard filters: `date`, `month`, `department`, `staff_id`, `attendance_status`, `verification_method`,
`page`, `page_size`. Statuses: `PRESENT, LATE, ABSENT, OFF_DUTY, ON_LEAVE, HOLIDAY, MISSING_CHECKOUT,
UNSCHEDULED_PRESENT, SCHEDULED`.

## Staff profiles (existing endpoint, extended)

`profiles/` and `profiles/<id>/` accept `shift_pattern` (an active pattern id or `null`) and return
`shift_pattern`, `shift_pattern_name`, `shift_pattern_code`.
