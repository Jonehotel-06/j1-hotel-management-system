# J-ONE urgent fixes — staging delivery

Source: public GitHub `Jonehotel-06/j1-hotel-management-system`, commit `e33983261a17e36cd9338a996527b5a0845faa22`. No ZIP was provided for comparison. Work was performed in a separate clone; the remote repository and hotel data were not modified. This package contains changed/new source files only. **Do not treat this as production-verified:** the full backend suite, real browser/camera testing, and production-database concurrency testing remain outstanding.

## Findings and changes

### Room changing
- The frontend API helper already sent the correct `assignment_id` and `room_id`, but no production UI called it. The booking detail page now offers Change room per assignment; it requests suitable replacements from a new booking-management-protected endpoint and submits the existing action, with an optional audit reason.
- The original service excluded the entire booking from overlap checks, allowing another assignment in the same booking to be selected. It re-pointed a checked-in assignment without moving room status or operational `StayRoom` history. The change now re-reads/locks the booking and assignment, retains the existing room-type lock, locks rooms, rejects duplicate, unready, occupied, wrong-type, conflicting, expired-pending and closed-booking moves, updates physical occupancy for checked-in moves, flags the vacated room dirty only if no other checked-in assignment remains, and preserves historical stay-room records. Audit/stay events capture the reason, actor and rooms. Payment/reservation records are not recreated.
- The new candidate list is advisory; the mutation repeats validation transactionally. Occupied-room rejection is conservative even for future stays.

### Facial verification
- The vendored face-api exposes and uses its own `faceapi.tf`; the previous loader started loading models without selecting and awaiting that instance's backend. The loader now selects WebGL and awaits readiness, with CPU fallback, before model loading. Its shared promise prevents concurrent initialization, resets on failure, and removes failed script elements for retries. Model-load retries now wait for every in-flight load to settle, and already-loaded models are reused. Existing biometric thresholds, template handling, approval and anti-spoof logic were not weakened or changed.

### Monthly staff scheduling
- Previously generation chose every eligible employee in scope when no `staff_ids` were supplied; the UI offered no staff selector or durable monthly roster. Added a roster model, migration, management-protected API, prominent monthly button, search, registry-based department filter, select-all-visible, add/update, draft-only remove with confirmation, and month-specific per-person pattern/template overrides. Server eligibility rejects inactive/suspended/ended staff, out-of-scope staff and duplicates; changes are audited. Existing draft calendar entries for explicitly removed people are deleted after confirmation.
- New UI-created schedules use explicit rosters. Legacy API-created schedules retain their existing all-in-scope behavior for compatibility; first roster edit on an existing schedule imports staff already present in its entries before applying the change. Generate uses explicit roster membership and preserves manual changes by default. Publishing checks that every selected member has a complete month's entries. Published schedules must be edited day-by-day rather than regenerated; draft roster removal cannot remove published records. The existing daily-shift endpoints and UI were not intentionally changed. A further bug fix makes publish conflict handling atomic: if any planned shift conflicts, new materialised shifts are rolled back and the schedule stays draft. The UI reports which days need correction. Published day edits now create a new valid planned shift rather than reusing an idempotency key that pointed to a cancelled one; completed shifts are protected from this edit path.
- Fixed whole-hotel month lookup to avoid selecting a department-specific schedule. Pattern form department options now come from the existing registry instead of a hardcoded list.

## Files

- `backend/apps/bookings/services/booking_service.py`, `urls_admin.py`, `views_admin.py`
- `backend/apps/staff_operations/models.py`, `scheduling_models.py`, `serializers.py`, `services/monthly_schedule_service.py`, `urls.py`, `views_scheduling.py`
- `backend/apps/staff_operations/migrations/0023_monthlyschedule_explicit_staff_monthlyschedulestaff.py` (new)
- `backend/tests/test_urgent_room_change.py`, `test_urgent_monthly_roster.py` (new)
- `frontend/dashboard/booking-details.html`, `workforce.html`
- `frontend/js/api.js`, `face-verification.js`
- `frontend/tests-js/test-urgent-face-init.js`, `frontend/tests-browser/test_urgent_face_models.py` (new)

## Tests and checks actually run

- Django development `check`, `makemigrations --check --dry-run`, Python compilation, JavaScript syntax and `git diff --check`: passed. The migration was applied to disposable SQLite databases; no production migration was run.
- `python manage.py test tests.test_urgent_monthly_roster tests.test_urgent_room_change tests.test_monthly_scheduling --noinput`: 24 passed on SQLite. New tests include publish conflict rollback/retry without touching a daily shift; published day reschedule/off/work transitions; protection of completed shifts; department scope and admin/manager/supervisor/staff permissions; and retaining occupancy when another active stay still occupies the old room.
- Prior targeted Django run including facial backend and breakfast roster tests: 46 passed before the latest changes. Separate JS initialization/face tests: 9 passed. Inline HTML scripts parsed successfully.
- Headless Chromium with the actual bundled face-api and weights: models loaded on WebGL, blank canvas correctly yielded no detections, recognition network produced a finite 128-component vector. `python frontend/tests-browser/test_urgent_face_models.py` passed. This synthetic-canvas smoke test is **not** a face, camera, liveness or real enrollment verification.
- A separate disposable local SQLite database and actual Django server were used for headless Chromium desktop UI tests: a real manager login moved a booked room through the UI, then opened a month, selected a laundry employee, generated 31 entries and published. A 390px-wide Chromium viewport showed 31 published My Schedule rows for that employee, with no page-level horizontal overflow in that check. The employee UI test used a locally minted test JWT; the normal staff login correctly refused access without the registered reception workstation. Thus the staff sign-in journey itself was not verified. These are narrow smoke tests, not full UI/device coverage.
- Full Node suite before the final loader micro-change: 1,113 tests, 1,014 passed, 23 failed, 76 skipped; the same 23 failure names occur on the unmodified GitHub baseline. The final loader change was separately covered by the 9 passing face tests and real Chromium smoke above.
- The full Django suite was started again in the background; it has not completed and its final results are unknown. It started before the most recent publish and facial retry changes, so even eventual results do not replace a fresh full run on the final files. The earlier full-suite attempt timed out after 180 seconds.

## Remaining blockers and cautions

- Real camera permission/device testing, real-face detection, liveness and complete enrollment-to-approval-to-verification were not performed. The synthetic descriptor does not validate biometric matching. Test all supported browsers and real hardware before deployment.
- SQLite does not verify production row locks. Test concurrent room allocation, lock ordering, housekeeping/room-status transitions, and legacy in-house stays on the production database engine in staging. All room-changing and payment/permission edge cases have not yet been tested.
- The new atomic conflict rule applies to new publish attempts; previously published incomplete schedules are not automatically repaired. They require review and authorised per-day correction. Overrides are selected in batches through the roster dialog; there is no dedicated staff-row calendar view. Legacy schedules remain all-in-scope until explicitly converted through staff selection. An already generated legacy draft can have many people imported into its roster on first edit; review carefully.
- Complete the full backend suite and broader administrator/manager/supervisor/staff permission, department-filter, daily-shift, migration-upgrade, integration and UI regression testing. Existing production data and external integrations were unavailable. The live browser tests used synthetic records and do not prove existing integration behavior. These changes should not be deployed solely on the evidence in this report.
