# CRM rebuild timer

`sirius-crm-build.timer` runs `python3 -m crm.build` for kegeldoc, then Routine Lab, every 15
minutes. It reads both funnels' SQLite files and writes `/var/lib/sirius-crm/crm.sqlite3`
(contacts, lifecycle stage, stage history). Stdlib only: no venv.

## Install (on the VPS, after `git pull`)

```bash
cd /home/ubuntu/Sirius && bash deploy/crm/install-crm.sh
```

```bash
cd /home/ubuntu/Sirius && sudo bash deploy/crm/install-crm.sh --apply
```

The first run is plan only. It checks the code, Python, the four funnel databases (as the run
user), does one throwaway build into a temp directory, and renders and verifies the units. `--apply`
installs the two units, enables the timer and runs one build.

## Check

```bash
systemctl list-timers sirius-crm-build.timer && journalctl -u sirius-crm-build -n 5 -o cat
```

Each run logs one JSON line per brand: `contacts`, `stage_changes`, `by_stage`.

## Notes

- Runs as `ubuntu`, the owner of `/var/lib/{funnel,kegeldoc}-app` (mode 0750). Those two
  directories are `ReadWritePaths` only so a WAL reader can map the `-shm` file; the build never
  writes a funnel database.
- Visitors with no email are left out (on 2026-12-05 that was 1,215 kegeldoc visitors against 6
  contacts with an email).
- A run fails on an unknown subscription status (see `crm/stages.py`). Give the status a stage
  in `STATUS_STAGE`, then the next run succeeds.
- The Web UI `crm` views need the gateway deployed with `CRM_DB_PATH=/var/lib/sirius-crm/crm.sqlite3`
  and read access to that directory and to the funnel directories (for timelines). The gateway is
  not deployed yet.
- Remove: `sudo systemctl disable --now sirius-crm-build.timer`, delete the two units from
  `/etc/systemd/system`, `daemon-reload`. `/var/lib/sirius-crm` can then be deleted.
