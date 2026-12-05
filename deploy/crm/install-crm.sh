#!/usr/bin/env bash
# Preflight + installer for the CRM rebuild timer (sirius-crm-build.service / .timer).
#
# Run it first with no arguments: it checks, does one throwaway build into a temp directory as
# RUN_USER (reading the funnel databases, writing only the temp file), renders and verifies the
# units, prints a plan, and installs nothing. Run it with --apply, as root, once that reads right.
#
#   REPO_DIR   /home/ubuntu/Sirius   repo checkout that contains crm/
#   RUN_USER   ubuntu                user that owns /var/lib/{funnel,kegeldoc}-app
#   PYTHON     /usr/bin/python3      stdlib only, >= 3.9
#
# It never touches a funnel's .env, unit or database, and never restarts a funnel service.

set -euo pipefail

REPO_DIR="${REPO_DIR:-/home/ubuntu/Sirius}"
RUN_USER="${RUN_USER:-ubuntu}"
PYTHON="${PYTHON:-/usr/bin/python3}"
UNITS_DIR=/etc/systemd/system
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNITS=(sirius-crm-build.service sirius-crm-build.timer)
SOURCES=(/var/lib/kegeldoc-app/responses.sqlite3 /var/lib/kegeldoc-app/billing.sqlite3
         /var/lib/funnel-app/responses.sqlite3 /var/lib/funnel-app/billing.sqlite3)
APPLY=0

case "${1:-}" in
  --apply) APPLY=1 ;;
  "") ;;
  *) echo "usage: $0 [--apply]" >&2; exit 64 ;;
esac

say()  { printf '%s\n' "$*"; }
ok()   { printf '  ok      %s\n' "$*"; }
fail() { printf '  FAIL    %s\n' "$*"; BAD=$((BAD + 1)); }
BAD=0

# Run a command as RUN_USER: directly if we already are, else through sudo.
as_user() {
  if [ "$(id -un)" = "$RUN_USER" ]; then "$@"; else sudo -n -u "$RUN_USER" -- "$@"; fi
}

TMP=$(mktemp -d)
chmod 0755 "$TMP"
# Under sudo the temp dir is root's; the throwaway build runs as RUN_USER and writes into it.
if [ "$(id -u)" = 0 ] && id "$RUN_USER" >/dev/null 2>&1; then chown "$RUN_USER" "$TMP"; fi
trap 'rm -rf "$TMP"' EXIT

say "== CRM rebuild timer preflight ($([ "$APPLY" = 1 ] && echo APPLY || echo "plan only")) =="

# --- 1. code and interpreter -----------------------------------------------
say "1. code and interpreter"
for f in crm/__init__.py crm/stages.py crm/build.py; do
  if [ -f "$REPO_DIR/$f" ]; then ok "$REPO_DIR/$f"; else fail "missing $REPO_DIR/$f (git pull?)"; fi
done
if [ -x "$PYTHON" ] && "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  ok "$PYTHON is $("$PYTHON" -c 'import platform; print(platform.python_version())')"
else
  fail "$PYTHON missing or older than 3.9"
fi
if id "$RUN_USER" >/dev/null 2>&1; then ok "user $RUN_USER exists"; else fail "no user $RUN_USER"; fi

# --- 2. sources readable by RUN_USER ---------------------------------------
say "2. funnel databases readable by $RUN_USER"
for s in "${SOURCES[@]}"; do
  if as_user test -r "$s"; then ok "$s"; else fail "$s missing or unreadable as $RUN_USER"; fi
done

# --- 3. one throwaway build ------------------------------------------------
say "3. throwaway build into $TMP (sources read, nothing else written)"
if [ "$BAD" = 0 ]; then
  for brand in kegeldoc routinelab; do
    if out=$(cd "$REPO_DIR" && as_user env CRM_DB_PATH="$TMP/crm.sqlite3" PYTHONDONTWRITEBYTECODE=1 \
               "$PYTHON" -m crm.build --brand "$brand" 2>&1); then
      ok "$brand: $out"
    else
      fail "$brand build failed: $out"
    fi
  done
else
  say "  skipped: fix the failures above first"
fi

# --- 4. units render and verify ---------------------------------------------
say "4. units"
for u in "${UNITS[@]}"; do
  sed -e "s|@RUN_USER@|$RUN_USER|g" -e "s|@REPO_DIR@|$REPO_DIR|g" -e "s|@PYTHON@|$PYTHON|g" \
      "$SRC_DIR/$u" > "$TMP/$u"
  if leftover=$(grep -o '@[A-Z_]*@' "$TMP/$u"); then
    fail "$u still has tokens: $(printf '%s ' $leftover)"
  else
    ok "rendered $u"
  fi
done
if command -v systemd-analyze >/dev/null 2>&1; then
  if verify=$(systemd-analyze verify "$TMP/sirius-crm-build.service" "$TMP/sirius-crm-build.timer" 2>&1 \
                | grep -F "sirius-crm-build" || true) && [ -z "$verify" ]; then
    ok "systemd-analyze verify: no findings for our units"
  else
    fail "systemd-analyze verify:"; printf '%s\n' "$verify" | sed 's/^/          /'
  fi
else
  fail "systemd-analyze not available"
fi

if [ "$APPLY" = 0 ]; then
  say ""
  if [ "$BAD" -gt 0 ]; then
    say "plan only — $BAD blocker(s) above. Nothing installed."
    exit 1
  fi
  say "plan only — nothing installed. To install: sudo REPO_DIR=$REPO_DIR RUN_USER=$RUN_USER $0 --apply"
  say "it will: copy the two units to $UNITS_DIR, daemon-reload, enable --now the timer, run one build"
  exit 0
fi

# --- apply -----------------------------------------------------------------
[ "$BAD" = 0 ] || { say "refusing --apply: $BAD blocker(s) above"; exit 1; }
[ "$(id -u)" = 0 ] || { say "--apply needs root"; exit 1; }
for u in "${UNITS[@]}"; do install -m 0644 "$TMP/$u" "$UNITS_DIR/$u"; done
systemctl daemon-reload
systemctl enable --now sirius-crm-build.timer
systemctl start sirius-crm-build.service
say ""
systemctl --no-pager --lines=0 status sirius-crm-build.service | sed -n '1,4p' || true
journalctl -u sirius-crm-build.service -n 4 --no-pager -o cat || true
systemctl list-timers --no-pager sirius-crm-build.timer | sed -n '1,2p'
result=$(systemctl show -p Result --value sirius-crm-build.service)
say "last run: Result=$result"
[ "$result" = success ]
