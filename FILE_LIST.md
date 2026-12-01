# Complete file list

## New files (11)

```
backend/apps/staff_operations/scheduling_models.py
backend/apps/staff_operations/attendance_settings_models.py
backend/apps/staff_operations/services/monthly_schedule_service.py
backend/apps/staff_operations/services/attendance_alternatives_service.py
backend/apps/staff_operations/views_scheduling.py
backend/apps/staff_operations/views_attendance_alternatives.py
backend/apps/accounts/migrations/0039_add_supervisor_laundry_roles.py
backend/apps/staff_operations/migrations/0021_monthly_scheduling_and_attendance_alternatives.py
backend/apps/staff_operations/migrations/0022_add_staff_profile_shift_pattern.py
backend/tests/test_monthly_scheduling.py
backend/tests/test_attendance_alternatives.py
```

## Modified files (13)

```
backend/apps/accounts/models.py
backend/apps/accounts/departments.py
backend/apps/accounts/capabilities.py
backend/apps/staff_operations/models.py
backend/apps/staff_operations/serializers.py
backend/apps/staff_operations/urls.py
backend/apps/staff_operations/views.py
backend/apps/staff_operations/admin.py
backend/tests/test_approved_11_departments_consolidation.py
frontend/dashboard/staff.html
frontend/dashboard/workforce.html
frontend/js/config.js
frontend/js/dashboard.js
```

## Documentation in this folder

```
README.md
MODIFIED_FILES.md         13 modified files, each with the reason
FILE_LIST.md              this file
INSTALLATION.md           apply / rollback / verify instructions
TEST_RESULTS.md           tests performed and their results
API_REFERENCE.md          every endpoint the patch adds
SECURITY_NOTES.md         permissions, biometrics, audit
acceptance-checklist.md   requirement → implementation → evidence
```

## Explicitly NOT in this folder

- `.env`, `.env.example` (no new variables are required)
- `db.sqlite3` / database dumps
- `node_modules`, `__pycache__`, build output
- Media/uploads, fingerprint data, face templates
- Any untouched file from the original repository
