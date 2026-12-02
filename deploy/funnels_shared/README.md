# Shared funnel settings (one Stripe key file for every funnel)

Every funnel app on the VPS (kegeldoc on 8091, Daygo on 8090, any future fork) reads the funnel
Stripe keys from one file, `/etc/sirius/funnels.env`, so a new funnel never needs keys copied in.

| Setting | Where it lives |
|---|---|
| `STRIPE_SECRET_KEY_FUNNEL`, `STRIPE_PUBLISHABLE_KEY_FUNNEL`, `FUNNEL_STRIPE_MODE`, optional `FUNNEL_SMTP_URL` | `/etc/sirius/funnels.env` (shared) |
| `STRIPE_WEBHOOK_SECRET_FUNNEL` | each app's own `.env`: Stripe gives every webhook endpoint its own secret |
| `FUNNEL_CHARGES_ENABLED` | each app's own `.env`: keys being present never turns charging on by itself |
| Domain, brand, prices, DB paths, `FUNNEL_EMAIL_FROM` | each app's own `.env` |

An app's own `.env` overrides the shared file, so one funnel can move to its own Stripe account
by setting its keys locally.

## Install (done once per host)

```bash
sudo install -d -m 755 /etc/sirius
[ -e /etc/sirius/funnels.env ] || sudo install -m 640 -o root -g ubuntu \
    deploy/funnels_shared/funnels.env.template /etc/sirius/funnels.env
```

Then give each funnel unit the drop-in. Units with an env file get it as `@APP_ENV@`; the
notices units have none, so that line is removed:

```bash
add_dropin() {  # unit, app env file or ""
  sudo install -d /etc/systemd/system/$1.service.d
  if [ -n "$2" ]; then sed "s#@APP_ENV@#$2#" deploy/funnels_shared/funnels-shared.conf
  else grep -v '@APP_ENV@' deploy/funnels_shared/funnels-shared.conf; fi \
    | sudo tee /etc/systemd/system/$1.service.d/funnels-shared.conf >/dev/null
}
add_dropin kegeldoc-app      /home/ubuntu/Sirius/kegeldoc_app/.env
add_dropin kegeldoc-metrics  /home/ubuntu/Sirius/kegeldoc_app/.env
add_dropin kegeldoc-notices  ""
add_dropin funnel-app        /home/ubuntu/Sirius/funnel_app/.env
add_dropin funnel-metrics    /home/ubuntu/Sirius/funnel_app/.env
add_dropin funnel-notices    ""
sudo systemctl daemon-reload
systemctl show kegeldoc-app -p EnvironmentFiles   # shared file first, app .env second
```

A new funnel: run `add_dropin` for its units. Nothing else.

## Fill in the keys

```bash
sudo nano /etc/sirius/funnels.env
sudo systemctl restart kegeldoc-app funnel-app
```

Then check each funnel's `/health` "Billing readiness" section. A key that does not match
`FUNNEL_STRIPE_MODE` is refused loudly there.

## Limits

* Only systemd units see this file. A script run by hand in a shell reads the app's `.env` and the
  repo-root `.env`, not `/etc/sirius/funnels.env`; export it first with
  `set -a; . /etc/sirius/funnels.env; set +a`.
* Every funnel sharing one Stripe account means every webhook endpoint receives every funnel's
  events. Each app logs the other funnels' events as `unmatched` and changes nothing; disputes
  still count against the one account.
