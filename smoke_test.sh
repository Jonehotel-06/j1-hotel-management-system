#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# J-ONE December 4 critical fixes — deployment smoke check
#
# One command that proves the five fixes are present and working on a deployed
# checkout, before anyone tells the hotel it is safe.
#
#   ./smoke_test.sh                 # from the repository root
#   ./smoke_test.sh /path/to/repo   # explicit root
#
# It runs three independent layers and stops at the first hard failure:
#
#   1. STATIC   — the app boots, migrations are in sync, the new modules and the
#                 new endpoint exist, the frontend JS parses.
#   2. BACKEND  — the pytest suites that cover issues 1, 2, 4 and 5, plus the
#                 pre-existing suites those changes touch.
#   3. FRONTEND — the camera readiness helper tests (issue 3), which need Node
#                 but no browser.
#
# Exit codes: 0 = everything passed, 1 = a check failed, 2 = environment problem
# (no interpreter / no Node). Nothing here touches production data: the backend
# tests use Django's throwaway test database, and no email or provider call is
# made (the provider is mocked in the suites).
# ---------------------------------------------------------------------------
set -uo pipefail

ROOT="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
BACKEND="$ROOT/backend"
FAILED=0
SKIPPED=0

bold()  { printf '\033[1m%s\033[0m\n' "$*"; }
ok()    { printf '  \033[32mPASS\033[0m  %s\n' "$*"; }
bad()   { printf '  \033[31mFAIL\033[0m  %s\n' "$*"; FAILED=$((FAILED+1)); }
skip()  { printf '  \033[33mSKIP\033[0m  %s\n' "$*"; SKIPPED=$((SKIPPED+1)); }
note()  { printf '        %s\n' "$*"; }

# Locate a Python that can import Django. Prefer a project venv.
# Honour an explicit PYTHON override first, then walk up looking for a venv.
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in \
      "$ROOT/.venv/bin/python" \
      "$ROOT/../.venv/bin/python" \
      "$ROOT/../../.venv/bin/python" \
      "$ROOT/backend/.venv/bin/python" \
      "$(command -v python3 || true)" \
      "$(command -v python || true)"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ] && "$candidate" -c 'import django' >/dev/null 2>&1; then
      PY="$candidate"; break
    fi
  done
fi
if [ -z "$PY" ]; then
  printf '\033[31mNo Python interpreter with Django found.\033[0m\n' >&2
  printf 'Activate the project virtualenv, install backend/requirements.txt, or run:\n' >&2
  printf '  PYTHON=/path/to/python ./smoke_test.sh\n' >&2
  exit 2
fi

bold "J-ONE December 4 fixes — smoke check"
echo  "  repo:   $ROOT"
echo  "  python: $PY ($("$PY" -c 'import django;print("Django "+django.get_version())'))"
echo

# ---------------------------------------------------------------------------
bold "1. STATIC"
# ---------------------------------------------------------------------------
cd "$BACKEND" || { bad "cannot enter $BACKEND"; exit 1; }

if out=$("$PY" manage.py check 2>&1); then
  ok "Django system check"
else
  bad "Django system check"; note "$(echo "$out" | tail -5)"
fi

if out=$("$PY" manage.py makemigrations --check --dry-run 2>&1); then
  ok "models and migrations are in sync"
else
  bad "unapplied model changes — run makemigrations"; note "$(echo "$out" | tail -5)"
fi

# The issue-5 migration must exist (it is the only schema change in this work).
if [ -f "$BACKEND/apps/bookings/migrations/0010_extension_on_credit.py" ]; then
  ok "migration bookings/0010_extension_on_credit.py present"
else
  bad "migration bookings/0010_extension_on_credit.py is missing"
fi

# The new modules must be importable — a syntax error or a bad import fails here
# rather than at 8pm on the reception desk.
MODULES=(
  "apps.bookings.services.guest_eligibility"
  "apps.finance.services.folio_charge_status"
  "apps.finance.services.extension_charge_service"
  "apps.enquiries.services"
)
for module in "${MODULES[@]}"; do
  if "$PY" -c "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.development');django.setup();import $module" >/dev/null 2>&1; then
    ok "imports: $module"
  else
    bad "cannot import: $module"
  fi
done

# Issue 1: the reply endpoint must be routed. Asserted against the URLconf, not
# by reading source, so a mis-registered route is caught.
if "$PY" -c "
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.development')
django.setup()
from django.urls import resolve
m = resolve('/api/admin/enquiries/1/reply/')
assert m.url_name or m.func, 'no view'
print(m.func.view_class.__name__)
" >/dev/null 2>&1; then
  ok "route: POST/GET /api/admin/enquiries/<pk>/reply/"
else
  bad "route /api/admin/enquiries/<pk>/reply/ is not registered (issue 1)"
fi

# Frontend syntax (no browser needed).
if command -v node >/dev/null 2>&1; then
  for js in "$ROOT/frontend/js/dashboard.js" \
            "$ROOT/frontend/js/face-verification.js" \
            "$ROOT/frontend/js/minimart.js" \
            "$ROOT/frontend/js/reception-services.js"; do
    if [ -f "$js" ] && node --check "$js" >/dev/null 2>&1; then
      ok "syntax: $(basename "$js")"
    else
      bad "syntax error / missing file: $(basename "$js")"
    fi
  done
else
  skip "node not installed — frontend syntax checks skipped"
fi
echo

# ---------------------------------------------------------------------------
bold "2. BACKEND TESTS"
# ---------------------------------------------------------------------------
# The suites that cover the December 4 work, plus the pre-existing behaviour
# those changes touch. Deliberately NOT the whole suite: this is a smoke check,
# and the full suite contains known-unrelated failures (see the reports).
SUITES=(
  # issues 1, 2, 4, 5 — written for this work
  "tests/test_enquiry_reply.py"
  "tests/test_checked_in_guest_eligibility.py"
  "tests/test_folio_charge_and_credit_extension.py"
  # regressions the changes could plausibly cause
  "tests/test_enquiries.py"
  "tests/test_pass_regressions.py"
  "tests/test_stay_extension.py"
  "tests/test_urgent_extension_cash.py"
  "tests/test_minimart_room_charge.py"
  "tests/test_reception_minimart_repair.py"
  "tests/test_pos.py"
  "tests/test_pos_tender_balance.py"
  "tests/test_incident_endpoint_repairs.py"
  "tests/test_reception_terminal_face.py"
  "tests/test_staff_face_verification.py"
  "tests/test_query_efficiency.py"
)

for suite in "${SUITES[@]}"; do
  if [ ! -f "$BACKEND/$suite" ]; then
    skip "$suite (not present in this checkout)"
    continue
  fi
  # Each suite gets its own process so one crash cannot mask the next result.
  # The settings module is stated explicitly (and -c /dev/null suppresses any
  # ambient pytest.ini) so this works on a machine that has no pytest config of
  # its own — the repository ships none.
  if out=$("$PY" -m pytest "$suite" -q -p no:randomly \
             -c /dev/null --rootdir="$BACKEND" \
             --ds=config.settings.development 2>&1); then
    summary=$(echo "$out" | grep -E '[0-9]+ passed' | tail -1)
    ok "$(basename "$suite")  — ${summary:-passed}"
  else
    bad "$(basename "$suite")"
    echo "$out" | grep -E '^FAILED|^ERROR' | head -5 | while read -r line; do note "$line"; done
  fi
done
echo

# ---------------------------------------------------------------------------
bold "3. FRONTEND TESTS (issue 3 — camera readiness)"
# ---------------------------------------------------------------------------
CAM_TEST="$ROOT/frontend/tests/face_camera_readiness.test.js"
if ! command -v node >/dev/null 2>&1; then
  skip "node not installed — camera readiness tests skipped"
elif [ ! -f "$CAM_TEST" ]; then
  skip "face_camera_readiness.test.js not present"
else
  if out=$(node "$CAM_TEST" 2>&1); then
    passed=$(echo "$out" | grep -E '^# pass' | awk '{print $3}')
    ok "face_camera_readiness.test.js — ${passed:-?} passed"
  else
    bad "face_camera_readiness.test.js"
    echo "$out" | grep -E '^not ok' | head -5 | while read -r line; do note "$line"; done
  fi
  # Browser suites. These need Playwright AND a Chromium that can actually
  # launch; on a box without the browser's system libraries, say so plainly
  # rather than pretending they ran.
  if "$PY" -c 'from playwright.sync_api import sync_playwright
with sync_playwright() as p: p.chromium.launch().close()' >/dev/null 2>&1; then
    BROWSER_OK=1
  else
    BROWSER_OK=0
  fi
  if [ "$BROWSER_OK" -eq 1 ]; then
    # The December 4 UI changes: enquiries composer, extension dialog,
    # Mini Mart folio note. Drives the shipped files.
    if out=$("$PY" "$ROOT/frontend/tests/december_fixes_ui_test.py" 2>&1); then
      got=$(echo "$out" | grep -oE '[0-9]+ checks passed' | tail -1)
      ok "december_fixes_ui_test.py — ${got:-passed}"
    else
      bad "december_fixes_ui_test.py"
      echo "$out" | grep -E '^FAIL' | head -5 | while read -r line; do note "$line"; done
    fi
    # The repo's own facial-verification browser suite, which this work touches.
    if [ -f "$ROOT/frontend/tests/face_biometric_ui_test.py" ]; then
      if out=$("$PY" "$ROOT/frontend/tests/face_biometric_ui_test.py" 2>&1); then
        ok "face_biometric_ui_test.py (camera UI, no hardware claimed)"
      else
        bad "face_biometric_ui_test.py"
      fi
    fi
  else
    skip "browser UI suites (Playwright/Chromium cannot launch on this machine)"
    note "Run them where a browser is available: reports/testing_report.md"
  fi
fi
echo

# ---------------------------------------------------------------------------
bold "RESULT"
# ---------------------------------------------------------------------------
if [ "$FAILED" -eq 0 ]; then
  printf '  \033[32mAll checks passed\033[0m'
  [ "$SKIPPED" -gt 0 ] && printf ' (%d skipped — see notes above)' "$SKIPPED"
  printf '\n\n'
  cat <<'EOF'
  This proves the code is present and its automated coverage is green.
  It does NOT prove the camera works on the desk hardware.

  Still required before calling issue 3 fixed — at the real terminal:
    * press the action IMMEDIATELY after the camera LED comes on (must wait,
      then succeed — this is what produced the reported modal);
    * sit with a bright window BEHIND you (must give overexposed advice or
      succeed, never "the requested motion was not clear enough");
    * dim the desk light (must name the light, and recover when it is turned on);
    * confirm a different person is still rejected and a photo of a face is
      still refused by anti-spoofing.

  Full checklist: reports/testing_report.md section 5.
EOF
  exit 0
else
  printf '  \033[31m%d check(s) failed\033[0m' "$FAILED"
  [ "$SKIPPED" -gt 0 ] && printf ' (%d skipped)' "$SKIPPED"
  printf '\n  Do not deploy. See reports/testing_report.md.\n\n'
  exit 1
fi
