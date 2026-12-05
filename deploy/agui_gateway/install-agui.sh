#!/usr/bin/env bash
# Preflight + installer for the Sirius dashboard at https://crm.vegastudios.site.
#
# No arguments: checks and prints a plan, changes nothing. --apply (as root):
#   1. agui_gateway/.venv from agui_gateway/requirements.txt (if missing or stale)
#   2. agui_gateway/.env (0600, owned by RUN_USER) with a random AGUI_GATEWAY_TOKEN and
#      AGUI_SESSION_SECRET, only if the file does not exist; an existing file is never rewritten
#   3. sirius-agui.service installed, enabled, started; /healthz must answer
#   4. the tunnel: an ingress rule for HOSTNAME -> 127.0.0.1:8095 added before the catch-all in
#      /etc/cloudflared/config.yml (timestamped backup first, `ingress validate` must say OK or the
#      backup is restored), the DNS record created with `cloudflared tunnel route dns`, and
#      cloudflared restarted. The restart drops tunnel connections for a few seconds, which every
#      funnel on this tunnel feels.
# The password is never handled here: run agui_gateway/.venv/bin/python -m agui_gateway.set_password
# afterwards, then `sudo systemctl restart sirius-agui`. Until then the login page says
# "not configured" and nothing is served.

set -euo pipefail

REPO_DIR="${REPO_DIR:-/home/ubuntu/Sirius}"
RUN_USER="${RUN_USER:-ubuntu}"
HOSTNAME_PUBLIC="${HOSTNAME_PUBLIC:-crm.vegastudios.site}"
PORT=8095
CF_CONFIG=/etc/cloudflared/config.yml
UNITS_DIR=/etc/systemd/system
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$REPO_DIR/agui_gateway/.venv"
ENV_FILE="$REPO_DIR/agui_gateway/.env"
APPLY=0

case "${1:-}" in
  --apply) APPLY=1 ;;
  "") ;;
  *) echo "usage: $0 [--apply]" >&2; exit 64 ;;
esac

say()  { printf '%s\n' "$*"; }
ok()   { printf '  ok      %s\n' "$*"; }
todo() { printf '  todo    %s\n' "$*"; }
fail() { printf '  FAIL    %s\n' "$*"; BAD=$((BAD + 1)); }
BAD=0
as_user() { if [ "$(id -un)" = "$RUN_USER" ]; then "$@"; else sudo -n -u "$RUN_USER" -H -- "$@"; fi; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT

say "== dashboard install for https://$HOSTNAME_PUBLIC ($([ "$APPLY" = 1 ] && echo APPLY || echo "plan only")) =="

say "1. code, python, cloudflared"
for f in agui_gateway/server.py agui_gateway/auth.py agui_gateway/requirements.txt crm/export.py; do
  [ -f "$REPO_DIR/$f" ] && ok "$f" || fail "missing $REPO_DIR/$f (git pull?)"
done
python3 -c 'import venv, ensurepip' 2>/dev/null && ok "python3 venv available" || fail "python3 -m venv unavailable"
command -v cloudflared >/dev/null && ok "cloudflared $(cloudflared --version 2>&1 | awk '{print $3}')" \
  || fail "cloudflared not installed"
TUNNEL=$(sed -n 's/^tunnel:[[:space:]]*//p' "$CF_CONFIG" 2>/dev/null | head -1)
[ -n "$TUNNEL" ] && ok "tunnel $TUNNEL in $CF_CONFIG" || fail "no tunnel id in $CF_CONFIG"
[ -f "/home/$RUN_USER/.cloudflared/cert.pem" ] && ok "origin cert for DNS routing" \
  || fail "/home/$RUN_USER/.cloudflared/cert.pem missing (needed to create the DNS record)"
if ss -ltn 2>/dev/null | grep -q "127.0.0.1:$PORT "; then
  systemctl is-active --quiet sirius-agui && ok "port $PORT held by sirius-agui" \
    || fail "port $PORT already in use by something else"
else
  ok "port $PORT free"
fi

say "2. venv and env file"
[ -x "$VENV/bin/python" ] && ok "venv exists" || todo "create $VENV and install requirements"
if [ -f "$ENV_FILE" ]; then
  ok "$ENV_FILE exists (left as is)"
  grep -q '^AGUI_LOGIN_PASSWORD_HASH=pbkdf2_sha256\$' "$ENV_FILE" && ok "login configured" \
    || todo "login not set yet: run set_password after install"
else
  todo "create $ENV_FILE (0600) with a random token and session secret"
fi

say "3. unit"
sed -e "s|@RUN_USER@|$RUN_USER|g" -e "s|@REPO_DIR@|$REPO_DIR|g" "$SRC_DIR/sirius-agui.service" > "$TMP/sirius-agui.service"
if grep -q '@[A-Z_]*@' "$TMP/sirius-agui.service"; then fail "unit has tokens left"; else ok "rendered sirius-agui.service"; fi
verify=$(systemd-analyze verify "$TMP/sirius-agui.service" 2>&1 | grep -F sirius-agui.service \
         | grep -v "EnvironmentFile\|No such file" || true)
[ -z "$verify" ] && ok "systemd-analyze verify: no findings" || { fail "systemd-analyze:"; say "$verify"; }

say "4. tunnel ingress and DNS"
if grep -qE "hostname:[[:space:]]*$HOSTNAME_PUBLIC[[:space:]]*$" "$CF_CONFIG"; then
  ok "ingress rule for $HOSTNAME_PUBLIC already present"
  INGRESS_NEEDED=0
else
  todo "add ingress $HOSTNAME_PUBLIC -> http://127.0.0.1:$PORT before the catch-all"
  INGRESS_NEEDED=1
fi
if getent hosts "$HOSTNAME_PUBLIC" >/dev/null 2>&1; then ok "$HOSTNAME_PUBLIC resolves"; else todo "create DNS record (cloudflared tunnel route dns)"; fi

if [ "$APPLY" = 0 ]; then
  say ""
  [ "$BAD" -gt 0 ] && { say "plan only — $BAD blocker(s) above. Nothing changed."; exit 1; }
  say "plan only — nothing changed. Apply: sudo bash $0 --apply"
  exit 0
fi

[ "$BAD" = 0 ] || { say "refusing --apply: $BAD blocker(s)"; exit 1; }
[ "$(id -u)" = 0 ] || { say "--apply needs root"; exit 1; }

say ""; say "== applying =="
if [ ! -x "$VENV/bin/python" ]; then as_user python3 -m venv "$VENV"; fi
as_user "$VENV/bin/pip" install --quiet --disable-pip-version-check -r "$REPO_DIR/agui_gateway/requirements.txt"
ok "venv ready"

if [ ! -f "$ENV_FILE" ]; then
  as_user sh -c "umask 077 && { echo '# created by install-agui.sh; login: python -m agui_gateway.set_password'; \
    echo AGUI_GATEWAY_TOKEN=\$(python3 -c 'import secrets; print(secrets.token_urlsafe(40))'); \
    echo AGUI_SESSION_SECRET=\$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))'); } > '$ENV_FILE'"
  ok "created $ENV_FILE (0600)"
fi

install -m 0644 "$TMP/sirius-agui.service" "$UNITS_DIR/"
systemctl daemon-reload
systemctl enable --now sirius-agui.service
systemctl restart sirius-agui.service
for _ in $(seq 1 20); do curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null && ok "sirius-agui answers /healthz" \
  || { journalctl -u sirius-agui -n 20 --no-pager -o cat; say "sirius-agui did not come up"; exit 1; }

if [ "$INGRESS_NEEDED" = 1 ]; then
  BACKUP="$CF_CONFIG.bak.$(date -u +%Y%m%dT%H%M%SZ)"
  cp -p "$CF_CONFIG" "$BACKUP"
  python3 - "$CF_CONFIG" "$HOSTNAME_PUBLIC" "$PORT" <<'PY'
import sys
path, host, port = sys.argv[1], sys.argv[2], sys.argv[3]
lines = open(path).read().splitlines()
idx = next(i for i, l in enumerate(lines) if l.strip() == "- service: http_status:404")
indent = lines[idx][: len(lines[idx]) - len(lines[idx].lstrip())]
rule = [f"{indent}- hostname: {host}", f"{indent}  service: http://127.0.0.1:{port}"]
open(path, "w").write("\n".join(lines[:idx] + rule + lines[idx:]) + "\n")
PY
  if cloudflared tunnel --config "$CF_CONFIG" ingress validate 2>&1 | grep -q '^OK'; then
    ok "ingress added and validated (backup $BACKUP)"
  else
    cp -p "$BACKUP" "$CF_CONFIG"; say "ingress validate failed; config restored from $BACKUP"; exit 1
  fi
  [ "$(cloudflared tunnel --config "$CF_CONFIG" ingress rule "https://$HOSTNAME_PUBLIC" 2>&1 | grep -c "127.0.0.1:$PORT")" -ge 1 ] \
    && ok "rule matches $HOSTNAME_PUBLIC" || { cp -p "$BACKUP" "$CF_CONFIG"; say "rule does not match; restored"; exit 1; }
fi
if ! getent hosts "$HOSTNAME_PUBLIC" >/dev/null 2>&1; then
  as_user cloudflared tunnel route dns "$TUNNEL" "$HOSTNAME_PUBLIC" 2>&1 | tail -1
fi
if [ "$INGRESS_NEEDED" = 1 ]; then
  systemctl restart cloudflared
  sleep 5
  systemctl is-active --quiet cloudflared && ok "cloudflared restarted" || { say "cloudflared not active!"; exit 1; }
fi
say ""
say "done. Next, as $RUN_USER:"
say "  cd $REPO_DIR && agui_gateway/.venv/bin/python -m agui_gateway.set_password"
say "  sudo systemctl restart sirius-agui"
say "then open https://$HOSTNAME_PUBLIC"
