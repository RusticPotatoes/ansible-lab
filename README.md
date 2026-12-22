# ansible-lab

Generic, offline-stageable Ansible roles that rebuild two things from a fresh OS image:

1. `lab_worker`: a lab offload node (Raspberry Pi 5, Debian or Ubuntu).
2. `endora_service`: the Endora unified app plus the Rust Core trust service as systemd units.

Only `ansible.builtin` modules are used, so no collection installs are needed.
All addresses, names and keys here are placeholders (RFC 5737 `192.0.2.x`, `example.internal`).

## Quickstart (personal disaster recovery)

```sh
cp inventory.example.yml inventory.local.yml   # git-ignored
$EDITOR inventory.local.yml                    # your hosts, user, public keys
make check      # --syntax-check on all playbooks
make dry-run    # --check --diff against inventory.local.yml
make apply      # real run; refuses without a local inventory (never the example one)
make test       # offline test suite
```

Override with `make dry-run INVENTORY=path/to/inv.yml PLAYBOOK=playbooks/lab-worker.yml`.

Run one half only with `playbooks/lab-worker.yml` or `playbooks/endora-service.yml`.
`--tags validate` runs only the fail-closed input checks.

## Community reuse

Override variables in your own inventory or group_vars; defaults live in each role's
`defaults/main.yml`. Stage binaries on the controller and set `endora_core_binary_src`
and `endora_app_binary_src`; nothing is downloaded.

## Safety defaults

- `lab_worker`: Node.js and Rust are off (`lab_worker_install_node`, `lab_worker_install_rust_toolchain`).
  Workspace is `0700`; the env file sets `PYTHONDONTWRITEBYTECODE=1`. Empty user or workspace, workspace `/`,
  and any authorized key line that is not a public key (including `PRIVATE KEY`) are refused.
- `endora_service`: flags match the real binaries (read from `parse_cli_args`, not guessed).
  - Core: `endora-desk --config FILE --listen 127.0.0.1:8797` (no `--bind`, `--db`, or recovery flag; the config file
    `desk.conf` is yours to provide). Non-loopback binds are refused.
  - App: `endora_app.py --host 127.0.0.1 --port 10004 --db PATH --core-url http://127.0.0.1:8797/api/v1/trust`.
  - Opt-in boolean flags, all `false`: `--allow-readonly-live`, `--allow-gvisor-sandbox`, `--allow-weather-live`,
    `--allow-media-live`, `--enable-scheduler`, `--enable-local-embeddings`, `--core-supports-readonly-recovery`.
    Only a real boolean `true` adds one; the string `"false"` or `"yes"` is refused and never enables anything.
  - External connectors (portal, CalDAV, IMAP, Home Assistant, outbound mail) have no CLI flag in `endora_app.py`
    on purpose. They are controlled only through Endora's authenticated policy and vault flow, so this kit
    never emits a flag for them.
  - `ExecStart` arguments are double-quoted. Paths, env names and env values are limited to a safe character set
    (no quotes, backslash, percent, dollar, or newlines); `endora_user` must match `^[a-z_][a-z0-9_-]*$`.
  - Secret-looking env vars are refused. Data dir `0700`, SQLite DB `0600`. Services are not started until
    `endora_start_services: true`.
- `pre-upgrade-backup.sh`: run with services stopped. It uses `sqlite3.backup()`, checks
  `PRAGMA integrity_check`, compares row counts to the source and to the previous backup, writes `0600`, and fails
  closed. Set `ENDORA_BACKUP_ALLOW_ROW_DROP=1` only after an intentional bulk delete.

## Semaphore UI drift management

Point a Semaphore UI project at this repo and create one task template per playbook:

| Template | Playbook | Arguments |
| --- | --- | --- |
| Drift: everything | `site.yml` | `["--check", "--diff"]` |
| Drift: lab worker | `playbooks/lab-worker.yml` | `["--check", "--diff"]` |
| Drift: Endora service | `playbooks/endora-service.yml` | `["--check", "--diff"]` |

Use your own local inventory and SSH key store inside Semaphore (never commit them). Schedule each drift
template with a cron expression, for example nightly. A run that reports `changed` means the host drifted from
the declared state; review the diff, then run a separate template without `--check` to apply.
Keep apply templates manual-only.

## Tests

```sh
python3 -B -W error::ResourceWarning -m unittest discover -s tests -p 'test_*.py'
```
