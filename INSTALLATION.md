# Installation / how to apply this patch

This folder contains **only** the files that were added or changed. Apply them onto your existing repository;
nothing here overwrites your `.env`, your database, or unrelated modules.

## 0. Before you start

```bash
# From the root of your J-ONE project (the folder that contains backend/ and frontend/)
git status                 # make sure the tree is clean, or commit/stash first
git checkout -b feature/monthly-scheduling-attendance
mysqldump -u <user> -p <database> > backup-$(date +%F-%H%M).sql    # production: back up first
```

## 1. Copy the files

The folder mirrors the repository layout, so a plain copy preserves every path:

> The trailing `/.` is important: without it `cp` creates `backend/backend`. This was tested by copying onto a
> fresh clone of the repository and running the full suite there (148 tests, all passing).

```bash
# Linux / macOS — run from the root of your J-ONE project
cp -r JONE-HOTEL-SYSTEM-FIXES/backend/.   ./backend/
cp -r JONE-HOTEL-SYSTEM-FIXES/frontend/.  ./frontend/

# rsync users get the same result (and can preview with --dry-run):
rsync -av JONE-HOTEL-SYSTEM-FIXES/backend/  backend/
rsync -av JONE-HOTEL-SYSTEM-FIXES/frontend/ frontend/
```

Windows (PowerShell):

```powershell
# Copy-Item -Recurse already merges contents; verify afterwards that
# .\backend\backend does NOT exist.
Copy-Item -Recurse -Force .\JONE-HOTEL-SYSTEM-FIXES\backend\*  .\backend
Copy-Item -Recurse -Force .\JONE-HOTEL-SYSTEM-FIXES\frontend\* .\frontend
Test-Path .\backend\backend      # must print False
```

Then sanity-check that the new modules landed and nothing nested:

```bash
ls backend/apps/staff_operations/scheduling_models.py   # must exist
ls backend/backend 2>/dev/null                          # must print nothing
```

Every file in the patch either is new or replaces a file you already have — the lists in `MODIFIED_FILES.md`
tell you exactly which. `.env`, `db.sqlite3`, uploads and media are **not** included and are never touched.

## 2. Dependencies

**No new Python or JavaScript packages are required.** The feature uses what the project already declares:

- Django / DRF (already installed)
- `openpyxl` — already in `requirements.txt`, used for the Excel schedule export
- No ML, camera SDK, face-recognition library or paid API is added

If you want to confirm:

```bash
cd backend
pip install -r requirements.txt      # a no-op on an up-to-date environment
```

## 3. Run the migrations

```bash
cd backend
python manage.py migrate
```

Three migrations apply, in this order:

1. `accounts.0039_add_supervisor_laundry_roles` — adds the two role choices and seeds their capability rows.
2. `staff_operations.0021_monthly_scheduling_and_attendance_alternatives` — creates 10 new tables, adds nullable
   columns to `AttendanceRecord` / `ShiftAssignment`, seeds the Supervisor and Laundry department registry rows
   and the attendance-settings singleton.
3. `staff_operations.0022_add_staff_profile_shift_pattern` — adds the per-staff pattern FK.

They are **additive**: no table is dropped, no column removed, no existing row rewritten. Attendance history,
staff records, departments and fingerprint enrolment data are untouched.

Rollback (if you ever need it, and only after a backup):

```bash
python manage.py migrate staff_operations 0020
python manage.py migrate accounts 0038
```

The data migrations are reversible and delete only the rows they created.

## 4. Restart and verify

```bash
python manage.py check                 # expect: no issues
python manage.py test tests.test_monthly_scheduling tests.test_attendance_alternatives
```

Then sign in as an administrator and open **Workforce**:

- **Monthly schedule** — pick a month, *Open / create*, *Generate*, review, *Publish*.
- **Attendance dashboard** — schedule-linked present/late/absent/off/leave/missing-check-out with filters.
- **Attendance settings** — enable only the methods you can actually support, set the grace period.
- **Staff** page — Supervisor and Laundry now appear in the department and role pickers.

Then sign in as an ordinary staff member (or use the Receptionist Desktop flow) and confirm **My schedule**
and the self clock-in behave as configured.

## 5. Configuration

Nothing new is required in `.env`. The attendance rules live in the database (Attendance settings) so they can be
changed without a redeploy. Existing fingerprint settings (`STAFF_FINGERPRINT_*`) and face settings
(`STAFF_FACE_VERIFICATION_REQUIRED`, retention days) keep working exactly as before.

If you later place the hotel's coordinates, do it in **Attendance settings → Rules** (latitude, longitude, radius),
not in code.

## 6. Order of operations on a live site

1. Back up the database.
2. Copy the files.
3. `python manage.py migrate`.
4. Restart the Django process (gunicorn/uwsgi) and hard-refresh the browser (the JS files changed).
5. Open **Attendance settings** and choose the methods this hotel can support today.
6. Create your shift patterns, then generate and publish the first month.

Nothing is published to staff until you press **Publish**, so you can build a draft month quietly first.
